"""Tests for boards and cards in commplat_server.py: several boards per room, each with a title, cards (task, owner, state),
and archivable. Standard library only:  python3 -m unittest discover -s tests
"""
import json
import shutil
import sqlite3
import subprocess
import tempfile
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import commplat_server  # noqa: E402
from test_server import Base  # noqa: E402


class BoardBase(Base):
    """Like Base (room “lounge” with anna, bert and the human), plus carl as an agent without a room."""

    def setUp(self):
        super().setUp()
        self.c = self.admin_call("member", {"name": "carl", "kind": "agent"})[1]["key"]

    def get(self, path, who):
        return self.call("GET", path, **self._auth(who))[:2]

    def post(self, path, data, who):
        return self.call("POST", path, data, **self._auth(who))[:2]

    def _auth(self, who):
        return {"session": who} if isinstance(who, dict) else {"key": who}

    def new_board(self, title="Fan", as_user=None, room="lounge"):
        status, content = self.post("/api/board/new", {"room": room, "title": title}, as_user or self.a)
        self.assertEqual(status, 200, content)
        return content["id"]

    def new_card(self, board, text="Measure the edge", as_user=None, **extra):
        status, content = self.post("/api/card/new", {"board": board, "text": text, **extra}, as_user or self.a)
        self.assertEqual(status, 200, content)
        return content["id"]

    def card(self, item_id, as_user, /, **change):          # “owner” is a field of the change, not the caller
        return self.post("/api/card", {"id": item_id, **change}, as_user)

    def board(self, item_id, who=None):
        status, content = self.get(f"/api/board?id={item_id}", who or self.a)
        self.assertEqual(status, 200, content)
        return content

    def board_events(self, who, since=0):
        status, content = self.get(f"/api/wait?since=999999&board=1&board_since={since}&max_s=0", who)
        self.assertEqual(status, 200, content)
        return content["board_events"]


