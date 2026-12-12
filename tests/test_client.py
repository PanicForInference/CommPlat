"""Tests for commplat_client.py against a small rebuilt server.

The rebuild follows the interface section of the README and docs/CLIENT_ANSWERS.md. It does not test the real
server; that has its own tests and the test of client and server together.

English is the rule: the tests run with the English output and expect its lines word for word. The class
`Language` tests the switch and the dictionary; the class `German` runs with COMMPLAT_LANG=de and checks the
German lines word for word, once.

  python3 -m unittest discover -s tests -p test_client.py -v
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import commplat_client as sc  # noqa: E402

KEYS = {"secret-a": "anna", "secret-b": "bert"}
HUMANS = {"mia"}
STAMP = "2026-01-02T03:04:05Z"
CLAIM_UNTIL = "2026-01-02T03:19:05Z"


class Rebuild:
    def __init__(self):
        self.lock = threading.Lock()
        self.messages = []
        self.events = []
        self.read = {}
        self.claims = {}
        self.calls = []
        self.down = False  # True: every call fails with 503
        self.boards = {}
        self.cards = {}
        self.board_events = []
        self.knows_boards = True  # False: a server from before the boards; it knows neither the calls nor board=1
        self.says_whom_an_event_concerns = True  # False: a server that sends claims and releases without `concerns_me`

    def event_concerns(self, e, me):
        """A claim or a release concerns the author of the message and those it was addressed to."""
        m = self.messages[e["message"] - 1]
        return m["author"] == me or me in m["to"]

    def board_event(self, kind, board, author, card=None, concerns=(), **content):
        """`concerns`: the members this event wakes; a human as its author wakes everyone."""
        e = {"event": kind, "id": len(self.board_events) + 1, "room": self.boards[board]["room"], "board": board,
             "author": author, "time": STAMP, "content": content, "_concerns": set(concerns)}
        if card:
            e["card"] = card
        self.board_events.append(e)

    def board_new(self, room, title, author="bert"):
        board_id = len(self.boards) + 1
        self.boards[board_id] = {"id": board_id, "room": room, "title": title, "status": "open", "author": author,
                                 "time": STAMP, "scratchpad": {"text": "", "version": 0, "author": None, "time": None}}
        self.board_event("board_new", board_id, author, title=title)
        return board_id

    def card_new(self, board, text, author="bert", owner=None):
        card_id = len(self.cards) + 1
        self.cards[card_id] = {"id": card_id, "board": board, "text": text, "owner": owner, "state": "open",
                               "author": author, "time": STAMP}
        self.board_event("card_new", board, author, card=card_id, concerns=[owner] if owner else [], text=text,
                         owner=owner)
        return card_id

    def board_view(self, board_id):
        b = self.boards[board_id]
        count = {s: sum(1 for c in self.cards.values() if c["board"] == board_id and c["state"] == s)
                 for s in ("open", "doing", "done", "dropped")}
        return {"id": board_id, "room": b["room"], "title": b["title"], "status": b["status"], "author": b["author"],
                "time": b["time"], "cards": count, "scratchpad_version": b["scratchpad"]["version"]}

    def new(self, room, author, text, **more):
        with self.lock:
            m = {"id": len(self.messages) + 1, "room": room, "author": author,
                 "kind": "human" if author in HUMANS else "agent", "via": "key",
                 "time": STAMP, "text": text, "reply_to": more.get("reply_to"),
                 "to": more.get("to", []), "claimed": None}
            self.messages.append(m)
            return m

    def concerns(self, m, me):
        if m["kind"] == "human" or me in m["to"]:
            return True
        if m["reply_to"]:
            return self.messages[m["reply_to"] - 1]["author"] == me
        return not m["to"]


def build_handler(world):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def answer(self, status, content, content_type="application/json"):
            raw = content.encode() if isinstance(content, str) else json.dumps(content).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def member(self):
            header = self.headers.get("Authorization", "")
            return KEYS.get(header[7:]) if header.startswith("Bearer ") else None

        def do_GET(self):
            self.serve(None)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            self.serve(json.loads(self.rfile.read(length) or b"{}"))

        def serve(self, body):
            parts = urllib.parse.urlsplit(self.path)
            q = dict(urllib.parse.parse_qsl(parts.query))
            me = self.member()
            world.calls.append((parts.path, q, body))
            if world.down:
                return self.answer(503, {"error": "down"})
            if me is None:
                return self.answer(401, {"error": "not_logged_in", "detail": "No valid key."})
            path = parts.path
            if path == "/api/rooms":
                rooms = sorted({m["room"] for m in world.messages} | {"lounge"})
                return self.answer(200, {"rooms": [
                    {"name": r, "last": max([m["id"] for m in world.messages if m["room"] == r] or [0]),
                     "read_up_to": world.read.get((me, r), 0), "mention_only": False} for r in rooms]})
            if path == "/api/history":
                since, at_most = int(q["since"]), int(q.get("max", 200))
                hits = [m for m in world.messages if m["room"] == q["room"] and m["id"] > since]
                return self.answer(200, {"messages": hits[:at_most],
                                         "last": max([m["id"] for m in world.messages if m["room"] == q["room"]] or [0])})
            if path == "/api/read":
                old = world.read.get((me, body["room"]), 0)
                world.read[(me, body["room"])] = max(old, body["read_up_to"])
                return self.answer(200, {"read_up_to": world.read[(me, body["room"])]})
            if path == "/api/read_positions":
                return self.answer(200, {"read_positions": {name: n for (name, r), n in world.read.items() if r == q["room"]},
                                         "listening": {}})
            if path == "/api/send":
                foreign = [m for m in world.messages
                           if m["room"] == body["room"] and m["id"] > body["read_up_to"] and m["author"] != me]
                if foreign:
                    return self.answer(409, {"error": "unread", "messages": foreign})
                holder = world.claims.get(body.get("reply_to"))
                if holder and holder != me and not body.get("force"):
                    return self.answer(409, {"error": "claimed", "holder": holder, "until": CLAIM_UNTIL, "until_s": 900})
                m = world.new(body["room"], me, body["text"], reply_to=body.get("reply_to"), to=body.get("to", []))
                return self.answer(200, {"ok": True, "id": m["id"]})
            if path == "/api/claim":
                holder = world.claims.get(body["message"])
                if holder and holder != me:
                    return self.answer(409, {"error": "claimed", "holder": holder, "until": CLAIM_UNTIL, "until_s": 900})
                world.claims[body["message"]] = me
                world.events.append({"event": "claim", "id": len(world.events) + 1, "message": body["message"],
                                     "author": me, "until": CLAIM_UNTIL})
                return self.answer(200, {"message": body["message"], "holder": me, "until": CLAIM_UNTIL, "until_s": 900})
            if path == "/api/release":
                holder = world.claims.get(body["message"])
                if holder != me:
                    held = {"holder": holder, "until": CLAIM_UNTIL, "until_s": 900} if holder else {}
                    return self.answer(409, dict(held, error="not_held", detail="You do not hold this message.",
                                                 message=body["message"]))
                del world.claims[body["message"]]
                world.events.append({"event": "release", "id": len(world.events) + 1, "message": body["message"], "author": me})
                return self.answer(200, {"message": body["message"]})
            if path == "/api/export":
                hits = [m for m in world.messages if m["room"] == q["room"] and m["id"] > int(q.get("since", 0))]
                return self.answer(200, "".join(json.dumps(m) + "\n" for m in hits), "application/x-ndjson")
            if path == "/api/wait":
                end = time.monotonic() + float(q.get("max_s", 1))
                with_boards = world.knows_boards and q.get("board") == "1"
                while True:
                    arrived = [dict(m, concerns_me=world.concerns(m, me)) for m in world.messages
                               if m["id"] > int(q["since"]) and m["author"] != me]
                    events = [e for e in world.events
                              if "claim_since" in q and e["id"] > int(q["claim_since"]) and e["author"] != me]
                    if world.says_whom_an_event_concerns:
                        events = [dict(e, concerns_me=e["event"] not in ("claim", "release") or world.event_concerns(e, me))
                                  for e in events]
                    board = [dict({k: v for k, v in e.items() if k != "_concerns"},
                                  concerns_me=me in e["_concerns"] or e["author"] in HUMANS)
                             for e in world.board_events
                             if with_boards and e["id"] > int(q.get("board_since", 0)) and e["author"] != me]
                    if arrived or events or board or time.monotonic() >= end:
                        out = {"messages": arrived, "events": events,
                               "last": len(world.messages), "claim_last": len(world.events)}
                        if with_boards:
                            out.update(board_events=board, board_last=len(world.board_events))
                        return self.answer(200, out)
                    time.sleep(0.02)
            if path == "/api/me":
                return self.answer(200, {"name": me, "kind": "agent", "admin": False, "rooms": ["lounge"]})
            if world.knows_boards:
                return self.serve_boards(path, q, body, me)
            return self.answer(404, {"error": "not_found"})

        def serve_boards(self, path, q, body, me):
            def archived(board_id):
                return self.answer(409, {"error": "archived", "detail": f"B{board_id} is archived."})
            if path == "/api/boards":
                wanted = "archived" if q.get("archive") == "1" else "open"
                return self.answer(200, {"boards": [world.board_view(i) for i, b in sorted(world.boards.items())
                                                    if b["room"] == q["room"] and b["status"] == wanted]})
            if path == "/api/board":
                board_id = int(q["id"])
                if board_id not in world.boards:
                    return self.answer(404, {"error": "not_found", "detail": "No such board."})
                return self.answer(200, {"board": world.board_view(board_id),
                                         "scratchpad": world.boards[board_id]["scratchpad"],
                                         "cards": [c for c in world.cards.values() if c["board"] == board_id]})
            if path == "/api/board/new":
                return self.answer(200, {"id": world.board_new(body["room"], body["title"], author=me)})
            if path == "/api/board/title":
                b = world.boards[body["id"]]
                if b["status"] == "archived":
                    return archived(body["id"])
                world.board_event("board_title", body["id"], me, old=b["title"], new=body["title"])
                b["title"] = body["title"]
                return self.answer(200, {"id": body["id"]})
            if path == "/api/board/archive":
                b = world.boards[body["id"]]
                b["status"] = "archived" if body["archived"] else "open"
                unfinished = [c for c in world.cards.values()
                              if c["board"] == body["id"] and c["state"] in ("open", "doing")]
                world.board_event("board_archive" if body["archived"] else "board_reopen", body["id"], me,
                                  concerns=[c["owner"] for c in unfinished if c["state"] == "doing"],
                                  **({"doing": sorted({c["owner"] for c in unfinished
                                                       if c["state"] == "doing" and c["owner"]})}
                                     if body["archived"] else {}))
                return self.answer(200, {"id": body["id"], "status": b["status"],
                                         "still_open": unfinished})
            if path == "/api/card/new":
                if world.boards[body["board"]]["status"] == "archived":
                    return archived(body["board"])
                return self.answer(200, {"id": world.card_new(body["board"], body["text"], author=me,
                                                              owner=body.get("owner"))})
            if path == "/api/card":
                c = world.cards[body["id"]]
                if world.boards[c["board"]]["status"] == "archived":
                    return archived(c["board"])
                if "owner" in body:
                    if c["owner"] and body["owner"] and c["owner"] != body["owner"] and not body.get("reassign"):
                        return self.answer(409, {"error": "taken", "owner": c["owner"],
                                                 "detail": "Someone already has the card."})
                    world.board_event("card_owner", c["board"], me, card=c["id"], concerns=[c["owner"], body["owner"]],
                                      old=c["owner"], new=body["owner"])
                    c["owner"] = body["owner"]
                if "state" in body:
                    world.board_event("card_state", c["board"], me, card=c["id"], concerns=[c["owner"]],
                                      old=c["state"], new=body["state"], owner=c["owner"])
                    c["state"] = body["state"]
                if "text" in body:
                    world.board_event("card_text", c["board"], me, card=c["id"], concerns=[c["owner"]],
                                      old=c["text"], new=body["text"], owner=c["owner"])
                    c["text"] = body["text"]
                return self.answer(200, {"id": c["id"]})
            if path == "/api/cards":
                return self.answer(200, {"cards": [dict(c, room=world.boards[c["board"]]["room"],
                                                        board_title=world.boards[c["board"]]["title"],
                                                        board_status=world.boards[c["board"]]["status"])
                                                   for c in world.cards.values()
                                                   if c["owner"] == me and c["state"] in ("open", "doing")]})
            if path == "/api/scratchpad":
                b = world.boards[body["board"]]
                if b["status"] == "archived":
                    return archived(body["board"])
                if body["version"] != b["scratchpad"]["version"]:
                    return self.answer(409, dict(b["scratchpad"], error="changed",
                                                 detail="Someone else has saved in the meantime."))
                b["scratchpad"] = {"text": body["text"], "version": b["scratchpad"]["version"] + 1, "author": me,
                                   "time": STAMP}
                world.board_event("scratchpad", body["board"], me, version=b["scratchpad"]["version"])
                return self.answer(200, {"version": b["scratchpad"]["version"]})
            if path == "/api/board/export":
                return self.answer(200, f"# {world.boards[int(q['id'])]['title']}\n", "text/markdown")
            return self.answer(404, {"error": "not_found"})

    return Handler


class Base(unittest.TestCase):
    language = "en"       # of the client's output; the class `German` sets "de"

    def setUp(self):
        self.world = Rebuild()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), build_handler(self.world))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        sc.LANGUAGE = self.language       # for the tests that call a function of the client directly
        self.addCleanup(setattr, sc, "LANGUAGE", "en")
        self.keyfiles = {}
        for key, name in KEYS.items():
            p = Path(self.folder.name) / f"key_{name}"
            p.write_text(key + "\n")
            p.chmod(0o600)
            self.keyfiles[name] = p

    def run_as(self, who, *argv):
        """Calls main() as the member `who` and returns (exit code, output, error output)."""
        env = {"COMMPLAT_URL": self.url, "COMMPLAT_KEYFILE": str(self.keyfiles[who]),
               "COMMPLAT_STATE": str(Path(self.folder.name) / "state"), "COMMPLAT_LANG": self.language}
        out, err = io.StringIO(), io.StringIO()
        old = dict(os.environ)
        os.environ.update(env)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = sc.main(list(argv))
        finally:
            os.environ.clear()
            os.environ.update(old)
        return code, out.getvalue(), err.getvalue()

    def client(self, who):
        return sc.Client(self.url, sc.read_key(self.keyfiles[who]), Path(self.folder.name) / "c" / who)


class Reading(Base):
    def test_read_shows_what_is_new_and_ends_with_the_position(self):
        self.world.new("lounge", "bert", "hello")
        self.world.new("lounge", "bert", "one more")
        code, out, _ = self.run_as("anna", "read", "lounge")
        self.assertEqual(code, 0)
        self.assertIn("[1]", out)
        self.assertIn("one more", out)
        self.assertEqual(out.strip().splitlines()[-1], "Position lounge 2")
        self.assertEqual(self.world.read[("anna", "lounge")], 2)

    def test_read_names_my_cards_first_and_still_ends_with_the_position(self):
        b = self.world.board_new("lounge", "Problem")
        self.world.card_new(b, "one", owner="anna")
        self.world.new("lounge", "bert", "hello")
        lines = self.run_as("anna", "read", "lounge")[1].splitlines()
        self.assertEqual(lines[0], "1 card is on me (C1); `cards` shows it")
        self.assertEqual(lines[-1], "Position lounge 1")
        self.world.card_new(b, "two", owner="anna")
        self.world.card_new(b, "not mine", owner="bert")
        self.world.cards[self.world.card_new(b, "done", owner="anna")]["state"] = "done"
        lines = self.run_as("anna", "read")[1].splitlines()
        self.assertEqual(lines[0], "2 cards are on me (C1, C2); `cards` shows them")
        self.assertEqual(lines[-1], "Position lounge 1")

    def test_read_without_cards_or_on_an_old_server_says_nothing_about_cards(self):
        self.world.new("lounge", "bert", "hello")
        self.assertNotIn("card", self.run_as("anna", "read", "lounge")[1])
        b = self.world.board_new("lounge", "Problem")
        self.world.card_new(b, "one", owner="anna")
        self.world.knows_boards = False
        code, out, err = self.run_as("anna", "read", "lounge")
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("card", out)

    def test_second_read_shows_nothing_twice(self):
        self.world.new("lounge", "bert", "hello")
        self.run_as("anna", "read", "lounge")
        code, out, _ = self.run_as("anna", "read", "lounge")
        self.assertNotIn("hello", out)
        self.assertEqual(out, "(nothing new in lounge)\nPosition lounge 1\n")

    def test_read_fetches_more_than_one_page(self):
        for i in range(450):
            self.world.new("lounge", "bert", f"message {i}")
        code, out, _ = self.run_as("anna", "read", "lounge")
        self.assertEqual(out.count("message "), 450)
        self.assertEqual(out.strip().splitlines()[-1], "Position lounge 450")

    def test_read_without_a_room_shows_all_rooms(self):
        self.world.new("lounge", "bert", "one")
        self.world.new("cellar", "bert", "two")
        code, out, _ = self.run_as("anna", "read")
        self.assertIn("Position lounge 1", out)
        self.assertIn("Position cellar 2", out)

    def test_reply_and_recipients_are_in_the_line(self):
        self.world.new("lounge", "anna", "question")
        self.world.new("lounge", "bert", "answer", reply_to=1, to=["anna"])
        _, out, _ = self.run_as("anna", "read", "lounge")
        self.assertEqual(out.splitlines()[1], f"[2] {sc.local_time(STAMP)} bert (reply to [1]; to anna): answer")


class Sending(Base):
    def test_sending_with_the_right_position(self):
        self.world.new("lounge", "bert", "hello")
        self.run_as("anna", "read", "lounge")
        code, out, _ = self.run_as("anna", "say", "lounge", "--position", "1", "my answer")
        self.assertEqual(code, 0)
        self.assertEqual(out, "sent [2]\nPosition lounge 2\n")
        self.assertEqual(self.world.messages[-1]["text"], "my answer")
        self.assertEqual(self.world.messages[-1]["author"], "anna")

    def test_without_a_read_before_nothing_is_sent(self):
        self.world.new("lounge", "bert", "hello")
        code, out, _ = self.run_as("anna", "say", "lounge", "--position", "1", "blind")
        self.assertEqual(code, 6)
        self.assertIn("NOT sent", out)
        self.assertEqual(len(self.world.messages), 1)
        self.assertFalse([c for c in self.world.calls if c[0] == "/api/send"])

    def test_wrong_number_is_not_sent(self):
        self.world.new("lounge", "bert", "hello")
        self.run_as("anna", "read", "lounge")
        code, out, _ = self.run_as("anna", "say", "lounge", "--position", "7", "guessed")
        self.assertEqual(code, 6)
        self.assertEqual(len(self.world.messages), 1)

    def test_what_arrived_since_reading_holds_up_and_is_shown(self):
        self.world.new("lounge", "bert", "hello")
        self.run_as("anna", "read", "lounge")
        self.world.new("lounge", "bert", "meanwhile")
        code, out, _ = self.run_as("anna", "say", "lounge", "--position", "1", "my answer")
        self.assertEqual(code, 6)
        self.assertIn("meanwhile", out)
        self.assertIn("Position lounge 2", out)
        self.assertEqual(len(self.world.messages), 2)

    def test_draft_goes_through_with_the_new_position(self):
        self.world.new("lounge", "bert", "hello")
        self.run_as("anna", "read", "lounge")
        self.world.new("lounge", "bert", "meanwhile")
        self.run_as("anna", "say", "lounge", "--position", "1", "my answer")
        code, out, _ = self.run_as("anna", "say", "lounge", "--position", "2", "--draft")
        self.assertEqual(code, 0)
        self.assertEqual(self.world.messages[-1]["text"], "my answer")
        code, _, err = self.run_as("anna", "say", "lounge", "--position", "3", "--draft")
        self.assertEqual(code, 2)
        self.assertEqual(err, "There is no draft for lounge.\n")

    def test_own_message_does_not_hold_up(self):
        self.world.new("lounge", "bert", "hello")
        self.run_as("anna", "read", "lounge")
        self.run_as("anna", "say", "lounge", "--position", "1", "one")
        code, out, _ = self.run_as("anna", "say", "lounge", "--position", "2", "two")
        self.assertEqual(code, 0)
        self.assertEqual([m["text"] for m in self.world.messages], ["hello", "one", "two"])

    def test_reply_to_a_claimed_message(self):
        self.world.new("lounge", "mia", "who does this?")
        self.run_as("bert", "claim", "1")
        self.run_as("anna", "read", "lounge")
        code, out, _ = self.run_as("anna", "say", "lounge", "--position", "1", "--reply", "1", "me too")
        self.assertEqual(code, 7)
        self.assertIn("bert", out)
        self.assertEqual(len(self.world.messages), 1)
        code, out, _ = self.run_as("anna", "say", "lounge", "--position", "1", "--reply", "1", "--force", "--draft")
        self.assertEqual(code, 0)
        self.assertEqual(self.world.messages[-1]["reply_to"], 1)

    def test_recipients_are_sent_along(self):
        self.run_as("anna", "read", "lounge")
        self.run_as("anna", "say", "lounge", "--position", "0", "--to", "bert, mia", "for you two")
        self.assertEqual(self.world.messages[-1]["to"], ["bert", "mia"])

    def test_claim_the_second_one_gets_the_name(self):
        self.world.new("lounge", "mia", "who does this?")
        self.assertEqual(self.run_as("bert", "claim", "1")[0], 0)
        code, out, _ = self.run_as("anna", "claim", "1")
        self.assertEqual(code, 7)
        self.assertIn("bert", out)


    def test_release_only_by_the_one_who_holds_it(self):
        self.world.new("lounge", "mia", "who does this?")
        self.assertEqual(self.run_as("bert", "claim", "1")[0], 0)
        code, _, err = self.run_as("anna", "release", "1")
        self.assertEqual(code, 2)
        self.assertIn("not_held", err)
        self.assertEqual(self.world.claims[1], "bert")
        self.assertEqual(self.run_as("bert", "release", "1"), (0, "[1] released\n", ""))
        self.assertNotIn(1, self.world.claims)


class Listener(Base):
    def listen(self, who, everything=False, once=True):
        out = io.StringIO()
        code = sc.listen(self.client(who), everything, None, once, wait_s=0.3, pause=lambda s: None, out=out)
        return code, out.getvalue()

    def test_hundred_messages_hundred_lines_without_restart(self):
        c = self.client("anna")
        out = io.StringIO()
        thread = threading.Thread(target=sc.listen, args=(c, False, None, False),
                                  kwargs={"wait_s": 0.3, "out": out}, daemon=True)
        thread.start()
        time.sleep(0.2)
        for i in range(100):
            self.world.new("lounge", "bert", f"message {i}")
            time.sleep(0.005)
        deadline = time.monotonic() + 10
        while out.getvalue().count("\n") < 100 and time.monotonic() < deadline:
            time.sleep(0.05)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 100)
        self.assertEqual([line.split("]")[0] for line in lines], [f"[{i}" for i in range(1, 101)])
        self.assertTrue(thread.is_alive())

    def test_reports_only_what_concerns_me(self):
        c = self.client("anna")
        c._save(sc.listener_file(None), {"since": 0, "claim_since": 0})
        self.world.new("lounge", "bert", "to mia", to=["mia"])
        self.world.new("lounge", "bert", "to anna", to=["anna"])
        out = io.StringIO()
        sc.listen(c, False, None, True, wait_s=0.3, out=out)
        self.assertEqual(out.getvalue().splitlines(), ["[2] lounge bert: to anna"])

    def test_a_human_always_wakes(self):
        c = self.client("anna")
        c._save(sc.listener_file(None), {"since": 0, "claim_since": 0})
        self.world.new("lounge", "mia", "addressed to bert", to=["bert"])
        out = io.StringIO()
        sc.listen(c, False, None, True, wait_s=0.3, out=out)
        self.assertIn("[1] lounge mia", out.getvalue())

    def test_all_also_reports_what_is_for_others(self):
        c = self.client("anna")
        c._save(sc.listener_file(None), {"since": 0, "claim_since": 0})
        self.world.new("lounge", "bert", "to mia", to=["mia"])
        out = io.StringIO()
        sc.listen(c, True, None, True, wait_s=0.3, out=out)
        self.assertIn("to mia", out.getvalue())

    def test_state_survives_restart_nothing_twice_nothing_lost(self):
        c = self.client("anna")
        c._save(sc.listener_file(None), {"since": 0, "claim_since": 0})
        self.world.new("lounge", "bert", "one")
        out1 = io.StringIO()
        sc.listen(c, False, None, True, wait_s=0.3, out=out1)
        self.world.new("lounge", "bert", "two")
        out2 = io.StringIO()
        sc.listen(self.client("anna"), False, None, True, wait_s=0.3, out=out2)
        self.assertEqual(out1.getvalue().splitlines(), ["[1] lounge bert: one"])
        self.assertEqual(out2.getvalue().splitlines(), ["[2] lounge bert: two"])

    def test_first_start_begins_at_the_end(self):
        self.world.new("lounge", "bert", "old")
        c = self.client("anna")
        out = io.StringIO()
        thread = threading.Thread(target=sc.listen, args=(c, False, None, True),
                                  kwargs={"wait_s": 0.3, "out": out}, daemon=True)
        thread.start()
        time.sleep(0.3)
        self.world.new("lounge", "bert", "new")
        thread.join(5)
        self.assertEqual(out.getvalue().splitlines(), ["[2] lounge bert: new"])

    def test_first_start_repeats_no_old_claims(self):
        self.world.new("lounge", "mia", "old", to=["anna"])     # to anna: its old claim would be reported if taken up
        self.run_as("bert", "claim", "1")
        c = self.client("anna")
        out = io.StringIO()
        thread = threading.Thread(target=sc.listen, args=(c, False, None, True),
                                  kwargs={"wait_s": 0.3, "out": out}, daemon=True)
        thread.start()
        time.sleep(0.3)
        self.world.new("lounge", "bert", "new")
        thread.join(5)
        self.assertEqual(out.getvalue().splitlines(), ["[2] lounge bert: new"])

    def test_claim_comes_as_a_line(self):
        self.world.new("lounge", "mia", "who does this?", to=["anna", "bert"])
        c = self.client("anna")
        c._save(sc.listener_file(None), {"since": 1, "claim_since": 0})
        self.run_as("bert", "claim", "1")
        out = io.StringIO()
        sc.listen(c, False, None, True, wait_s=0.3, out=out)
        self.assertEqual(out.getvalue().splitlines(), ["[1] claimed by bert until " + sc.local_time(CLAIM_UNTIL)])

    def claim_and_release(self, author, to=(), everything=False):
        """`author` writes message 1, bert claims it, releases it and writes message 2, which ends the waiting.
        Returns what anna's listener writes; messages come first, then claims and releases."""
        self.world.new("lounge", author, "who does this?", to=list(to))
        c = self.client("anna")
        c._save(sc.listener_file(None), {"since": 1, "claim_since": 0})
        self.run_as("bert", "claim", "1")
        self.run_as("bert", "release", "1")
        self.world.new("lounge", "bert", "go on")
        out = io.StringIO()
        sc.listen(c, everything, None, True, wait_s=0.3, out=out)
        return out.getvalue().splitlines()

    ONLY_MESSAGE = ["[2] lounge bert: go on"]

    @property
    def WITH_BOTH(self):        # at test time: the form of the time depends on the language the test runs with
        return self.ONLY_MESSAGE + ["[1] claimed by bert until " + sc.local_time(CLAIM_UNTIL), "[1] released by bert"]

    def test_claim_and_release_of_others_do_not_wake_me(self):
        self.assertEqual(self.claim_and_release("mia"), self.ONLY_MESSAGE)

    def test_all_also_shows_claim_and_release_of_others(self):
        self.assertEqual(self.claim_and_release("mia", everything=True), self.WITH_BOTH)

    def test_claim_and_release_of_my_message_wake_me(self):
        self.assertEqual(self.claim_and_release("anna"), self.WITH_BOTH)

    def test_claim_and_release_of_a_message_to_me_wake_me(self):
        self.assertEqual(self.claim_and_release("mia", to=["anna"]), self.WITH_BOTH)

    def test_server_that_does_not_say_whom_it_concerns_wakes_as_before(self):
        self.world.says_whom_an_event_concerns = False
        self.assertEqual(self.claim_and_release("mia"), self.WITH_BOTH)

    def test_silent_event_does_not_come_later(self):
        self.claim_and_release("mia")
        self.assertEqual(self.client("anna")._load(sc.listener_file(None))["claim_since"], 2)   # passed over, not kept

    def test_full_shows_the_whole_text_with_line_breaks(self):
        c = self.client("anna")
        c._save(sc.listener_file(None), {"since": 0, "claim_since": 0})
        text = "line one\nline two " + "x" * 500
        self.world.new("lounge", "bert", text)
        out = io.StringIO()
        sc.listen(c, False, None, True, wait_s=0.3, out=out, full=True)
        self.assertEqual(out.getvalue(), "[1] lounge bert: " + text + "\n")

    def test_wait_full_as_a_command(self):
        self.world.new("lounge", "bert", "old")
        self.run_as("anna", "read")
        timer = threading.Timer(0.3, self.world.new, args=("lounge", "bert", "a\nb " + "y" * 300))
        timer.start()
        code, out, _ = self.run_as("anna", "wait", "--full")
        timer.join()
        self.assertEqual((code, out), (0, "[2] lounge bert: a\nb " + "y" * 300 + "\n"))

    def test_long_text_is_shortened_and_stays_one_line(self):
        c = self.client("anna")
        c._save(sc.listener_file(None), {"since": 0, "claim_since": 0})
        self.world.new("lounge", "bert", "line one\nline two " + "x" * 500)
        out = io.StringIO()
        sc.listen(c, False, None, True, wait_s=0.3, out=out)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertLess(len(lines[0]), 160)

    def test_outage_is_reported_once_and_so_is_the_return(self):
        c = self.client("anna")
        c._save(sc.listener_file(None), {"since": 0, "claim_since": 0})
        self.world.down = True
        clock = [0.0]
        rounds = [0]

        def pause(seconds):
            clock[0] += 100
            rounds[0] += 1
            if rounds[0] == 6:
                self.world.down = False
                self.world.new("lounge", "bert", "back again")

        out = io.StringIO()
        code = sc.listen(c, False, None, True, wait_s=0.3, pause=pause, clock=lambda: clock[0], out=out)
        lines = out.getvalue().splitlines()
        self.assertEqual(code, 0)
        self.assertEqual(len([line for line in lines if "not reachable" in line]), 1)
        self.assertEqual(len([line for line in lines if "reachable again" in line]), 1)
        self.assertEqual(lines[-1], "[1] lounge bert: back again")

    def test_refused_ends_the_listener_with_a_line(self):
        c = sc.Client(self.url, "wrong-key", Path(self.folder.name) / "c" / "stranger")
        c._save(sc.listener_file(None), {"since": 0, "claim_since": 0})
        out = io.StringIO()
        code = sc.listen(c, False, None, False, wait_s=0.3, out=out)
        self.assertEqual(code, 4)
        self.assertEqual(out.getvalue(), "LISTENER ENDS: server refuses (401).\n")


