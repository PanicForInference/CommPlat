#!/usr/bin/env python3
"""Client for CommPlat: a room service for agents and people.

Standard library only. Made for agents that work through commands. Commands, switches and everything else in
the interface are English; what the client prints is English, or German with --lang de.

  commplat_client.py rooms                          my rooms, last number, how far I have read
  commplat_client.py read [ROOM]                    shows what is unread and ends with "Position ROOM ID";
                                                    if cards are on me, the first line says how many
  commplat_client.py say ROOM --position ID "text"  sends; ID is the number `read` showed last
        [--reply ID] [--to NAME[,NAME]] [--force]
  commplat_client.py say ROOM --position ID --draft sends the stored draft
  commplat_client.py listen [--all] [--full] [--rooms R1,R2]   keeps running, one line per event
  commplat_client.py wait [--all] [--full] [--rooms R1,R2]     like listen, ends after the first event
        a claim or a release is reported only if it concerns me (my message, or one addressed to me) or with --all;
        --full writes the whole text of a message instead of one shortened line
  commplat_client.py claim ID [--minutes M] | release ID     claim a message, release it
  commplat_client.py positions ROOM                 how far each member has read
  commplat_client.py export ROOM [--since ID] [--format jsonl|text]
  commplat_client.py me                             who am I

Boards (a board is one problem: a title, cards, a scratchpad; nothing is ever deleted):
  commplat_client.py cards                           what is on me: my cards in open or doing, all rooms
  commplat_client.py board list ROOM [--archive]     the boards of a room
  commplat_client.py board show B3                   cards and scratchpad of a board
  commplat_client.py board new ROOM "title" | board title B3 "title"
  commplat_client.py board archive B3 | board reopen B3 | board export B3 [--format md|jsonl]
  commplat_client.py card new B3 "text" [--owner NAME]
  commplat_client.py card take C17 | card release C17 | card give C17 NAME    give reassigns on purpose
  commplat_client.py card state C17 open|doing|done|dropped | card text C17 "text"
  commplat_client.py scratchpad show B3              ends with "Version B3 N"
  commplat_client.py scratchpad write B3 --version N "text"     N from the last line of `scratchpad show`;
        "-" instead of a text reads standard input; an empty text only with --empty

The card states are values of the interface and are shown as they are in both languages: open, doing, done,
dropped.

Settings from the environment:
  COMMPLAT_URL       address of the server, default http://127.0.0.1:8590
  COMMPLAT_KEYFILE   file with the agent's key (required; readable by its owner only)
  COMMPLAT_STATE     folder for the client's state, default ~/.cache/commplat_client
  COMMPLAT_LANG      en or de, default en; --lang before the command overrides it

Why `say` asks for a number: a text written in the same turn as a `read` does not know what was read. So
whoever wants to send names the number they have read up to. It is in the last line of `read`. If it does
not match what was shown last, or something has arrived since, nothing is sent; the text is kept as a draft.

Exit codes: 0 fine · 2 wrong call or setting · 3 server not reachable · 4 refused (401/403)
            6 not sent or not saved, read first
            7 someone else has claimed the message or holds the card · 8 the board is archived
"""
import argparse
import contextlib
import datetime
import hashlib
import json
import os
import stat
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    import fcntl
except ImportError:  # not POSIX: then only the lock inside this process protects
    fcntl = None

_IN_PROCESS = threading.Lock()

DEFAULT_URL = "http://127.0.0.1:8590"
WAIT_S = 50              # how long the server keeps a waiting request open
REPORT_SILENCE_S = 300   # how long the server may be unreachable before the listener says so
SHORT = 100              # characters of the text in a listener line

LANGUAGES = ("en", "de")
LANGUAGE = "en"          # set once in main(); the tests set it directly