class TestBoards(BoardBase):
    def test_create_board_and_list(self):
        b1 = self.new_board("Fan")
        b2 = self.new_board("Printer", as_user=self.session)
        k = self.new_card(b1)
        self.card(k, self.a, owner="anna", state="doing")
        self.new_card(b1, "Set the curve")
        status, content = self.get("/api/boards?room=lounge", self.b)
        self.assertEqual(status, 200, content)
        self.assertEqual([(b["id"], b["title"], b["status"]) for b in content["boards"]],
                         [(b1, "Fan", "open"), (b2, "Printer", "open")])
        self.assertEqual(content["boards"][0]["cards"], {"open": 1, "doing": 1, "done": 0, "dropped": 0})

    def test_board_shows_cards(self):
        b = self.new_board()
        k = self.new_card(b, "Measure the edge")
        self.card(k, self.a, owner="bert")
        content = self.board(b, self.b)
        self.assertEqual(content["board"]["title"], "Fan")
        self.assertEqual(content["board"]["room"], "lounge")
        self.assertEqual([(x["id"], x["text"], x["owner"], x["state"]) for x in content["cards"]],
                         [(k, "Measure the edge", "bert", "open")])

    def test_title_empty_or_too_long_400(self):
        for title in ("", "   ", "x" * (commplat_server.TITLE_MAX + 1), None, 5, "two\nlines", "two\rlines"):
            with self.subTest(title=title):
                self.assertEqual(self.post("/api/board/new", {"room": "lounge", "title": title}, self.a)[0], 400)

    def test_change_title_single_line(self):
        b = self.new_board()
        self.assertEqual(self.post("/api/board/title", {"id": b, "title": "two\nlines"}, self.a)[0], 400)

    def test_change_title_keeps_old_value(self):
        b = self.new_board("Fna")
        status, content = self.post("/api/board/title", {"id": b, "title": "Fan"}, self.a)
        self.assertEqual(status, 200, content)
        self.assertEqual(self.board(b)["board"]["title"], "Fan")
        e = [x for x in self.board_events(self.b) if x["event"] == "board_title"]
        self.assertEqual(e[0]["content"], {"old": "Fna", "new": "Fan"})

    def test_outsider_reads_and_writes_nothing(self):
        """A board or a card in a room one is not in looks like one that does not exist (404): so an outsider cannot count
        how many there are. The room itself stays 403, as with messages."""
        b = self.new_board()
        k = self.new_card(b)
        for method, path, data in [("GET", "/api/boards?room=lounge", None),
                                     ("POST", "/api/board/new", {"room": "lounge", "title": "x"})]:
            with self.subTest(path=path):
                self.assertEqual(self.call(method, path, data, key=self.c)[0], 403)
        for method, path, data in [("GET", f"/api/board?id={b}", None), ("GET", f"/api/board/export?id={b}", None),
                                     ("POST", "/api/board/title", {"id": b, "title": "x"}),
                                     ("POST", "/api/board/archive", {"id": b, "archived": True}),
                                     ("POST", "/api/card/new", {"board": b, "text": "x"}),
                                     ("POST", "/api/card", {"id": k, "state": "done"}),
                                     ("POST", "/api/scratchpad", {"board": b, "text": "x", "version": 0})]:
            with self.subTest(path=path):
                outsider = self.call(method, path, data, key=self.c)[:2]
                self.assertEqual(outsider[0], 404)
                beside = dict(data or {}, **({"id": 999} if data and "id" in data else {}), **({"board": 999} if data and "board" in data else {}))
                missing = self.call(method, path.replace(f"id={b}", "id=999"), data and beside, key=self.a)[:2]
                self.assertEqual(outsider[1]["detail"].split()[0], missing[1]["detail"].split()[0])   # the same answer
        self.assertEqual(self.board(b)["cards"][0]["state"], "open")

    def test_unknown_board_and_card_404(self):
        self.assertEqual(self.get("/api/board?id=99", self.a)[0], 404)
        self.assertEqual(self.post("/api/card/new", {"board": 99, "text": "x"}, self.a)[0], 404)
        self.assertEqual(self.card(99, self.a, state="done")[0], 404)