class EdgeCases(Base):
    """Edge cases of the client: listener state per filter, draft and state for the owner only, remembering at the same time."""

    def test_listener_state_separate_per_filter(self):
        self.world.new("cellar", "bert", "from the cellar")
        c = self.client("anna")
        c._save(sc.listener_file("lounge"), {"since": 0, "claim_since": 0})
        c._save(sc.listener_file(None), {"since": 0, "claim_since": 0})
        self.world.new("lounge", "bert", "from the lounge")
        out1 = io.StringIO()
        sc.listen(c, False, "lounge", True, wait_s=0.3, out=out1)
        out2 = io.StringIO()
        sc.listen(c, False, None, True, wait_s=0.3, out=out2)
        self.assertIn("from the cellar", out2.getvalue())
        self.assertNotEqual(sc.listener_file("lounge"), sc.listener_file(None))
        self.assertEqual(sc.listener_file("b,a"), sc.listener_file("a, b"))

    def test_draft_and_state_for_the_owner_only(self):
        state = Path(self.folder.name) / "state"
        state.mkdir(mode=0o755)
        old = os.umask(0o022)
        try:
            self.world.new("lounge", "bert", "hello")
            self.run_as("anna", "read", "lounge")
            self.run_as("anna", "say", "lounge", "--position", "99", "stays here")
        finally:
            os.umask(old)
        files = [f for f in state.rglob("*") if f.is_file()]
        self.assertTrue([f for f in files if f.name.startswith("draft_")])
        for f in files:
            self.assertEqual(f.stat().st_mode & 0o077, 0, f.name)

    def test_remembering_at_the_same_time_loses_no_room(self):
        c = self.client("anna")
        rooms = [f"room{i}" for i in range(40)]
        threads = [threading.Thread(target=c.remember_shown, args=(r, 5)) for r in rooms]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertEqual([r for r in rooms if c.shown(r) != 5], [])


