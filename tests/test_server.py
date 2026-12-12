"""Tests for commplat_server.py. Standard library only:  python3 -m unittest discover -s tests

Every test starts its own server on 127.0.0.1 with a free port and its own database in a temporary folder.
The clock is a stand-in, so expiry times can be tested without waiting.
"""
import http.client
import json
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import commplat_server  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


class Base(unittest.TestCase):
    """A server with an administrator (human) and two agents in one room."""
    serve_options = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.platform = commplat_server.Platform(Path(self.tmp.name) / "commplat.db", clock=self.clock, rounds=1000)
        self.server = commplat_server.build_server(self.platform, "127.0.0.1", 0, **self.serve_options)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.platform.create_admin("human", "a-long-password")
        self.session = self.login("human", "a-long-password")
        self.admin_call("room", {"name": "lounge"})
        self.a = self.admin_call("member", {"name": "anna", "kind": "agent"})[1]["key"]
        self.b = self.admin_call("member", {"name": "bert", "kind": "agent"})[1]["key"]
        for name in ("anna", "bert", "human"):
            self.admin_call("add", {"room": "lounge", "name": name})

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.platform.close()
        self.tmp.cleanup()

    # — Helpers —
    def call(self, method, path, data=None, key=None, session=None, csrf=True, header=None):
        verb = http.client.HTTPConnection("127.0.0.1", self.port, timeout=70)
        extra_headers = dict(header or {})
        body = None
        if data is not None:
            body = data if isinstance(data, bytes) else json.dumps(data).encode()
            extra_headers.setdefault("Content-Type", "application/json")
        if key:
            extra_headers["Authorization"] = "Bearer " + key
        if session:
            extra_headers["Cookie"] = "commplat_session=" + session["cookie"]
            if csrf and method == "POST":
                extra_headers["X-CommPlat-Csrf"] = session["csrf"]
        verb.request(method, path, body=body, headers=extra_headers)
        response = verb.getresponse()
        raw = response.read()
        verb.close()
        kind = response.getheader("Content-Type", "")
        content = json.loads(raw) if kind.startswith("application/json") and raw else raw
        return response.status, content, response

    def login(self, name, password):
        status, content, response = self.call("POST", "/api/login", {"name": name, "password": password})
        self.assertEqual(status, 200, content)
        cookie = response.getheader("Set-Cookie")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        value = cookie.split(";")[0].split("=", 1)[1]
        return {"cookie": value, "csrf": content["csrf"]}

    def admin_call(self, what, data):
        status, content, _ = self.call("POST", "/api/admin/" + what, data, session=self.session)
        self.assertEqual(status, 200, content)
        return status, content

    def send(self, key, text, read_up_to, **extra):
        return self.call("POST", "/api/send", {"room": "lounge", "text": text, "read_up_to": read_up_to, **extra},
                         key=key)[:2]


class TestLogin(Base):
    CALLS = [("GET", "/api/me", None), ("GET", "/api/rooms", None), ("GET", "/api/history?room=lounge&since=0", None),
               ("GET", "/api/export?room=lounge&since=0", None), ("GET", "/api/read_positions?room=lounge", None),
               ("GET", "/api/wait?since=0&max_s=0", None),
               ("POST", "/api/send", {"room": "lounge", "text": "x", "read_up_to": 0}),
               ("POST", "/api/read", {"room": "lounge", "read_up_to": 0}), ("POST", "/api/claim", {"message": 1}),
               ("POST", "/api/release", {"message": 1})]

    def test_without_and_with_wrong_key_401(self):
        for method, path, data in self.CALLS:
            with self.subTest(path=path):
                self.assertEqual(self.call(method, path, data)[0], 401)
                self.assertEqual(self.call(method, path, data, key="wrong")[0], 401)

    def test_not_a_member_403(self):
        c = self.admin_call("member", {"name": "carl", "kind": "agent"})[1]["key"]
        for method, path, data in self.CALLS[2:5] + self.CALLS[6:8]:
            with self.subTest(path=path):
                self.assertEqual(self.call(method, path, data, key=c)[0], 403)

    def test_wrong_password_and_lock_after_five(self):
        for _ in range(5):
            self.assertEqual(self.call("POST", "/api/login", {"name": "human", "password": "wrong"})[0], 401)
        self.assertEqual(self.call("POST", "/api/login", {"name": "human", "password": "a-long-password"})[0], 429)
        self.clock.t += 601
        self.assertEqual(self.call("POST", "/api/login", {"name": "human", "password": "a-long-password"})[0], 200)

    def test_session_without_csrf_token_403(self):
        status, _, _ = self.call("POST", "/api/send", {"room": "lounge", "text": "x", "read_up_to": 0},
                                 session=self.session, csrf=False)
        self.assertEqual(status, 403)
        status, content, _ = self.call("POST", "/api/send", {"room": "lounge", "text": "x", "read_up_to": 0},
                                      session=self.session)
        self.assertEqual(status, 200, content)

    def test_logout_invalidates_session(self):
        self.assertEqual(self.call("POST", "/api/logout", {}, session=self.session)[0], 200)
        self.assertEqual(self.call("GET", "/api/me", session=self.session)[0], 401)

    def test_admin_never_with_agent_key(self):
        self.platform.set_role("anna", admin=True)
        status, _, _ = self.call("POST", "/api/admin/room", {"name": "x"}, key=self.a)
        self.assertEqual(status, 403)

    def test_admin_only_for_admins(self):
        self.platform.create_human("guest", "another-password")
        guest = self.login("guest", "another-password")
        status, _, _ = self.call("POST", "/api/admin/room", {"name": "x"}, session=guest)
        self.assertEqual(status, 403)

    def test_me_names_name_kind_rooms(self):
        status, content, _ = self.call("GET", "/api/me", key=self.a)
        self.assertEqual((status, content["name"], content["kind"], content["rooms"]), (200, "anna", "agent", ["lounge"]))
        self.assertNotIn("csrf", content)