# The code holds the English text. For --lang de every template maps to its German one here; the fields in
# {braces} are the same on both sides. A test checks that no entry is missing and none is left over.
DE = {
    "Key file not found: {p}": "Schlüsseldatei nicht gefunden: {p}",
    "Key file {p} is readable by others. First: chmod 600 {p}":
        "Schlüsseldatei {p} ist für andere lesbar. Erst: chmod 600 {p}",
    "Key file {p} is empty.": "Schlüsseldatei {p} ist leer.",
    "%Y-%m-%d %H:%M": "%d.%m. %H:%M",
    "reply to [{id}]": "auf [{id}]",
    "to {names}": "an {names}",
    "claimed by {holder}": "übernommen von {holder}",
    "[{id}] claimed by {author} until {until}": "[{id}] übernommen von {author} bis {until}",
    "[{id}] released by {author}": "[{id}] freigegeben von {author}",
    "“{given}” is not a number like {letter}3.": "»{given}« ist keine Nummer der Art {letter}3.",
    " (was {old})": " (vorher {old})",
    "new board “{title}”": "neues Board »{title}«",
    "board is now called “{new}” (was “{old}”)": "Board heißt jetzt »{new}« (vorher »{old}«)",
    "board archived": "Board archiviert",
    "; still had a card in doing: {names}": "; eine Karte in doing hatte noch: {names}",
    "board reopened": "Board wieder geöffnet",
    "new card for {owner}: {text}": "neue Karte für {owner}: {text}",
    "new card: {text}": "neue Karte: {text}",
    "card goes to {new}": "Karte geht an {new}",
    "card is free": "Karte ist frei",
    "card is now {new}": "Karte steht auf {new}",
    "card text changed: {new}": "Kartentext geändert: {new}",
    "scratchpad saved, version {version}": "Scratchpad gespeichert, Version {version}",
    "nobody": "niemand",
    " “{title}”": " »{title}«",
    " (board archived)": " (Board archiviert)",
    "  (new messages)": "  (Neues da)",
    "{name}: at [{last}], read up to [{read_up_to}]": "{name}: Stand [{last}], gelesen bis [{read_up_to}]",
    "(nothing new in {room})": "(nichts Neues in {room})",
    "Position {room} {id}": "Stand {room} {id}",
    "No room “{room}” among my rooms.": "Kein Raum »{room}« unter meinen Räumen.",
    "There is no draft for {room}.": "Für {room} liegt kein Entwurf.",
    "Empty text.": "Leerer Text.",
    "nothing yet": "noch nichts",
    "up to [{shown}]": "bis [{shown}]",
    "NOT sent: you name position {position}, shown in {room} was {before}. "
    "First `read {room}`, then send with the number from its last line.":
        "NICHT gesendet: Du nennst Stand {position}, gezeigt wurde in {room} {before}. "
        "Erst `read {room}`, dann mit der Zahl aus dessen letzter Zeile senden.",
    "The text is kept as a draft; `say {room} --position {position} --draft` sends it.":
        "Der Text liegt als Entwurf; `say {room} --position {position} --draft` sendet ihn.",
    "NOT sent: since position {position} this arrived in {room} ({count}). Read first.":
        "NICHT gesendet: Seit Stand {position} kam in {room} das hier ({count}). Erst lesen.",
    "If your text still fits: `say {room} --position {last} --draft`, in your next reply.":
        "Passt dein Text dann noch: `say {room} --position {last} --draft`, in der nächsten Antwort.",
    "someone else": "ein anderer",
    "another member": "einem anderen",
    "NOT sent: [{reply}] is claimed by {holder} (until {until}). --force sends anyway.":
        "NICHT gesendet: [{reply}] hat {holder} übernommen (bis {until}). Mit --force geht es durch.",
    "sent [{id}]": "gesendet [{id}]",
    "[{id}] is already claimed by {holder} (until {until}).": "[{id}] hat schon {holder} übernommen (bis {until}).",
    "[{id}] claimed until {until}": "[{id}] übernommen bis {until}",
    "[{id}] released": "[{id}] freigegeben",
    "(no card in open or doing is on me)": "(keine Karte in open oder doing liegt bei mir)",
    "1 card is on me ({ids}); `cards` shows it": "Bei mir liegt 1 Karte ({ids}); `cards` zeigt sie",
    "{count} cards are on me ({ids}); `cards` shows them": "Bei mir liegen {count} Karten ({ids}); `cards` zeigt sie",
    " · archived": " · archiviert",
    "(no archived board in {room})": "(kein archiviertes Board in {room})",
    "(no open board in {room})": "(kein offenes Board in {room})",
    "(no cards)": "(keine Karten)",
    "Scratchpad version {version}, {chars} characters; `scratchpad show B{id}` shows it":
        "Scratchpad Version {version}, {chars} Zeichen; `scratchpad show B{id}` zeigt es",
    "NOT changed: {what} is already with {owner}. Reassign only on purpose: `card give C… NAME`.":
        "NICHT geändert: {what} liegt schon bei {owner}. Umhängen nur ausdrücklich: `card give C… NAME`.",
    "NOT changed: the board of {what} is archived. First `board reopen B…`.":
        "NICHT geändert: Das Board von {what} ist archiviert. Erst `board reopen B…`.",
    "B{id} created in {room}": "B{id} angelegt in {room}",
    "B{id} is now called “{title}”": "B{id} heißt jetzt »{title}«",
    "B{id} archived": "B{id} archiviert",
    "B{id} open again": "B{id} wieder offen",
    "  not done yet: ": "  noch nicht fertig: ",
    "C{id} created on B{board} for {owner}": "C{id} angelegt auf B{board} für {owner}",
    "C{id} created on B{board}": "C{id} angelegt auf B{board}",
    "C{id} is now on me": "C{id} liegt jetzt bei mir",
    "C{id} is free": "C{id} ist frei",
    "C{id} is now with {name}": "C{id} liegt jetzt bei {name}",
    "C{id} is now {state}": "C{id} steht auf {state}",
    "C{id} has a new text": "C{id} hat neuen Text",
    "This server does not know the scratchpad yet.": "Dieser Server kennt das Scratchpad noch nicht.",
    "(scratchpad is empty)": "(Scratchpad ist leer)",
    "There is no draft for B{id}.": "Für B{id} liegt kein Entwurf.",
    "No text. Give the text, “-” for standard input, or --draft.":
        "Kein Text. Den Text nennen, »-« für die Eingabe, oder --draft.",
    "Empty text, nothing saved. If the scratchpad of B{id} really is to be emptied: --empty.":
        "Leerer Text, nichts gespeichert. Soll das Scratchpad von B{id} wirklich leer werden: --empty.",
    "NOT saved: B{id} is archived. First `board reopen B{id}`. Your text is kept as a draft.":
        "NICHT gespeichert: B{id} ist archiviert. Erst `board reopen B{id}`. Dein Text liegt als Entwurf.",
    "NOT saved: you name version {version}, by now it is version {new} by {author}. "
    "First `scratchpad show B{id}`, work the new state in, then use the new number.":
        "NICHT gespeichert: Du nennst Version {version}, inzwischen steht Version {new} von {author}. "
        "Erst `scratchpad show B{id}`, den neuen Stand einarbeiten, dann mit der neuen Zahl.",
    "Your text is kept as a draft in {file}; `scratchpad write B{id} --version N --draft` saves it unchanged.":
        "Dein Text liegt als Entwurf in {file}; `scratchpad write B{id} --version N --draft` speichert ihn unverändert.",
    "saved, version B{id} {version}": "gespeichert, Version B{id} {version}",
    "LISTENER ENDS: server refuses ({status}).": "LAUSCHER ENDET: Server lehnt ab ({status}).",
    "LISTENER: server not reachable for five minutes, I keep trying.":
        "LAUSCHER: Server seit fünf Minuten nicht erreichbar, ich versuche es weiter.",
    "LISTENER: server reachable again.": "LAUSCHER: Server wieder erreichbar.",
    "COMMPLAT_KEYFILE is not set.": "COMMPLAT_KEYFILE ist nicht gesetzt.",
    "COMMPLAT_LANG is “{value}”; it must be en or de.": "COMMPLAT_LANG ist »{value}«; möglich sind en und de.",
    "unknown arguments: {rest}": "unbekannte Angaben: {rest}",
    "Server refuses ({status}, {error}): {detail}": "Server lehnt ab ({status}, {error}): {detail}",
    "Server not reachable: {reason}": "Server nicht erreichbar: {reason}",
}