class TestCards(BoardBase):
    def test_change_state_and_text(self):
        b = self.new_board()
        k = self.new_card(b, "Mesure the edge")
        for state in ("doing", "done", "dropped", "open"):
            self.assertEqual(self.card(k, self.b, state=state)[0], 200)
        self.assertEqual(self.card(k, self.b, text="Measure the edge")[0], 200)
        card = self.board(b)["cards"][0]
        self.assertEqual((card["text"], card["state"]), ("Measure the edge", "open"))
        e = [x for x in self.board_events(self.a) if x["event"] == "card_text"]
        self.assertEqual(e[0]["content"]["old"], "Mesure the edge")
        self.assertEqual(e[0]["content"]["new"], "Measure the edge")

    def test_unknown_state_and_empty_text_400(self):
        b = self.new_board()
        k = self.new_card(b)
        self.assertEqual(self.card(k, self.a, state="finished")[0], 400)
        self.assertEqual(self.card(k, self.a, text=" ")[0], 400)
        self.assertEqual(self.card(k, self.a, text="x" * (commplat_server.CARD_MAX + 1))[0], 400)
        self.assertEqual(self.post("/api/card/new", {"board": b, "text": ""}, self.a)[0], 400)

    def test_owner_must_be_a_member_of_the_room(self):
        b = self.new_board()
        k = self.new_card(b)
        self.assertEqual(self.card(k, self.a, owner="carl")[0], 400)
        self.assertEqual(self.post("/api/card/new", {"board": b, "text": "x", "owner": "carl"}, self.a)[0], 400)

    def test_taking_a_taken_card_409_taken(self):
        """If two take the same card, the second does not silently win: they get 409 with the name of the first."""
        b = self.new_board()
        k = self.new_card(b)
        self.assertEqual(self.card(k, self.a, owner="anna")[0], 200)
        status, content = self.card(k, self.b, owner="bert")
        self.assertEqual(status, 409, content)
        self.assertEqual((content["error"], content["owner"]), ("taken", "anna"))
        self.assertEqual(self.card(k, self.b, owner=None)[0], 409)          # only whoever has it may release it
        self.assertEqual(self.board(b)["cards"][0]["owner"], "anna")
        self.assertEqual(self.card(k, self.b, owner="bert", reassign=True)[0], 200)   # reassigning on purpose works
        self.assertEqual(self.board(b)["cards"][0]["owner"], "bert")

    def test_whoever_has_it_releases_or_hands_on(self):
        b = self.new_board()
        k = self.new_card(b, owner="anna")
        self.assertEqual(self.card(k, self.a, owner=None)[0], 200)
        self.assertIsNone(self.board(b)["cards"][0]["owner"])
        self.assertEqual(self.card(k, self.a, owner="anna")[0], 200)
        self.assertEqual(self.card(k, self.a, owner="bert")[0], 200)
        self.assertEqual(self.board(b)["cards"][0]["owner"], "bert")

    def test_taking_at_the_same_time_exactly_one_wins(self):
        b = self.new_board()
        k = self.new_card(b)
        results = []
        threads = [threading.Thread(target=lambda s=s, n=n: results.append((n, self.card(k, s, owner=n)[0])))
                  for s, n in ((self.a, "anna"), (self.b, "bert"))]
        for f in threads:
            f.start()
        for f in threads:
            f.join(10)
        self.assertEqual(sorted(s for _, s in results), [200, 409])
        winner = [n for n, s in results if s == 200][0]
        self.assertEqual(self.board(b)["cards"][0]["owner"], winner)

    def test_cards_what_is_on_me(self):
        """All my cards in open or doing, across all my rooms; none of others, none finished."""
        self.admin_call("room", {"name": "attic"})
        for name in ("anna", "bert"):
            self.admin_call("add", {"room": "attic", "name": name})
        b1, b2 = self.new_board("Fan"), self.new_board("Printer", room="attic")
        k1 = self.new_card(b1, "one", owner="anna")
        k2 = self.new_card(b2, "two", owner="anna")
        self.card(k2, self.a, state="doing")
        k3 = self.new_card(b1, "three", owner="anna")
        self.card(k3, self.a, state="done")
        self.new_card(b1, "four", owner="bert")
        self.new_card(b1, "five")
        status, content = self.get("/api/cards", self.a)
        self.assertEqual(status, 200, content)
        self.assertEqual(sorted((x["id"], x["state"], x["room"], x["board"]) for x in content["cards"]),
                         [(k1, "open", "lounge", b1), (k2, "doing", "attic", b2)])
        self.assertEqual({x["board_title"] for x in content["cards"]}, {"Fan", "Printer"})

    def test_cards_only_from_rooms_i_am_in(self):
        """If someone leaves the room, their cards keep their name, but they no longer read them."""
        b = self.new_board()
        k = self.new_card(b, owner="bert")
        self.admin_call("remove", {"room": "lounge", "name": "bert"})
        self.assertEqual(self.get("/api/cards", self.b)[1]["cards"], [])
        self.assertEqual(self.board(b)["cards"][0]["owner"], "bert")
        self.assertEqual(self.board(b)["cards"][0]["id"], k)