class TestRooms(Base):
    def test_outsider_reads_no_room(self):
        self.admin_call("room", {"name": "second"})
        self.admin_call("add", {"room": "second", "name": "anna"})
        self.call("POST", "/api/send", {"room": "second", "text": "only for anna", "read_up_to": 0}, key=self.a)
        self.assertEqual(self.call("GET", "/api/history?room=second&since=0", key=self.b)[0], 403)
        status, content, _ = self.call("GET", "/api/wait?since=0&max_s=0", key=self.b)
        self.assertEqual(status, 200)
        self.assertEqual([n["text"] for n in content["messages"]], [])

    def test_removed_member_reads_nothing_at_all(self):
        self.send(self.a, "old", 0)
        self.admin_call("remove", {"room": "lounge", "name": "bert"})
        self.assertEqual(self.call("GET", "/api/history?room=lounge&since=0", key=self.b)[0], 403)
        self.assertEqual(self.call("GET", "/api/export?room=lounge&since=0", key=self.b)[0], 403)
        self.assertEqual(self.send(self.b, "still there?", 99)[0], 403)

    def test_ids_count_across_the_whole_server(self):
        self.admin_call("room", {"name": "second"})
        self.admin_call("add", {"room": "second", "name": "anna"})
        n1 = self.send(self.a, "one", 0)[1]["id"]
        n2 = self.call("POST", "/api/send", {"room": "second", "text": "two", "read_up_to": 0}, key=self.a)[1]["id"]
        n3 = self.send(self.a, "three", n1)[1]["id"]
        self.assertEqual((n1, n2, n3), (1, 2, 3))


class TestSend(Base):
    def test_author_and_via_come_from_the_server(self):
        status, content = self.send(self.a, "I am bert", 0, author="bert")
        self.assertEqual(status, 200, content)
        n = self.call("GET", "/api/history?room=lounge&since=0", key=self.b)[1]["messages"][0]
        self.assertEqual((n["author"], n["kind"], n["via"]), ("anna", "agent", "key"))
        self.call("POST", "/api/send", {"room": "lounge", "text": "hello", "read_up_to": 1}, session=self.session)
        n = self.call("GET", "/api/history?room=lounge&since=1", key=self.b)[1]["messages"][0]
        self.assertEqual((n["author"], n["kind"], n["via"]), ("human", "human", "session"))

    def test_refused_by_read_position(self):
        self.assertEqual(self.send(self.a, "first", 0)[0], 200)
        status, content = self.send(self.b, "does not know the first", 0)
        self.assertEqual((status, content["error"]), (409, "unread"))
        self.assertEqual([n["text"] for n in content["messages"]], ["first"])
        history = self.call("GET", "/api/history?room=lounge&since=0", key=self.a)[1]["messages"]
        self.assertEqual(len(history), 1)
        self.assertEqual(self.send(self.b, "knows it now", 1)[0], 200)   # without a waiting period

    def test_own_messages_do_not_hold_up(self):
        self.assertEqual(self.send(self.a, "one", 0)[0], 200)
        self.assertEqual(self.send(self.a, "two", 0)[0], 200)

    def test_sending_advances_own_read_position(self):
        message_id = self.send(self.a, "one", 0)[1]["id"]
        last = self.call("GET", "/api/read_positions?room=lounge", key=self.b)[1]["read_positions"]
        self.assertEqual(last["anna"], message_id)

    def test_too_long_413_and_empty_400(self):
        self.assertEqual(self.send(self.a, "x" * 20001, 0)[0], 413)
        self.assertEqual(self.send(self.a, "   ", 0)[0], 400)

    def test_reply_to_and_to(self):
        message_id = self.send(self.a, "question", 0)[1]["id"]
        status, content = self.send(self.b, "answer", message_id, reply_to=message_id, to=["anna"])
        self.assertEqual(status, 200, content)
        n = self.call("GET", f"/api/history?room=lounge&since={message_id}", key=self.a)[1]["messages"][0]
        self.assertEqual((n["reply_to"], n["to"]), (message_id, ["anna"]))
        self.assertEqual(self.send(self.b, "to nothing", 2, reply_to=999)[0], 400)
        self.assertEqual(self.send(self.b, "to nobody", 2, to=["nobody"])[0], 400)


