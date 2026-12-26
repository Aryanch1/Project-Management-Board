"""SQLite-backed domain store for the Project Management Board.

All business rules live here, independent of HTTP, so the full feature
set is unit testable without sockets:

- users and teams (with membership)
- boards owned by a user, optionally shared with a team
- lists (columns) and cards with assignee, labels, due date, position
- card moves with deterministic re-ordering inside a transaction
- comments and an append-only activity log
- permission checks: only the board owner or members of the board's
  team may mutate board contents; only the owner deletes a board

Positions use spaced integers (1024, 2048, ...) so ordering is stable
and a move renumbers only the affected lists.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .broker import EventBroker
from .errors import bad_request, conflict, forbidden, not_found

POSITION_STEP = 1024
MAX_TITLE = 200
MAX_TEXT = 5000
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
LABEL_RE = re.compile(r"^[\w][\w \-]{0,39}$", re.UNICODE)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS teams (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    owner_id INTEGER NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS team_members (
    team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL DEFAULT 'member',
    PRIMARY KEY (team_id, user_id)
);
CREATE TABLE IF NOT EXISTS boards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    owner_id INTEGER NOT NULL REFERENCES users(id),
    team_id INTEGER REFERENCES teams(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    board_id INTEGER NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    position INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    list_id INTEGER NOT NULL REFERENCES lists(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    assignee_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    labels TEXT NOT NULL DEFAULT '[]',
    due_date TEXT,
    position INTEGER NOT NULL,
    created_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    author_id INTEGER NOT NULL REFERENCES users(id),
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    board_id INTEGER NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
    actor_id INTEGER REFERENCES users(id),
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lists_board ON lists(board_id, position);
CREATE INDEX IF NOT EXISTS idx_cards_list ON cards(list_id, position);
CREATE INDEX IF NOT EXISTS idx_comments_card ON comments(card_id, id);
CREATE INDEX IF NOT EXISTS idx_activity_board ON activity(board_id, id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clean_title(value: Any, field: str = "title") -> str:
    if not isinstance(value, str) or not value.strip():
        raise bad_request(f"{field} is required and must be a non-empty string.")
    value = value.strip()
    if len(value) > MAX_TITLE:
        raise bad_request(f"{field} must be at most {MAX_TITLE} characters.")
    return value


def _clean_text(value: Any, field: str, required: bool = False) -> str:
    if value is None:
        if required:
            raise bad_request(f"{field} is required.")
        return ""
    if not isinstance(value, str):
        raise bad_request(f"{field} must be a string.")
    value = value.strip()
    if required and not value:
        raise bad_request(f"{field} must not be empty.")
    if len(value) > MAX_TEXT:
        raise bad_request(f"{field} must be at most {MAX_TEXT} characters.")
    return value


def _clean_labels(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 10:
        raise bad_request("labels must be a list of at most 10 strings.")
    labels: list[str] = []
    for item in value:
        if not isinstance(item, str) or not LABEL_RE.match(item.strip()):
            raise bad_request(f"Invalid label: {item!r}.")
        label = item.strip()
        if label not in labels:
            labels.append(label)
    return labels


def _clean_due_date(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise bad_request("due_date must be an ISO date string (YYYY-MM-DD).")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise bad_request("due_date must be a valid ISO date (YYYY-MM-DD).")


class BoardStore:
    """Thread-safe store; one connection guarded by a re-entrant lock."""

    def __init__(self, db_path: str | Path = ":memory:", broker: Optional[EventBroker] = None):
        self.db_path = str(db_path)
        self.broker = broker or EventBroker()
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if self.db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- internal helpers -------------------------------------------------
    def _one(self, sql: str, params: tuple = ()) -> Optional[sqlite3.Row]:
        return self._conn.execute(sql, params).fetchone()

    def _all(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        return self._conn.execute(sql, params).fetchall()

    def _emit(self, event_type: str, board_id: Optional[int], payload: dict) -> None:
        self.broker.publish(event_type, board_id, payload)

    def _log(self, board_id: int, actor_id: Optional[int], action: str, detail: str = "") -> None:
        self._conn.execute(
            "INSERT INTO activity (board_id, actor_id, action, detail, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (board_id, actor_id, action, detail, _now()),
        )

    def _require_user(self, user_id: Any) -> sqlite3.Row:
        if not isinstance(user_id, int) or isinstance(user_id, bool):
            raise bad_request("A valid user id is required.")
        row = self._one("SELECT * FROM users WHERE id = ?", (user_id,))
        if row is None:
            raise not_found("User")
        return row

    def _require_board(self, board_id: int) -> sqlite3.Row:
        row = self._one("SELECT * FROM boards WHERE id = ?", (board_id,))
        if row is None:
            raise not_found("Board")
        return row

    def _board_id_for_list(self, list_id: int) -> int:
        row = self._one("SELECT board_id FROM lists WHERE id = ?", (list_id,))
        if row is None:
            raise not_found("List")
        return row["board_id"]

    def _board_id_for_card(self, card_id: int) -> int:
        row = self._one(
            "SELECT l.board_id AS board_id FROM cards c"
            " JOIN lists l ON l.id = c.list_id WHERE c.id = ?",
            (card_id,),
        )
        if row is None:
            raise not_found("Card")
        return row["board_id"]

    def _can_access(self, board: sqlite3.Row, user_id: int) -> bool:
        if board["owner_id"] == user_id:
            return True
        if board["team_id"] is None:
            return False
        row = self._one(
            "SELECT 1 FROM team_members WHERE team_id = ? AND user_id = ?",
            (board["team_id"], user_id),
        )
        return row is not None

    def _require_access(self, board_id: int, user_id: int) -> sqlite3.Row:
        board = self._require_board(board_id)
        self._require_user(user_id)
        if not self._can_access(board, user_id):
            raise forbidden()
        return board

    # -- serializers --------------------------------------------------------
    @staticmethod
    def _user_dict(row: sqlite3.Row) -> dict:
        return {"id": row["id"], "name": row["name"], "email": row["email"],
                "created_at": row["created_at"]}

    def _card_dict(self, row: sqlite3.Row) -> dict:
        comments = self._one(
            "SELECT COUNT(*) AS n FROM comments WHERE card_id = ?", (row["id"],)
        )["n"]
        return {
            "id": row["id"], "list_id": row["list_id"], "title": row["title"],
            "description": row["description"], "assignee_id": row["assignee_id"],
            "labels": json.loads(row["labels"]), "due_date": row["due_date"],
            "position": row["position"], "created_by": row["created_by"],
            "comment_count": comments,
            "created_at": row["created_at"], "updated_at": row["updated_at"],
        }

    # -- users & teams ------------------------------------------------------
    def create_user(self, name: Any, email: Any) -> dict:
        name = _clean_title(name, "name")
        if not isinstance(email, str) or not EMAIL_RE.match(email.strip()):
            raise bad_request("A valid email address is required.")
        email = email.strip().lower()
        with self._lock:
            if self._one("SELECT id FROM users WHERE email = ?", (email,)):
                raise conflict("A user with this email already exists.")
            cur = self._conn.execute(
                "INSERT INTO users (name, email, created_at) VALUES (?, ?, ?)",
                (name, email, _now()),
            )
            self._conn.commit()
            return self._user_dict(self._require_user(cur.lastrowid))

    def get_user(self, user_id: int) -> dict:
        with self._lock:
            return self._user_dict(self._require_user(user_id))

    def list_users(self) -> list[dict]:
        with self._lock:
            return [self._user_dict(r) for r in self._all("SELECT * FROM users ORDER BY id")]

    def create_team(self, name: Any, owner_id: int) -> dict:
        name = _clean_title(name, "name")
        with self._lock:
            self._require_user(owner_id)
            cur = self._conn.execute(
                "INSERT INTO teams (name, owner_id, created_at) VALUES (?, ?, ?)",
                (name, owner_id, _now()),
            )
            team_id = cur.lastrowid
            self._conn.execute(
                "INSERT INTO team_members (team_id, user_id, role) VALUES (?, ?, 'owner')",
                (team_id, owner_id),
            )
            self._conn.commit()
            return self.get_team(team_id)

    def get_team(self, team_id: int) -> dict:
        with self._lock:
            row = self._one("SELECT * FROM teams WHERE id = ?", (team_id,))
            if row is None:
                raise not_found("Team")
            members = self._all(
                "SELECT u.*, m.role FROM team_members m JOIN users u ON u.id = m.user_id"
                " WHERE m.team_id = ? ORDER BY u.id",
                (team_id,),
            )
            return {
                "id": row["id"], "name": row["name"], "owner_id": row["owner_id"],
                "created_at": row["created_at"],
                "members": [{**self._user_dict(m), "role": m["role"]} for m in members],
            }

    def list_teams(self) -> list[dict]:
        with self._lock:
            ids = [r["id"] for r in self._all("SELECT id FROM teams ORDER BY id")]
            return [self.get_team(i) for i in ids]

    def add_team_member(self, team_id: int, user_id: int, actor_id: int) -> dict:
        with self._lock:
            team = self.get_team(team_id)
            self._require_user(user_id)
            member_ids = {m["id"] for m in team["members"]}
            if actor_id not in member_ids:
                raise forbidden("Only team members can add people to the team.")
            if user_id in member_ids:
                raise conflict("User is already a member of this team.")
            self._conn.execute(
                "INSERT INTO team_members (team_id, user_id, role) VALUES (?, ?, 'member')",
                (team_id, user_id),
            )
            self._conn.commit()
            return self.get_team(team_id)

    # -- boards -------------------------------------------------------------
    def create_board(self, title: Any, owner_id: int, description: Any = "",
                     team_id: Optional[int] = None) -> dict:
        title = _clean_title(title)
        description = _clean_text(description, "description")
        with self._lock:
            self._require_user(owner_id)
            if team_id is not None:
                team = self.get_team(team_id)
                if owner_id not in {m["id"] for m in team["members"]}:
                    raise forbidden("You must belong to a team to share a board with it.")
            now = _now()
            cur = self._conn.execute(
                "INSERT INTO boards (title, description, owner_id, team_id, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (title, description, owner_id, team_id, now, now),
            )
            board_id = cur.lastrowid
            self._log(board_id, owner_id, "board.created", title)
            self._conn.commit()
            board = self.get_board(board_id)
            self._emit("board.created", board_id, {"board": board})
            return board

    def get_board(self, board_id: int) -> dict:
        """Full board payload: board + ordered lists + ordered cards."""
        with self._lock:
            row = self._require_board(board_id)
            lists = []
            for lst in self._all(
                "SELECT * FROM lists WHERE board_id = ? ORDER BY position, id", (board_id,)
            ):
                cards = self._all(
                    "SELECT * FROM cards WHERE list_id = ? ORDER BY position, id", (lst["id"],)
                )
                lists.append({
                    "id": lst["id"], "board_id": lst["board_id"], "title": lst["title"],
                    "position": lst["position"],
                    "cards": [self._card_dict(c) for c in cards],
                })
            return {
                "id": row["id"], "title": row["title"], "description": row["description"],
                "owner_id": row["owner_id"], "team_id": row["team_id"],
                "created_at": row["created_at"], "updated_at": row["updated_at"],
                "lists": lists,
            }

    def list_boards(self, user_id: Optional[int] = None) -> list[dict]:
        with self._lock:
            if user_id is None:
                rows = self._all("SELECT id FROM boards ORDER BY id")
            else:
                self._require_user(user_id)
                rows = self._all(
                    "SELECT DISTINCT b.id FROM boards b"
                    " LEFT JOIN team_members m ON m.team_id = b.team_id"
                    " WHERE b.owner_id = ? OR m.user_id = ? ORDER BY b.id",
                    (user_id, user_id),
                )
            summaries = []
            for r in rows:
                board = self.get_board(r["id"])
                board["card_count"] = sum(len(l["cards"]) for l in board["lists"])
                board["list_count"] = len(board["lists"])
                del board["lists"]
                summaries.append(board)
            return summaries

    def update_board(self, board_id: int, actor_id: int, fields: dict) -> dict:
        with self._lock:
            self._require_access(board_id, actor_id)
            updates, params = [], []
            if "title" in fields:
                updates.append("title = ?")
                params.append(_clean_title(fields["title"]))
            if "description" in fields:
                updates.append("description = ?")
                params.append(_clean_text(fields["description"], "description"))
            if not updates:
                raise bad_request("Provide title and/or description to update.")
            updates.append("updated_at = ?")
            params += [_now(), board_id]
            self._conn.execute(f"UPDATE boards SET {', '.join(updates)} WHERE id = ?", params)
            self._log(board_id, actor_id, "board.updated")
            self._conn.commit()
            board = self.get_board(board_id)
            self._emit("board.updated", board_id, {"board": board})
            return board

    def delete_board(self, board_id: int, actor_id: int) -> None:
        with self._lock:
            board = self._require_board(board_id)
            if board["owner_id"] != actor_id:
                raise forbidden("Only the board owner can delete the board.")
            self._conn.execute("DELETE FROM boards WHERE id = ?", (board_id,))
            self._conn.commit()
            self._emit("board.deleted", board_id, {"board_id": board_id})

    # -- lists --------------------------------------------------------------
    def create_list(self, board_id: int, actor_id: int, title: Any) -> dict:
        title = _clean_title(title)
        with self._lock:
            self._require_access(board_id, actor_id)
            row = self._one(
                "SELECT COALESCE(MAX(position), 0) AS p FROM lists WHERE board_id = ?",
                (board_id,),
            )
            cur = self._conn.execute(
                "INSERT INTO lists (board_id, title, position, created_at) VALUES (?, ?, ?, ?)",
                (board_id, title, row["p"] + POSITION_STEP, _now()),
            )
            self._log(board_id, actor_id, "list.created", title)
            self._conn.commit()
            result = {"id": cur.lastrowid, "board_id": board_id, "title": title,
                      "position": row["p"] + POSITION_STEP, "cards": []}
            self._emit("list.created", board_id, {"list": result})
            return result

    def rename_list(self, list_id: int, actor_id: int, title: Any) -> dict:
        title = _clean_title(title)
        with self._lock:
            board_id = self._board_id_for_list(list_id)
            self._require_access(board_id, actor_id)
            self._conn.execute("UPDATE lists SET title = ? WHERE id = ?", (title, list_id))
            self._log(board_id, actor_id, "list.renamed", title)
            self._conn.commit()
            self._emit("list.updated", board_id, {"list_id": list_id, "title": title})
            return {"id": list_id, "board_id": board_id, "title": title}

    def delete_list(self, list_id: int, actor_id: int) -> None:
        with self._lock:
            board_id = self._board_id_for_list(list_id)
            self._require_access(board_id, actor_id)
            self._conn.execute("DELETE FROM lists WHERE id = ?", (list_id,))
            self._log(board_id, actor_id, "list.deleted", str(list_id))
            self._conn.commit()
            self._emit("list.deleted", board_id, {"list_id": list_id})

    # -- cards --------------------------------------------------------------
    def create_card(self, list_id: int, actor_id: int, fields: dict) -> dict:
        title = _clean_title(fields.get("title"))
        description = _clean_text(fields.get("description"), "description")
        labels = _clean_labels(fields.get("labels"))
        due_date = _clean_due_date(fields.get("due_date"))
        assignee_id = fields.get("assignee_id")
        with self._lock:
            board_id = self._board_id_for_list(list_id)
            self._require_access(board_id, actor_id)
            if assignee_id is not None:
                self._require_user(assignee_id)
            row = self._one(
                "SELECT COALESCE(MAX(position), 0) AS p FROM cards WHERE list_id = ?",
                (list_id,),
            )
            now = _now()
            cur = self._conn.execute(
                "INSERT INTO cards (list_id, title, description, assignee_id, labels,"
                " due_date, position, created_by, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (list_id, title, description, assignee_id, json.dumps(labels),
                 due_date, row["p"] + POSITION_STEP, actor_id, now, now),
            )
            self._log(board_id, actor_id, "card.created", title)
            self._conn.commit()
            card = self.get_card(cur.lastrowid)
            self._emit("card.created", board_id, {"card": card})
            return card

    def get_card(self, card_id: int) -> dict:
        with self._lock:
            row = self._one("SELECT * FROM cards WHERE id = ?", (card_id,))
            if row is None:
                raise not_found("Card")
            return self._card_dict(row)

    def update_card(self, card_id: int, actor_id: int, fields: dict) -> dict:
        allowed = {"title", "description", "assignee_id", "labels", "due_date"}
        unknown = set(fields) - allowed
        if unknown:
            raise bad_request(f"Unknown card fields: {', '.join(sorted(unknown))}.")
        if not fields:
            raise bad_request("Provide at least one field to update.")
        with self._lock:
            board_id = self._board_id_for_card(card_id)
            self._require_access(board_id, actor_id)
            updates, params = [], []
            if "title" in fields:
                updates.append("title = ?")
                params.append(_clean_title(fields["title"]))
            if "description" in fields:
                updates.append("description = ?")
                params.append(_clean_text(fields["description"], "description"))
            if "assignee_id" in fields:
                if fields["assignee_id"] is not None:
                    self._require_user(fields["assignee_id"])
                updates.append("assignee_id = ?")
                params.append(fields["assignee_id"])
            if "labels" in fields:
                updates.append("labels = ?")
                params.append(json.dumps(_clean_labels(fields["labels"])))
            if "due_date" in fields:
                updates.append("due_date = ?")
                params.append(_clean_due_date(fields["due_date"]))
            updates.append("updated_at = ?")
            params += [_now(), card_id]
            self._conn.execute(f"UPDATE cards SET {', '.join(updates)} WHERE id = ?", params)
            card = self.get_card(card_id)
            self._log(board_id, actor_id, "card.updated", card["title"])
            self._conn.commit()
            self._emit("card.updated", board_id, {"card": card})
            return card

    def delete_card(self, card_id: int, actor_id: int) -> None:
        with self._lock:
            board_id = self._board_id_for_card(card_id)
            self._require_access(board_id, actor_id)
            self._conn.execute("DELETE FROM cards WHERE id = ?", (card_id,))
            self._log(board_id, actor_id, "card.deleted", str(card_id))
            self._conn.commit()
            self._emit("card.deleted", board_id, {"card_id": card_id})

    def move_card(self, card_id: int, actor_id: int, target_list_id: Any,
                  index: Any = None) -> dict:
        """Move a card to ``target_list_id`` at 0-based ``index``.

        ``index=None`` appends to the end. Both affected lists are
        renumbered with spaced positions in one transaction, so the
        resulting order is exact and stable.
        """
        if not isinstance(target_list_id, int) or isinstance(target_list_id, bool):
            raise bad_request("target_list_id must be an integer.")
        if index is not None and (not isinstance(index, int) or isinstance(index, bool)
                                  or index < 0):
            raise bad_request("index must be a non-negative integer.")
        with self._lock:
            board_id = self._board_id_for_card(card_id)
            target_board = self._board_id_for_list(target_list_id)
            if target_board != board_id:
                raise bad_request("Cards can only move between lists on the same board.")
            self._require_access(board_id, actor_id)
            card = self.get_card(card_id)
            source_list_id = card["list_id"]

            def ordered_ids(list_id: int) -> list[int]:
                return [r["id"] for r in self._all(
                    "SELECT id FROM cards WHERE list_id = ? ORDER BY position, id",
                    (list_id,),
                )]

            target_ids = [i for i in ordered_ids(target_list_id) if i != card_id]
            insert_at = len(target_ids) if index is None else min(index, len(target_ids))
            target_ids.insert(insert_at, card_id)
            source_ids = ([i for i in ordered_ids(source_list_id) if i != card_id]
                          if source_list_id != target_list_id else [])

            self._conn.execute(
                "UPDATE cards SET list_id = ?, updated_at = ? WHERE id = ?",
                (target_list_id, _now(), card_id),
            )
            for position, cid in enumerate(target_ids, start=1):
                self._conn.execute(
                    "UPDATE cards SET position = ? WHERE id = ?",
                    (position * POSITION_STEP, cid),
                )
            for position, cid in enumerate(source_ids, start=1):
                self._conn.execute(
                    "UPDATE cards SET position = ? WHERE id = ?",
                    (position * POSITION_STEP, cid),
                )
            self._log(board_id, actor_id, "card.moved",
                      f"{card['title']} -> list {target_list_id} at {insert_at}")
            self._conn.commit()
            moved = self.get_card(card_id)
            self._emit("card.moved", board_id,
                       {"card": moved, "from_list_id": source_list_id,
                        "to_list_id": target_list_id, "index": insert_at})
            return moved

    # -- comments & activity --------------------------------------------------
    def add_comment(self, card_id: int, author_id: int, body: Any) -> dict:
        body = _clean_text(body, "body", required=True)
        with self._lock:
            board_id = self._board_id_for_card(card_id)
            self._require_access(board_id, author_id)
            cur = self._conn.execute(
                "INSERT INTO comments (card_id, author_id, body, created_at)"
                " VALUES (?, ?, ?, ?)",
                (card_id, author_id, body, _now()),
            )
            card = self.get_card(card_id)
            self._log(board_id, author_id, "comment.added", card["title"])
            self._conn.commit()
            comment = self._comment_dict(cur.lastrowid)
            self._emit("comment.added", board_id, {"comment": comment})
            return comment

    def _comment_dict(self, comment_id: int) -> dict:
        row = self._one(
            "SELECT c.*, u.name AS author_name FROM comments c"
            " JOIN users u ON u.id = c.author_id WHERE c.id = ?",
            (comment_id,),
        )
        if row is None:
            raise not_found("Comment")
        return {"id": row["id"], "card_id": row["card_id"],
                "author_id": row["author_id"], "author_name": row["author_name"],
                "body": row["body"], "created_at": row["created_at"]}

    def list_comments(self, card_id: int) -> list[dict]:
        with self._lock:
            self.get_card(card_id)  # raises 404 for a missing card
            rows = self._all("SELECT id FROM comments WHERE card_id = ? ORDER BY id",
                             (card_id,))
            return [self._comment_dict(r["id"]) for r in rows]

    def delete_comment(self, comment_id: int, actor_id: int) -> None:
        with self._lock:
            row = self._one("SELECT * FROM comments WHERE id = ?", (comment_id,))
            if row is None:
                raise not_found("Comment")
            board_id = self._board_id_for_card(row["card_id"])
            board = self._require_board(board_id)
            if row["author_id"] != actor_id and board["owner_id"] != actor_id:
                raise forbidden("Only the comment author or board owner can delete it.")
            self._conn.execute("DELETE FROM comments WHERE id = ?", (comment_id,))
            self._log(board_id, actor_id, "comment.deleted", str(comment_id))
            self._conn.commit()
            self._emit("comment.deleted", board_id, {"comment_id": comment_id})

    def list_activity(self, board_id: int, limit: int = 100) -> list[dict]:
        if not isinstance(limit, int) or limit < 1 or limit > 500:
            raise bad_request("limit must be between 1 and 500.")
        with self._lock:
            self._require_board(board_id)
            rows = self._all(
                "SELECT a.*, u.name AS actor_name FROM activity a"
                " LEFT JOIN users u ON u.id = a.actor_id"
                " WHERE a.board_id = ? ORDER BY a.id DESC LIMIT ?",
                (board_id, limit),
            )
            return [{"id": r["id"], "board_id": r["board_id"], "actor_id": r["actor_id"],
                     "actor_name": r["actor_name"], "action": r["action"],
                     "detail": r["detail"], "created_at": r["created_at"]} for r in rows]

    # -- demo seed ------------------------------------------------------------
    def seed_demo(self) -> Optional[dict]:
        """Create a labelled demo workspace only when the database is empty."""
        with self._lock:
            if self._one("SELECT id FROM users LIMIT 1"):
                return None
            owner = self.create_user("Demo Owner", "demo.owner@example.com")
            teammate = self.create_user("Demo Teammate", "demo.teammate@example.com")
            team = self.create_team("Demo Product Team", owner["id"])
            self.add_team_member(team["id"], teammate["id"], owner["id"])
            board = self.create_board(
                "Product Launch (Demo)", owner["id"],
                "Demo board. Drag cards between columns, open a card to comment, "
                "and watch live updates arrive over Server-Sent Events.",
                team_id=team["id"],
            )
            columns = {}
            for title in ("Backlog", "In Progress", "Review", "Done"):
                columns[title] = self.create_list(board["id"], owner["id"], title)
            samples = [
                ("Backlog", "Write launch announcement", ["marketing"], None),
                ("Backlog", "Plan onboarding emails", ["growth"], teammate["id"]),
                ("In Progress", "Build board drag and drop", ["frontend", "ux"], owner["id"]),
                ("In Progress", "Wire live updates with SSE", ["backend"], owner["id"]),
                ("Review", "Review API error responses", ["api"], teammate["id"]),
                ("Done", "Design database schema", ["backend"], owner["id"]),
            ]
            first_card = None
            for column, title, labels, assignee in samples:
                card = self.create_card(columns[column]["id"], owner["id"], {
                    "title": title, "labels": labels, "assignee_id": assignee,
                    "description": "Demo card created by the seed data.",
                })
                first_card = first_card or card
            self.add_comment(first_card["id"], teammate["id"],
                             "Demo comment: this board updates live for everyone.")
            return {"user_id": owner["id"], "team_id": team["id"], "board_id": board["id"]}