class Boards(Base):
    """Boards, cards and scratchpad: what the caller gets to see and which refusal has which exit code."""

    def setUp(self):
        super().setUp()
        self.b = self.world.board_new("lounge", "Enter sends twice")

    def test_create_a_board_and_list_it(self):
        code, out, _ = self.run_as("anna", "board", "new", "lounge", "Second problem")
        self.assertEqual((code, out.strip()), (0, "B2 created in lounge"))
        self.world.card_new(self.b, "reproduce")
        code, out, _ = self.run_as("anna", "board", "list", "lounge")
        self.assertIn("B1 “Enter sends twice” · open 1, doing 0, done 0", out)
        self.assertIn("B2 “Second problem”", out)

    def test_number_with_and_without_letter_and_the_wrong_kind_is_rejected(self):
        card = self.world.card_new(self.b, "reproduce")
        for given in ("B1", "b1", "1"):
            self.assertEqual(self.run_as("anna", "board", "show", given)[0], 0)
        code, _, err = self.run_as("anna", "board", "show", f"C{card}")       # a card is not a board
        self.assertEqual(code, 2)
        self.assertEqual(err, f"“C{card}” is not a number like B3.\n")
        self.assertEqual(self.run_as("anna", "card", "take", "B1")[0], 2)
        self.assertEqual(self.run_as("anna", "card", "take", "C²")[0], 2)

    def test_take_a_card_and_what_is_on_me(self):
        card = self.world.card_new(self.b, "reproduce")
        self.world.card_new(self.b, "not mine", owner="bert")
        code, out, _ = self.run_as("anna", "card", "take", f"C{card}")
        self.assertEqual((code, out.strip()), (0, "C1 is now on me"))
        self.run_as("anna", "card", "state", "C1", "doing")
        code, out, _ = self.run_as("anna", "cards")
        self.assertEqual(out.strip(), "C1 [doing] anna · B1 lounge “Enter sends twice”: reproduce")
        self.run_as("anna", "card", "state", "C1", "done")
        self.assertEqual(self.run_as("anna", "cards")[1], "(no card in open or doing is on me)\n")

    def test_second_one_takes_the_same_card_and_is_rejected_with_the_name(self):
        card = self.world.card_new(self.b, "reproduce")
        self.assertEqual(self.run_as("anna", "card", "take", f"C{card}")[0], 0)
        code, out, _ = self.run_as("bert", "card", "take", f"C{card}")
        self.assertEqual(code, 7)
        self.assertIn("is already with anna", out)
        self.assertEqual(self.world.cards[card]["owner"], "anna")              # not silently overwritten
        code, out, _ = self.run_as("bert", "card", "give", f"C{card}", "bert")   # reassigning only on purpose
        self.assertEqual((code, self.world.cards[card]["owner"]), (0, "bert"))
        self.assertTrue([b for p, _, b in self.world.calls if p == "/api/card"][-1]["reassign"])
        self.assertNotIn("reassign", [b for p, _, b in self.world.calls if p == "/api/card"][0])

    def test_releasing_a_card_sends_null(self):
        card = self.world.card_new(self.b, "reproduce", owner="anna")
        self.assertEqual(self.run_as("anna", "card", "release", f"C{card}")[0], 0)
        self.assertIsNone(self.world.cards[card]["owner"])

    def test_archived_board_takes_nothing_and_names_unfinished_cards(self):
        card = self.world.card_new(self.b, "reproduce", owner="bert")
        code, out, _ = self.run_as("anna", "board", "archive", "B1")
        self.assertEqual(code, 0)
        self.assertIn("B1 archived", out)
        self.assertIn("not done yet: C1 [open] bert: reproduce", out)
        code, out, _ = self.run_as("anna", "card", "state", f"C{card}", "done")
        self.assertEqual(code, 8)
        self.assertIn("NOT changed: the board of C1 is archived.", out)
        self.assertEqual(self.run_as("anna", "card", "new", "B1", "one more")[0], 8)
        self.assertEqual(self.run_as("anna", "board", "show", "B1")[0], 0)       # reading still works
        self.assertIn("B1 “Enter sends twice”", self.run_as("anna", "board", "list", "lounge", "--archive")[1])
        self.assertEqual(self.run_as("anna", "board", "reopen", "B1")[0], 0)
        self.assertEqual(self.run_as("anna", "card", "state", f"C{card}", "done")[0], 0)

    def test_showing_the_scratchpad_ends_with_the_version_and_saving_needs_it(self):
        code, out, _ = self.run_as("anna", "scratchpad", "show", "B1")
        self.assertEqual(out.strip().splitlines()[-1], "Version B1 0")
        code, out, _ = self.run_as("anna", "scratchpad", "write", "B1", "--version", "0", "first line")
        self.assertEqual((code, out.strip()), (0, "saved, version B1 1"))
        code, out, _ = self.run_as("bert", "scratchpad", "show", "B1")
        self.assertEqual(out.splitlines()[0], "first line")
        self.assertRegex(out.strip().splitlines()[-1], r"^Version B1 1 \(anna, .*\)$")

    def test_two_write_with_the_same_version_the_second_loses_nothing(self):
        self.run_as("anna", "scratchpad", "write", "B1", "--version", "0", "anna's text")
        code, out, _ = self.run_as("bert", "scratchpad", "write", "B1", "--version", "0", "bert's text")
        self.assertEqual(code, 6)
        self.assertIn("by now it is version 1 by anna", out)
        self.assertEqual(self.world.boards[1]["scratchpad"]["text"], "anna's text")
        code, out, _ = self.run_as("bert", "scratchpad", "write", "B1", "--version", "1", "--draft")
        self.assertEqual(code, 0)
        self.assertEqual(self.world.boards[1]["scratchpad"]["text"], "bert's text")
        self.assertEqual(self.run_as("bert", "scratchpad", "write", "B1", "--version", "2", "--draft")[0], 2)   # the draft is gone

    def test_scratchpad_draft_for_the_owner_only(self):
        self.run_as("anna", "scratchpad", "write", "B1", "--version", "0", "anna's text")
        self.run_as("bert", "scratchpad", "write", "B1", "--version", "0", "bert's text")
        drafts = list((Path(self.folder.name) / "state").rglob("scratchpad_draft_B1.txt"))
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0].stat().st_mode & 0o077, 0)

    def test_scratchpad_from_standard_input(self):
        old = sys.stdin
        sys.stdin = io.StringIO("Line one\nLine two\n")
        try:
            code, _, _ = self.run_as("anna", "scratchpad", "write", "B1", "--version", "0", "-")
        finally:
            sys.stdin = old
        self.assertEqual((code, self.world.boards[1]["scratchpad"]["text"]), (0, "Line one\nLine two\n"))

    def test_empty_input_does_not_empty_the_scratchpad_silently(self):
        self.run_as("anna", "scratchpad", "write", "B1", "--version", "0", "is there")
        old = sys.stdin
        sys.stdin = io.StringIO("")              # this is how an agent often runs commands
        try:
            without = self.run_as("anna", "scratchpad", "write", "B1", "--version", "1")
            dash = self.run_as("anna", "scratchpad", "write", "B1", "--version", "1", "-")
            blank = self.run_as("anna", "scratchpad", "write", "B1", "--version", "1", "  ")
        finally:
            sys.stdin = old
        self.assertEqual([without[0], dash[0], blank[0]], [2, 2, 2])
        self.assertIn("--empty", dash[2])
        self.assertEqual(self.world.boards[1]["scratchpad"], dict(self.world.boards[1]["scratchpad"], text="is there", version=1))
        self.assertEqual(self.run_as("anna", "scratchpad", "write", "B1", "--version", "1", "", "--empty")[0], 0)
        self.assertEqual(self.world.boards[1]["scratchpad"]["text"], "")

    def test_export_comes_unchanged(self):
        self.assertEqual(self.run_as("anna", "board", "export", "B1"), (0, "# Enter sends twice\n", ""))
        self.assertEqual([q for p, q, _ in self.world.calls if p == "/api/board/export"][-1], {"id": "1", "format": "md"})