class TestClaim(Base):
    def setUp(self):
        super().setUp()
        self.message_id = self.call("POST", "/api/send", {"room": "lounge", "text": "who does this?", "read_up_to": 0},
                            session=self.session)[1]["id"]

    def test_second_gets_409(self):
        self.assertEqual(self.call("POST", "/api/claim", {"message": self.message_id}, key=self.a)[0], 200)
        status, content, _ = self.call("POST", "/api/claim", {"message": self.message_id}, key=self.b)
        self.assertEqual((status, content["error"], content["holder"]), (409, "claimed", "anna"))
        self.assertIn("until", content)

    def test_expires_after_the_time(self):
        self.call("POST", "/api/claim", {"message": self.message_id, "minutes": 5}, key=self.a)
        self.clock.t += 5 * 60 + 1
        self.assertEqual(self.call("POST", "/api/claim", {"message": self.message_id}, key=self.b)[0], 200)

    def test_at_most_120_minutes(self):
        status, content, _ = self.call("POST", "/api/claim", {"message": self.message_id, "minutes": 999}, key=self.a)
        self.assertEqual(status, 200)
        self.assertEqual(content["until_s"], self.clock.t + 120 * 60)

    def test_reply_of_the_holder_releases_it(self):
        self.call("POST", "/api/claim", {"message": self.message_id}, key=self.a)
        self.assertEqual(self.send(self.a, "I will do it", self.message_id, reply_to=self.message_id)[0], 200)
        self.assertEqual(self.call("POST", "/api/claim", {"message": self.message_id}, key=self.b)[0], 200)

    def test_reply_of_someone_else_409_unless_force(self):
        self.call("POST", "/api/claim", {"message": self.message_id}, key=self.a)
        status, content = self.send(self.b, "me too", self.message_id, reply_to=self.message_id)
        self.assertEqual((status, content["error"], content["holder"]), (409, "claimed", "anna"))
        self.assertEqual(self.send(self.b, "me too", self.message_id, reply_to=self.message_id, force=True)[0], 200)

    def test_release_only_by_the_holder(self):
        self.call("POST", "/api/claim", {"message": self.message_id}, key=self.a)
        status, content, _ = self.call("POST", "/api/release", {"message": self.message_id}, key=self.b)
        self.assertEqual((status, content["error"]), (409, "not_held"))
        self.assertEqual(self.call("POST", "/api/release", {"message": self.message_id}, key=self.a)[0], 200)
        self.assertEqual(self.call("POST", "/api/claim", {"message": self.message_id}, key=self.b)[0], 200)

    def test_message_shows_claim(self):
        self.call("POST", "/api/claim", {"message": self.message_id}, key=self.a)
        n = self.call("GET", "/api/history?room=lounge&since=0", key=self.b)[1]["messages"][0]
        self.assertEqual(n["claimed"]["holder"], "anna")
        self.clock.t += 16 * 60
        n = self.call("GET", "/api/history?room=lounge&since=0", key=self.b)[1]["messages"][0]
        self.assertIsNone(n["claimed"])


