"""In-process publish/subscribe broker that powers Server-Sent Events.

Every mutation publishes a small JSON event. Browsers subscribed to a
board's SSE endpoint receive the event immediately, so open boards stay
in sync without polling. The broker is deliberately transport-agnostic:
``format_sse`` turns an event into wire format, which keeps it unit
testable without a socket.
"""

from __future__ import annotations

import json
import queue
import threading
import time
from typing import Any, Optional


class EventBroker:
    """Thread-safe fan-out of board events to SSE subscribers."""

    def __init__(self, max_queue: int = 256):
        self._lock = threading.Lock()
        self._subscribers: dict[int, queue.Queue] = {}
        self._next_id = 0
        self._max_queue = max_queue
        self._sequence = 0

    def subscribe(self, board_id: Optional[int] = None) -> tuple[int, queue.Queue]:
        """Register a subscriber. ``board_id=None`` receives every event."""
        q: queue.Queue = queue.Queue(maxsize=self._max_queue)
        with self._lock:
            self._next_id += 1
            sub_id = self._next_id
            self._subscribers[sub_id] = (board_id, q)  # type: ignore[assignment]
        return sub_id, q

    def unsubscribe(self, sub_id: int) -> None:
        with self._lock:
            self._subscribers.pop(sub_id, None)

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def publish(self, event_type: str, board_id: Optional[int], payload: dict[str, Any]) -> dict:
        """Broadcast an event to matching subscribers; returns the event."""
        with self._lock:
            self._sequence += 1
            event = {
                "id": self._sequence,
                "type": event_type,
                "board_id": board_id,
                "payload": payload,
                "timestamp": time.time(),
            }
            targets = [
                q for wanted, q in self._subscribers.values()  # type: ignore[misc]
                if wanted is None or wanted == board_id
            ]
        for q in targets:
            try:
                q.put_nowait(event)
            except queue.Full:
                # A slow consumer misses an update rather than blocking
                # every writer; the client re-syncs on reconnect/poll.
                pass
        return event


def format_sse(event: dict) -> str:
    """Serialize one event in Server-Sent Events wire format."""
    data = json.dumps(event, separators=(",", ":"), ensure_ascii=False)
    return f"id: {event['id']}\nevent: {event['type']}\ndata: {data}\n\n"


def format_heartbeat() -> str:
    """SSE comment line that keeps proxies from closing idle streams."""
    return ": heartbeat\n\n"
