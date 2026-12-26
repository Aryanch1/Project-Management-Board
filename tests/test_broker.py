"""Live-update broker tests: fan-out, board filtering, SSE formatting."""

import json
import os
import queue
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from board_app.broker import EventBroker, format_heartbeat, format_sse
from board_app.store import BoardStore


class TestBroker(unittest.TestCase):
    def test_subscriber_receives_matching_board_event(self):
        broker = EventBroker()
        _, events = broker.subscribe(board_id=7)
        broker.publish("card.created", 7, {"card": {"id": 1}})
        event = events.get_nowait()
        self.assertEqual(event["type"], "card.created")
        self.assertEqual(event["payload"]["card"]["id"], 1)

    def test_other_board_events_are_filtered(self):
        broker = EventBroker()
        _, events = broker.subscribe(board_id=7)
        broker.publish("card.created", 8, {})
        with self.assertRaises(queue.Empty):
            events.get_nowait()

    def test_global_subscriber_receives_everything(self):
        broker = EventBroker()
        _, events = broker.subscribe(board_id=None)
        broker.publish("board.created", 1, {})
        broker.publish("card.moved", 2, {})
        self.assertEqual(events.qsize(), 2)

    def test_event_ids_increase(self):
        broker = EventBroker()
        first = broker.publish("a", 1, {})
        second = broker.publish("b", 1, {})
        self.assertLess(first["id"], second["id"])

    def test_unsubscribe_stops_delivery(self):
        broker = EventBroker()
        sub_id, events = broker.subscribe(board_id=1)
        broker.unsubscribe(sub_id)
        broker.publish("card.created", 1, {})
        self.assertEqual(broker.subscriber_count, 0)
        with self.assertRaises(queue.Empty):
            events.get_nowait()

    def test_slow_consumer_never_blocks_publisher(self):
        broker = EventBroker(max_queue=2)
        broker.subscribe(board_id=1)
        for i in range(10):  # must not raise or block
            broker.publish("card.updated", 1, {"i": i})

    def test_format_sse_wire_shape(self):
        broker = EventBroker()
        event = broker.publish("card.moved", 3, {"card": {"id": 9, "title": "Ship"}})
        wire = format_sse(event)
        lines = wire.strip().split("\n")
        self.assertEqual(lines[0], f"id: {event['id']}")
        self.assertEqual(lines[1], "event: card.moved")
        self.assertTrue(lines[2].startswith("data: "))
        payload = json.loads(lines[2][len("data: "):])
        self.assertEqual(payload["payload"]["card"]["title"], "Ship")
        self.assertTrue(wire.endswith("\n\n"))

    def test_heartbeat_is_sse_comment(self):
        self.assertEqual(format_heartbeat(), ": heartbeat\n\n")

    def test_store_mutations_publish_events(self):
        broker = EventBroker()
        store = BoardStore(":memory:", broker=broker)
        user = store.create_user("Live", "live@example.com")
        board = store.create_board("Live Board", user["id"])
        _, events = broker.subscribe(board_id=board["id"])
        lst = store.create_list(board["id"], user["id"], "To Do")
        card = store.create_card(lst["id"], user["id"], {"title": "Ping"})
        store.add_comment(card["id"], user["id"], "hello")
        types = [events.get_nowait()["type"] for _ in range(3)]
        self.assertEqual(types, ["list.created", "card.created", "comment.added"])
        store.close()


if __name__ == "__main__":
    unittest.main()
