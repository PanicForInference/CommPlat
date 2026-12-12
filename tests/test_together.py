"""Client and server together: commplat_client.py against the real commplat_server.py on a free port.

Most tests run in English on both sides. The class `German` runs server and client with `--lang de` once.

  python3 -m unittest discover -s tests -p 'test_together.py' -v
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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import commplat_client as sc  # noqa: E402
import commplat_server as ss  # noqa: E402


class Base(unittest.TestCase):
    """A real server with one human, two agents and two rooms; plus the helpers. No tests of its own."""

    language = "en"       # of the server and of the client

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        root = Path(self.folder.name)
        self.platform = ss.Platform(root / "commplat.db", rounds=1000)
        self.server = ss.build_server(self.platform, port=0, language=self.language)
        # quiet test runs: no line per call, and no traceback if a listener still asks during teardown.
        self.server.RequestHandlerClass = type("QuietHandler", (ss.Handler,), {"_log": lambda handler, status: None})
        self.server.handle_error = lambda *a: None
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.platform.close)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        sc.LANGUAGE = self.language       # for the listener, which the tests call directly
        self.addCleanup(setattr, sc, "LANGUAGE", "en")
        self.platform.create_human("mia", "a rather long password")
        self.platform.create_room("lounge")
        self.platform.create_room("cellar")
        self.platform.add_member("lounge", "mia")
        self.keyfiles = {}
        for name in ("anna", "bert"):
            keyfile = root / f"key_{name}"
            keyfile.write_text(self.platform.create_agent(name) + "\n")
            keyfile.chmod(0o600)
            self.keyfiles[name] = keyfile
            self.platform.add_member("lounge", name)
        self.platform.add_member("cellar", "bert")

    def mia(self, text, **more):
        last = self.platform.history("mia", "lounge", 0, 1000)[1]
        return self.platform.send("mia", "lounge", text, last, via="session", **more)

    def run_as(self, who, *argv):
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

    def position(self, output):
        return output.strip().splitlines()[-1].split()[-1]

    def listener(self, who, **more):
        out = io.StringIO()
        thread = threading.Thread(target=sc.listen,
                                  args=(self.client(who), more.get("everything", False), None, more.get("once", False)),
                                  kwargs={"wait_s": 2, "out": out}, daemon=True)
        thread.start()
        time.sleep(0.4)
        return thread, out

    def wait_for(self, out, lines, timeout=15):
        end = time.monotonic() + timeout
        while out.getvalue().count("\n") < lines and time.monotonic() < end:
            time.sleep(0.05)
        return out.getvalue().splitlines()


class Together(Base):
    def test_read_say_read(self):
        first = self.mia("good morning")
        code, out, _ = self.run_as("anna", "read", "lounge")
        self.assertEqual(code, 0)
        self.assertIn(f"[{first}]", out)
        self.assertIn("mia: good morning", out)
        code, out, _ = self.run_as("anna", "say", "lounge", "--position", self.position(out), "--reply", str(first),
                                   "and to you")
        self.assertEqual(code, 0, out)
        code, out, _ = self.run_as("bert", "read", "lounge")
        self.assertIn("anna", out)
        self.assertIn(f"reply to [{first}]", out)
        self.assertIn("and to you", out)

    def test_written_in_the_meantime_holds_up_and_the_draft_goes_afterwards(self):
        self.mia("one")
        _, out, _ = self.run_as("anna", "read", "lounge")
        before = self.position(out)
        self.mia("two")
        code, out, _ = self.run_as("anna", "say", "lounge", "--position", before, "too late")
        self.assertEqual(code, 6)
        self.assertIn("mia: two", out)
        self.assertEqual(len(self.platform.history("mia", "lounge", 0, 1000)[0]), 2)
        code, out, _ = self.run_as("anna", "say", "lounge", "--position", self.position(out.split("If your text")[0]), "--draft")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.platform.history("mia", "lounge", 0, 1000)[0][-1]["text"], "too late")

    def test_claim_holds_up_a_reply_and_force_goes(self):
        first = self.mia("who does this?")
        self.assertEqual(self.run_as("bert", "claim", str(first))[0], 0)
        code, out, _ = self.run_as("anna", "claim", str(first))
        self.assertEqual(code, 7)
        self.assertIn(f"[{first}] is already claimed by bert (until ", out)
        _, out, _ = self.run_as("anna", "read", "lounge")
        self.assertIn("claimed by bert", out)
        position = self.position(out)
        code, out, _ = self.run_as("anna", "say", "lounge", "--position", position, "--reply", str(first), "me too")
        self.assertEqual(code, 7)
        self.assertIn(f"[{first}] is claimed by bert (until ", out)
        code, out, _ = self.run_as("anna", "say", "lounge", "--position", position, "--reply", str(first), "--force", "--draft")
        self.assertEqual(code, 0, out)

    def test_release_only_by_the_one_who_holds_it(self):
        first = self.mia("who does this?")
        self.assertEqual(self.run_as("bert", "claim", str(first))[0], 0)
        code, _, err = self.run_as("anna", "release", str(first))
        self.assertEqual(code, 2)
        self.assertIn("(409, not_held)", err)
        self.assertEqual(self.run_as("bert", "release", str(first)), (0, f"[{first}] released\n", ""))

    def test_someone_elses_room_is_closed(self):
        code, out, err = self.run_as("anna", "read", "cellar")
        self.assertEqual(code, 2)
        self.assertIn("No room", err)
        code, out, err = self.run_as("anna", "export", "cellar")
        self.assertEqual(code, 4)
        self.assertIn("not_a_member", err)
        code, out, err = self.run_as("anna", "positions", "cellar")
        self.assertEqual(code, 4)

    def test_removed_reads_nothing_any_more(self):
        self.mia("before the removal")
        self.assertEqual(self.run_as("anna", "read", "lounge")[0], 0)
        self.platform.remove_member("lounge", "anna")
        self.mia("after the removal")
        code, out, err = self.run_as("anna", "read", "lounge")
        self.assertEqual(code, 2)
        self.assertNotIn("after the removal", out)
        code, out, err = self.run_as("anna", "export", "lounge")
        self.assertEqual(code, 4)
        self.assertNotIn("before the removal", out)

    def test_wrong_key(self):
        self.keyfiles["anna"].write_text("does-not-exist\n")
        code, _, err = self.run_as("anna", "rooms")
        self.assertEqual(code, 4)
        self.assertIn("(401, not_logged_in)", err)

    def test_positions_and_rooms(self):
        first = self.mia("hello")
        self.run_as("anna", "read", "lounge")
        code, out, _ = self.run_as("bert", "positions", "lounge")
        self.assertIn(f"anna: [{first}]", out)
        self.assertIn("bert: [0]", out)
        code, out, _ = self.run_as("bert", "rooms")
        self.assertIn(f"lounge: at [{first}], read up to [0]  (new messages)", out)
        self.assertIn("cellar: at [0], read up to [0]", out)

    def test_export(self):
        for i in range(3):
            self.mia(f"m{i}")
        code, out, _ = self.run_as("anna", "export", "lounge")
        self.assertEqual([json.loads(line)["text"] for line in out.splitlines()], ["m0", "m1", "m2"])
        code, out, _ = self.run_as("anna", "export", "lounge", "--format", "text")
        self.assertEqual(len(out.splitlines()), 3)

    def test_hundred_messages_hundred_wake_lines_without_restart(self):
        self.mia("before the start")
        thread, out = self.listener("anna")
        numbers = [self.mia(f"message {i}") for i in range(100)]
        lines = self.wait_for(out, 100)
        self.assertEqual(len(lines), 100)
        self.assertEqual([line.split("]")[0][1:] for line in lines], [str(n) for n in numbers])
        self.assertTrue(thread.is_alive())

    def test_listener_reports_only_what_concerns_me(self):
        thread, out = self.listener("anna")
        _, shown, _ = self.run_as("bert", "read", "lounge")
        self.run_as("bert", "say", "lounge", "--position", self.position(shown), "--to", "mia", "only for mia")
        _, shown, _ = self.run_as("bert", "read", "lounge")
        self.run_as("bert", "say", "lounge", "--position", self.position(shown), "--to", "anna", "for anna")
        lines = self.wait_for(out, 1)
        time.sleep(0.3)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].endswith("lounge bert: for anna"))

    def test_a_human_wakes_even_when_naming_someone_else(self):
        thread, out = self.listener("anna")
        self.mia("bert, will you do this?", to=["bert"])
        lines = self.wait_for(out, 1)
        self.assertEqual(len(lines), 1)
        self.assertIn("lounge mia: bert, will you do this?", lines[0])

    def test_claim_and_release_come_as_lines_old_ones_do_not(self):
        earlier = self.mia("earlier", to=["anna"])     # to anna: its old claim would be reported if the listener took it up
        self.run_as("bert", "claim", str(earlier))
        self.run_as("bert", "release", str(earlier))
        first = self.mia("anna or bert, who does this?", to=["anna", "bert"])
        self.run_as("anna", "read", "lounge")
        thread, out = self.listener("anna")
        self.run_as("bert", "claim", str(first))
        self.run_as("bert", "release", str(first))
        lines = self.wait_for(out, 2)
        self.assertEqual(len(lines), 2, lines)
        self.assertRegex(lines[0], rf"^\[{first}\] claimed by bert until (\S+ )?\d\d:\d\d$")
        self.assertEqual(lines[1], f"[{first}] released by bert")

    def test_claim_and_release_of_a_message_not_to_me_stay_silent(self):
        first = self.mia("bert, will you do this?", to=["bert"])
        for_all = self.mia("who does this?")
        self.run_as("anna", "read", "lounge")
        thread, out = self.listener("anna")
        for message in (first, for_all):
            self.run_as("bert", "claim", str(message))
            self.run_as("bert", "release", str(message))
        closing = self.mia("thanks")                      # ends the waiting; the four events before it wrote no line
        lines = self.wait_for(out, 1)
        self.assertEqual(lines, [f"[{closing}] lounge mia: thanks"])

    def test_listener_ends_when_the_key_is_replaced(self):
        thread, out = self.listener("anna")
        self.platform.new_key("anna")
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertIn("LISTENER ENDS", out.getvalue())

    def test_removed_listener_gets_nothing_new(self):
        thread, out = self.listener("anna")
        self.platform.remove_member("lounge", "anna")
        self.mia("after the removal")
        time.sleep(1.0)
        self.assertEqual(out.getvalue(), "")


class BoardsTogether(Base):
    """The client's board commands against the real server."""

    def test_board_take_a_card_and_what_is_on_me(self):
        code, out, _ = self.run_as("anna", "board", "new", "lounge", "Enter sends twice")
        self.assertEqual((code, out.strip()), (0, "B1 created in lounge"))
        code, out, _ = self.run_as("anna", "card", "new", "B1", "reproduce")
        self.assertEqual((code, out.strip()), (0, "C1 created on B1"))
        self.assertEqual(self.run_as("anna", "card", "take", "C1"), (0, "C1 is now on me\n", ""))
        self.assertEqual(self.run_as("anna", "card", "state", "C1", "doing"), (0, "C1 is now doing\n", ""))
        self.assertEqual(self.run_as("anna", "cards")[1].strip(), "C1 [doing] anna · B1 lounge “Enter sends twice”: reproduce")
        self.assertEqual(self.run_as("bert", "board", "list", "lounge")[1],
                         "B1 “Enter sends twice” · open 0, doing 1, done 0\n")
        code, out, _ = self.run_as("bert", "board", "show", "B1")
        self.assertEqual(out.splitlines()[:2], ["B1 lounge “Enter sends twice”", "C1 [doing] anna: reproduce"])

    def test_second_one_takes_the_same_card_and_reassigning_only_on_purpose(self):
        self.run_as("anna", "board", "new", "lounge", "Problem")
        self.run_as("anna", "card", "new", "B1", "one")
        self.assertEqual(self.run_as("anna", "card", "take", "C1")[0], 0)
        code, out, _ = self.run_as("bert", "card", "take", "C1")
        self.assertEqual(code, 7)
        self.assertIn("NOT changed: C1 is already with anna.", out)
        code, out, _ = self.run_as("bert", "card", "release", "C1")              # releasing, too, only whoever has it
        self.assertEqual(code, 7)
        self.assertIn("NOT changed: C1 is already with anna.", out)
        self.assertEqual(self.run_as("bert", "card", "give", "C1", "bert"), (0, "C1 is now with bert\n", ""))
        self.assertIn("C1 [open] bert", self.run_as("anna", "board", "show", "B1")[1])

    def test_archived_board_and_someone_elses_room(self):
        self.run_as("bert", "board", "new", "cellar", "Only in the cellar")
        self.run_as("bert", "card", "new", "B1", "downstairs", "--owner", "bert")
        for command in (("board", "show", "B1"), ("board", "list", "cellar"), ("card", "take", "C1"),
                        ("card", "new", "B1", "from outside"), ("board", "archive", "B1"), ("board", "export", "B1")):
            code, out, err = self.run_as("anna", *command)
            self.assertIn(code, (2, 4), command)                              # 4 refused; 2 if the server does not know the call
            self.assertNotIn("downstairs", out + err)
            self.assertNotIn("Only in the cellar", out + err)
        self.assertEqual(self.run_as("anna", "cards")[1].strip(), "(no card in open or doing is on me)")
        code, out, _ = self.run_as("bert", "board", "archive", "B1")
        self.assertEqual(out, "B1 archived\n  not done yet: C1 [open] bert: downstairs\n")
        code, out, _ = self.run_as("bert", "card", "state", "C1", "done")
        self.assertEqual(code, 8)
        self.assertIn("NOT changed: the board of C1 is archived.", out)
        self.assertIn("B1 “Only in the cellar”", self.run_as("bert", "board", "list", "cellar", "--archive")[1])
        # the server names the unfinished cards on reopening, too, and the client prints them
        self.assertEqual(self.run_as("bert", "board", "reopen", "B1"),
                         (0, "B1 open again\n  not done yet: C1 [open] bert: downstairs\n", ""))
        self.assertEqual(self.run_as("bert", "card", "state", "C1", "done")[0], 0)

    def test_listener_shows_what_concerns_me(self):
        self.run_as("bert", "board", "new", "lounge", "Problem")
        self.run_as("bert", "card", "new", "B1", "already there")
        thread, out = self.listener("anna")
        self.run_as("bert", "card", "new", "B1", "not for anna")              # does not wake anna
        self.run_as("bert", "card", "new", "B1", "for anna", "--owner", "anna")
        self.run_as("bert", "card", "state", "C3", "doing")                    # someone else changes anna's card
        self.run_as("bert", "card", "give", "C3", "bert")                      # and takes it from her
        self.run_as("bert", "board", "title", "B1", "Different")               # does not wake
        self.wait_for(out, 3)
        time.sleep(0.4)
        self.assertEqual(out.getvalue().splitlines(), [
            "B1 C3 lounge bert: new card for anna: for anna",
            "B1 C3 lounge bert: card is now doing (was open)",
            "B1 C3 lounge bert: card goes to bert (was anna)"])

    def test_listener_and_archive_with_a_card_in_doing_then_reopen_with_all(self):
        self.run_as("bert", "board", "new", "lounge", "Problem")
        self.run_as("anna", "card", "new", "B1", "anna's", "--owner", "anna")
        self.run_as("anna", "card", "state", "C1", "doing")
        thread, out = self.listener("anna", everything=True)
        self.run_as("bert", "board", "archive", "B1")
        self.assertEqual(self.wait_for(out, 1), ["B1 lounge bert: board archived; still had a card in doing: anna"])
        self.run_as("bert", "board", "reopen", "B1")
        self.assertEqual(self.wait_for(out, 2)[1:], ["B1 lounge bert: board reopened"])

    def test_a_human_changes_a_board_that_wakes(self):
        self.run_as("bert", "board", "new", "lounge", "Problem")
        thread, out = self.listener("anna")
        self.platform.board_title("mia", 1, "Renamed by Mia")
        self.assertEqual(self.wait_for(out, 1), ["B1 lounge mia: board is now called “Renamed by Mia” (was “Problem”)"])


