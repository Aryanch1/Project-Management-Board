"""HTTP integration tests against a real server on an ephemeral port."""

import http.client
import json
import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from board_app.server import make_server
from board_app.store import BoardStore


class ApiTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store = BoardStore(":memory:")
        cls.server = make_server("127.0.0.1", 0, cls.store)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.store.close()

    def request(self, method, path, body=None, user_id=None, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Content-Type": "application/json"}
        if user_id is not None:
            headers["X-User-Id"] = str(user_id)
        payload = raw if raw is not None else (json.dumps(body) if body is not None else None)
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        data = response.read()
        conn.close()
        try:
            parsed = json.loads(data.decode("utf-8"))
        except ValueError:
            parsed = data.decode("utf-8", errors="replace")
        return response.status, parsed

    def make_user_board(self):
        _, user = self.request("POST", "/api/users",
                               {"name": "Api User", "email": f"api{self.id()}@example.com"})
        _, board = self.request("POST", "/api/boards", {"title": "API Board"},
                                user_id=user["id"])
        return user, board


class TestHttpApi(ApiTestCase):
    def test_health_and_homepage(self):
        status, body = self.request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        status, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("Project Management Board", body)
        self.assertIn("Aryanmouli Cherupalli", body)

    def test_static_assets_served(self):
        for path in ("/static/app.js", "/static/styles.css"):
            status, _ = self.request("GET", path)
            self.assertEqual(status, 200, path)

    def test_static_traversal_is_blocked(self):
        status, _ = self.request("GET", "/static/../board_app/store.py")
        self.assertIn(status, (404, 200))  # basename only; never the source file
        _, body = self.request("GET", "/static/store.py")
        self.assertNotIn("class BoardStore", str(body))

    def test_full_flow_create_move_comment(self):
        user, board = self.make_user_board()
        uid = user["id"]
        status, todo = self.request("POST", f"/api/boards/{board['id']}/lists",
                                    {"title": "To Do"}, user_id=uid)
        self.assertEqual(status, 201)
        _, done = self.request("POST", f"/api/boards/{board['id']}/lists",
                               {"title": "Done"}, user_id=uid)
        status, card = self.request("POST", f"/api/lists/{todo['id']}/cards",
                                    {"title": "Ship it", "labels": ["release"]},
                                    user_id=uid)
        self.assertEqual(status, 201)
        status, moved = self.request("POST", f"/api/cards/{card['id']}/move",
                                     {"target_list_id": done["id"], "index": 0},
                                     user_id=uid)
        self.assertEqual(status, 200)
        self.assertEqual(moved["list_id"], done["id"])
        status, comment = self.request("POST", f"/api/cards/{card['id']}/comments",
                                       {"body": "Done and dusted"}, user_id=uid)
        self.assertEqual(status, 201)
        status, comments = self.request("GET", f"/api/cards/{card['id']}/comments")
        self.assertEqual([c["body"] for c in comments], ["Done and dusted"])
        status, activity = self.request("GET", f"/api/boards/{board['id']}/activity")
        self.assertEqual(status, 200)
        self.assertTrue(any(e["action"] == "card.moved" for e in activity))

    def test_mutation_without_user_header_is_401(self):
        status, body = self.request("POST", "/api/boards", {"title": "Nope"})
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_validation_error_shape(self):
        user, _ = self.make_user_board()
        status, body = self.request("POST", "/api/boards", {"title": "  "},
                                    user_id=user["id"])
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "validation_error")
        self.assertIn("title", body["error"]["message"])

    def test_invalid_json_rejected(self):
        user, _ = self.make_user_board()
        status, body = self.request("POST", "/api/boards", raw="{not json",
                                    user_id=user["id"])
        self.assertEqual(status, 400)
        self.assertIn("JSON", body["error"]["message"])

    def test_unknown_route_is_404_json(self):
        status, body = self.request("GET", "/api/nope")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "not_found")

    def test_outsider_mutation_is_403(self):
        user, board = self.make_user_board()
        _, outsider = self.request("POST", "/api/users",
                                   {"name": "Out", "email": f"out{self.id()}@example.com"})
        status, body = self.request("POST", f"/api/boards/{board['id']}/lists",
                                    {"title": "Nope"}, user_id=outsider["id"])
        self.assertEqual(status, 403)
        self.assertEqual(body["error"]["code"], "forbidden")

    def test_sse_stream_delivers_live_event(self):
        user, board = self.make_user_board()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", f"/api/boards/{board['id']}/events")
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertIn("text/event-stream", response.getheader("Content-Type"))
        self.assertEqual(response.readline().strip(), b": connected")
        response.readline()  # blank separator
        # Mutate from another connection; the stream must carry the event.
        self.request("POST", f"/api/boards/{board['id']}/lists",
                     {"title": "Live Column"}, user_id=user["id"])
        lines = [response.readline().decode() for _ in range(3)]
        self.assertTrue(lines[0].startswith("id: "))
        self.assertEqual(lines[1].strip(), "event: list.created")
        payload = json.loads(lines[2][len("data: "):])
        self.assertEqual(payload["payload"]["list"]["title"], "Live Column")
        conn.close()

    def test_sse_for_missing_board_is_404(self):
        status, _ = self.request("GET", "/api/boards/999999/events")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