class TestWait(Base):
    def test_returns_at_once_on_a_new_message(self):
        result = {}

        def wait():
            t0 = time.monotonic()
            result["answer"] = self.call("GET", "/api/wait?since=0&max_s=30", key=self.b)[1]
            result["duration"] = time.monotonic() - t0

        f = threading.Thread(target=wait)
        f.start()
        time.sleep(0.3)
        self.send(self.a, "here", 0)
        f.join(10)
        self.assertLess(result["duration"], 5)
        self.assertEqual([n["text"] for n in result["answer"]["messages"]], ["here"])

    def test_empty_after_max_s(self):
        t0 = time.monotonic()
        status, content, _ = self.call("GET", "/api/wait?since=0&max_s=1", key=self.b)
        self.assertEqual((status, content["messages"]), (200, []))
        self.assertLess(time.monotonic() - t0, 5)

    def test_own_messages_do_not_come_but_last_advances(self):
        message_id = self.send(self.b, "from me", 0)[1]["id"]
        content = self.call("GET", "/api/wait?since=0&max_s=0", key=self.b)[1]
        self.assertEqual((content["messages"], content["last"]), ([], message_id))

    def test_concerns_me_in_every_case(self):
        self.admin_call("room", {"name": "quiet", "mention_only": True})
        for name in ("anna", "bert", "human"):
            self.admin_call("add", {"room": "quiet", "name": name})

        def write(key, text, **extra):
            return self.call("POST", "/api/send", {"room": "quiet", "text": text, "read_up_to": 10**6, **extra},
                             key=key)[1]["id"]

        own = write(self.b, "bert asks")
        write(self.a, "general")
        write(self.a, "to bert", to=["bert"])
        write(self.a, "reply to bert", reply_to=own)
        self.call("POST", "/api/send", {"room": "quiet", "text": "from the human", "read_up_to": 10**6}, session=self.session)
        content = self.call("GET", "/api/wait?since=0&max_s=0&rooms=quiet", key=self.b)[1]
        self.assertEqual({n["text"]: n["concerns_me"] for n in content["messages"]},
                         {"general": False, "to bert": True, "reply to bert": True, "from the human": True})
        # in an ordinary room a message without “to” concerns everyone
        self.send(self.a, "for all", 0)
        content = self.call("GET", "/api/wait?since=0&max_s=0&rooms=lounge", key=self.b)[1]
        self.assertEqual([n["concerns_me"] for n in content["messages"]], [True])

    def test_reports_claim_and_release(self):
        message_id = self.send(self.a, "task", 0)[1]["id"]
        self.call("POST", "/api/claim", {"message": message_id}, key=self.a)
        self.call("POST", "/api/release", {"message": message_id}, key=self.a)
        content = self.call("GET", f"/api/wait?since={message_id}&claim_since=0&max_s=0", key=self.b)[1]
        self.assertEqual([(e["event"], e["message"], e["author"]) for e in content["events"]],
                         [("claim", message_id, "anna"), ("release", message_id, "anna")])
        self.assertEqual(content["claim_last"], content["events"][-1]["id"])

    def test_claim_concerns_only_author_and_recipients(self):
        c = self.admin_call("member", {"name": "carla", "kind": "agent"})[1]["key"]
        self.admin_call("add", {"room": "lounge", "name": "carla"})

        def write(text, **extra):
            if extra.pop("human", False):
                return self.call("POST", "/api/send", {"room": "lounge", "text": text, "read_up_to": 10**6, **extra},
                                 session=self.session)[1]["id"]
            key = extra.pop("key")
            return self.call("POST", "/api/send", {"room": "lounge", "text": text, "read_up_to": 10**6, **extra},
                             key=key)[1]["id"]

        by_bert = write("bert asks", key=self.b)
        to_bert = write("to bert", key=self.a, to=["bert"])
        for_all = write("for all", key=self.a)
        by_human = write("from the human", human=True)
        human_to_bert = write("human to bert", human=True, to=["bert"])
        for message_id in (by_bert, to_bert, for_all, by_human, human_to_bert):
            self.call("POST", "/api/claim", {"message": message_id}, key=c)
        self.call("POST", "/api/release", {"message": for_all}, key=c)
        write("on it", key=c, reply_to=by_bert)          # the reply releases it
        content = self.call("GET", f"/api/wait?since={10**6}&claim_since=0&max_s=0", key=self.b)[1]
        self.assertEqual([(e["event"], e["message"], e["concerns_me"]) for e in content["events"]],
                         [("claim", by_bert, True), ("claim", to_bert, True), ("claim", for_all, False),
                          ("claim", by_human, False), ("claim", human_to_bert, True),
                          ("release", for_all, False), ("release", by_bert, True)])
        # the human who wrote it is concerned by the claim on their message, the other agent is not
        for_human = self.call("GET", f"/api/wait?since={10**6}&claim_since=0&max_s=0", session=self.session)[1]
        self.assertEqual({e["message"]: e["concerns_me"] for e in for_human["events"] if e["event"] == "claim"},
                         {by_bert: False, to_bert: False, for_all: False, by_human: True, human_to_bert: True})


class TestReadPositionsAndExport(Base):
    def test_forward_only_and_visible_to_all(self):
        for i in range(3):
            self.send(self.a, f"n{i}", i)
        self.call("POST", "/api/read", {"room": "lounge", "read_up_to": 2}, key=self.b)
        self.call("POST", "/api/read", {"room": "lounge", "read_up_to": 1}, key=self.b)
        last = self.call("GET", "/api/read_positions?room=lounge", key=self.a)[1]["read_positions"]
        self.assertEqual(last, {"anna": 3, "bert": 2, "human": 0})

    def test_export_complete_beyond_1000(self):
        for i in range(1200):
            self.platform.send("anna", "lounge", f"n{i}", read_up_to=10**6, via="key")
        status, content, _ = self.call("GET", "/api/export?room=lounge&since=0&format=jsonl", key=self.b)
        rows = content.decode().splitlines()
        self.assertEqual((status, len(rows)), (200, 1200))
        self.assertEqual(json.loads(rows[-1])["text"], "n1199")
        self.assertEqual(len(self.call("GET", "/api/history?room=lounge&since=0&max=5000", key=self.b)[1]["messages"]), 1000)
        text = self.call("GET", "/api/export?room=lounge&since=1199&format=text", key=self.b)[1].decode()
        self.assertIn("[1200]", text)
        self.assertIn("anna: n1199", text)