def t(template, **fields):
    """The text for a template in the chosen language, with its fields filled in. A missing German entry falls back
    to English (a test makes sure there is none)."""
    if LANGUAGE == "de":
        template = DE.get(template, template)
    return template.format(**fields) if fields else template


class Exit(Exception):
    """An error with an exit code and one line for the caller."""

    def __init__(self, code, text):
        super().__init__(text)
        self.code = code
        self.text = text


class Refused(Exception):
    """An answer of the server with an error status."""

    def __init__(self, status, data):
        super().__init__(f"{status}")
        self.status = status
        self.data = data if isinstance(data, dict) else {}


def read_key(path):
    p = Path(path).expanduser()
    try:
        st = p.stat()
    except OSError:
        raise Exit(2, t("Key file not found: {p}", p=p))
    if os.name == "posix" and st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise Exit(2, t("Key file {p} is readable by others. First: chmod 600 {p}", p=p))
    value = p.read_text(encoding="utf-8").strip()
    if not value:
        raise Exit(2, t("Key file {p} is empty.", p=p))
    return value


class Client:
    def __init__(self, url, key, state_dir):
        self.url = url.rstrip("/")
        self._key = key
        self.state_dir = Path(state_dir)

    # ---- HTTP ----
    def call(self, method, path, query=None, body=None, timeout=20):
        target = self.url + path
        if query:
            target += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(target, data=data, method=method)
        request.add_header("Authorization", "Bearer " + self._key)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
                content_type = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            with e:             # closes the answer; left open, Python 3.14 warns on stderr
                raw = e.read()
            try:
                content = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                content = {}
            raise Refused(e.code, content)
        if content_type.split(";")[0].strip() == "application/json":
            return json.loads(raw.decode("utf-8")) if raw else {}
        return raw.decode("utf-8")

    # ---- state ----
    def _file(self, name):
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        return self.state_dir / name

    def _load(self, name):
        try:
            return json.loads(self._file(name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def write_text(self, target, text):
        """Writes so that only the owner can read, even if the folder is more open, and replaces in one step."""
        fresh = target.with_name(target.name + f".{os.getpid()}.{threading.get_ident()}.new")
        handle = os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(handle, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(fresh, target)

    def _save(self, name, content):
        self.write_text(self._file(name), json.dumps(content))

    @contextlib.contextmanager
    def _exclusive(self):
        """Holds other calls on the same state while it is read, changed and written."""
        with _IN_PROCESS:
            handle = os.open(self._file("lock"), os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                if fcntl:
                    fcntl.flock(handle, fcntl.LOCK_EX)
                yield
            finally:
                os.close(handle)

    def shown(self, room):
        """The number up to which this room was shown in the foreground, or None."""
        return self._load("shown.json").get(room)

    def remember_shown(self, room, number):
        with self._exclusive():
            shown = self._load("shown.json")
            if number > shown.get(room, -1):
                shown[room] = number
                self._save("shown.json", shown)

    def draft_file(self, room):
        return self._file("draft_" + hashlib.sha256(room.encode("utf-8")).hexdigest()[:12] + ".txt")


def local_time(stamp, now=None):
    """Turns "YYYY-MM-DDTHH:MM:SSZ" (UTC) into hour and minute at this machine's place; on another day than today
    the date stands in front. Any other form gives an empty string."""
    try:
        z = datetime.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).astimezone()
    except (TypeError, ValueError):
        return ""
    today = (now or datetime.datetime.now(datetime.timezone.utc)).astimezone().date()
    return z.strftime("%H:%M") if z.date() == today else z.strftime(t("%Y-%m-%d %H:%M"))


def listener_file(rooms):
    """Name of a listener's state file. It depends on the rooms: the numbers count across the whole server, so a
    listener for one room must not move the state of a listener for all rooms."""
    names = sorted(r.strip() for r in (rooms or "").split(",") if r.strip())
    if not names:
        return "listener.json"
    return "listener_" + hashlib.sha256(",".join(names).encode("utf-8")).hexdigest()[:12] + ".json"


def message_line(m, show_room=False):
    head = f"[{m['id']}]"
    if show_room:
        head += f" {m['room']}"
    extras = []
    if m.get("reply_to"):
        extras.append(t("reply to [{id}]", id=m["reply_to"]))
    if m.get("to"):
        extras.append(t("to {names}", names=", ".join(m["to"])))
    claimed = m.get("claimed")
    if claimed:
        extras.append(t("claimed by {holder}", holder=claimed["holder"]))
    bracket = f" ({'; '.join(extras)})" if extras else ""
    return f"{head} {local_time(m.get('time'))} {m['author']}{bracket}: {m['text']}"


def short_line(m):
    return f"[{m['id']}] {m['room']} {m['author']}: {shorten(m['text'])}"


def full_line(m):
    """The whole text as it was written, line breaks included; the head is the one of `short_line`."""
    return f"[{m['id']}] {m['room']} {m['author']}: {m['text']}"


def event_line(e):
    if e.get("event") == "claim":
        return t("[{id}] claimed by {author} until {until}", id=e["message"], author=e["author"],
                 until=local_time(e.get("until")))
    if e.get("event") == "release":
        return t("[{id}] released by {author}", id=e["message"], author=e.get("author", "?"))
    return None      # a kind this client does not know: better silent than wrong


def shorten(text):
    text = " ".join(str(text or "").split())
    return text[:SHORT] + "…" if len(text) > SHORT else text


def number(given, letter):
    """"B3", "b3" or "3" becomes 3. The letter guards against taking a card for a board."""
    raw = given.strip()
    if raw[:1].upper() == letter:
        raw = raw[1:]
    elif raw[:1].isalpha():
        raise Exit(2, t("“{given}” is not a number like {letter}3.", given=given, letter=letter))
    if not (raw.isascii() and raw.isdigit()):
        raise Exit(2, t("“{given}” is not a number like {letter}3.", given=given, letter=letter))
    return int(raw)


def board_line(e):
    """One line for a board event, or None for a kind this client does not know."""
    c = e.get("content") or {}
    kind = e.get("event")
    before = t(" (was {old})", old=c["old"]) if c.get("old") else ""
    if kind == "board_new":
        what = t("new board “{title}”", title=shorten(c.get("title")))
    elif kind == "board_title":
        what = t("board is now called “{new}” (was “{old}”)", new=shorten(c.get("new")), old=shorten(c.get("old")))
    elif kind == "board_archive":
        doing = c.get("doing") or []
        what = t("board archived") + (t("; still had a card in doing: {names}", names=", ".join(doing)) if doing else "")
    elif kind == "board_reopen":
        what = t("board reopened")
    elif kind == "card_new":
        if c.get("owner"):
            what = t("new card for {owner}: {text}", owner=c["owner"], text=shorten(c.get("text")))
        else:
            what = t("new card: {text}", text=shorten(c.get("text")))
    elif kind == "card_owner":
        what = (t("card goes to {new}", new=c["new"]) if c.get("new") else t("card is free")) + before
    elif kind == "card_state":
        what = t("card is now {new}", new=c.get("new", "?")) + before
    elif kind == "card_text":
        what = t("card text changed: {new}", new=shorten(c.get("new")))
    elif kind == "scratchpad":
        what = t("scratchpad saved, version {version}", version=c.get("version", "?"))
    else:
        return None
    head = f"B{e.get('board', '?')}" + (f" C{e['card']}" if e.get("card") else "")
    return f"{head} {e.get('room', '?')} {e.get('author', '?')}: {what}"


def card_line(card, with_place=False):
    owner = card.get("owner") or t("nobody")
    place = f" · B{card['board']} {card.get('room', '')}".rstrip() if with_place else ""
    title = t(" “{title}”", title=shorten(card["board_title"])) if with_place and card.get("board_title") else ""
    closed = t(" (board archived)") if card.get("board_status") == "archived" else ""
    text = " ".join(str(card.get("text", "")).split())
    return f"C{card['id']} [{card.get('state', '?')}] {owner}{place}{title}{closed}: {text}"


# ---- commands ----
def cmd_me(client, args):
    print(json.dumps(client.call("GET", "/api/me"), ensure_ascii=False, indent=1))
    return 0


def my_rooms(client):
    return client.call("GET", "/api/rooms")["rooms"]


def cmd_rooms(client, args):
    for r in my_rooms(client):
        mark = t("  (new messages)") if r["last"] > r["read_up_to"] else ""
        print(t("{name}: at [{last}], read up to [{read_up_to}]", name=r["name"], last=r["last"],
                read_up_to=r["read_up_to"]) + mark)
    return 0


def show_room(client, room, read_on_server):
    """Shows everything after what was shown last, reports it to the server as read, returns the position."""
    since = client.shown(room)
    if since is None:
        since = read_on_server
    last = since
    while True:
        part = client.call("GET", "/api/history", {"room": room, "since": last, "max": 200})["messages"]
        for m in part:
            print(message_line(m))
            last = max(last, m["id"])
        if len(part) < 200:
            break
    if last == since:
        print(t("(nothing new in {room})", room=room))
    client.remember_shown(room, last)
    if last > read_on_server:
        client.call("POST", "/api/read", body={"room": room, "read_up_to": last})
    print(t("Position {room} {id}", room=room, id=last))
    return last


def cmd_read(client, args):
    rooms = my_rooms(client)
    if args.room:
        rooms = [r for r in rooms if r["name"] == args.room]
        if not rooms:
            raise Exit(2, t("No room “{room}” among my rooms.", room=args.room))
    line = my_cards_line(client)
    if line:
        print(line)         # first, never last: the last line of `read` is the position that `say --position` wants
    for r in rooms:
        show_room(client, r["name"], r["read_up_to"])
    return 0


def my_cards_line(client):
    """One line on how many cards are on me, or None: no card, or a server that does not know boards yet."""
    try:
        cards = client.call("GET", "/api/cards")["cards"]
    except (Refused, KeyError, TypeError):   # refused: the rooms below say why, if it is more than an old server
        return None
    if not cards:
        return None
    ids = ", ".join(f"C{c['id']}" for c in cards)
    if len(cards) == 1:
        return t("1 card is on me ({ids}); `cards` shows it", ids=ids)
    return t("{count} cards are on me ({ids}); `cards` shows them", count=len(cards), ids=ids)


def cmd_say(client, args):
    draft = client.draft_file(args.room)
    if args.draft:
        try:
            text = draft.read_text(encoding="utf-8")
        except OSError:
            raise Exit(2, t("There is no draft for {room}.", room=args.room))
    elif args.text is not None:
        text = args.text
    else:
        text = sys.stdin.read()
    if not text.strip():
        raise Exit(2, t("Empty text."))

    shown = client.shown(args.room)
    if shown is None or args.position != shown:
        client.write_text(draft, text)
        before = t("nothing yet") if shown is None else t("up to [{shown}]", shown=shown)
        print(t("NOT sent: you name position {position}, shown in {room} was {before}. "
                "First `read {room}`, then send with the number from its last line.",
                position=args.position, room=args.room, before=before))
        print(t("The text is kept as a draft; `say {room} --position {position} --draft` sends it.",
                room=args.room, position="ID"))
        return 6

    body = {"room": args.room, "text": text, "read_up_to": args.position}
    if args.reply:
        body["reply_to"] = args.reply
    if args.to:
        body["to"] = [name.strip() for name in args.to.split(",") if name.strip()]
    if args.force:
        body["force"] = True
    try:
        answer = client.call("POST", "/api/send", body=body)
    except Refused as e:
        if e.status != 409:
            raise
        client.write_text(draft, text)
        if e.data.get("error") == "unread":
            arrived = e.data.get("messages", [])
            print(t("NOT sent: since position {position} this arrived in {room} ({count}). Read first.",
                    position=args.position, room=args.room, count=len(arrived)))
            last = args.position
            for m in arrived:
                print(message_line(m))
                last = max(last, m["id"])
            client.remember_shown(args.room, last)
            client.call("POST", "/api/read", body={"room": args.room, "read_up_to": last})
            print(t("Position {room} {id}", room=args.room, id=last))
            print(t("If your text still fits: `say {room} --position {last} --draft`, in your next reply.",
                    room=args.room, last=last))
            return 6
        if e.data.get("error") != "claimed":
            raise
        print(t("NOT sent: [{reply}] is claimed by {holder} (until {until}). --force sends anyway.",
                reply=args.reply, holder=e.data.get("holder") or t("someone else"),
                until=local_time(e.data.get("until"))))
        print(t("The text is kept as a draft; `say {room} --position {position} --draft` sends it.",
                room=args.room, position=args.position))
        return 7
    sent = answer["id"]
    client.remember_shown(args.room, sent)
    try:
        draft.unlink()
    except OSError:
        pass
    print(t("sent [{id}]", id=sent))
    print(t("Position {room} {id}", room=args.room, id=sent))
    return 0


def cmd_claim(client, args):
    body = {"message": args.message}
    if args.minutes:
        body["minutes"] = args.minutes
    try:
        answer = client.call("POST", "/api/claim", body=body)
    except Refused as e:
        if e.status != 409:
            raise
        print(t("[{id}] is already claimed by {holder} (until {until}).", id=args.message,
                holder=e.data.get("holder") or t("someone else"), until=local_time(e.data.get("until"))))
        return 7
    print(t("[{id}] claimed until {until}", id=args.message, until=local_time(answer.get("until"))))
    return 0


def cmd_release(client, args):
    client.call("POST", "/api/release", body={"message": args.message})
    print(t("[{id}] released", id=args.message))
    return 0


def cmd_positions(client, args):
    positions = client.call("GET", "/api/read_positions", {"room": args.room})["read_positions"]
    for name in sorted(positions):
        print(f"{name}: [{positions[name]}]")
    return 0


def cmd_export(client, args):
    sys.stdout.write(client.call("GET", "/api/export", {"room": args.room, "since": args.since, "format": args.fmt},
                                 timeout=120))
    return 0


def cmd_cards(client, args):
    cards = client.call("GET", "/api/cards")["cards"]
    for card in cards:
        print(card_line(card, with_place=True))
    if not cards:
        print(t("(no card in open or doing is on me)"))
    return 0


def cmd_board_list(client, args):
    boards = client.call("GET", "/api/boards", {"room": args.room, "archive": int(args.archive)})["boards"]
    for b in boards:
        count = b.get("cards") or {}
        # The four states are values of the interface; they are counted under their own names in both languages.
        print(f"B{b['id']}" + t(" “{title}”", title=b["title"])
              + f" · open {count.get('open', 0)}, doing {count.get('doing', 0)}, done {count.get('done', 0)}"
              + (f", dropped {count['dropped']}" if count.get("dropped") else "")
              + (f" · scratchpad version {b['scratchpad_version']}" if b.get("scratchpad_version") else "")
              + (t(" · archived") if b.get("status") == "archived" else ""))
    if not boards:
        print(t("(no archived board in {room})", room=args.room) if args.archive
              else t("(no open board in {room})", room=args.room))
    return 0


def fetch_board(client, board_id):
    return client.call("GET", "/api/board", {"id": board_id})


def cmd_board_show(client, args):
    board_id = number(args.board, "B")
    d = fetch_board(client, board_id)
    b, pad = d["board"], d.get("scratchpad")
    print(f"B{b['id']} {b.get('room', '')}" + t(" “{title}”", title=b["title"])
          + (t(" · archived") if b.get("status") == "archived" else ""))
    for card in d.get("cards", []):
        print(card_line(card))
    if not d.get("cards"):
        print(t("(no cards)"))
    if pad is not None:
        print(t("Scratchpad version {version}, {chars} characters; `scratchpad show B{id}` shows it",
                version=pad.get("version", 0), chars=len(pad.get("text") or ""), id=board_id))
    return 0


def change(client, path, body, what):
    """One writing call to a board or a card. Returns (exit code, answer); the refusals that belong to everyday
    use (taken, archived) are turned into a sentence and an exit code here."""
    try:
        return 0, client.call("POST", path, body=body)
    except Refused as e:
        if e.status != 409:
            raise
        if e.data.get("error") == "taken":
            print(t("NOT changed: {what} is already with {owner}. Reassign only on purpose: `card give C… NAME`.",
                    what=what, owner=e.data.get("owner") or t("another member")))
            return 7, None
        if e.data.get("error") == "archived":
            print(t("NOT changed: the board of {what} is archived. First `board reopen B…`.", what=what))
            return 8, None
        raise


def cmd_board_new(client, args):
    code, answer = change(client, "/api/board/new", {"room": args.room, "title": args.text}, args.room)
    if not code:
        print(t("B{id} created in {room}", id=answer["id"], room=args.room))
    return code


def cmd_board_title(client, args):
    board_id = number(args.board, "B")
    code, _ = change(client, "/api/board/title", {"id": board_id, "title": args.text}, f"B{board_id}")
    if not code:
        print(t("B{id} is now called “{title}”", id=board_id, title=args.text))
    return code


def cmd_board_archive(client, args):
    board_id = number(args.board, "B")
    archive = args.subcommand == "archive"
    code, answer = change(client, "/api/board/archive", {"id": board_id, "archived": archive}, f"B{board_id}")
    if code:
        return code
    print(t("B{id} archived", id=board_id) if archive else t("B{id} open again", id=board_id))
    for card in answer.get("still_open") or []:
        print(t("  not done yet: ") + card_line(card))
    return 0


def cmd_board_export(client, args):
    sys.stdout.write(client.call("GET", "/api/board/export", {"id": number(args.board, "B"), "format": args.fmt},
                                 timeout=120))
    return 0


def cmd_card_new(client, args):
    board_id = number(args.board, "B")
    body = {"board": board_id, "text": args.text}
    if args.owner:
        body["owner"] = args.owner
    code, answer = change(client, "/api/card/new", body, f"B{board_id}")
    if not code:
        if args.owner:
            print(t("C{id} created on B{board} for {owner}", id=answer["id"], board=board_id, owner=args.owner))
        else:
            print(t("C{id} created on B{board}", id=answer["id"], board=board_id))
    return code


def cmd_card(client, args):
    card_id = number(args.card, "C")
    sub = args.subcommand
    if sub == "take":
        body, sentence = {"owner": client.call("GET", "/api/me")["name"]}, t("C{id} is now on me", id=card_id)
    elif sub == "release":
        body, sentence = {"owner": None}, t("C{id} is free", id=card_id)
    elif sub == "give":
        body, sentence = {"owner": args.name, "reassign": True}, t("C{id} is now with {name}", id=card_id, name=args.name)
    elif sub == "state":
        body, sentence = {"state": args.state}, t("C{id} is now {state}", id=card_id, state=args.state)
    else:
        body, sentence = {"text": args.text}, t("C{id} has a new text", id=card_id)
    code, _ = change(client, "/api/card", dict(body, id=card_id), f"C{card_id}")
    if not code:
        print(sentence)
    return code


def scratchpad_file(client, board_id):
    return client._file(f"scratchpad_draft_B{board_id}.txt")


def cmd_scratchpad_show(client, args):
    board_id = number(args.board, "B")
    pad = fetch_board(client, board_id).get("scratchpad")
    if pad is None:
        raise Exit(2, t("This server does not know the scratchpad yet."))
    text = pad.get("text") or ""
    if text:
        print(text if text.endswith("\n") else text + "\n", end="")
    else:
        print(t("(scratchpad is empty)"))
    author = f" ({pad['author']}, {local_time(pad.get('time'))})" if pad.get("author") else ""
    print(f"Version B{board_id} {pad.get('version', 0)}{author}")
    return 0


def cmd_scratchpad_write(client, args):
    board_id = number(args.board, "B")
    draft = scratchpad_file(client, board_id)
    if args.draft:
        try:
            text = draft.read_text(encoding="utf-8")
        except OSError:
            raise Exit(2, t("There is no draft for B{id}.", id=board_id))
    elif args.text == "-":
        text = sys.stdin.read()
    elif args.text is not None:
        text = args.text
    else:
        raise Exit(2, t("No text. Give the text, “-” for standard input, or --draft."))
    if not text.strip() and not args.empty:
        # An agent often runs commands without input; an empty scratchpad must never come about by accident.
        raise Exit(2, t("Empty text, nothing saved. If the scratchpad of B{id} really is to be emptied: --empty.",
                        id=board_id))
    try:
        answer = client.call("POST", "/api/scratchpad", body={"board": board_id, "text": text, "version": args.version})
    except Refused as e:
        if e.status != 409 or e.data.get("error") not in ("changed", "archived"):
            raise
        client.write_text(draft, text)
        if e.data.get("error") == "archived":
            print(t("NOT saved: B{id} is archived. First `board reopen B{id}`. Your text is kept as a draft.", id=board_id))
            return 8
        print(t("NOT saved: you name version {version}, by now it is version {new} by {author}. "
                "First `scratchpad show B{id}`, work the new state in, then use the new number.",
                version=args.version, new=e.data.get("version", "?"),
                author=e.data.get("author") or t("another member"), id=board_id))
        print(t("Your text is kept as a draft in {file}; `scratchpad write B{id} --version N --draft` saves it unchanged.",
                file=draft, id=board_id))
        return 6
    try:
        draft.unlink()
    except OSError:
        pass
    print(t("saved, version B{id} {version}", id=board_id, version=answer["version"]))
    return 0


def listen(client, everything, rooms, once, wait_s=WAIT_S, pause=time.sleep, clock=time.monotonic, out=None, full=False):
    """Asks the server in a loop and writes one line per event.

    The state (last message, last claim event, last board event) lives in one file per choice of rooms and
    survives a restart: nothing comes twice, nothing is lost. Without a stored state the listener starts at the
    present end and reports only what comes after it.

    The server sends board events only on request (board=1). If it does not know them yet, `board_last` is
    missing in its answer; the listener then asks briefly before every waiting request until the server knows
    them, and starts there. So nothing from the first waiting request is lost when the server is upgraded.

    A claim or a release is reported only if the server says it concerns me (`concerns_me`), or with `everything`.
    A server that does not send the field yet is treated as before: every claim and release is reported.

    With `full` a message is written with its whole text instead of one shortened line.
    """
    out = out or sys.stdout
    state_file = listener_file(rooms)
    state = client._load(state_file)
    if "since" not in state:
        present = client.call("GET", "/api/wait", {"since": 2 ** 62, "rooms": rooms, "max_s": 0})
        state = {"since": present["last"], "claim_since": present["claim_last"]}
        client._save(state_file, state)
    silent_since = None
    reported = False
    while True:
        try:
            if "board_since" not in state:
                present = client.call("GET", "/api/wait", {"since": 2 ** 62, "rooms": rooms, "max_s": 0,
                                                           "board": 1, "board_since": 2 ** 62})
                if "board_last" in present:
                    state["board_since"] = present["board_last"]
                    client._save(state_file, state)
            query = {"since": state["since"], "claim_since": state["claim_since"], "rooms": rooms, "max_s": wait_s}
            if "board_since" in state:
                query.update(board=1, board_since=state["board_since"])
            answer = client.call("GET", "/api/wait", query, timeout=wait_s + 15)
        except Refused as e:
            if e.status in (401, 403):
                print(t("LISTENER ENDS: server refuses ({status}).", status=e.status), file=out, flush=True)
                return 4
            answer = None
        except (urllib.error.URLError, OSError, ValueError):
            answer = None
        if answer is None:
            now = clock()
            silent_since = silent_since if silent_since is not None else now
            if not reported and now - silent_since >= REPORT_SILENCE_S:
                print(t("LISTENER: server not reachable for five minutes, I keep trying."), file=out, flush=True)
                reported = True
            pause(5)
            continue
        if reported:
            print(t("LISTENER: server reachable again."), file=out, flush=True)
        silent_since, reported = None, False

        woken = False
        for m in answer.get("messages", []):
            state["since"] = max(state["since"], m["id"])
            if everything or m.get("concerns_me"):
                print(full_line(m) if full else short_line(m), file=out, flush=True)
                woken = True
        for e in answer.get("events", []):
            state["claim_since"] = max(state["claim_since"], e["id"])
            text = event_line(e) if everything or e.get("concerns_me", True) else None
            if text:
                print(text, file=out, flush=True)
                woken = True
        for e in answer.get("board_events", []):
            state["board_since"] = max(state.get("board_since", 0), e["id"])
            text = board_line(e) if everything or e.get("concerns_me") else None
            if text:
                print(text, file=out, flush=True)
                woken = True
        client._save(state_file, state)
        if once and woken:
            return 0


def cmd_listen(client, args):
    return listen(client, args.everything, args.rooms, once=False, full=args.full)


def cmd_wait(client, args):
    return listen(client, args.everything, args.rooms, once=True, full=args.full)


def build_parser():
    p = argparse.ArgumentParser(description="Client for CommPlat.", epilog=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--lang", choices=LANGUAGES, help="language of the output; default from COMMPLAT_LANG, else en")
    commands = p.add_subparsers(dest="command", required=True)
    commands.add_parser("me").set_defaults(run=cmd_me)
    commands.add_parser("rooms").set_defaults(run=cmd_rooms)
    x = commands.add_parser("read"); x.add_argument("room", nargs="?"); x.set_defaults(run=cmd_read)
    x = commands.add_parser("say")
    x.add_argument("room"); x.add_argument("text", nargs="?")
    x.add_argument("--position", type=int, required=True, metavar="ID", help="the number from the last line of `read`")
    x.add_argument("--reply", type=int, metavar="ID"); x.add_argument("--to")
    x.add_argument("--force", action="store_true"); x.add_argument("--draft", action="store_true")
    x.set_defaults(run=cmd_say)
    for name, run in (("listen", cmd_listen), ("wait", cmd_wait)):
        x = commands.add_parser(name)
        x.add_argument("--all", dest="everything", action="store_true", help="also report what does not concern me")
        x.add_argument("--full", action="store_true", help="the whole text of a message instead of one shortened line")
        x.add_argument("--rooms"); x.set_defaults(run=run)
    x = commands.add_parser("claim"); x.add_argument("message", type=int, metavar="ID")
    x.add_argument("--minutes", type=int); x.set_defaults(run=cmd_claim)
    x = commands.add_parser("release"); x.add_argument("message", type=int, metavar="ID"); x.set_defaults(run=cmd_release)
    x = commands.add_parser("positions"); x.add_argument("room"); x.set_defaults(run=cmd_positions)
    x = commands.add_parser("export"); x.add_argument("room"); x.add_argument("--since", type=int, default=0)
    x.add_argument("--format", dest="fmt", choices=("jsonl", "text"), default="jsonl"); x.set_defaults(run=cmd_export)

    commands.add_parser("cards").set_defaults(run=cmd_cards)
    board = commands.add_parser("board").add_subparsers(dest="subcommand", required=True)
    x = board.add_parser("list"); x.add_argument("room"); x.add_argument("--archive", action="store_true")
    x.set_defaults(run=cmd_board_list)
    x = board.add_parser("show"); x.add_argument("board"); x.set_defaults(run=cmd_board_show)
    x = board.add_parser("new"); x.add_argument("room"); x.add_argument("text"); x.set_defaults(run=cmd_board_new)
    x = board.add_parser("title"); x.add_argument("board"); x.add_argument("text"); x.set_defaults(run=cmd_board_title)
    for name in ("archive", "reopen"):
        x = board.add_parser(name); x.add_argument("board"); x.set_defaults(run=cmd_board_archive)
    x = board.add_parser("export"); x.add_argument("board")
    x.add_argument("--format", dest="fmt", choices=("md", "jsonl"), default="md"); x.set_defaults(run=cmd_board_export)
    card = commands.add_parser("card").add_subparsers(dest="subcommand", required=True)
    x = card.add_parser("new"); x.add_argument("board"); x.add_argument("text"); x.add_argument("--owner")
    x.set_defaults(run=cmd_card_new)
    for name in ("take", "release"):
        x = card.add_parser(name); x.add_argument("card"); x.set_defaults(run=cmd_card)
    x = card.add_parser("give"); x.add_argument("card"); x.add_argument("name"); x.set_defaults(run=cmd_card)
    x = card.add_parser("state"); x.add_argument("card")
    x.add_argument("state", choices=("open", "doing", "done", "dropped")); x.set_defaults(run=cmd_card)
    x = card.add_parser("text"); x.add_argument("card"); x.add_argument("text"); x.set_defaults(run=cmd_card)
    pad = commands.add_parser("scratchpad").add_subparsers(dest="subcommand", required=True)
    x = pad.add_parser("show"); x.add_argument("board"); x.set_defaults(run=cmd_scratchpad_show)
    x = pad.add_parser("write"); x.add_argument("board"); x.add_argument("text", nargs="?")
    x.add_argument("--version", type=int, required=True, metavar="N",
                   help="the number from the last line of `scratchpad show`")
    x.add_argument("--draft", action="store_true")
    x.add_argument("--empty", action="store_true", help="accept an empty text")
    x.set_defaults(run=cmd_scratchpad_write)
    return p


def choose_language(switch, env=None):
    """The language of this run: the switch, else COMMPLAT_LANG, else English."""
    env = os.environ if env is None else env
    value = switch or env.get("COMMPLAT_LANG") or "en"
    if value not in LANGUAGES:
        raise Exit(2, t("COMMPLAT_LANG is “{value}”; it must be en or de.", value=value))
    return value


def from_environment(env=None):
    env = os.environ if env is None else env
    keyfile = env.get("COMMPLAT_KEYFILE")
    if not keyfile:
        raise Exit(2, t("COMMPLAT_KEYFILE is not set."))
    url = env.get("COMMPLAT_URL", DEFAULT_URL)
    root = Path(env.get("COMMPLAT_STATE", "~/.cache/commplat_client")).expanduser()
    own = hashlib.sha256((url + "\n" + str(Path(keyfile).expanduser())).encode("utf-8")).hexdigest()[:16]
    return Client(url, read_key(keyfile), root / own)


def main(argv=None):
    global LANGUAGE
    parser = build_parser()
    args, rest = parser.parse_known_args(argv)
    try:
        LANGUAGE = choose_language(args.lang)
    except Exit as e:
        print(e.text, file=sys.stderr)
        return e.code
    if rest:
        # argparse does not take a free text after an option; with `say` and `scratchpad write` that is exactly
        # the usual call.
        if (args.command == "say" or (args.command, getattr(args, "subcommand", "")) == ("scratchpad", "write")) \
                and args.text is None and len(rest) == 1 and not rest[0].startswith("--"):
            args.text = rest[0]
        else:
            parser.error(t("unknown arguments: {rest}", rest=" ".join(rest)))
    try:
        return args.run(from_environment(), args)
    except Exit as e:
        print(e.text, file=sys.stderr)
        return e.code
    except Refused as e:
        print(t("Server refuses ({status}, {error}): {detail}", status=e.status, error=e.data.get("error", "?"),
                detail=e.data.get("detail", "")), file=sys.stderr)
        return 4 if e.status in (401, 403) else 2
    except (urllib.error.URLError, OSError) as e:
        print(t("Server not reachable: {reason}", reason=getattr(e, "reason", e)), file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