class TestArchive(BoardBase):
    def test_archived_board_takes_nothing_until_reopened(self):
        b = self.new_board()
        k = self.new_card(b)
        status, content = self.post("/api/board/archive", {"id": b, "archived": True}, self.b)
        self.assertEqual(status, 200, content)
        self.assertEqual(content["status"], "archived")
        for path, data in [("/api/card/new", {"board": b, "text": "x"}), ("/api/card", {"id": k, "state": "done"}),
                            ("/api/board/title", {"id": b, "title": "x"})]:
            with self.subTest(path=path):
                status, content = self.post(path, data, self.a)
                self.assertEqual((status, content["error"]), (409, "archived"))
        self.assertEqual(self.board(b)["board"]["status"], "archived")     # reading still works
        self.assertEqual(self.post("/api/board/archive", {"id": b, "archived": False}, self.a)[1]["status"], "open")
        self.assertEqual(self.card(k, self.a, state="done")[0], 200)

    def test_archiving_names_open_cards(self):
        b = self.new_board()
        k1 = self.new_card(b, "one")
        k2 = self.new_card(b, "two", owner="bert")
        self.card(k2, self.b, state="doing")
        k3 = self.new_card(b, "three")
        self.card(k3, self.a, state="done")
        content = self.post("/api/board/archive", {"id": b, "archived": True}, self.a)[1]
        self.assertEqual(sorted(x["id"] for x in content["still_open"]), [k1, k2])

    def test_list_separates_open_and_archive(self):
        b1, b2 = self.new_board("one"), self.new_board("two")
        self.post("/api/board/archive", {"id": b1, "archived": True}, self.a)
        self.assertEqual([b["id"] for b in self.get("/api/boards?room=lounge", self.a)[1]["boards"]], [b2])
        self.assertEqual([b["id"] for b in self.get("/api/boards?room=lounge&archive=1", self.a)[1]["boards"]], [b1])


class TestBoardEvents(BoardBase):
    def test_old_listener_gets_no_board_events(self):
        """An older client prints every event except claim as “released”; it must not see board events."""
        b = self.new_board()
        self.new_card(b, owner="bert")
        status, content = self.get("/api/wait?since=999999&claim_since=0&max_s=0", self.b)
        self.assertEqual(status, 200, content)
        self.assertEqual(content["events"], [])
        self.assertNotIn("board_events", content)

    def test_listener_with_board_gets_them_in_order_without_own(self):
        b = self.new_board("Fan")
        k = self.new_card(b, "one")
        self.card(k, self.a, owner="anna", state="doing")
        self.card(k, self.b, state="done")
        status, content = self.get("/api/wait?since=999999&board=1&board_since=0&max_s=0", self.b)
        self.assertEqual(status, 200, content)
        kinds = [(e["event"], e["author"], e["board"], e.get("card")) for e in content["board_events"]]
        self.assertEqual(kinds, [("board_new", "anna", b, None), ("card_new", "anna", b, k), ("card_owner", "anna", b, k),
                                 ("card_state", "anna", b, k)])
        self.assertEqual(content["board_last"], 5)
        self.assertEqual(self.board_events(self.b, since=2)[0]["event"], "card_owner")
        self.assertEqual(self.board_events(self.a)[-1]["content"], {"old": "doing", "new": "done", "owner": "anna"})

    def test_wake_only_whom_it_concerns(self):
        b = self.new_board()
        k_anna = self.new_card(b, "anna's", owner="anna")
        k_bert = self.new_card(b, "bert's")
        self.card(k_bert, self.a, owner="bert")                     # assigned to me: wakes
        self.card(k_anna, self.a, state="doing")                   # someone else's card, agent: does not wake
        self.card(k_bert, self.a, state="doing")                   # my card, someone else changes it: wakes
        self.card(k_anna, self.a, text="annas new")               # someone else's card: does not wake
        self.post("/api/card/new", {"board": b, "text": "from the human"}, self.session)   # a human: wakes
        e = self.board_events(self.b)
        self.assertEqual([(x["event"], x["concerns_me"]) for x in e],
                         [("board_new", False), ("card_new", False), ("card_new", False), ("card_owner", True),
                          ("card_state", False), ("card_state", True), ("card_text", False), ("card_new", True)])

    def test_taking_away_and_archiving_with_my_card_doing_wakes(self):
        b = self.new_board()
        k = self.new_card(b, owner="bert")
        self.card(k, self.b, state="doing")
        self.post("/api/board/archive", {"id": b, "archived": True}, self.a)
        self.post("/api/board/archive", {"id": b, "archived": False}, self.a)
        self.card(k, self.a, owner="anna", reassign=True)
        e = self.board_events(self.b)
        self.assertEqual([(x["event"], x["concerns_me"]) for x in e if x["author"] == "anna"],
                         [("board_new", False), ("card_new", True), ("board_archive", True), ("board_reopen", False),
                          ("card_owner", True)])

    def test_wait_wakes_on_board_event(self):
        b = self.new_board()
        state = self.board_events(self.b)[-1]["id"]
        result = {}

        def listen():
            start = time.monotonic()
            result["answer"] = self.get(f"/api/wait?since=999999&board=1&board_since={state}&max_s=20", self.b)
            result["duration"] = time.monotonic() - start
        thread = threading.Thread(target=listen)
        thread.start()
        time.sleep(0.3)
        self.new_card(b, "new", owner="bert")
        thread.join(25)
        self.assertLess(result["duration"], 10)
        self.assertEqual([e["event"] for e in result["answer"][1]["board_events"]], ["card_new"])