class TestResponseShapes(Base):
    """The answer shapes the client is built against (docs/CLIENT_ANSWERS.md)."""

    def test_responses_on_200(self):
        message_id = self.send(self.a, "one", 0)[1]["id"]
        self.send(self.a, "two", message_id)
        self.assertEqual(self.call("POST", "/api/read", {"room": "lounge", "read_up_to": 1}, key=self.b)[1], {"read_up_to": 1})
        self.assertEqual(self.call("POST", "/api/read", {"room": "lounge", "read_up_to": 0}, key=self.b)[1], {"read_up_to": 1})
        claim = self.call("POST", "/api/claim", {"message": message_id}, key=self.b)[1]
        self.assertEqual((claim["message"], claim["holder"]), (message_id, "bert"))
        self.assertTrue(claim["until"].endswith("Z"))
        self.assertEqual(self.call("POST", "/api/release", {"message": message_id}, key=self.b)[1], {"message": message_id})
        room = self.call("GET", "/api/rooms", key=self.b)[1]["rooms"][0]
        self.assertEqual((room["name"], room["last"], room["read_up_to"]), ("lounge", 2, 1))
        self.assertEqual(self.send(self.a, "three", 2)[1]["id"], 3)

    def test_every_error_has_code_and_detail(self):
        self.platform.create_human("guest", "another-password")
        cases = [
            (401, "not_logged_in", self.call("GET", "/api/me")),
            (401, "not_logged_in", self.call("GET", "/api/me", key="wrong")),
            (403, "csrf", self.call("POST", "/api/read", {"room": "lounge", "read_up_to": 0}, session=self.session, csrf=False)),
            (403, "not_a_member", self.call("GET", "/api/history?room=nosuchroom", key=self.a)),
            (403, "forbidden", self.call("POST", "/api/admin/room", {"name": "x"}, session=self.login("guest", "another-password"))),
            (400, "invalid", self.call("POST", "/api/send", {"room": "lounge", "text": "x", "read_up_to": "much"}, key=self.a)),
            (400, "invalid", self.call("POST", "/api/send", b"not json", key=self.a)),
            (413, "too_large", self.call("POST", "/api/send", {"room": "lounge", "text": "x" * 20001, "read_up_to": 0}, key=self.a)),
            (404, "not_found", self.call("GET", "/api/nosuchpath", key=self.a)),
            (404, "not_found", self.call("POST", "/api/claim", {"message": 999}, key=self.a)),
            (409, "already_exists", self.call("POST", "/api/admin/room", {"name": "lounge"}, session=self.session)),
        ]
        for status, code, (actual, content, _) in cases:
            with self.subTest(code=code, status=status):
                self.assertEqual((actual, content["error"]), (status, code))
                self.assertTrue(content["detail"])
        for _ in range(5):
            self.call("POST", "/api/login", {"name": "guest", "password": "wrong-wrong-wrong"})
        status, content, _ = self.call("POST", "/api/login", {"name": "guest", "password": "another-password"})
        self.assertEqual((status, content["error"]), (429, "locked"))


class TestPage(Base):
    def test_page_and_theme_hooks(self):
        status, content, response = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"theme.css", content)
        self.assertIn("default-src 'self'", response.getheader("Content-Security-Policy"))
        self.assertEqual(self.call("GET", "/theme.css")[0], 404)       # no theme without --theme

    def test_theme_is_served(self):
        folder = Path(self.tmp.name) / "theme"
        folder.mkdir()
        (folder / "theme.css").write_text("body { color: #fc0; }", encoding="utf-8")
        server = commplat_server.build_server(self.platform, "127.0.0.1", 0, theme=folder)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            verb = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
            verb.request("GET", "/theme.css")
            response = verb.getresponse()
            self.assertEqual((response.status, response.read()), (200, b"body { color: #fc0; }"))
            verb.request("GET", "/theme.css/../commplat.db")
            self.assertEqual(verb.getresponse().status, 404)
        finally:
            server.shutdown()
            server.server_close()


class TestNoSecrets(Base):
    def test_db_keeps_no_keys_or_passwords_in_plain_text(self):
        self.platform.close()
        raw = (Path(self.tmp.name) / "commplat.db").read_bytes()
        for secret in (self.a, self.b, "a-long-password", self.session["cookie"]):
            self.assertNotIn(secret.encode(), raw)
        self.platform = commplat_server.Platform(Path(self.tmp.name) / "commplat.db", clock=self.clock, rounds=1000)
        self.server.platform = self.platform