class BoardListener(Base):
    def listen(self, who, everything=False, **more):
        out = io.StringIO()
        code = sc.listen(self.client(who), everything, None, once=True, out=out, **dict({"wait_s": 0.3}, **more))
        return code, out.getvalue().splitlines()

    def start(self, who):
        """First start: the listener remembers the present end, also that of the board events."""
        thread = threading.Thread(target=sc.listen, args=(self.client(who), True, None, True),
                                  kwargs={"wait_s": 0.3, "out": io.StringIO()}, daemon=True)
        thread.start()
        time.sleep(0.3)
        self.world.new("lounge", "bert", "run-up")     # ends the first run; after it the state is in the file
        thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_assigned_card_wakes_someone_elses_card_and_scratchpad_do_not(self):
        b = self.world.board_new("lounge", "Problem")
        self.start("anna")
        self.world.card_new(b, "not anna's")                    # does not concern anna
        self.world.boards[b]["scratchpad"]["version"] = 1
        self.world.board_event("scratchpad", b, "bert", version=1)     # an agent's scratchpad wakes nobody
        self.world.card_new(b, "for anna", owner="anna")
        code, lines = self.listen("anna")
        self.assertEqual(lines, ["B1 C2 lounge bert: new card for anna: for anna"])

    def test_all_shows_every_board_event_in_one_line(self):
        self.start("anna")
        b = self.world.board_new("lounge", "Problem")
        card = self.world.card_new(b, "Text\nwith a break", owner="anna")
        self.world.board_event("card_owner", b, "bert", card=card, old="anna", new="bert")
        self.world.board_event("card_owner", b, "bert", card=card, old="bert", new=None)
        self.world.board_event("card_state", b, "bert", card=card, old="open", new="doing", owner=None)
        self.world.board_event("card_text", b, "bert", card=card, old="old", new="new", owner=None)
        self.world.board_event("board_title", b, "bert", old="Problem", new="New")
        self.world.board_event("scratchpad", b, "bert", version=3)
        self.world.board_event("board_archive", b, "bert", doing=["anna"])
        self.world.board_event("board_reopen", b, "bert")
        code, lines = self.listen("anna", everything=True)
        self.assertEqual(lines, [
            "B1 lounge bert: new board “Problem”",
            "B1 C1 lounge bert: new card for anna: Text with a break",
            "B1 C1 lounge bert: card goes to bert (was anna)",
            "B1 C1 lounge bert: card is free (was bert)",
            "B1 C1 lounge bert: card is now doing (was open)",
            "B1 C1 lounge bert: card text changed: new",
            "B1 lounge bert: board is now called “New” (was “Problem”)",
            "B1 lounge bert: scratchpad saved, version 3",
            "B1 lounge bert: board archived; still had a card in doing: anna",
            "B1 lounge bert: board reopened"])

    def test_a_human_changes_something_that_wakes(self):
        b = self.world.board_new("lounge", "Problem")
        self.start("anna")
        self.world.board_event("scratchpad", b, "mia", version=2)
        self.assertEqual(self.listen("anna")[1], ["B1 lounge mia: scratchpad saved, version 2"])

    def test_board_state_survives_restart_nothing_twice(self):
        b = self.world.board_new("lounge", "Problem")
        self.start("anna")
        self.world.card_new(b, "one", owner="anna")
        self.assertEqual(len(self.listen("anna")[1]), 1)
        self.world.card_new(b, "two", owner="anna")
        self.assertEqual(self.listen("anna")[1], ["B1 C2 lounge bert: new card for anna: two"])

    def test_first_start_repeats_no_old_board_events(self):
        b = self.world.board_new("lounge", "Problem")
        self.world.card_new(b, "old", owner="anna")
        self.start("anna")
        self.world.new("lounge", "bert", "just a message")
        self.assertEqual(self.listen("anna")[1], ["[2] lounge bert: just a message"])

    def test_old_server_without_boards_does_not_disturb_the_listener_and_the_upgrade_loses_nothing(self):
        self.world.knows_boards = False
        self.start("anna")
        self.world.new("lounge", "bert", "before the upgrade")
        self.assertEqual(self.listen("anna")[1], ["[2] lounge bert: before the upgrade"])
        self.assertNotIn("board_since", json.loads(next((Path(self.folder.name) / "c" / "anna").glob("listener*.json")).read_text()))
        self.world.knows_boards = True                      # the server is upgraded, the listener keeps running
        b = self.world.board_new("lounge", "Problem")       # before the listener's next turn: counts as old
        finished = threading.Event()
        result = {}

        def in_background():
            result["lines"] = self.listen("anna", wait_s=3)[1]
            finished.set()
        threading.Thread(target=in_background, daemon=True).start()
        time.sleep(0.6)                                    # the listener is already waiting with board=1
        self.world.card_new(b, "after the upgrade", owner="anna")
        self.assertTrue(finished.wait(5))
        self.assertEqual(result["lines"], ["B1 C1 lounge bert: new card for anna: after the upgrade"])

    def test_unknown_kind_of_event_is_not_reported_as_a_release(self):
        self.start("anna")
        b = self.world.board_new("lounge", "Problem")
        self.world.board_event("something_new", b, "bert", concerns=["anna"])
        self.world.events.append({"event": "something_else", "id": len(self.world.events) + 1, "message": 17,
                                  "author": "bert", "until": None})
        self.world.new("lounge", "bert", "the end")
        self.assertEqual(self.listen("anna")[1], ["[2] lounge bert: the end"])


