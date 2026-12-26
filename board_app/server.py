"""HTTP layer: REST JSON API + Server-Sent Events + static web client.

Standard library only (``http.server``), so the app runs anywhere
Python 3.10+ runs with zero installs:

    python -m board_app --port 8000

Mutations require an ``X-User-Id`` header naming an existing user;
the store enforces board membership on top of that. Reads are open so
the demo board is viewable immediately.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import queue
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

from .broker import format_heartbeat, format_sse
from .errors import ApiError, bad_request, not_found, unauthorized
from .store import BoardStore

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
MAX_BODY_BYTES = 1_000_000
HEARTBEAT_SECONDS = 15


class BoardRequestHandler(BaseHTTPRequestHandler):
    server_version = "ProjectManagementBoard/1.0"
    store: BoardStore  # injected by make_server

    # -- plumbing ---------------------------------------------------------
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if os.environ.get("BOARD_DEBUG"):
            super().log_message(format, *args)

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, error: ApiError) -> None:
        self._send_json(error.status, error.to_dict())

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            raise bad_request("Request body is too large.")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise bad_request("Request body must be valid JSON.")
        if not isinstance(data, dict):
            raise bad_request("Request body must be a JSON object.")
        return data

    def _actor_id(self) -> int:
        raw = self.headers.get("X-User-Id")
        if raw is None or not raw.strip().isdigit():
            raise unauthorized()
        return int(raw)

    # -- routing ------------------------------------------------------------
    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        try:
            self._route(method, path, query)
        except ApiError as error:
            self._send_error(error)
        except BrokenPipeError:
            pass
        except Exception:  # pragma: no cover - defensive guard
            self._send_error(ApiError(500, "internal_error", "Unexpected server error."))

    def _route(self, method: str, path: str, query: dict) -> None:
        store = self.store
        if method == "GET" and path in ("/", "/index.html"):
            return self._serve_static("index.html")
        if method == "GET" and path.startswith("/static/"):
            return self._serve_static(path.removeprefix("/static/"))
        if method == "GET" and path == "/api/health":
            return self._send_json(200, {"status": "ok", "service": "project-management-board"})

        match = re.fullmatch(r"/api/boards/(\d+)/events", path)
        if method == "GET" and match:
            return self._stream_events(int(match.group(1)))

        routes = [
            ("POST", r"/api/users", lambda m: self._created(
                store.create_user(self._body("name"), self._body("email")))),
            ("GET", r"/api/users", lambda m: self._send_json(200, store.list_users())),
            ("GET", r"/api/users/(\d+)", lambda m: self._send_json(
                200, store.get_user(int(m.group(1))))),
            ("POST", r"/api/teams", lambda m: self._created(
                store.create_team(self._body("name"), self._actor_id()))),
            ("GET", r"/api/teams", lambda m: self._send_json(200, store.list_teams())),
            ("GET", r"/api/teams/(\d+)", lambda m: self._send_json(
                200, store.get_team(int(m.group(1))))),
            ("POST", r"/api/teams/(\d+)/members", lambda m: self._send_json(200,
                store.add_team_member(int(m.group(1)), self._require_int("user_id"),
                                      self._actor_id()))),
            ("POST", r"/api/boards", lambda m: self._created(store.create_board(
                self._body("title"), self._actor_id(), self._body("description", ""),
                self._body("team_id")))),
            ("GET", r"/api/boards", lambda m: self._send_json(
                200, store.list_boards(self._query_int(query, "user_id")))),
            ("GET", r"/api/boards/(\d+)", lambda m: self._send_json(
                200, store.get_board(int(m.group(1))))),
            ("PATCH", r"/api/boards/(\d+)", lambda m: self._send_json(
                200, store.update_board(int(m.group(1)), self._actor_id(), self._json()))),
            ("DELETE", r"/api/boards/(\d+)", lambda m: self._deleted(
                store.delete_board(int(m.group(1)), self._actor_id()))),
            ("POST", r"/api/boards/(\d+)/lists", lambda m: self._created(
                store.create_list(int(m.group(1)), self._actor_id(), self._body("title")))),
            ("GET", r"/api/boards/(\d+)/activity", lambda m: self._send_json(200,
                store.list_activity(int(m.group(1)),
                                    self._query_int(query, "limit") or 100))),
            ("PATCH", r"/api/lists/(\d+)", lambda m: self._send_json(200,
                store.rename_list(int(m.group(1)), self._actor_id(), self._body("title")))),
            ("DELETE", r"/api/lists/(\d+)", lambda m: self._deleted(
                store.delete_list(int(m.group(1)), self._actor_id()))),
            ("POST", r"/api/lists/(\d+)/cards", lambda m: self._created(
                store.create_card(int(m.group(1)), self._actor_id(), self._json()))),
            ("GET", r"/api/cards/(\d+)", lambda m: self._send_json(
                200, store.get_card(int(m.group(1))))),
            ("PATCH", r"/api/cards/(\d+)", lambda m: self._send_json(200,
                store.update_card(int(m.group(1)), self._actor_id(), self._json()))),
            ("DELETE", r"/api/cards/(\d+)", lambda m: self._deleted(
                store.delete_card(int(m.group(1)), self._actor_id()))),
            ("POST", r"/api/cards/(\d+)/move", lambda m: self._send_json(200,
                store.move_card(int(m.group(1)), self._actor_id(),
                                self._body("target_list_id"), self._body("index")))),
            ("GET", r"/api/cards/(\d+)/comments", lambda m: self._send_json(
                200, store.list_comments(int(m.group(1))))),
            ("POST", r"/api/cards/(\d+)/comments", lambda m: self._created(
                store.add_comment(int(m.group(1)), self._actor_id(), self._body("body")))),
            ("DELETE", r"/api/comments/(\d+)", lambda m: self._deleted(
                store.delete_comment(int(m.group(1)), self._actor_id()))),
        ]
        for route_method, pattern, handler in routes:
            if route_method != method:
                continue
            matched = re.fullmatch(pattern, path)
            if matched:
                self._cached_json = None
                handler(matched)
                return
        raise not_found("Route")

    # -- body helpers (read once, reuse across field lookups) ----------------
    _cached_json: Optional[dict] = None

    def _json(self) -> dict:
        if self._cached_json is None:
            self._cached_json = self._read_json()
        return self._cached_json

    def _body(self, field: str, default: Any = None) -> Any:
        return self._json().get(field, default)

    def _require_int(self, field: str) -> int:
        value = self._body(field)
        if not isinstance(value, int) or isinstance(value, bool):
            raise bad_request(f"{field} must be an integer.")
        return value

    @staticmethod
    def _query_int(query: dict, field: str) -> Optional[int]:
        values = query.get(field)
        if not values:
            return None
        if not values[0].isdigit():
            raise bad_request(f"{field} must be an integer.")
        return int(values[0])

    def _created(self, payload: Any) -> None:
        self._send_json(201, payload)

    def _deleted(self, _result: Any) -> None:
        self._send_json(200, {"deleted": True})

    # -- static files & SSE ----------------------------------------------------
    def _serve_static(self, name: str) -> None:
        safe = Path(name).name  # basename only: no directory traversal
        file_path = STATIC_DIR / safe
        if not file_path.is_file():
            raise not_found("File")
        body = file_path.read_bytes()
        content_type = mimetypes.guess_type(safe)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _stream_events(self, board_id: int) -> None:
        self.store.get_board(board_id)  # 404 before opening the stream
        sub_id, events = self.store.broker.subscribe(board_id)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    event = events.get(timeout=HEARTBEAT_SECONDS)
                    chunk = format_sse(event)
                except queue.Empty:
                    chunk = format_heartbeat()
                self.wfile.write(chunk.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self.store.broker.unsubscribe(sub_id)


def make_server(host: str, port: int, store: BoardStore) -> ThreadingHTTPServer:
    handler = type("BoundBoardHandler", (BoardRequestHandler,), {"store": store})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="project-management-board",
        description="Full stack project management board with live updates.",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db", default=os.environ.get("BOARD_DB", "board.db"),
                        help="SQLite database path (default: board.db)")
    parser.add_argument("--no-seed", action="store_true",
                        help="Do not create demo data on an empty database")
    args = parser.parse_args(argv)

    store = BoardStore(args.db)
    if not args.no_seed:
        seeded = store.seed_demo()
        if seeded:
            print(f"Seeded demo workspace: board {seeded['board_id']} "
                  f"(demo user id {seeded['user_id']})")
    server = make_server(args.host, args.port, store)
    print(f"Project Management Board running at http://{args.host}:{args.port}/", flush=True)
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.shutdown()
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