class TestEdgeCases(Base):
    """Edge cases of the server: own messages while waiting, the brake per address, signing in without a stall, broken requests."""

    def test_wait_with_own_also_returns_mine(self):
        message_id = self.send(self.b, "from me", 0)[1]["id"]
        content = self.call("GET", "/api/wait?since=0&max_s=0&own=1", key=self.b)[1]
        self.assertEqual([(n["id"], n["concerns_me"]) for n in content["messages"]], [(message_id, False)])
        self.assertEqual(self.call("GET", "/api/wait?since=0&max_s=0", key=self.b)[1]["messages"], [])

    def test_brake_per_address_even_with_changing_names(self):
        for i in range(20):
            self.call("POST", "/api/login", {"name": f"ghost{i}", "password": "wrong-wrong-wrong"})
        status, content, _ = self.call("POST", "/api/login", {"name": "human", "password": "a-long-password"})
        self.assertEqual((status, content["error"]), (429, "locked"))

    def test_login_does_not_stall_the_server(self):
        self.platform.rounds = 20_000_000                # enough rounds that this sign-in takes a noticeable moment
        self.platform.create_human("slow", "a-long-password")
        thread = threading.Thread(target=self.call, args=("POST", "/api/login", {"name": "slow", "password": "a-long-password"}))
        thread.start()
        time.sleep(0.3)
        t0 = time.monotonic()
        self.assertEqual(self.call("GET", "/api/me", key=self.a)[0], 200)
        duration = time.monotonic() - t0
        thread.join(30)
        self.assertLess(duration, 0.5)

    def test_negative_length_is_refused_instead_of_hanging(self):
        import socket
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.sendall(b"POST /api/send HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + self.a.encode() +
                      b"\r\nContent-Type: application/json\r\nContent-Length: -1\r\n\r\n")
            self.assertIn(b" 400 ", s.recv(200))

    def test_post_without_json_type_415(self):
        for path, data, extra in (("/api/login", b'{"name": "human", "password": "a-long-password"}', {}),
                                 ("/api/send", b'{"room": "lounge", "text": "x", "read_up_to": 0}', {"key": self.a})):
            with self.subTest(path=path):
                status, content, _ = self.call("POST", path, data, header={"Content-Type": "application/x-www-form-urlencoded"}, **extra)
                self.assertEqual((status, content["error"]), (415, "wrong_type"))


