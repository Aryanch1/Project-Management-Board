"""Domain tests: boards, lists, cards, moves, comments, activity, rules."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from board_app.errors import ApiError
from board_app.store import BoardStore


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self.store = BoardStore(":memory:")
        self.owner = self.store.create_user("Aryan Owner", "owner@example.com")
        self.teammate = self.store.create_user("Team Mate", "mate@example.com")
        self.outsider = self.store.create_user("Out Sider", "outsider@example.com")
        self.team = self.store.create_team("Product Team", self.owner["id"])
        self.store.add_team_member(self.team["id"], self.teammate["id"], self.owner["id"])
        self.board = self.store.create_board(
            "Launch Plan", self.owner["id"], "Ship it", team_id=self.team["id"])
        self.todo = self.store.create_list(self.board["id"], self.owner["id"], "To Do")
        self.doing = self.store.create_list(self.board["id"], self.owner["id"], "Doing")

    def tearDown(self):
        self.store.close()

    def add_card(self, title, list_id=None, **fields):
        return self.store.create_card(
            list_id or self.todo["id"], self.owner["id"], {"title": title, **fields})

    def titles_in(self, list_id):
        board = self.store.get_board(self.board["id"])
        for lst in board["lists"]:
            if lst["id"] == list_id:
                return [c["title"] for c in lst["cards"]]
        raise AssertionError("list not on board")


class TestUsersAndTeams(StoreTestCase):
    def test_create_and_fetch_user(self):
        self.assertEqual(self.store.get_user(self.owner["id"])["email"], "owner@example.com")

    def test_duplicate_email_conflicts(self):
        with self.assertRaises(ApiError) as ctx:
            self.store.create_user("Copy", "owner@example.com")
        self.assertEqual(ctx.exception.status, 409)

    def test_invalid_email_rejected(self):
        with self.assertRaises(ApiError) as ctx:
            self.store.create_user("Bad", "not-an-email")
        self.assertEqual(ctx.exception.status, 400)

    def test_blank_name_rejected(self):
        with self.assertRaises(ApiError):
            self.store.create_user("   ", "blank@example.com")

    def test_team_owner_is_member(self):
        team = self.store.get_team(self.team["id"])
        roles = {m["id"]: m["role"] for m in team["members"]}
        self.assertEqual(roles[self.owner["id"]], "owner")
        self.assertEqual(roles[self.teammate["id"]], "member")

    def test_outsider_cannot_add_team_members(self):
        with self.assertRaises(ApiError) as ctx:
            self.store.add_team_member(self.team["id"], self.outsider["id"],
                                       self.outsider["id"])
        self.assertEqual(ctx.exception.status, 403)

    def test_adding_existing_member_conflicts(self):
        with self.assertRaises(ApiError) as ctx:
            self.store.add_team_member(self.team["id"], self.teammate["id"],
                                       self.owner["id"])
        self.assertEqual(ctx.exception.status, 409)


class TestBoards(StoreTestCase):
    def test_board_payload_has_ordered_lists(self):
        board = self.store.get_board(self.board["id"])
        self.assertEqual([l["title"] for l in board["lists"]], ["To Do", "Doing"])

    def test_list_boards_for_member_and_outsider(self):
        self.assertEqual(len(self.store.list_boards(self.teammate["id"])), 1)
        self.assertEqual(self.store.list_boards(self.outsider["id"]), [])

    def test_update_board(self):
        updated = self.store.update_board(
            self.board["id"], self.teammate["id"], {"title": "Launch Plan v2"})
        self.assertEqual(updated["title"], "Launch Plan v2")

    def test_update_board_rejects_empty_fields(self):
        with self.assertRaises(ApiError):
            self.store.update_board(self.board["id"], self.owner["id"], {})

    def test_only_owner_deletes_board(self):
        with self.assertRaises(ApiError) as ctx:
            self.store.delete_board(self.board["id"], self.teammate["id"])
        self.assertEqual(ctx.exception.status, 403)
        self.store.delete_board(self.board["id"], self.owner["id"])
        with self.assertRaises(ApiError) as ctx:
            self.store.get_board(self.board["id"])
        self.assertEqual(ctx.exception.status, 404)

    def test_missing_board_is_404(self):
        with self.assertRaises(ApiError) as ctx:
            self.store.get_board(999999)
        self.assertEqual(ctx.exception.status, 404)

    def test_cannot_share_board_with_foreign_team(self):
        other = self.store.create_team("Other Team", self.outsider["id"])
        with self.assertRaises(ApiError) as ctx:
            self.store.create_board("Sneaky", self.owner["id"], team_id=other["id"])
        self.assertEqual(ctx.exception.status, 403)


class TestListsAndCards(StoreTestCase):
    def test_card_crud_with_all_fields(self):
        card = self.add_card("Write docs", description="API guide",
                             assignee_id=self.teammate["id"],
                             labels=["docs", "api"], due_date="2026-12-31")
        self.assertEqual(card["labels"], ["docs", "api"])
        self.assertEqual(card["due_date"], "2026-12-31")
        self.assertEqual(card["assignee_id"], self.teammate["id"])
        updated = self.store.update_card(card["id"], self.teammate["id"],
                                         {"title": "Write great docs", "due_date": None})
        self.assertEqual(updated["title"], "Write great docs")
        self.assertIsNone(updated["due_date"])
        self.store.delete_card(card["id"], self.owner["id"])
        with self.assertRaises(ApiError):
            self.store.get_card(card["id"])

    def test_cards_keep_creation_order(self):
        for title in ("One", "Two", "Three"):
            self.add_card(title)
        self.assertEqual(self.titles_in(self.todo["id"]), ["One", "Two", "Three"])

    def test_invalid_due_date_rejected(self):
        with self.assertRaises(ApiError):
            self.add_card("Bad date", due_date="31-12-2026")

    def test_invalid_labels_rejected(self):
        with self.assertRaises(ApiError):
            self.add_card("Bad labels", labels=["ok", ""])
        with self.assertRaises(ApiError):
            self.add_card("Too many", labels=[f"l{i}" for i in range(11)])

    def test_duplicate_labels_deduped(self):
        card = self.add_card("Dedupe", labels=["api", "api", "docs"])
        self.assertEqual(card["labels"], ["api", "docs"])

    def test_unknown_card_field_rejected(self):
        card = self.add_card("Strict")
        with self.assertRaises(ApiError):
            self.store.update_card(card["id"], self.owner["id"], {"priority": "high"})

    def test_assigning_unknown_user_rejected(self):
        with self.assertRaises(ApiError) as ctx:
            self.add_card("Ghost", assignee_id=999999)
        self.assertEqual(ctx.exception.status, 404)

    def test_rename_and_delete_list_cascades_cards(self):
        card = self.add_card("Doomed")
        renamed = self.store.rename_list(self.todo["id"], self.owner["id"], "Backlog")
        self.assertEqual(renamed["title"], "Backlog")
        self.store.delete_list(self.todo["id"], self.owner["id"])
        with self.assertRaises(ApiError):
            self.store.get_card(card["id"])


class TestMoveCard(StoreTestCase):
    def setUp(self):
        super().setUp()
        self.a = self.add_card("A")
        self.b = self.add_card("B")
        self.c = self.add_card("C")
        self.d = self.add_card("D", list_id=self.doing["id"])

    def test_move_to_other_list_at_index(self):
        self.store.move_card(self.b["id"], self.owner["id"], self.doing["id"], index=0)
        self.assertEqual(self.titles_in(self.todo["id"]), ["A", "C"])
        self.assertEqual(self.titles_in(self.doing["id"]), ["B", "D"])

    def test_move_within_list_reorders(self):
        self.store.move_card(self.c["id"], self.owner["id"], self.todo["id"], index=0)
        self.assertEqual(self.titles_in(self.todo["id"]), ["C", "A", "B"])

    def test_move_without_index_appends(self):
        self.store.move_card(self.a["id"], self.owner["id"], self.doing["id"])
        self.assertEqual(self.titles_in(self.doing["id"]), ["D", "A"])

    def test_move_index_clamps_to_end(self):
        self.store.move_card(self.a["id"], self.owner["id"], self.doing["id"], index=99)
        self.assertEqual(self.titles_in(self.doing["id"]), ["D", "A"])

    def test_move_positions_are_spaced_and_ascending(self):
        self.store.move_card(self.b["id"], self.owner["id"], self.doing["id"], index=0)
        board = self.store.get_board(self.board["id"])
        for lst in board["lists"]:
            positions = [c["position"] for c in lst["cards"]]
            self.assertEqual(positions, sorted(positions))
            self.assertEqual(len(positions), len(set(positions)))

    def test_move_across_boards_rejected(self):
        other_board = self.store.create_board("Other", self.owner["id"])
        other_list = self.store.create_list(other_board["id"], self.owner["id"], "Elsewhere")
        with self.assertRaises(ApiError) as ctx:
            self.store.move_card(self.a["id"], self.owner["id"], other_list["id"])
        self.assertEqual(ctx.exception.status, 400)

    def test_move_negative_index_rejected(self):
        with self.assertRaises(ApiError):
            self.store.move_card(self.a["id"], self.owner["id"], self.doing["id"], index=-1)


class TestPermissions(StoreTestCase):
    def test_outsider_cannot_create_list_or_card(self):
        with self.assertRaises(ApiError) as ctx:
            self.store.create_list(self.board["id"], self.outsider["id"], "Nope")
        self.assertEqual(ctx.exception.status, 403)
        with self.assertRaises(ApiError):
            self.store.create_card(self.todo["id"], self.outsider["id"], {"title": "Nope"})

    def test_teammate_can_work_on_shared_board(self):
        card = self.store.create_card(self.todo["id"], self.teammate["id"],
                                      {"title": "From teammate"})
        self.assertEqual(card["created_by"], self.teammate["id"])

    def test_private_board_blocks_teammate(self):
        private = self.store.create_board("Private", self.owner["id"])
        lst = self.store.create_list(private["id"], self.owner["id"], "Secret")
        with self.assertRaises(ApiError) as ctx:
            self.store.create_card(lst["id"], self.teammate["id"], {"title": "Spy"})
        self.assertEqual(ctx.exception.status, 403)


class TestCommentsAndActivity(StoreTestCase):
    def test_comment_lifecycle(self):
        card = self.add_card("Discuss me")
        comment = self.store.add_comment(card["id"], self.teammate["id"], "Looks good")
        self.assertEqual(comment["author_name"], "Team Mate")
        self.assertEqual(len(self.store.list_comments(card["id"])), 1)
        self.assertEqual(self.store.get_card(card["id"])["comment_count"], 1)
        self.store.delete_comment(comment["id"], self.teammate["id"])
        self.assertEqual(self.store.list_comments(card["id"]), [])

    def test_empty_comment_rejected(self):
        card = self.add_card("Quiet")
        with self.assertRaises(ApiError):
            self.store.add_comment(card["id"], self.owner["id"], "   ")

    def test_only_author_or_owner_deletes_comment(self):
        card = self.add_card("Guarded")
        comment = self.store.add_comment(card["id"], self.teammate["id"], "Mine")
        with self.assertRaises(ApiError) as ctx:
            self.store.delete_comment(comment["id"], self.outsider["id"])
        self.assertEqual(ctx.exception.status, 403)
        self.store.delete_comment(comment["id"], self.owner["id"])  # owner may

    def test_activity_log_records_actions_newest_first(self):
        card = self.add_card("Logged")
        self.store.move_card(card["id"], self.owner["id"], self.doing["id"])
        self.store.add_comment(card["id"], self.owner["id"], "Moved it")
        actions = [e["action"] for e in self.store.list_activity(self.board["id"])]
        self.assertEqual(actions[0], "comment.added")
        self.assertIn("card.moved", actions)
        self.assertIn("card.created", actions)
        self.assertIn("board.created", actions)

    def test_activity_limit_validated(self):
        with self.assertRaises(ApiError):
            self.store.list_activity(self.board["id"], limit=0)


class TestPersistenceAndSeed(unittest.TestCase):
    def test_data_survives_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "board.db")
            store = BoardStore(path)
            user = store.create_user("Persist", "persist@example.com")
            board = store.create_board("Durable", user["id"])
            lst = store.create_list(board["id"], user["id"], "To Do")
            store.create_card(lst["id"], user["id"], {"title": "Still here"})
            store.close()

            reopened = BoardStore(path)
            loaded = reopened.get_board(board["id"])
            self.assertEqual(loaded["lists"][0]["cards"][0]["title"], "Still here")
            reopened.close()

    def test_seed_demo_only_on_empty_database(self):
        store = BoardStore(":memory:")
        seeded = store.seed_demo()
        self.assertIsNotNone(seeded)
        board = store.get_board(seeded["board_id"])
        self.assertEqual([l["title"] for l in board["lists"]],
                         ["Backlog", "In Progress", "Review", "Done"])
        self.assertGreater(sum(len(l["cards"]) for l in board["lists"]), 0)
        self.assertIsNone(store.seed_demo())  # second call is a no-op
        store.close()


if __name__ == "__main__":
    unittest.main()