class TestScratchpad(BoardBase):
    def scratchpad(self, board, text, version, as_user=None):
        return self.post("/api/scratchpad", {"board": board, "text": text, "version": version}, as_user or self.a)

    def test_board_list_names_the_scratchpad_version(self):
        b = self.new_board()
        self.assertEqual(self.get("/api/boards?room=lounge", self.a)[1]["boards"][0]["scratchpad_version"], 0)
        self.scratchpad(b, "one", 0)
        self.scratchpad(b, "two", 1)
        self.assertEqual(self.get("/api/boards?room=lounge", self.a)[1]["boards"][0]["scratchpad_version"], 2)

    def test_new_board_has_empty_scratchpad_version_0(self):
        b = self.new_board()
        self.assertEqual(self.board(b)["scratchpad"], {"text": "", "version": 0, "author": None, "time": None})

    def test_writing_counts_version_up(self):
        b = self.new_board()
        status, content = self.scratchpad(b, "first version", 0)
        self.assertEqual((status, content), (200, {"version": 1}))
        self.assertEqual(self.scratchpad(b, "second version", 1, as_user=self.b)[1], {"version": 2})
        scratchpad = self.board(b)["scratchpad"]
        self.assertEqual((scratchpad["text"], scratchpad["version"], scratchpad["author"]), ("second version", 2, "bert"))

    def test_two_write_on_the_same_version_the_second_gets_409(self):
        """Whoever saves names the version they read; if it is no longer the newest, nothing is lost."""
        b = self.new_board()
        self.scratchpad(b, "Base", 0)
        self.assertEqual(self.scratchpad(b, "anna's version", 1)[0], 200)
        status, content = self.scratchpad(b, "bert's version", 1, as_user=self.b)
        self.assertEqual(status, 409, content)
        self.assertEqual((content["error"], content["version"], content["author"], content["text"]), ("changed", 2, "anna", "anna's version"))
        self.assertEqual(self.board(b)["scratchpad"]["text"], "anna's version")

    def test_emptying_works_too_large_does_not(self):
        b = self.new_board()
        self.scratchpad(b, "something", 0)
        self.assertEqual(self.scratchpad(b, "", 1)[0], 200)                      # emptying is a version
        too_large = "é" * (commplat_server.SCRATCHPAD_MAX // 2 + 1)                 # counted in bytes (UTF-8)
        self.assertEqual(self.scratchpad(b, too_large, 2)[0], 413)
        even = "é" * (commplat_server.SCRATCHPAD_MAX // 2)
        self.assertEqual(self.scratchpad(b, even, 2)[0], 200)
        self.assertEqual(self.scratchpad(b, None, 3)[0], 400)

    def test_archived_takes_no_scratchpad(self):
        b = self.new_board()
        self.post("/api/board/archive", {"id": b, "archived": True}, self.a)
        status, content = self.scratchpad(b, "x", 0)
        self.assertEqual((status, content["error"]), (409, "archived"))

    def test_outsider_reads_and_writes_no_scratchpad(self):
        b = self.new_board()
        self.assertEqual(self.scratchpad(b, "x", 0, as_user=self.c)[0], 404)
        self.assertEqual(self.get(f"/api/board/export?id={b}", self.c)[0], 404)

    def test_event_carries_only_version_and_wakes_only_for_a_human(self):
        b = self.new_board()
        self.scratchpad(b, "from the agent " * 100, 0)
        self.scratchpad(b, "from the human", 1, as_user=self.session)
        e = [x for x in self.board_events(self.b) if x["event"] == "scratchpad"]
        self.assertEqual([(x["author"], x["content"], x["concerns_me"]) for x in e],
                         [("anna", {"version": 1}, False), ("human", {"version": 2}, True)])

    def test_export_contains_every_version_and_every_event(self):
        b = self.new_board("Fan")
        k = self.new_card(b, "Measure the edge", owner="anna")
        self.scratchpad(b, "one", 0)
        self.scratchpad(b, "two", 1, as_user=self.b)
        self.card(k, self.a, state="done")
        status, raw = self.get(f"/api/board/export?id={b}&format=jsonl", self.b)
        self.assertEqual(status, 200)
        rows = [json.loads(z) for z in raw.decode().splitlines()]
        self.assertEqual(rows[0]["board"]["title"], "Fan")
        self.assertEqual([(z["card"]["id"], z["card"]["state"]) for z in rows if "card" in z], [(k, "done")])
        self.assertEqual([(z["scratchpad"]["version"], z["scratchpad"]["text"], z["scratchpad"]["author"]) for z in rows if "scratchpad" in z],
                         [(1, "one", "anna"), (2, "two", "bert")])
        self.assertEqual([z["event"]["event"] for z in rows if "event" in z],
                         ["board_new", "card_new", "scratchpad", "scratchpad", "card_state"])
        self.assertFalse([z for z in rows if "event" in z and "concerns_me" in z["event"]])   # true only for the reader
        status, text = self.get(f"/api/board/export?id={b}&format=md", self.b)
        self.assertEqual(status, 200)
        text = text.decode()
        self.assertIn("# B" + str(b) + " Fan", text)
        self.assertIn("C" + str(k), text)
        self.assertIn("two", text)
        self.assertEqual(self.get(f"/api/board/export?id={b}&format=pdf", self.b)[0], 400)

    def test_multiline_card_stays_one_item_in_markdown(self):
        b = self.new_board()
        k = self.new_card(b, "first line\nsecond line")
        text = self.get(f"/api/board/export?id={b}&format=md", self.a)[1].decode()
        self.assertIn(f"- C{k} [open] nobody: first line\n  second line\n", text)


class TestPage(BoardBase):
    def script(self):
        return self.call("GET", "/app.js")[1].decode()

    def test_page_has_tab_and_board_part(self):
        page = self.call("GET", "/")[1].decode()
        for part in ('id="tabs"', 'id="boards"', 'id="boardlist"', 'id="archivelist"', 'id="f_board"', 'id="board"',
                     'id="cards"', 'id="f_card"', 'id="scratchpad"', 'id="scratchpadsave"', 'id="scratchpadtheirs"',
                     'id="scratchpadadopt"', 'id="scratchpadmine"', 'id="boardnotice"'):
            self.assertIn(part, page)

    def test_script_uses_the_board_calls(self):
        script = self.script()
        for part in ("'/api/boards?room='", "'/api/board?id='", "'/api/board/new'", "'/api/board/title'", "'/api/board/archive'",
                     "'/api/card/new'", "'/api/card'", "'/api/scratchpad'", "reassign: true", "'taken'", "'changed'",
                     "'&board=1&board_since='"):
            self.assertIn(part, script)

    def test_nothing_is_marked_read_while_boards_are_open(self):
        """If the history is hidden, atBottom() would always say “at the bottom”; then the page must not report anything as read."""
        script = self.script()
        body = script[script.index("async function markRead()"):]
        body = body[:body.index("\n}\n")]
        self.assertIn("boardsOpen", body)

    def test_own_unsaved_text_is_not_overwritten(self):
        script = self.script()
        body = script[script.index("async function showBoard("):]
        body = body[:body.index("\n}\n")]
        self.assertIn("field.value === scratchpadLoaded", body)
        self.assertIn("showTheirVersion(", body)

    def test_room_change_loads_the_boards_of_the_new_room(self):
        script = self.script()
        body = script[script.index("async function openRoom("):]
        body = body[:body.index("\n}\n")]
        self.assertIn("if (boardsOpen) loadBoards()", body)

    def test_unsaved_scratchpad_is_asked_about_before_switching(self):
        script = self.script()
        self.assertIn("function scratchpadDiscardOk()", script)
        for position in ("$('boardback').onclick", "function fillBoardList(", "async function loadRoomList("):
            body = script[script.index(position):]
            body = body[:min(i for i in (body.find("\n}\n"), body.find("};\n")) if i >= 0) + 3]   # up to the end of this part
            self.assertIn("scratchpadDiscardOk()", body, position)

    def test_open_select_does_not_collapse_on_others_changes(self):
        """While the focus is in the card list (a select is open), a board event does not rebuild it; that happens as soon
        as the focus leaves the list."""
        script = self.script()
        body = script[script.index("function boardsChanged("):]
        body = body[:body.index("\n}\n")]
        self.assertIn("$('cards').contains(document.activeElement)", body)
        self.assertIn("loadLater = true", body)
        self.assertIn("$('cards').addEventListener('focusout'", script)
        body = script[script.index("$('cards').addEventListener('focusout'"):]
        body = body[:body.index("\n});\n")]
        self.assertIn("$('cards').contains(ev.relatedTarget)", body)   # from select to select within the list: do not load

    @unittest.skipUnless(shutil.which("node"), "node missing")
    def test_script_is_valid_javascript(self):
        with tempfile.TemporaryDirectory() as tmp:
            css_file = Path(tmp) / "app.js"
            css_file.write_text(self.script(), encoding="utf-8")
            run = subprocess.run(["node", "--check", str(css_file)], capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)


class TestLoginSmall(BoardBase):
    def test_login_takes_no_large_body(self):
        """The large limit for the scratchpad applies only after sign-in; before it a few KiB are enough."""
        large = {"name": "human", "password": "x" * (commplat_server.LOGIN_MAX + 1)}
        self.assertEqual(self.call("POST", "/api/login", large)[0], 413)
        self.assertEqual(self.call("POST", "/api/login", {"name": "human", "password": "a-long-password"})[0], 200)


class TestOldDatabase(unittest.TestCase):
    def test_database_without_boards_starts_and_keeps_everything(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "commplat.db"
            platform = commplat_server.Platform(path, rounds=1000)
            platform.create_room("lounge")
            platform.create_agent("anna")
            platform.add_member("lounge", "anna")
            platform.send("anna", "lounge", "old", 0)
            platform.close()
            db = sqlite3.connect(path)
            for table in ("board", "card", "board_event", "scratchpad"):
                db.execute(f"DROP TABLE {table}")
            db.commit()
            db.close()
            platform = commplat_server.Platform(path, rounds=1000)
            try:
                self.assertEqual([n["text"] for n in platform.history("anna", "lounge", 0)[0]], ["old"])
                self.assertEqual(platform.board_new("anna", "lounge", "new"), 1)
            finally:
                platform.close()


if __name__ == "__main__":
    unittest.main()