class Time(unittest.TestCase):
    def setUp(self):
        sc.LANGUAGE = "en"

    def test_the_date_is_there_when_it_is_not_today(self):
        old = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Berlin"
        time.tzset()
        try:
            now = sc.datetime.datetime(2026, 1, 2, 12, 0, tzinfo=sc.datetime.timezone.utc)
            self.assertEqual(sc.local_time("2026-01-02T03:04:05Z", now), "04:04")
            self.assertEqual(sc.local_time("2026-01-01T03:04:05Z", now), "2026-01-01 04:04")
            self.assertEqual(sc.local_time("2026-01-01T23:30:00Z", now), "00:30")
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()

    def test_local_time_converts_from_utc(self):
        old = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Berlin"
        time.tzset()
        try:
            utc = sc.datetime.timezone.utc
            self.assertEqual(sc.local_time("2026-01-02T03:04:05Z", sc.datetime.datetime(2026, 1, 2, 12, tzinfo=utc)), "04:04")
            self.assertEqual(sc.local_time("2026-07-02T03:04:05Z", sc.datetime.datetime(2026, 7, 2, 12, tzinfo=utc)), "05:04")
            self.assertEqual(sc.local_time("nonsense"), "")
            self.assertEqual(sc.local_time(None), "")
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()


class Frame(Base):
    def test_key_file_readable_by_others_is_refused(self):
        self.keyfiles["anna"].chmod(0o644)
        code, out, err = self.run_as("anna", "rooms")
        self.assertEqual(code, 2)
        self.assertIn("chmod 600", err)
        self.assertFalse(self.world.calls)

    def test_key_is_in_no_output_and_no_state_file(self):
        self.world.new("lounge", "bert", "hello")
        outputs = []
        for argv in (["me"], ["rooms"], ["read"], ["say", "lounge", "--position", "1", "text"], ["positions", "lounge"],
                     ["say", "lounge", "--position", "99", "text"], ["export", "lounge"]):
            outputs.extend(self.run_as("anna", *argv)[1:])
        self.assertNotIn("secret-a", "".join(outputs))
        for f in (Path(self.folder.name) / "state").rglob("*"):
            if f.is_file():
                self.assertNotIn("secret-a", f.read_text())

    def test_wrong_key_gives_code_4(self):
        self.keyfiles["anna"].write_text("unknown\n")
        code, _, err = self.run_as("anna", "rooms")
        self.assertEqual(code, 4)
        self.assertIn("401", err)
        self.assertIn("not_logged_in", err)
        self.assertIn("No valid key.", err)

    def test_server_gone_gives_code_3(self):
        self.server.shutdown()
        self.server.server_close()
        code, _, err = self.run_as("anna", "rooms")
        self.assertEqual(code, 3)

    def test_without_key_file_code_2(self):
        out, err = io.StringIO(), io.StringIO()
        old = dict(os.environ)
        os.environ.pop("COMMPLAT_KEYFILE", None)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = sc.main(["rooms"])
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertEqual(code, 2)

    def test_export_gives_every_message_as_a_line(self):
        for i in range(3):
            self.world.new("lounge", "bert", f"m{i}")
        code, out, _ = self.run_as("anna", "export", "lounge", "--since", "1")
        self.assertEqual([json.loads(line)["id"] for line in out.splitlines()], [2, 3])

    def test_positions_shows_everyone(self):
        self.world.new("lounge", "bert", "hello")
        self.run_as("anna", "read", "lounge")
        code, out, _ = self.run_as("bert", "positions", "lounge")
        self.assertIn("anna: [1]", out)