class TestBehindProxy(unittest.TestCase):
    """With --proxy-header the brake counts per address from the proxy's header, not per 127.0.0.1."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.platform = commplat_server.Platform(Path(self.tmp.name) / "commplat.db", rounds=1000)
        self.platform.create_admin("human", "a-long-password")
        self.server = commplat_server.build_server(self.platform, "127.0.0.1", 0, proxy_header="X-Forwarded-For")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.platform.close()
        self.tmp.cleanup()

    def login(self, password, address):
        verb = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        verb.request("POST", "/api/login", body=json.dumps({"name": "human", "password": password}),
                     headers={"Content-Type": "application/json", "X-Forwarded-For": f"203.0.113.9, {address}"})
        status = verb.getresponse().status
        verb.close()
        return status

    def test_foreign_address_does_not_lock_out_the_human(self):
        for _ in range(5):
            self.assertEqual(self.login("wrong-wrong-wrong", "198.51.100.7"), 401)
        self.assertEqual(self.login("a-long-password", "198.51.100.7"), 429)
        self.assertEqual(self.login("a-long-password", "192.0.2.44"), 200)


class TestAdminOverview(Base):
    def test_overview_shows_rooms_members_and_membership(self):
        self.admin_call("room", {"name": "quiet", "mention_only": True})
        self.admin_call("add", {"room": "quiet", "name": "anna"})
        status, content, _ = self.call("GET", "/api/admin/overview", session=self.session)
        self.assertEqual(status, 200)
        self.assertEqual(content["rooms"], [{"name": "lounge", "mention_only": False, "members": ["anna", "bert", "human"]},
                                            {"name": "quiet", "mention_only": True, "members": ["anna"]}])
        self.assertEqual(content["members"], [{"name": "anna", "kind": "agent", "admin": False},
                                                {"name": "bert", "kind": "agent", "admin": False},
                                                {"name": "human", "kind": "human", "admin": True}])
        self.assertNotIn("key", json.dumps(content))

    def test_overview_only_for_the_admin(self):
        self.assertEqual(self.call("GET", "/api/admin/overview", key=self.a)[1]["error"], "forbidden")
        self.platform.create_human("guest", "another-password")
        guest = self.login("guest", "another-password")
        self.assertEqual(self.call("GET", "/api/admin/overview", session=guest)[1]["error"], "forbidden")

    def test_page_has_admin_part(self):
        script = self.call("GET", "/app.js")[1]
        for snippet in (b"/api/admin/overview", b"/api/admin/room", b"/api/admin/member",
                     b"/api/admin/add", b"/api/admin/remove", b"/api/admin/new_key"):
            self.assertIn(snippet, script)
        self.assertIn(b'id="admin"', self.call("GET", "/")[1])

    def test_admin_has_its_own_page(self):
        status, content, response = self.call("GET", "/admin")
        self.assertEqual(status, 200)
        self.assertTrue(response.getheader("Content-Type").startswith("text/html"))
        self.assertIn(b'id="admin"', content)
        self.assertIn(b'href="/"', content)                       # back to the rooms
        self.assertIn(b'href="/admin"', self.call("GET", "/")[1])   # the room page links there
        self.assertEqual(self.call("GET", "/admin/")[0], 404)

    def test_room_list_on_the_left_instead_of_a_select(self):
        page = self.call("GET", "/")[1]
        self.assertIn(b'id="roomlist"', page)
        self.assertNotIn(b'<select id="roomselect"', page)
        self.assertIn(b"/api/rooms", self.call("GET", "/app.js")[1])     # unread counts per room come from there

    def test_history_scrolls_on_its_own_send_form_stays(self):
        page = self.call("GET", "/")[1]
        self.assertIn(b'id="newbelow"', page)                      # a hint when something new is below
        style = self.call("GET", "/commplat.css")[1]
        self.assertRegex(style, rb"#history\{[^}]*overflow-y:auto")      # its own scrolling; header and send field stay put

    def test_enter_sends_on_a_computer_shift_enter_makes_a_line(self):
        """On a computer Enter sends, Shift+Enter makes a new line. With touch only the button sends, otherwise typing on a
        phone would send too early. During an input method composition (isComposing) Enter does not send."""
        script = self.call("GET", "/app.js")[1].decode()
        body = script[script.index("function enterSends("):]
        body = body[:body.index("\n}\n")]
        for snippet in ("'Enter'", "shiftKey", "isComposing", "(pointer: coarse)", "preventDefault()", "requestSubmit()"):
            self.assertIn(snippet, body)
        self.assertIn("elements.text.addEventListener('keydown', enterSends)", script)

    def test_sending_does_not_go_out_twice(self):
        """A held Enter (key repeat) and a second click before the answer send nothing a second time; an empty field, or one
        of only whitespace, sends nothing at all."""
        script = self.call("GET", "/app.js")[1].decode()
        handler = script[script.index("function enterSends("):]
        handler = handler[:handler.index("\n}\n")]
        self.assertIn("ev.repeat", handler)
        send = script[script.index("$('sendform').onsubmit"):]
        send = send[:send.index("\n};\n")]
        self.assertIn("if (sending || !field.value.trim()) return;", send)
        self.assertIn("sending = true;", send)
        self.assertIn("finally { sending = false; }", send)


def _contrast_to_white(color: str) -> float:
    """Contrast ratio per WCAG 2.x against #ffffff."""
    channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = [k / 12.92 if k <= 0.03928 else ((k + 0.055) / 1.055) ** 2.4 for k in channels]
    return 1.05 / (0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05)


class TestAuthorColor(Base):
    """Every sender has a fixed color, the same in every room."""

    def colors(self, room="lounge"):
        status, content, _ = self.call("GET", f"/api/history?room={room}&since=0", key=self.a)
        self.assertEqual(status, 200, content)
        return [(n["author"], n["color"]) for n in content["messages"]]

    def test_color_by_first_message_and_fixed(self):
        self.assertEqual(self.send(self.b, "one", 0)[0], 200)
        self.assertEqual(self.send(self.a, "two", 1)[0], 200)
        self.assertEqual(self.send(self.b, "three", 2)[0], 200)
        self.assertEqual(self.colors(), [("bert", 0), ("anna", 1), ("bert", 0)])

    def test_same_color_in_every_room_and_when_waiting(self):
        self.send(self.b, "one", 0)
        self.send(self.a, "two", 1)
        self.admin_call("room", {"name": "attic"})
        self.admin_call("add", {"room": "attic", "name": "anna"})
        status, content, _ = self.call("POST", "/api/send", {"room": "attic", "text": "over there", "read_up_to": 0},
                                      key=self.a)
        self.assertEqual(status, 200, content)
        self.assertEqual(self.colors("attic"), [("anna", 1)])
        status, w, _ = self.call("GET", "/api/wait?since=0&max_s=0", key=self.b)
        self.assertEqual([(n["author"], n["color"]) for n in w["messages"]], [("anna", 1)])

    def test_cycles_after_as_many_authors_as_colors(self):
        key = []
        for i in range(commplat_server.COLORS):
            key.append(self.admin_call("member", {"name": f"a{i}", "kind": "agent"})[1]["key"])
            self.admin_call("add", {"room": "lounge", "name": f"a{i}"})
        last = 0
        for s in [*key, self.a]:
            status, content = self.send(s, "hello", last)
            self.assertEqual(status, 200, content)
            last = content["id"]
        self.assertEqual([f for _, f in self.colors()], [*range(commplat_server.COLORS), 0])

    def test_page_colors_name_and_margin_legibly(self):
        style = self.call("GET", "/commplat.css")[1].decode()
        for i in range(commplat_server.COLORS):
            with self.subTest(color=i):
                hits = re.search(rf"--f{i}:(#[0-9a-f]{{6}})", style)
                self.assertIsNotNone(hits)
                self.assertGreaterEqual(_contrast_to_white(hits[1]), 4.5)     # the name reads well as text
        self.assertNotIn(f"--f{commplat_server.COLORS}:", style)
        self.assertRegex(style, r"#history li\{[^}]*border-left:[^}]*var\(--color")
        self.assertRegex(style, r"\.author\{[^}]*color:var\(--color")
        self.assertNotRegex(style, r"\.head\{[^}]*opacity")      # otherwise the color on the name fades
        script = self.call("GET", "/app.js")[1]
        self.assertIn(b"n.color", script)
        self.assertIn(b"dataset.author", script)                # a theme can recolor single names