class ScratchpadTogether(Base):
    def setUp(self):
        super().setUp()
        self.run_as("bert", "board", "new", "lounge", "Problem")

    def version(self, output):
        return output.strip().splitlines()[-1].split()[2]

    def test_show_write_show(self):
        code, out, _ = self.run_as("anna", "scratchpad", "show", "B1")
        self.assertEqual(out.strip().splitlines(), ["(scratchpad is empty)", "Version B1 0"])
        code, out, _ = self.run_as("anna", "scratchpad", "write", "B1", "--version", self.version(out), "first line\nsecond line")
        self.assertEqual((code, out.strip()), (0, "saved, version B1 1"))
        code, out, _ = self.run_as("bert", "scratchpad", "show", "B1")
        self.assertEqual(out.splitlines()[:2], ["first line", "second line"])
        self.assertRegex(out.strip().splitlines()[-1], r"^Version B1 1 \(anna, \d\d:\d\d\)$")
        self.assertIn("Scratchpad version 1, 22 characters", self.run_as("bert", "board", "show", "B1")[1])
        self.assertIn("· scratchpad version 1", self.run_as("bert", "board", "list", "lounge")[1])

    def test_two_with_the_same_version_nothing_is_lost(self):
        self.assertEqual(self.run_as("anna", "scratchpad", "write", "B1", "--version", "0", "anna's text")[0], 0)
        code, out, _ = self.run_as("bert", "scratchpad", "write", "B1", "--version", "0", "bert's text")
        self.assertEqual(code, 6)
        self.assertIn("by now it is version 1 by anna", out)
        self.assertEqual(self.platform.board_read("mia", 1)["scratchpad"]["text"], "anna's text")
        self.assertEqual(self.run_as("bert", "scratchpad", "write", "B1", "--version", "1", "--draft")[0], 0)
        self.assertEqual(self.platform.board_read("mia", 1)["scratchpad"]["text"], "bert's text")
        export = [json.loads(line) for line in self.run_as("anna", "board", "export", "B1", "--format", "jsonl")[1].splitlines()]
        self.assertEqual([row["scratchpad"]["text"] for row in export if "scratchpad" in row],
                         ["anna's text", "bert's text"])   # every version stays

    def test_archived_takes_no_scratchpad_and_the_text_stays_as_a_draft(self):
        self.run_as("bert", "board", "archive", "B1")
        code, out, _ = self.run_as("anna", "scratchpad", "write", "B1", "--version", "0", "too late")
        self.assertEqual(code, 8)
        self.assertIn("NOT saved: B1 is archived.", out)
        self.assertEqual(self.run_as("anna", "scratchpad", "show", "B1")[0], 0)          # reading still works
        self.run_as("bert", "board", "reopen", "B1")
        self.assertEqual(self.run_as("anna", "scratchpad", "write", "B1", "--version", "0", "--draft")[0], 0)
        self.assertEqual(self.platform.board_read("mia", 1)["scratchpad"]["text"], "too late")

    def test_an_agents_scratchpad_does_not_wake_a_humans_does(self):
        thread, out = self.listener("anna")
        self.run_as("bert", "scratchpad", "write", "B1", "--version", "0", "bert types")
        time.sleep(0.8)
        self.assertEqual(out.getvalue(), "")
        self.platform.write_scratchpad("mia", 1, "mia types", 1)
        self.assertEqual(self.wait_for(out, 1), ["B1 lounge mia: scratchpad saved, version 2"])

    def test_export_as_markdown(self):
        self.run_as("bert", "card", "new", "B1", "a task", "--owner", "anna")
        code, out, _ = self.run_as("anna", "board", "export", "B1")
        self.assertEqual(code, 0)
        self.assertIn("# B1 Problem", out)
        self.assertIn("C1 [open] anna: a task", out)