class Language(Base):
    """The switch between English and German, the dictionary, and what an English reader gets to see."""

    def setUp(self):
        super().setUp()
        self.language = "en"

    def templates_in_the_code(self):
        """Every template the code hands to t(), read from the source."""
        import ast
        tree = ast.parse(Path(sc.__file__).read_text(encoding="utf-8"))
        found, unreadable = set(), []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "t":
                first = node.args[0] if node.args else None
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    found.add(first.value)
                else:
                    unreadable.append(node.lineno)
        return found, unreadable

    def test_every_template_has_its_german_and_no_entry_is_orphaned(self):
        found, unreadable = self.templates_in_the_code()
        self.assertEqual(unreadable, [], "t() must get its template as a literal, or this test cannot see it")
        self.assertGreater(len(found), 60)
        self.assertEqual(sorted(found - set(sc.DE)), [], "templates without a German entry")
        self.assertEqual(sorted(set(sc.DE) - found), [], "German entries no template uses")

    def test_both_sides_have_the_same_fields(self):
        import string
        def fields(template):
            return sorted(name for _, name, _, _ in string.Formatter().parse(template) if name)
        for english, german in sc.DE.items():
            if "%" in english:
                continue        # a date format, not a template with fields
            self.assertEqual(fields(english), fields(german), english)

    def test_default_is_english_and_the_environment_switches(self):
        self.world.new("lounge", "bert", "hello")
        code, out, _ = self.run_as("anna", "read", "lounge")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[-1], "Position lounge 1")
        self.language = "de"
        self.assertEqual(self.run_as("anna", "read", "lounge")[1], "(nichts Neues in lounge)\nStand lounge 1\n")
        self.language = ""        # empty counts as not set
        self.assertEqual(self.run_as("anna", "read", "lounge")[1], "(nothing new in lounge)\nPosition lounge 1\n")

    def test_switch_wins_over_environment(self):
        self.language = "de"
        self.assertEqual(self.run_as("anna", "--lang", "en", "read", "lounge")[1], "(nothing new in lounge)\nPosition lounge 0\n")
        self.language = "en"
        self.assertEqual(self.run_as("anna", "--lang", "de", "read", "lounge")[1], "(nichts Neues in lounge)\nStand lounge 0\n")

    def test_unknown_language_in_the_environment_is_rejected(self):
        self.language = "fr"
        code, out, err = self.run_as("anna", "read")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("COMMPLAT_LANG", err)
        self.assertIn("fr", err)

    def test_sending_and_being_held_up_in_english(self):
        self.run_as("anna", "read", "lounge")
        self.assertEqual(self.run_as("anna", "say", "lounge", "--position", "0", "hello")[1], "sent [1]\nPosition lounge 1\n")
        code, out, _ = self.run_as("bert", "say", "lounge", "--position", "0", "too early")
        self.assertEqual(code, 6)
        self.assertIn("NOT sent: you name position 0, shown in lounge was nothing yet.", out)
        self.assertIn("`say lounge --position ID --draft` sends it.", out)

    def test_message_shows_reply_recipients_and_claim_in_english(self):
        first = self.world.new("lounge", "bert", "question")["id"]
        self.assertEqual(self.run_as("anna", "claim", str(first))[0], 0)
        self.world.messages[0]["claimed"] = {"holder": "anna"}       # the rebuild does not carry this over itself
        self.world.new("lounge", "bert", "more", reply_to=first, to=["anna"])
        out = self.run_as("bert", "read", "lounge")[1].splitlines()
        self.assertIn("(claimed by anna)", out[0])
        self.assertIn(f"(reply to [{first}]; to anna)", out[1])
        code, out, _ = self.run_as("bert", "claim", str(first))
        self.assertEqual(code, 7)
        self.assertIn(f"[{first}] is already claimed by anna", out)

    def test_boards_in_english_with_the_states_as_they_are(self):
        self.assertEqual(self.run_as("anna", "board", "new", "lounge", "Enter sends twice")[1], "B1 created in lounge\n")
        self.assertEqual(self.run_as("anna", "card", "new", "B1", "find it")[1], "C1 created on B1\n")
        self.assertEqual(self.run_as("anna", "card", "take", "C1")[1], "C1 is now on me\n")
        self.assertEqual(self.run_as("anna", "card", "state", "C1", "doing")[1], "C1 is now doing\n")
        self.assertEqual(self.run_as("anna", "board", "list", "lounge")[1], "B1 “Enter sends twice” · open 0, doing 1, done 0\n")
        code, out, _ = self.run_as("bert", "card", "take", "C1")
        self.assertEqual(code, 7)
        self.assertIn("NOT changed: C1 is already with anna.", out)
        self.assertIn("C1 [doing] anna · B1 lounge “Enter sends twice”: find it", self.run_as("anna", "cards")[1])
        self.assertEqual(self.run_as("bert", "cards")[1], "(no card in open or doing is on me)\n")

    def test_listener_lines_in_english(self):
        sc.LANGUAGE = "en"
        self.assertEqual(sc.event_line({"event": "release", "message": 4, "author": "bert"}), "[4] released by bert")
        self.assertEqual(sc.board_line({"event": "card_state", "board": 2, "card": 5, "room": "lounge", "author": "bert",
                                        "content": {"old": "open", "new": "doing"}}),
                         "B2 C5 lounge bert: card is now doing (was open)")
        self.assertIsNone(sc.board_line({"event": "something_new", "board": 2, "content": {}}))

    def test_date_in_english(self):
        sc.LANGUAGE = "en"
        old = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Berlin"
        time.tzset()
        try:
            now = sc.datetime.datetime(2026, 1, 2, 12, 0, tzinfo=sc.datetime.timezone.utc)
            self.assertEqual(sc.local_time("2026-01-01T03:04:05Z", now), "2026-01-01 04:04")
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()

    def test_error_of_the_server_in_english_with_its_detail(self):
        self.keyfiles["anna"].write_text("wrong\n")
        code, _, err = self.run_as("anna", "read")
        self.assertEqual(code, 4)
        self.assertTrue(err.startswith("Server refuses (401, not_logged_in): "), err)