class TestWhoListens(Base):
    """Next to the read positions it says who is listening right now and who has been quiet for how long."""

    def listening(self, room="lounge"):
        status, content, _ = self.call("GET", f"/api/read_positions?room={room}", session=self.session)
        self.assertEqual(status, 200, content)
        return content["listening"]

    def until_listening(self, name, room="lounge"):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            if self.listening(room)[name]["now"]:
                return
            time.sleep(0.05)
        self.fail(f"{name} is not listening in {room}")

    def listen(self, key, query="since=0&max_s=30"):
        thread = threading.Thread(target=self.call, args=("GET", "/api/wait?" + query), kwargs={"key": key})
        thread.start()
        return thread

    def test_listens_during_wait_then_quiet_for(self):
        self.assertEqual(self.listening()["anna"], {"now": False, "quiet_s": None})     # never listened since the start
        thread = self.listen(self.a)
        self.until_listening("anna")
        self.assertEqual(self.listening()["bert"], {"now": False, "quiet_s": None})
        self.send(self.b, "wake", 0)
        thread.join(10)
        self.clock.t += commplat_server.LISTEN_GRACE_S + 1
        self.assertEqual(self.listening()["anna"], {"now": False, "quiet_s": commplat_server.LISTEN_GRACE_S + 1})
        self.clock.t = 1_800_000_000.0 + 240
        self.assertEqual(self.listening()["anna"], {"now": False, "quiet_s": 240})

    def test_shortly_after_waiting_still_listening(self):
        """The page asks for the read positions exactly between two of its own /api/wait; without a grace period the viewer
        would never see themselves as “listening”. Listeners whose next call follows at once have the same gap."""
        self.listen(self.a, "since=0&max_s=0").join(10)
        self.assertEqual(self.listening()["anna"], {"now": True, "quiet_s": None})
        self.clock.t += commplat_server.LISTEN_GRACE_S
        self.assertTrue(self.listening()["anna"]["now"])
        self.clock.t += 1
        self.assertEqual(self.listening()["anna"], {"now": False, "quiet_s": commplat_server.LISTEN_GRACE_S + 1})

    def test_listening_is_per_room(self):
        self.admin_call("room", {"name": "attic"})
        for name in ("anna", "human"):
            self.admin_call("add", {"room": "attic", "name": name})
        thread = self.listen(self.a, "since=0&max_s=2&rooms=attic")
        self.until_listening("anna", "attic")
        self.assertFalse(self.listening("lounge")["anna"]["now"])
        thread.join(10)

    def test_two_listeners_of_one_member(self):
        lang = self.listen(self.a)
        self.until_listening("anna")
        short = self.listen(self.a, "since=0&max_s=1")
        short.join(10)
        self.assertTrue(self.listening()["anna"]["now"])          # the long one is still waiting
        self.send(self.b, "wake", 0)
        lang.join(10)
        self.clock.t += commplat_server.LISTEN_GRACE_S + 1
        self.assertFalse(self.listening()["anna"]["now"])

    def test_page_shows_who_listens(self):
        script = self.call("GET", "/app.js")[1].decode()
        for snippet in ("j.listening", "listening", "quiet for"):
            self.assertIn(snippet, script)

    def test_mark_read_advances_seen_only_after_success(self):
        """If /api/read fails, `seen` must not advance, otherwise the page never reports again."""
        script = self.call("GET", "/app.js")[1].decode()
        body = script[script.index("async function markRead()"):]
        body = body[:body.index("\n}\n")]
        self.assertLess(body.index("await api('/api/read'"), re.search(r"seen = (?!=)", body).start())
        self.assertIn("reported === last", body.split("\n")[1])      # while scrolling no second report as long as the first is running


if __name__ == "__main__":
    unittest.main()
