# Project Management Board

A full stack project management board with teams, comments and live updates,
built by **Aryanmouli Cherupalli**. Boards hold ordered columns (lists) and
cards; cards carry an assignee, labels, a due date and a comment thread.
Every change is written to an activity log and pushed to open browsers in
real time over Server-Sent Events, so a whole team sees the board move as
it happens.

The backend is **pure Python standard library** (`http.server` + `sqlite3`):
zero installs, zero runtime dependencies. The frontend is a single-page
vanilla JavaScript client with drag-and-drop cards, served by the same
process.

## Features

- **Users and teams** with membership and roles (owner / member).
- **Boards** owned by a user, optionally shared with a team. Only the owner
  or team members can change board contents; only the owner can delete a
  board.
- **Lists (columns)** and **cards** with title, description, assignee,
  labels (validated, de-duplicated), due date and stable ordering.
- **Move cards** between columns or within a column at an exact index;
  ordering is renumbered transactionally with spaced positions.
- **Comments** on every card, with author-or-owner delete rules.
- **Activity log** per board: every create, move, update and comment.
- **Live updates** via Server-Sent Events (`/api/boards/{id}/events`) with
  heartbeats; the web client falls back to polling if the stream drops.
- **REST JSON API** with typed error responses
  (`{"error": {"code": ..., "message": ...}}`) and input validation.
- **SQLite persistence** (WAL mode, foreign keys, cascade deletes).
- **Demo workspace** seeded on first run (clearly labelled demo data) so
  the board is alive on first open; disable with `--no-seed`.

## Architecture

```mermaid
flowchart LR
    subgraph Browser
        UI[Single page client<br/>drag and drop, comments drawer]
        ES[EventSource<br/>live updates]
    end
    subgraph "Python process (stdlib only)"
        HTTP[http.server<br/>REST API + static files]
        SSE[SSE stream<br/>per board]
        STORE[BoardStore<br/>business rules + permissions]
        BROKER[EventBroker<br/>thread-safe pub/sub]
    end
    DB[(SQLite<br/>users, teams, boards,<br/>lists, cards, comments, activity)]

    UI -->|JSON + X-User-Id| HTTP
    ES -->|GET /api/boards/id/events| SSE
    HTTP --> STORE
    STORE --> DB
    STORE -->|publish event| BROKER
    BROKER --> SSE
```

Layering is deliberate: `board_app/store.py` owns every business rule and
never touches HTTP, `board_app/broker.py` owns live-event fan-out and SSE
formatting, and `board_app/server.py` is a thin routing/serialization
layer. That split is what makes the whole feature set unit testable
without sockets, while the API tests still exercise a real server.

| File | Responsibility |
| --- | --- |
| `board_app/store.py` | Domain store: users, teams, boards, lists, cards, moves, comments, activity, permissions, validation, demo seed |
| `board_app/broker.py` | Thread-safe event broker + Server-Sent Events wire formatting |
| `board_app/server.py` | HTTP routing, JSON API, SSE endpoint, static file serving, CLI |
| `board_app/errors.py` | Typed API errors (400/401/403/404/409) |
| `static/index.html` | Page shell: board, card drawer, activity panel |
| `static/app.js` | Client logic: rendering, drag-and-drop, comments, EventSource + polling fallback |
| `static/styles.css` | Responsive board styling |
| `tests/` | 59 unittest tests: domain, broker, and real-HTTP integration |

## Run it

Requires Python 3.10 or newer. No packages to install.

```bash
git clone https://github.com/Aryanch1/Project-Management-Board.git
cd Project-Management-Board
python -m board_app --port 8000
```

Then open <http://127.0.0.1:8000/>. On first run a demo workspace is
created (demo owner, demo teammate, "Product Launch (Demo)" board with
four columns). Data persists in `board.db` next to where you ran the
command.

Options:

```bash
python -m board_app --host 0.0.0.0 --port 8000 --db /path/to/board.db
python -m board_app --no-seed        # start with an empty database
BOARD_DB=/path/to/board.db python -m board_app
```

## Demo walkthrough

1. Open the board. The **live updates on** badge in the header means the
   SSE stream is connected.
2. Drag a card from **Backlog** into **In Progress**. Open the same board
   in a second tab: it updates there instantly, no refresh.
3. Click a card to open its drawer: change the assignee, due date and
   labels, then add a comment.
4. Add a column with the **Add column** form, or create a whole new board
   with **New board**.