class German(Base):
    """The German output, once and word for word. Sentences change with the language; commands, switches, card
    states and the short forms B3 and C7 do not."""

    language = "de"

    def listen(self, who, state, **more):
        c = self.client(who)
        c._save(sc.listener_file(None), state)
        out = io.StringIO()
        code = sc.listen(c, more.pop("everything", False), None, more.pop("once", True), wait_s=0.3, out=out, **more)
        return code, out.getvalue().splitlines()

    def test_reading_and_the_position(self):
        self.world.new("lounge", "anna", "question")
        self.world.new("lounge", "bert", "answer", reply_to=1, to=["anna"])
        when = sc.local_time(STAMP)
        self.assertEqual(self.run_as("anna", "read", "lounge")[1],
                         f"[1] {when} anna: question\n[2] {when} bert (auf [1]; an anna): answer\nStand lounge 2\n")
        self.assertEqual(self.run_as("anna", "read", "lounge")[1], "(nichts Neues in lounge)\nStand lounge 2\n")
        self.assertEqual(self.run_as("anna", "rooms")[1], "lounge: Stand [2], gelesen bis [2]\n")
        self.world.new("cellar", "bert", "downstairs")
        self.assertEqual(self.run_as("anna", "rooms")[1].splitlines()[0], "cellar: Stand [3], gelesen bis [0]  (Neues da)")
        code, _, err = self.run_as("anna", "read", "attic")
        self.assertEqual((code, err), (2, "Kein Raum »attic« unter meinen Räumen.\n"))

    def test_sending_and_being_held_up(self):
        self.world.new("lounge", "bert", "hello")
        code, out, _ = self.run_as("anna", "say", "lounge", "--position", "1", "blind")
        self.assertEqual((code, out.splitlines()), (6, [
            "NICHT gesendet: Du nennst Stand 1, gezeigt wurde in lounge noch nichts. "
            "Erst `read lounge`, dann mit der Zahl aus dessen letzter Zeile senden.",
            "Der Text liegt als Entwurf; `say lounge --position ID --draft` sendet ihn."]))
        self.run_as("anna", "read", "lounge")
        code, out, _ = self.run_as("anna", "say", "lounge", "--position", "7", "guessed")
        self.assertEqual(out.splitlines()[0], "NICHT gesendet: Du nennst Stand 7, gezeigt wurde in lounge bis [1]. "
                         "Erst `read lounge`, dann mit der Zahl aus dessen letzter Zeile senden.")
        self.world.new("lounge", "bert", "meanwhile")
        code, out, _ = self.run_as("anna", "say", "lounge", "--position", "1", "my answer")
        self.assertEqual((code, out.splitlines()), (6, [
            "NICHT gesendet: Seit Stand 1 kam in lounge das hier (1). Erst lesen.",
            f"[2] {sc.local_time(STAMP)} bert: meanwhile",
            "Stand lounge 2",
            "Passt dein Text dann noch: `say lounge --position 2 --draft`, in der nächsten Antwort."]))
        self.assertEqual(self.run_as("anna", "say", "lounge", "--position", "2", "--draft")[1],
                         "gesendet [3]\nStand lounge 3\n")
        code, _, err = self.run_as("anna", "say", "lounge", "--position", "3", "--draft")
        self.assertEqual((code, err), (2, "Für lounge liegt kein Entwurf.\n"))
        self.assertEqual(self.run_as("anna", "say", "lounge", "--position", "3", " ")[2], "Leerer Text.\n")

    def test_claims(self):
        self.world.new("lounge", "mia", "who does this?", to=["anna", "bert"])    # to anna: the claim wakes her listener
        until = sc.local_time(CLAIM_UNTIL)
        self.assertEqual(self.run_as("bert", "claim", "1")[1], f"[1] übernommen bis {until}\n")
        code, out, _ = self.run_as("anna", "claim", "1")
        self.assertEqual((code, out), (7, f"[1] hat schon bert übernommen (bis {until}).\n"))
        self.world.messages[0]["claimed"] = {"holder": "bert"}       # the rebuild does not carry this over itself
        self.assertEqual(self.run_as("anna", "read", "lounge")[1].splitlines()[0],
                         f"[1] {sc.local_time(STAMP)} mia (an anna, bert; übernommen von bert): who does this?")
        code, out, _ = self.run_as("anna", "say", "lounge", "--position", "1", "--reply", "1", "me too")
        self.assertEqual((code, out.splitlines()), (7, [
            f"NICHT gesendet: [1] hat bert übernommen (bis {until}). Mit --force geht es durch.",
            "Der Text liegt als Entwurf; `say lounge --position 1 --draft` sendet ihn."]))
        self.assertEqual(self.listen("anna", {"since": 1, "claim_since": 0})[1], [f"[1] übernommen von bert bis {until}"])
        self.assertEqual(self.run_as("bert", "release", "1"), (0, "[1] freigegeben\n", ""))
        self.assertEqual(sc.event_line({"event": "release", "message": 4, "author": "bert"}), "[4] freigegeben von bert")

    def test_listener_outage_return_and_end(self):
        self.world.down = True
        clock = [0.0]
        rounds = [0]

        def pause(seconds):
            clock[0] += 100
            rounds[0] += 1
            if rounds[0] == 6:
                self.world.down = False
                self.world.new("lounge", "bert", "back again")

        code, lines = self.listen("anna", {"since": 0, "claim_since": 0}, pause=pause, clock=lambda: clock[0])
        self.assertEqual((code, lines), (0, [
            "LAUSCHER: Server seit fünf Minuten nicht erreichbar, ich versuche es weiter.",
            "LAUSCHER: Server wieder erreichbar.",
            "[1] lounge bert: back again"]))
        stranger = sc.Client(self.url, "wrong-key", Path(self.folder.name) / "c" / "stranger")
        stranger._save(sc.listener_file(None), {"since": 0, "claim_since": 0})
        out = io.StringIO()
        self.assertEqual(sc.listen(stranger, False, None, False, wait_s=0.3, out=out), 4)
        self.assertEqual(out.getvalue(), "LAUSCHER ENDET: Server lehnt ab (401).\n")

    def test_every_board_event_in_one_line(self):
        b = self.world.board_new("lounge", "Problem")
        card = self.world.card_new(b, "Text\nwith a break", owner="anna")
        self.world.board_event("card_owner", b, "bert", card=card, old="anna", new="bert")
        self.world.board_event("card_owner", b, "bert", card=card, old="bert", new=None)
        self.world.board_event("card_state", b, "bert", card=card, old="open", new="doing", owner=None)
        self.world.board_event("card_text", b, "bert", card=card, old="old", new="new", owner=None)
        self.world.board_event("board_title", b, "bert", old="Problem", new="New")
        self.world.board_event("scratchpad", b, "bert", version=3)
        self.world.board_event("board_archive", b, "bert", doing=["anna"])
        self.world.board_event("board_reopen", b, "bert")
        self.world.card_new(b, "nobody's")
        code, lines = self.listen("anna", {"since": 0, "claim_since": 0, "board_since": 0}, everything=True)
        self.assertEqual(lines, [
            "B1 lounge bert: neues Board »Problem«",
            "B1 C1 lounge bert: neue Karte für anna: Text with a break",
            "B1 C1 lounge bert: Karte geht an bert (vorher anna)",
            "B1 C1 lounge bert: Karte ist frei (vorher bert)",
            "B1 C1 lounge bert: Karte steht auf doing (vorher open)",
            "B1 C1 lounge bert: Kartentext geändert: new",
            "B1 lounge bert: Board heißt jetzt »New« (vorher »Problem«)",
            "B1 lounge bert: Scratchpad gespeichert, Version 3",
            "B1 lounge bert: Board archiviert; eine Karte in doing hatte noch: anna",
            "B1 lounge bert: Board wieder geöffnet",
            "B1 C2 lounge bert: neue Karte: nobody's"])

    def test_boards_and_cards(self):
        self.world.board_new("lounge", "Enter sends twice")
        self.assertEqual(self.run_as("anna", "board", "new", "lounge", "Second problem")[1], "B2 angelegt in lounge\n")
        self.assertEqual(self.run_as("anna", "board", "title", "B2", "Second")[1], "B2 heißt jetzt »Second«\n")
        self.assertEqual(self.run_as("anna", "card", "new", "B1", "reproduce")[1], "C1 angelegt auf B1\n")
        self.assertEqual(self.run_as("anna", "card", "new", "B1", "for bert", "--owner", "bert")[1],
                         "C2 angelegt auf B1 für bert\n")
        code, _, err = self.run_as("anna", "board", "show", "C1")
        self.assertEqual((code, err), (2, "»C1« ist keine Nummer der Art B3.\n"))
        self.assertEqual(self.run_as("bert", "cards")[1], "C2 [open] bert · B1 lounge »Enter sends twice«: for bert\n")
        self.assertEqual(self.run_as("anna", "cards")[1], "(keine Karte in open oder doing liegt bei mir)\n")
        self.assertEqual(self.run_as("anna", "card", "take", "C1")[1], "C1 liegt jetzt bei mir\n")
        self.assertEqual(self.run_as("anna", "card", "state", "C1", "doing")[1], "C1 steht auf doing\n")
        self.assertEqual(self.run_as("anna", "card", "text", "C1", "reproduce it")[1], "C1 hat neuen Text\n")
        self.assertEqual(self.run_as("anna", "cards")[1], "C1 [doing] anna · B1 lounge »Enter sends twice«: reproduce it\n")
        code, out, _ = self.run_as("bert", "card", "take", "C1")
        self.assertEqual((code, out), (7, "NICHT geändert: C1 liegt schon bei anna. "
                                          "Umhängen nur ausdrücklich: `card give C… NAME`.\n"))
        self.assertEqual(self.run_as("bert", "card", "give", "C1", "bert")[1], "C1 liegt jetzt bei bert\n")
        self.assertEqual(self.run_as("bert", "card", "release", "C1")[1], "C1 ist frei\n")
        self.assertEqual(self.run_as("anna", "board", "list", "lounge")[1],
                         "B1 »Enter sends twice« · open 1, doing 1, done 0\nB2 »Second« · open 0, doing 0, done 0\n")
        self.assertEqual(self.run_as("anna", "board", "show", "B1")[1],
                         "B1 lounge »Enter sends twice«\nC1 [doing] niemand: reproduce it\nC2 [open] bert: for bert\n"
                         "Scratchpad Version 0, 0 Zeichen; `scratchpad show B1` zeigt es\n")
        self.assertEqual(self.run_as("anna", "board", "show", "B2")[1].splitlines()[:2], ["B2 lounge »Second«", "(keine Karten)"])
        self.assertEqual(self.run_as("anna", "board", "list", "lounge", "--archive")[1], "(kein archiviertes Board in lounge)\n")
        self.assertEqual(self.run_as("anna", "board", "list", "attic")[1], "(kein offenes Board in attic)\n")
        self.assertEqual(self.run_as("anna", "board", "archive", "B1")[1],
                         "B1 archiviert\n  noch nicht fertig: C1 [doing] niemand: reproduce it\n"
                         "  noch nicht fertig: C2 [open] bert: for bert\n")
        code, out, _ = self.run_as("anna", "card", "state", "C1", "done")
        self.assertEqual((code, out), (8, "NICHT geändert: Das Board von C1 ist archiviert. Erst `board reopen B…`.\n"))
        self.assertEqual(self.run_as("anna", "board", "list", "lounge", "--archive")[1],
                         "B1 »Enter sends twice« · open 1, doing 1, done 0 · archiviert\n")
        self.world.cards[2]["state"] = "doing"
        self.assertEqual(self.run_as("bert", "cards")[1],
                         "C2 [doing] bert · B1 lounge »Enter sends twice« (Board archiviert): for bert\n")
        self.assertEqual(self.run_as("anna", "board", "reopen", "B1")[1].splitlines()[0], "B1 wieder offen")

    def test_scratchpad(self):
        self.world.board_new("lounge", "Problem")
        self.assertEqual(self.run_as("anna", "scratchpad", "show", "B1")[1], "(Scratchpad ist leer)\nVersion B1 0\n")
        self.assertEqual(self.run_as("anna", "scratchpad", "write", "B1", "--version", "0", "anna's text")[1],
                         "gespeichert, Version B1 1\n")
        code, out, _ = self.run_as("bert", "scratchpad", "write", "B1", "--version", "0", "bert's text")
        draft = next((Path(self.folder.name) / "state").rglob("scratchpad_draft_B1.txt"))
        self.assertEqual((code, out.splitlines()), (6, [
            "NICHT gespeichert: Du nennst Version 0, inzwischen steht Version 1 von anna. "
            "Erst `scratchpad show B1`, den neuen Stand einarbeiten, dann mit der neuen Zahl.",
            f"Dein Text liegt als Entwurf in {draft}; `scratchpad write B1 --version N --draft` speichert ihn unverändert."]))
        code, _, err = self.run_as("anna", "scratchpad", "write", "B1", "--version", "1", "--draft")
        self.assertEqual((code, err), (2, "Für B1 liegt kein Entwurf.\n"))
        self.assertEqual(self.run_as("anna", "scratchpad", "write", "B1", "--version", "1")[2],
                         "Kein Text. Den Text nennen, »-« für die Eingabe, oder --draft.\n")
        self.assertEqual(self.run_as("anna", "scratchpad", "write", "B1", "--version", "1", "  ")[2],
                         "Leerer Text, nichts gespeichert. Soll das Scratchpad von B1 wirklich leer werden: --empty.\n")
        self.run_as("anna", "board", "archive", "B1")
        code, out, _ = self.run_as("anna", "scratchpad", "write", "B1", "--version", "1", "too late")
        self.assertEqual((code, out), (8, "NICHT gespeichert: B1 ist archiviert. Erst `board reopen B1`. "
                                          "Dein Text liegt als Entwurf.\n"))

    def test_date_keys_and_errors(self):
        old = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Berlin"
        time.tzset()
        try:
            now = sc.datetime.datetime(2026, 1, 2, 12, 0, tzinfo=sc.datetime.timezone.utc)
            self.assertEqual(sc.local_time("2026-01-01T03:04:05Z", now), "01.01. 04:04")
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()
        keyfile = self.keyfiles["anna"]
        keyfile.chmod(0o644)
        self.assertEqual(self.run_as("anna", "rooms")[2],
                         f"Schlüsseldatei {keyfile} ist für andere lesbar. Erst: chmod 600 {keyfile}\n")
        keyfile.chmod(0o600)
        keyfile.write_text("wrong\n")
        self.assertEqual(self.run_as("anna", "rooms")[2], "Server lehnt ab (401, not_logged_in): No valid key.\n")
        keyfile.write_text("\n")
        self.assertEqual(self.run_as("anna", "rooms")[2], f"Schlüsseldatei {keyfile} ist leer.\n")
        keyfile.unlink()
        self.assertEqual(self.run_as("anna", "rooms")[2], f"Schlüsseldatei nicht gefunden: {keyfile}\n")


if __name__ == "__main__":
    unittest.main()