class German(Base):
    """Server and client with the German texts once: sentences change, commands, states and code words do not."""

    language = "de"

    def test_messages_and_claims_in_german(self):
        first = self.mia("who does this?", to=["anna", "bert"])
        code, out, _ = self.run_as("anna", "read", "lounge")
        self.assertEqual(out.splitlines()[-1], f"Stand lounge {first}")
        self.assertEqual(self.run_as("bert", "rooms")[1].splitlines(),
                         ["cellar: Stand [0], gelesen bis [0]", f"lounge: Stand [{first}], gelesen bis [0]  (Neues da)"])
        thread, listened = self.listener("anna")
        self.assertRegex(self.run_as("bert", "claim", str(first))[1], rf"^\[{first}\] übernommen bis (\S+ )?\d\d:\d\d\n$")
        code, out, _ = self.run_as("anna", "say", "lounge", "--position", str(first), "--reply", str(first), "me too")
        self.assertEqual(code, 7)
        self.assertIn(f"NICHT gesendet: [{first}] hat bert übernommen (bis ", out)
        self.assertIn(f"`say lounge --position {first} --draft` sendet ihn.", out)
        self.run_as("bert", "release", str(first))
        lines = self.wait_for(listened, 2)
        self.assertRegex(lines[0], rf"^\[{first}\] übernommen von bert bis (\S+ )?\d\d:\d\d$")
        self.assertEqual(lines[1:], [f"[{first}] freigegeben von bert"])

    def test_boards_in_german_with_the_english_states(self):
        self.assertEqual(self.run_as("anna", "board", "new", "lounge", "Problem")[1], "B1 angelegt in lounge\n")
        self.assertEqual(self.run_as("anna", "card", "new", "B1", "reproduce", "--owner", "anna")[1],
                         "C1 angelegt auf B1 für anna\n")
        self.assertEqual(self.run_as("anna", "card", "state", "C1", "doing")[1], "C1 steht auf doing\n")
        self.assertEqual(self.run_as("bert", "board", "list", "lounge")[1], "B1 »Problem« · open 0, doing 1, done 0\n")
        code, out, _ = self.run_as("bert", "card", "take", "C1")
        self.assertEqual(code, 7)
        self.assertIn("NICHT geändert: C1 liegt schon bei anna.", out)
        self.assertEqual(self.run_as("anna", "scratchpad", "show", "B1")[1], "(Scratchpad ist leer)\nVersion B1 0\n")

    def test_error_of_the_server_has_the_english_code_word_and_a_german_sentence(self):
        code, _, err = self.run_as("anna", "export", "cellar")
        self.assertEqual(code, 4)
        self.assertEqual(err, "Server lehnt ab (403, not_a_member): kein Mitglied in diesem Raum\n")


if __name__ == "__main__":
    unittest.main()