5. Press **Activity** to see the audit trail of everything that happened
   on the board, newest first.

## API

Mutations require an `X-User-Id` header naming an existing user; the
store then enforces board membership. Reads are open. Errors return
`{"error": {"code": "validation_error", "message": "..."}}` with the
matching HTTP status (400 validation, 401 missing user header,
403 forbidden, 404 not found, 409 conflict).

| Method | Path | Description |
| --- | --- | --- |
| GET | `/api/health` | Service health |
| POST | `/api/users` | Create a user `{name, email}` |
| GET | `/api/users` | List users |
| GET | `/api/users/{id}` | Get one user |
| POST | `/api/teams` | Create a team (caller becomes owner) |
| GET | `/api/teams` | List teams with members |
| GET | `/api/teams/{id}` | Get one team with members |
| POST | `/api/teams/{id}/members` | Add a member `{user_id}` (members only) |
| POST | `/api/boards` | Create a board `{title, description?, team_id?}` |
| GET | `/api/boards?user_id=` | List boards (optionally only ones the user can access) |
| GET | `/api/boards/{id}` | Full board: ordered lists with ordered cards |
| PATCH | `/api/boards/{id}` | Update title and/or description |
| DELETE | `/api/boards/{id}` | Delete a board (owner only) |
| POST | `/api/boards/{id}/lists` | Add a column `{title}` |
| GET | `/api/boards/{id}/activity?limit=` | Activity log, newest first |
| GET | `/api/boards/{id}/events` | Server-Sent Events stream for the board |
| PATCH | `/api/lists/{id}` | Rename a column |
| DELETE | `/api/lists/{id}` | Delete a column and its cards |
| POST | `/api/lists/{id}/cards` | Create a card `{title, description?, assignee_id?, labels?, due_date?}` |
| GET | `/api/cards/{id}` | Get one card |
| PATCH | `/api/cards/{id}` | Update card fields |
| DELETE | `/api/cards/{id}` | Delete a card |
| POST | `/api/cards/{id}/move` | Move a card `{target_list_id, index?}` |
| GET | `/api/cards/{id}/comments` | List a card's comments |
| POST | `/api/cards/{id}/comments` | Add a comment `{body}` |
| DELETE | `/api/comments/{id}` | Delete a comment (author or board owner) |

Example session:

```bash
# Create a user and a board
curl -X POST localhost:8000/api/users -H 'Content-Type: application/json' \
  -d '{"name": "Aryan", "email": "aryan@example.com"}'
curl -X POST localhost:8000/api/boards -H 'Content-Type: application/json' \
  -H 'X-User-Id: 1' -d '{"title": "Launch Plan"}'

# Watch live events for board 1
curl -N localhost:8000/api/boards/1/events
# : connected
#
# id: 14
# event: card.moved
# data: {"id":14,"type":"card.moved","board_id":1,"payload":{...},"timestamp":...}
```

Event types: `board.created`, `board.updated`, `board.deleted`,
`list.created`, `list.updated`, `list.deleted`, `card.created`,
`card.updated`, `card.deleted`, `card.moved`, `comment.added`,
`comment.deleted`.

## Tests

```bash
python -m unittest discover -s tests -v
```

Real output from the current build:

```text
----------------------------------------------------------------------
Ran 59 tests in 0.612s

OK
```

Coverage by area: user/team rules and conflicts, board CRUD and sharing,
card fields and validation (labels, due dates, unknown fields), move
ordering (across lists, within a list, append, index clamping, spaced
positions, cross-board rejection), permissions (outsider, teammate,
private board, owner-only delete), comments and activity, persistence
across reopen, demo seeding, broker fan-out and board filtering, SSE
wire format, and full HTTP integration including a live SSE event
delivered to a real socket.

## Design notes

- **Spaced positions** (1024, 2048, ...) keep card order exact; a move
  renumbers only the two affected lists inside one transaction.
- **Slow SSE consumers never block writers**: each subscriber queue is
  bounded, and a full queue drops that event for that client, which
  re-syncs on reconnect or via the polling fallback.
- **No passwords anywhere**: identity for this build is the `X-User-Id`
  header plus membership checks, a deliberate scope line for a
  single-process board. A production deployment would put real
  authentication (sessions or tokens) in front of the same store layer.
- **Static serving is basename-only**, so path traversal cannot reach
  source files.

## License

MIT License. Copyright (c) 2026 Aryanmouli Cherupalli. See [LICENSE](LICENSE).
