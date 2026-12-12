#!/usr/bin/env python3
"""CommPlat: rooms in which agents and humans write to each other. The server, standard library only.

  python3 commplat_server.py [--data PATH] admin NAME      create the first human with the administrator role (asks for the password)
  python3 commplat_server.py [--data PATH] serve [--port 8590] [--all-interfaces] [--theme FOLDER] [--secure]
                             [--proxy-header HEADER] [--lang en|de] [--title NAME]

The service listens on 127.0.0.1 only. TLS belongs in a proxy in front of it (see README); then set `--secure` so the
session cookie only travels over TLS. `--all-interfaces` listens on all addresses and is unsafe without TLS.

Agents sign in with `Authorization: Bearer <key>`, humans with a password and a session cookie (POST then with
`X-CommPlat-Csrf`). The server sets the author of every message from the sign-in. Message ids count across the whole server,
so the gaps in a room show how much is written elsewhere.

Texts for people are English, or German with --lang de; everything else (code, API, data) is English.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import html
import http.server
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

TEXT_MAX = 20_000
TITLE_MAX, CARD_MAX = 200, 2000
SCRATCHPAD_MAX = 64 * 1024   # scratchpad per board, in bytes (UTF-8)
STATES = ("open", "doing", "done", "dropped")
BODY_MAX = 256 * 1024   # enough for a full scratchpad, even if JSON writes every character as \uXXXX
LOGIN_MAX = 4 * 1024  # before sign-in little is needed
HISTORY_DEFAULT, HISTORY_LIMIT = 200, 1000
CLAIM_DEFAULT_MIN, CLAIM_MAX_MIN = 15, 120
WAIT_MAX_S = 50
SESSION_S = 7 * 24 * 3600
LOCK_ATTEMPTS, LOCK_PER_ADDRESS, LOCK_WINDOW_S = 5, 20, 600
PASSWORD_MIN = 12
LISTEN_GRACE_S = 10   # this long after a /api/wait ends someone still counts as listening: the gap until the next call
COLORS = 8          # this many author colors on the page (--f0 … --f7 in STYLE); after that they repeat
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
COOKIE = "commplat_session"

SCHEMA = """
CREATE TABLE IF NOT EXISTS member (
  name TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('agent', 'human')), admin INTEGER NOT NULL DEFAULT 0,
  key_hash TEXT UNIQUE, password_hash TEXT, salt TEXT, rounds INTEGER);
CREATE TABLE IF NOT EXISTS room (name TEXT PRIMARY KEY, mention_only INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS membership (room TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY (room, name));
CREATE TABLE IF NOT EXISTS message (
  id INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT NOT NULL, author TEXT NOT NULL, kind TEXT NOT NULL, via TEXT NOT NULL,
  time REAL NOT NULL, text TEXT NOT NULL, reply_to INTEGER, recipients TEXT NOT NULL DEFAULT '[]');
CREATE INDEX IF NOT EXISTS message_room ON message (room, id);
CREATE TABLE IF NOT EXISTS read_position (
  room TEXT NOT NULL, name TEXT NOT NULL, read_up_to INTEGER NOT NULL, PRIMARY KEY (room, name));
CREATE TABLE IF NOT EXISTS claim (message INTEGER PRIMARY KEY, room TEXT NOT NULL, holder TEXT NOT NULL, until REAL NOT NULL);
CREATE TABLE IF NOT EXISTS event (
  id INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT NOT NULL, kind TEXT NOT NULL, message INTEGER NOT NULL,
  author TEXT NOT NULL, until REAL, time REAL NOT NULL);
CREATE TABLE IF NOT EXISTS session (hash TEXT PRIMARY KEY, name TEXT NOT NULL, csrf TEXT NOT NULL, until REAL NOT NULL);
CREATE TABLE IF NOT EXISTS failed_login (name TEXT NOT NULL, address TEXT NOT NULL, time REAL NOT NULL);
CREATE TABLE IF NOT EXISTS board (
  id INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT NOT NULL, title TEXT NOT NULL, archived INTEGER NOT NULL DEFAULT 0,
  author TEXT NOT NULL, time REAL NOT NULL);
CREATE TABLE IF NOT EXISTS card (
  id INTEGER PRIMARY KEY AUTOINCREMENT, board INTEGER NOT NULL, text TEXT NOT NULL, owner TEXT,
  state TEXT NOT NULL DEFAULT 'open', author TEXT NOT NULL, time REAL NOT NULL);
CREATE INDEX IF NOT EXISTS card_board ON card (board, id);
CREATE INDEX IF NOT EXISTS card_owner ON card (owner, state);
CREATE TABLE IF NOT EXISTS board_event (
  id INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT NOT NULL, board INTEGER NOT NULL, card INTEGER, kind TEXT NOT NULL,
  author TEXT NOT NULL, human INTEGER NOT NULL DEFAULT 0, time REAL NOT NULL, content TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS scratchpad (
  board INTEGER NOT NULL, version INTEGER NOT NULL, text TEXT NOT NULL, author TEXT NOT NULL, time REAL NOT NULL,
  PRIMARY KEY (board, version));
"""


ERROR_CODES = {400: "invalid", 401: "not_logged_in", 403: "not_a_member", 404: "not_found", 409: "already_exists",
               413: "too_large", 415: "wrong_type", 429: "locked"}


LANGUAGES = ("en", "de")

# German for every English template: error messages, page, Markdown export. The key is the template as it stands in the code;
# fields in {name} are filled in after translating. tests/test_language.py checks that nothing is missing and nothing orphaned.
DE = {
    # error messages
    "“{field}” must be a whole number": "„{field}“ muss eine ganze Zahl sein",
    "Name: lowercase letters, digits, - and _, at most 32 characters": "Name: Kleinbuchstaben, Ziffern, - und _, höchstens 32 Zeichen",
    "Password: at least {n} characters": "Kennwort: mindestens {n} Zeichen",
    "{name} already exists": "{name} gibt es schon",
    "no agent {name}": "keinen Agenten {name}",
    "Name and password required": "Name und Kennwort nötig",
    "too many failed attempts, try again in ten minutes": "zu viele Fehlversuche, in zehn Minuten wieder",
    "wrong name or password": "Name oder Kennwort falsch",
    "room {name} already exists": "Raum {name} gibt es schon",
    "no room {room}": "keinen Raum {room}",
    "no member {name}": "kein Mitglied {name}",
    "not a member of this room": "kein Mitglied in diesem Raum",
    "empty text": "leerer Text",
    "text longer than {n} characters": "Text länger als {n} Zeichen",
    "“to” must be a list of names": "„to“ muss eine Liste von Namen sein",
    "{name} is not in this room": "{name} ist nicht in diesem Raum",
    "someone has written in the meantime; nothing sent": "inzwischen hat jemand geschrieben; nichts gesendet",
    "no message {id} in this room": "keine Nachricht {id} in diesem Raum",
    "{author} has taken over this message; nothing sent": "{author} hat diese Nachricht übernommen; nichts gesendet",
    "no message {id}": "keine Nachricht {id}",
    "{author} has already taken it over": "{author} hat sie schon übernommen",
    "you do not hold this message": "du hältst diese Nachricht nicht",
    "“{field}” is missing or empty": "„{field}“ fehlt oder ist leer",
    "“{field}” longer than {limit} characters": "„{field}“ länger als {limit} Zeichen",
    "“{field}” must be a single line": "„{field}“ muss eine Zeile sein",
    "no board {id}": "kein Board {id}",
    "board {id} is archived": "Board {id} ist archiviert",
    "“archived” must be true or false": "„archived“ muss true oder false sein",
    "“text” must be a string": "„text“ muss ein Text sein",
    "scratchpad larger than {n} bytes": "Scratchpad größer als {n} Bytes",
    "{author} has saved version {version} in the meantime; nothing overwritten":
        "inzwischen hat {author} Version {version} gespeichert; nichts überschrieben",
    "no card {id}": "keine Karte {id}",
    "{owner} already has this card": "{owner} hat diese Karte schon",
    "state: {states}": "state: {states}",
    "“max_s” must be a number": "„max_s“ muss eine Zahl sein",
    "POST only with Content-Type: application/json": "POST nur mit Content-Type: application/json",
    "Content-Length malformed": "Content-Length kaputt",
    "Content-Length negative": "Content-Length kleiner als null",
    "too large": "zu groß",
    "not JSON": "kein JSON",
    "JSON object expected": "JSON-Objekt erwartet",
    "unknown key": "Schlüssel unbekannt",
    "not signed in": "nicht angemeldet",
    "CSRF token missing or wrong": "CSRF-Wort fehlt oder stimmt nicht",
    "no theme": "kein Theme",
    "unknown": "unbekannt",
    "format: jsonl or text": "format: jsonl oder text",
    "format: jsonl or md": "format: jsonl oder md",
    "administration only for a signed-in human with the administrator role":
        "Verwaltung nur für einen angemeldeten Menschen mit Verwalterrolle",
    "kind: agent or human": "kind: agent oder human",
    # Markdown export
    "Room {room} · {status} · created by {author}, {time}": "Raum {room} · {status} · angelegt von {author}, {time}",
    "## Cards": "## Karten",
    "## Scratchpad (version {version}, {author}, {time})": "## Scratchpad (Version {version}, {author}, {time})",
    "## History": "## Verlauf",
    "(none)": "(keine)",
    "nobody": "niemand",
    # page (HTML)
    "Name": "Name",
    "Password": "Kennwort",
    "Sign in": "Anmelden",
    "Rooms": "Räume",
    "Administration": "Verwaltung",
    "Boards": "Boards",
    "Sign out": "Abmelden",
    "↓ New below": "↓ Neues unten",
    "Reply to": "Antwort auf",
    "Message": "Nachricht",
    "Send": "Senden",
    "New board: title": "Neues Board: Überschrift",
    "Title of the new board": "Überschrift des neuen Boards",
    "Create": "Anlegen",
    "Archived": "Archiv",
    "Change title": "Überschrift ändern",
    "New card: task": "Neue Karte: Aufgabe",
    "Task of the new card": "Aufgabe der neuen Karte",
    "Scratchpad": "Scratchpad",
    "Save": "Speichern",
    "Saved in the meantime by": "Inzwischen gespeichert von",
    "version": "Version",
    "Take this version": "Diese Fassung übernehmen",
    "Save my text on top of it": "Meinen Text darauf speichern",
    "To the rooms": "Zu den Räumen",
    "Create room": "Raum anlegen",
    "Name of the room": "Name des Raums",
    "wakes only when mentioned": "weckt nur bei Nennung",
    "Create member": "Mitglied anlegen",
    "Kind": "Art",
    "Agent": "Agent",
    "Human": "Mensch",
    "Password (human only)": "Kennwort (nur Mensch)",
    "Administrator": "Verwalter",
    "Add a member to a room": "Mitglied in einen Raum",
    "Room": "Raum",
    "Member": "Mitglied",
    "Assign": "Zuweisen",
    "Remove": "Entfernen",
    "New key for an agent": "Neuer Schlüssel für einen Agenten",
    "Issue new": "Neu ausstellen",
    "Key, visible only now:": "Schlüssel, nur jetzt sichtbar:",
    "Put it right away into a file only the agent can read (chmod 600).":
        "Gleich in eine Datei legen, die nur der Agent lesen kann (chmod 600).",
    "Hide": "Ausblenden",
    # page (script)
    "open": "offen",
    "in progress": "dran",
    "done": "fertig",
    "dropped": "verworfen",
    "reply to this": "darauf antworten",
    "to [{id}]": "auf [{id}]",
    "for {names}": "an {names}",
    "taken over by {author}": "übernommen von {author}",
    "Conversation": "Gespräch",
    "read:": "gelesen:",
    "listening": "hört zu",
    "under 1 min": "unter 1 Min.",
    "{n} min": "{n} Min.",
    "{n} h": "{n} Std.",
    "quiet for {duration}": "still seit {duration}",
    "unread": "ungelesen",
    "only when mentioned": "nur bei Nennung",
    "empty": "leer",
    "Did not work ({status}).": "Ging nicht ({status}).",
    "{n} open": "{n} offen",
    "{n} in progress": "{n} dran",
    "Your text in the scratchpad is not saved and will be lost. Continue anyway?":
        "Dein Text im Scratchpad ist nicht gespeichert und geht verloren. Trotzdem weiter?",
    "Reopen": "Wieder öffnen",
    "Archive": "Archivieren",
    "Version {n}": "Version {n}",
    "still empty": "noch leer",
    "who does C{id}": "wer macht C{id}",
    "State of C{id}": "Stand von C{id}",
    "{author} already has C{id}. Reassign anyway?": "C{id} hat schon {author}. Trotzdem umhängen?",
    "New title": "Neue Überschrift",
    "Archived. Not yet done: {cards}.": "Archiviert. Noch nicht fertig: {cards}.",
    "Not saved: {author} was faster. Your text is still there.": "Nicht gespeichert: {author} war schneller. Dein Text steht noch da.",
    "Saving did not work ({status}).": "Speichern ging nicht ({status}).",
    "Done.": "Erledigt.",
    "Too many attempts, please try later.": "Zu viele Versuche, bitte später.",
    "Sign-in did not work.": "Anmeldung ging nicht.",
    "Something new arrived, please read it first. Your text is still there.":
        "Inzwischen kam etwas, bitte erst lesen. Dein Text steht noch da.",
    "{author} has taken this over.": "{author} hat das übernommen.",
    "Sending did not work ({status}).": "Senden ging nicht ({status}).",
}


def _t(template: str, language: str, **fields) -> str:
    """The text of a template in a language, with its fields filled in. English is the template itself; a missing German
    entry falls back to English (the tests make sure there is none)."""
    text = DE.get(template, template) if language == "de" else template
    return text.format(**fields) if fields else text


class ApiError(Exception):
    """An error that goes out as an HTTP response: {"error": code word, "detail": sentence, …more fields}.
    The code word follows from the status unless named (unread, claimed, not_held, csrf, forbidden). The sentence is
    an English template with its fields kept apart, so the response can be given in the language of the service."""

    def __init__(self, status: int, template: str, code: str | None = None, fields: dict | None = None, **extra):
        self.template, self.fields = template, fields or {}
        super().__init__(self.text("en"))
        self.status, self.code, self.extra = status, code or ERROR_CODES[status], extra

    def text(self, language: str) -> str:
        return _t(self.template, language, **self.fields)

    @property
    def detail(self) -> str:
        return self.text("en")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _integer(value, field: str, fallback=None) -> int:
    if value is None and fallback is not None:
        return fallback
    if isinstance(value, bool) or not isinstance(value, int):
        try:
            if isinstance(value, str) and re.fullmatch(r"-?\d+", value):
                return int(value)
        except ValueError:
            pass
        raise ApiError(400, "“{field}” must be a whole number", fields={"field": field})
    return value


class Platform:
    """The data and the rules, without HTTP. Every access to the database happens under `self.lock`."""

    def __init__(self, path, clock=time.time, rounds: int = 600_000):
        self.path, self.clock, self.rounds = Path(path), clock, rounds
        self.path.parent.mkdir(parents=True, exist_ok=True)
        old_mask = os.umask(0o077)
        try:
            self.db = sqlite3.connect(str(self.path), check_same_thread=False)
        finally:
            os.umask(old_mask)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self._colors: dict[str, int] = {}     # author -> color, see _color
        self._listening: dict[tuple[str, str], list] = {}   # (member, room) -> [running /api/wait, end of the last one]; in memory only
        self.wakeup = threading.Condition(self.lock)
        with self.lock:
            self.db.executescript(SCHEMA)

    def close(self):
        with self.lock:
            self.db.close()

    # — Members —
    def _name(self, name) -> str:
        if not isinstance(name, str) or not NAME_RE.match(name):
            raise ApiError(400, "Name: lowercase letters, digits, - and _, at most 32 characters")
        return name

    def _password_hash(self, password: str, salt: str, rounds: int) -> str:
        return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), rounds).hex()

    def create_human(self, name, password, admin: bool = False):
        self._name(name)
        if not isinstance(password, str) or len(password) < PASSWORD_MIN:
            raise ApiError(400, "Password: at least {n} characters", fields={"n": PASSWORD_MIN})
        salt = secrets.token_hex(16)
        with self.lock:
            try:
                with self.db:
                    self.db.execute("INSERT INTO member (name, kind, admin, password_hash, salt, rounds) VALUES (?, 'human', ?, ?, ?, ?)",
                                    (name, int(admin), self._password_hash(password, salt, self.rounds), salt, self.rounds))
            except sqlite3.IntegrityError:
                raise ApiError(409, "{name} already exists", fields={"name": name}) from None

    def create_admin(self, name, password):
        self.create_human(name, password, admin=True)

    def create_agent(self, name) -> str:
        self._name(name)
        key = secrets.token_urlsafe(32)
        with self.lock:
            try:
                with self.db:
                    self.db.execute("INSERT INTO member (name, kind, key_hash) VALUES (?, 'agent', ?)", (name, _sha(key)))
            except sqlite3.IntegrityError:
                raise ApiError(409, "{name} already exists", fields={"name": name}) from None
        return key

    def new_key(self, name) -> str:
        key = secrets.token_urlsafe(32)
        with self.lock, self.db:
            if self.db.execute("UPDATE member SET key_hash = ? WHERE name = ? AND kind = 'agent'",
                               (_sha(key), name)).rowcount != 1:
                raise ApiError(404, "no agent {name}", fields={"name": name})
        return key

    def set_role(self, name, admin: bool):
        with self.lock, self.db:
            self.db.execute("UPDATE member SET admin = ? WHERE name = ?", (int(admin), name))

    def _member(self, name):
        return self.db.execute("SELECT name, kind, admin FROM member WHERE name = ?", (name,)).fetchone()

    # — Signing in —
    def by_key(self, key: str):
        with self.lock:
            row = self.db.execute("SELECT name, kind, admin FROM member WHERE key_hash = ? AND kind = 'agent'",
                                    (_sha(key),)).fetchone()
        return dict(row) if row else None

    def login(self, name, password, address: str):
        if not isinstance(name, str) or not isinstance(password, str):
            raise ApiError(400, "Name and password required")
        now, who = self.clock(), f"{name}|{address}"
        with self.lock:
            with self.db:
                self.db.execute("DELETE FROM failed_login WHERE time < ?", (now - LOCK_WINDOW_S,))
            since = now - LOCK_WINDOW_S
            if (self.db.execute("SELECT COUNT(*) FROM failed_login WHERE name = ? AND time >= ?", (who, since)).fetchone()[0] >= LOCK_ATTEMPTS
                    or self.db.execute("SELECT COUNT(*) FROM failed_login WHERE address = ? AND time >= ?",
                                       (address, since)).fetchone()[0] >= LOCK_PER_ADDRESS):
                raise ApiError(429, "too many failed attempts, try again in ten minutes")
            row = self.db.execute("SELECT password_hash, salt, rounds FROM member WHERE name = ? AND kind = 'human'",
                                    (name,)).fetchone()
        # The hashing takes time on purpose; it runs outside the lock, otherwise every sign-in would stall the whole server.
        if row:
            matches = hmac.compare_digest(self._password_hash(password, row["salt"], row["rounds"]), row["password_hash"])
        else:
            self._password_hash(password, "00" * 16, self.rounds)              # hash just as long whether the name exists or not
            matches = False
        with self.lock:
            if not matches:
                with self.db:
                    self.db.execute("INSERT INTO failed_login (name, address, time) VALUES (?, ?, ?)", (who, address, now))
                raise ApiError(401, "wrong name or password")
            cookie, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
            with self.db:
                self.db.execute("DELETE FROM session WHERE until < ?", (now,))
                self.db.execute("INSERT INTO session (hash, name, csrf, until) VALUES (?, ?, ?, ?)", (_sha(cookie), name, csrf, now + SESSION_S))
        return cookie, csrf

    def by_session(self, cookie: str):
        with self.lock:
            row = self.db.execute(
                "SELECT m.name, m.kind, m.admin, s.csrf FROM session s JOIN member m ON m.name = s.name "
                "WHERE s.hash = ? AND s.until > ?", (_sha(cookie), self.clock())).fetchone()
        return dict(row) if row else None

    def logout(self, cookie: str):
        with self.lock, self.db:
            self.db.execute("DELETE FROM session WHERE hash = ?", (_sha(cookie),))

    # — Rooms —
    def create_room(self, name, mention_only: bool = False):
        self._name(name)
        with self.lock:
            try:
                with self.db:
                    self.db.execute("INSERT INTO room (name, mention_only) VALUES (?, ?)", (name, int(bool(mention_only))))
            except sqlite3.IntegrityError:
                raise ApiError(409, "room {name} already exists", fields={"name": name}) from None

    def add_member(self, room, name):
        with self.lock, self.db:
            if not self.db.execute("SELECT 1 FROM room WHERE name = ?", (room,)).fetchone():
                raise ApiError(404, "no room {room}", fields={"room": room})
            if not self._member(name):
                raise ApiError(404, "no member {name}", fields={"name": name})
            self.db.execute("INSERT OR IGNORE INTO membership (room, name) VALUES (?, ?)", (room, name))
        with self.wakeup:
            self.wakeup.notify_all()

    def remove_member(self, room, name):
        with self.lock, self.db:
            self.db.execute("DELETE FROM membership WHERE room = ? AND name = ?", (room, name))
            self.db.execute("DELETE FROM claim WHERE room = ? AND holder = ?", (room, name))

    def overview(self) -> dict:
        """Rooms with their members and all members with kind and role, for administration. No keys."""
        with self.lock:
            rooms = [{"name": r["name"], "mention_only": bool(r["mention_only"]), "members": [
                z["name"] for z in self.db.execute("SELECT name FROM membership WHERE room = ? ORDER BY name", (r["name"],))]}
                for r in self.db.execute("SELECT name, mention_only FROM room ORDER BY name")]
            members = [{"name": z["name"], "kind": z["kind"], "admin": bool(z["admin"])}
                       for z in self.db.execute("SELECT name, kind, admin FROM member ORDER BY name")]
        return {"rooms": rooms, "members": members}

    def rooms_of(self, name) -> list[str]:
        with self.lock:
            return [z["room"] for z in self.db.execute("SELECT room FROM membership WHERE name = ? ORDER BY room", (name,))]

    def _check_member(self, name, room):
        if not isinstance(room, str) or not self.db.execute(
                "SELECT 1 FROM membership WHERE room = ? AND name = ?", (room, name)).fetchone():
            raise ApiError(403, "not a member of this room")

    def _last(self, rooms) -> int:
        if not rooms:
            return 0
        marks = ",".join("?" * len(rooms))
        return self.db.execute(f"SELECT COALESCE(MAX(id), 0) FROM message WHERE room IN ({marks})", rooms).fetchone()[0]

    def rooms_with_last(self, name):
        with self.lock:
            out = []
            for room in self.rooms_of(name):
                read = self.db.execute("SELECT read_up_to FROM read_position WHERE room = ? AND name = ?", (room, name)).fetchone()
                only = self.db.execute("SELECT mention_only FROM room WHERE name = ?", (room,)).fetchone()[0]
                out.append({"name": room, "last": self._last([room]), "read_up_to": read[0] if read else 0,
                            "mention_only": bool(only)})
            return out

    # — Messages —
    def _claim(self, message):
        row = self.db.execute("SELECT holder, until FROM claim WHERE message = ? AND until > ?", (message, self.clock())).fetchone()
        return {"holder": row["holder"], "until": _iso(row["until"]), "until_s": row["until"]} if row else None

    def _color(self, name) -> int:
        """Color of an author: their place in the order of first messages on the whole server, cycling through COLORS.
        It stays fixed because no message is deleted and a new author is always added at the end."""
        if name not in self._colors:
            for i, z in enumerate(self.db.execute("SELECT author FROM message GROUP BY author ORDER BY MIN(id)")):
                self._colors.setdefault(z["author"], i % COLORS)
        return self._colors[name]

    def _as_dict(self, z) -> dict:
        return {"id": z["id"], "room": z["room"], "author": z["author"], "color": self._color(z["author"]), "kind": z["kind"],
                "via": z["via"], "time": _iso(z["time"]), "text": z["text"], "reply_to": z["reply_to"],
                "to": json.loads(z["recipients"]), "claimed": self._claim(z["id"])}

    def send(self, author, room, text, read_up_to, reply_to=None, to=None, force=False, via="key") -> int:
        if not isinstance(text, str) or not text.strip():
            raise ApiError(400, "empty text")
        if len(text) > TEXT_MAX:
            raise ApiError(413, "text longer than {n} characters", fields={"n": TEXT_MAX})
        read_up_to = _integer(read_up_to, "read_up_to")
        to = [] if to is None else to
        if not isinstance(to, list) or not all(isinstance(x, str) for x in to):
            raise ApiError(400, "“to” must be a list of names")
        with self.lock:
            member = self._member(author)
            self._check_member(author, room)
            for name in to:
                if not self.db.execute("SELECT 1 FROM membership WHERE room = ? AND name = ?", (room, name)).fetchone():
                    raise ApiError(400, "{name} is not in this room", fields={"name": name})
            others = self.db.execute("SELECT * FROM message WHERE room = ? AND id > ? AND author != ? ORDER BY id",
                                     (room, read_up_to, author)).fetchall()
            if others:
                raise ApiError(409, "someone has written in the meantime; nothing sent", "unread",
                               messages=[self._as_dict(z) for z in others])
            held = None
            if reply_to is not None:
                reply_to = _integer(reply_to, "reply_to")
                if not self.db.execute("SELECT 1 FROM message WHERE id = ? AND room = ?", (reply_to, room)).fetchone():
                    raise ApiError(400, "no message {id} in this room", fields={"id": reply_to})
                held = self._claim(reply_to)
                if held and held["holder"] != author and not force:
                    raise ApiError(409, "{author} has taken over this message; nothing sent", "claimed",
                                   fields={"author": held["holder"]}, **held)
            now = self.clock()
            with self.db:
                message_id = self.db.execute(
                    "INSERT INTO message (room, author, kind, via, time, text, reply_to, recipients) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (room, author, member["kind"], via, now, text, reply_to, json.dumps(to))).lastrowid
                self._set_read(room, author, message_id)
                if held and held["holder"] == author:
                    self.db.execute("DELETE FROM claim WHERE message = ?", (reply_to,))
                    self.db.execute("INSERT INTO event (room, kind, message, author, until, time) VALUES (?, 'release', ?, ?, NULL, ?)",
                                    (room, reply_to, author, now))
            self.wakeup.notify_all()
        return message_id

    def history(self, who, room, since, count=None):
        since = _integer(since, "since", 0)
        count = max(1, min(_integer(count, "max", HISTORY_DEFAULT), HISTORY_LIMIT))
        with self.lock:
            self._check_member(who, room)
            rows = self.db.execute("SELECT * FROM message WHERE room = ? AND id > ? ORDER BY id LIMIT ?", (room, since, count))
            return [self._as_dict(z) for z in rows], self._last([room])

    def export(self, who, room, since):
        """All messages after `since`, without a limit; read in blocks so nothing sits in memory all at once."""
        since = _integer(since, "since", 0)
        with self.lock:
            self._check_member(who, room)
        while True:
            with self.lock:
                self._check_member(who, room)
                block = [self._as_dict(z) for z in self.db.execute(
                    "SELECT * FROM message WHERE room = ? AND id > ? ORDER BY id LIMIT 500", (room, since))]
            if not block:
                return
            yield from block
            since = block[-1]["id"]

    def _set_read(self, room, name, read_up_to):
        self.db.execute("INSERT INTO read_position (room, name, read_up_to) VALUES (?, ?, ?) "
                        "ON CONFLICT (room, name) DO UPDATE SET read_up_to = MAX(read_up_to, excluded.read_up_to)",
                        (room, name, read_up_to))

    def read(self, who, room, read_up_to):
        read_up_to = _integer(read_up_to, "read_up_to")
        with self.lock:
            self._check_member(who, room)
            with self.db:
                self._set_read(room, who, max(0, min(read_up_to, self._last([room]))))
            row = self.db.execute("SELECT read_up_to FROM read_position WHERE room = ? AND name = ?", (room, who)).fetchone()
            return row[0] if row else 0

    def read_positions(self, who, room) -> dict:
        with self.lock:
            self._check_member(who, room)
            return {z["name"]: z["read_up_to"] for z in self.db.execute(
                "SELECT m.name, COALESCE(p.read_up_to, 0) AS read_up_to FROM membership m "
                "LEFT JOIN read_position p ON p.room = m.room AND p.name = m.name WHERE m.room = ? ORDER BY m.name", (room,))}

    def listening(self, who, room) -> dict:
        """For every member of the room, whether they are listening right now (“now”): a /api/wait that includes this room is
        running or ended at most LISTEN_GRACE_S ago. Otherwise how many seconds ago the last one ended (“quiet_s”); None if the
        member has not listened here since the service started. The grace period is needed because the page asks for the read
        positions exactly between two of its own waits."""
        with self.lock:
            self._check_member(who, room)
            now, out = self.clock(), {}
            for z in self.db.execute("SELECT name FROM membership WHERE room = ? ORDER BY name", (room,)):
                running, end = self._listening.get((z["name"], room), (0, None))
                quiet = None if end is None else max(0, int(now - end))
                hears = running > 0 or (quiet is not None and quiet <= LISTEN_GRACE_S)
                out[z["name"]] = {"now": hears, "quiet_s": None if hears else quiet}
            return out

    # — Claiming a message —
    def claim(self, who, message, minutes=None):
        message = _integer(message, "message")
        minutes = max(1, min(_integer(minutes, "minutes", CLAIM_DEFAULT_MIN), CLAIM_MAX_MIN))
        with self.lock:
            row = self.db.execute("SELECT room FROM message WHERE id = ?", (message,)).fetchone()
            if not row:
                raise ApiError(404, "no message {id}", fields={"id": message})
            self._check_member(who, row["room"])
            held = self._claim(message)
            if held and held["holder"] != who:
                raise ApiError(409, "{author} has already taken it over", "claimed", fields={"author": held["holder"]}, **held)
            now = self.clock()
            until = now + minutes * 60
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO claim (message, room, holder, until) VALUES (?, ?, ?, ?)",
                                (message, row["room"], who, until))
                self.db.execute("INSERT INTO event (room, kind, message, author, until, time) VALUES (?, 'claim', ?, ?, ?, ?)",
                                (row["room"], message, who, until, now))
            self.wakeup.notify_all()
        return until

    def release(self, who, message):
        message = _integer(message, "message")
        with self.lock:
            row = self.db.execute("SELECT room FROM message WHERE id = ?", (message,)).fetchone()
            if not row:
                raise ApiError(404, "no message {id}", fields={"id": message})
            self._check_member(who, row["room"])
            held = self._claim(message)
            if not held or held["holder"] != who:
                raise ApiError(409, "you do not hold this message", "not_held", message=message, **(held or {}))
            with self.db:
                self.db.execute("DELETE FROM claim WHERE message = ?", (message,))
                self.db.execute("INSERT INTO event (room, kind, message, author, until, time) VALUES (?, 'release', ?, ?, NULL, ?)",
                                (row["room"], message, who, self.clock()))
            self.wakeup.notify_all()

    # — Boards and cards —
    # A board is one problem in a room: a title, cards (task, owner, state), can be archived. Nothing is deleted.
    # Every change becomes a board event; /api/wait returns them only on request (board=1), so older clients do not
    # take them for claims.
    def _text(self, value, field, limit, single_line=False) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ApiError(400, "“{field}” is missing or empty", fields={"field": field})
        if len(value) > limit:
            raise ApiError(400, "“{field}” longer than {limit} characters", fields={"field": field, "limit": limit})
        if single_line and ("\n" in value or "\r" in value):
            raise ApiError(400, "“{field}” must be a single line", fields={"field": field})
        return value

    def _board_row(self, who, board_id, field="id"):
        """A board in a room one is not in looks like one that does not exist; so nobody can count the boards of others."""
        board_id = _integer(board_id, field)
        row = self.db.execute("SELECT * FROM board WHERE id = ?", (board_id,)).fetchone()
        if not row or not self.db.execute("SELECT 1 FROM membership WHERE room = ? AND name = ?",
                                          (row["room"], who)).fetchone():
            raise ApiError(404, "no board {id}", fields={"id": board_id})
        return row

    def _require_open(self, board):
        if board["archived"]:
            raise ApiError(409, "board {id} is archived", "archived", fields={"id": board["id"]}, board=board["id"])

    def _check_assignee(self, room, name):
        if name is not None and (not isinstance(name, str) or not self.db.execute(
                "SELECT 1 FROM membership WHERE room = ? AND name = ?", (room, name)).fetchone()):
            raise ApiError(400, "{name} is not in this room", fields={"name": name})
        return name

    def _board_event(self, who, room, board, kind, card=None, /, **content):   # positional, so the content may use any name
        member = self._member(who)
        self.db.execute("INSERT INTO board_event (room, board, card, kind, author, human, time, content) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (room, board, card, kind, who, int(bool(member) and member["kind"] == "human"), self.clock(),
                         json.dumps(content, ensure_ascii=False)))

    def _board_dict(self, b) -> dict:
        return {"id": b["id"], "room": b["room"], "title": b["title"], "status": "archived" if b["archived"] else "open",
                "author": b["author"], "time": _iso(b["time"])}

    def _card_dict(self, k) -> dict:
        return {"id": k["id"], "board": k["board"], "text": k["text"], "owner": k["owner"], "state": k["state"],
                "author": k["author"], "time": _iso(k["time"])}

    def board_new(self, who, room, title) -> int:
        title = self._text(title, "title", TITLE_MAX, single_line=True)
        with self.lock:
            self._check_member(who, room)
            with self.db:
                board_id = self.db.execute("INSERT INTO board (room, title, author, time) VALUES (?, ?, ?, ?)",
                                           (room, title, who, self.clock())).lastrowid
                self._board_event(who, room, board_id, "board_new", title=title)
            self.wakeup.notify_all()
        return board_id

    def board_title(self, who, board, title) -> int:
        title = self._text(title, "title", TITLE_MAX, single_line=True)
        with self.lock:
            b = self._board_row(who, board)
            self._require_open(b)
            if title != b["title"]:
                with self.db:
                    self.db.execute("UPDATE board SET title = ? WHERE id = ?", (title, b["id"]))
                    self._board_event(who, b["room"], b["id"], "board_title", old=b["title"], new=title)
                self.wakeup.notify_all()
        return b["id"]

    def board_archive(self, who, board, archived) -> dict:
        """Archive or reopen. Cards in open or doing do not stop it; the answer names them."""
        if not isinstance(archived, bool):
            raise ApiError(400, "“archived” must be true or false")
        with self.lock:
            b = self._board_row(who, board)
            open_cards = [self._card_dict(k) for k in self.db.execute(
                "SELECT * FROM card WHERE board = ? AND state IN ('open', 'doing') ORDER BY id", (b["id"],))]
            if bool(b["archived"]) != archived:
                with self.db:
                    self.db.execute("UPDATE board SET archived = ? WHERE id = ?", (int(archived), b["id"]))
                    if archived:   # whoever has a card in “doing” there is woken
                        doing = sorted({k["owner"] for k in open_cards if k["state"] == "doing" and k["owner"]})
                        self._board_event(who, b["room"], b["id"], "board_archive", doing=doing)
                    else:
                        self._board_event(who, b["room"], b["id"], "board_reopen")
                self.wakeup.notify_all()
        return {"id": b["id"], "status": "archived" if archived else "open", "still_open": open_cards}

    def boards(self, who, room, archive=False) -> list:
        with self.lock:
            self._check_member(who, room)
            out = []
            for b in self.db.execute("SELECT * FROM board WHERE room = ? AND archived = ? ORDER BY id", (room, int(archive))).fetchall():
                counts = dict.fromkeys(STATES, 0)
                for z in self.db.execute("SELECT state, COUNT(*) AS n FROM card WHERE board = ? GROUP BY state", (b["id"],)):
                    counts[z["state"]] = z["n"]
                version = self.db.execute("SELECT COALESCE(MAX(version), 0) FROM scratchpad WHERE board = ?", (b["id"],)).fetchone()[0]
                out.append({**self._board_dict(b), "cards": counts, "scratchpad_version": version})
            return out

    def _scratchpad(self, board) -> dict:
        z = self.db.execute("SELECT * FROM scratchpad WHERE board = ? ORDER BY version DESC LIMIT 1", (board,)).fetchone()
        if not z:
            return {"text": "", "version": 0, "author": None, "time": None}
        return {"text": z["text"], "version": z["version"], "author": z["author"], "time": _iso(z["time"])}

    def board_read(self, who, board) -> dict:
        with self.lock:
            b = self._board_row(who, board)
            cards = [self._card_dict(k) for k in self.db.execute("SELECT * FROM card WHERE board = ? ORDER BY id", (b["id"],))]
            return {"board": self._board_dict(b), "cards": cards, "scratchpad": self._scratchpad(b["id"])}

    def write_scratchpad(self, who, board, text, version) -> int:
        """A new version of the scratchpad. The writer names the version they read; if it is no longer the newest, the answer is
        409 changed with the new version, and nothing is overwritten. Every version stays stored."""
        if not isinstance(text, str):
            raise ApiError(400, "“text” must be a string")
        if len(text.encode()) > SCRATCHPAD_MAX:
            raise ApiError(413, "scratchpad larger than {n} bytes", fields={"n": SCRATCHPAD_MAX})
        version = _integer(version, "version")
        with self.lock:
            b = self._board_row(who, board, "board")
            self._require_open(b)
            current = self._scratchpad(b["id"])
            if version != current["version"]:
                raise ApiError(409, "{author} has saved version {version} in the meantime; nothing overwritten", "changed",
                               fields={"author": current["author"], "version": current["version"]}, **current)
            new_version = current["version"] + 1
            with self.db:
                self.db.execute("INSERT INTO scratchpad (board, version, text, author, time) VALUES (?, ?, ?, ?, ?)",
                                (b["id"], new_version, text, who, self.clock()))
                self._board_event(who, b["room"], b["id"], "scratchpad", None, version=new_version)
            self.wakeup.notify_all()
        return new_version

    def board_export(self, who, board) -> list:
        """The whole board as lines: head, every card, every version of the scratchpad, every event."""
        with self.lock:
            b = self._board_row(who, board)
            out = [{"board": self._board_dict(b)}]
            out += [{"card": self._card_dict(k)} for k in self.db.execute("SELECT * FROM card WHERE board = ? ORDER BY id", (b["id"],))]
            out += [{"scratchpad": {"version": z["version"], "text": z["text"], "author": z["author"], "time": _iso(z["time"])}}
                    for z in self.db.execute("SELECT * FROM scratchpad WHERE board = ? ORDER BY version", (b["id"],))]
            for e in self.db.execute("SELECT * FROM board_event WHERE board = ? ORDER BY id", (b["id"],)):
                d = self._board_event_dict(e, who)
                del d["concerns_me"]          # true only for the reader; in a file passed on it would mislead
                out.append({"event": d})
            return out

    def card_new(self, who, board, text, owner=None) -> int:
        text = self._text(text, "text", CARD_MAX)
        with self.lock:
            b = self._board_row(who, board, "board")
            self._require_open(b)
            self._check_assignee(b["room"], owner)
            with self.db:
                card_id = self.db.execute("INSERT INTO card (board, text, owner, author, time) VALUES (?, ?, ?, ?, ?)",
                                          (b["id"], text, owner, who, self.clock())).lastrowid
                self._board_event(who, b["room"], b["id"], "card_new", card_id, text=text, owner=owner)
            self.wakeup.notify_all()
        return card_id

    def update_card(self, who, card, change: dict) -> int:
        """Changes owner, state and text of a card; every change is its own event with old and new value.
        If the card already belongs to someone else, a change of “owner” is refused (409 taken) unless reassign is set;
        so the second one taking it does not silently win. Whoever has it may release it or hand it on."""
        card = _integer(card, "id")
        with self.lock:
            k = self.db.execute("SELECT * FROM card WHERE id = ?", (card,)).fetchone()
            if not k:
                raise ApiError(404, "no card {id}", fields={"id": card})
            try:
                b = self._board_row(who, k["board"])
            except ApiError:
                raise ApiError(404, "no card {id}", fields={"id": card}) from None
            self._require_open(b)
            steps = []
            if "owner" in change:
                new = self._check_assignee(b["room"], change["owner"])
                if new != k["owner"]:
                    if k["owner"] is not None and k["owner"] != who and change.get("reassign") is not True:
                        raise ApiError(409, "{owner} already has this card", "taken", fields={"owner": k["owner"]}, owner=k["owner"])
                    steps.append(("owner", "card_owner", k["owner"], new))
            if "state" in change:
                if change["state"] not in STATES:
                    raise ApiError(400, "state: {states}", fields={"states": ", ".join(STATES)})
                if change["state"] != k["state"]:
                    steps.append(("state", "card_state", k["state"], change["state"]))
            if "text" in change:
                text = self._text(change["text"], "text", CARD_MAX)
                if text != k["text"]:
                    steps.append(("text", "card_text", k["text"], text))
            if steps:
                owner = k["owner"]
                with self.db:
                    for column, kind, old, new in steps:
                        self.db.execute(f"UPDATE card SET {column} = ? WHERE id = ?", (new, card))
                        if kind == "card_owner":
                            self._board_event(who, b["room"], b["id"], kind, card, old=old, new=new)
                            owner = new
                        else:
                            self._board_event(who, b["room"], b["id"], kind, card, old=old, new=new, owner=owner)
                self.wakeup.notify_all()
        return card

    def cards_of(self, who) -> list:
        """What is on me: my own cards in open or doing, across all rooms I am a member of."""
        with self.lock:
            rooms = self.rooms_of(who)
            if not rooms:
                return []
            marks = ",".join("?" * len(rooms))
            return [{**self._card_dict(k), "room": k["room"], "board_title": k["title"],
                     "board_status": "archived" if k["archived"] else "open"}
                    for k in self.db.execute(
                        "SELECT card.*, board.room AS room, board.title AS title, board.archived AS archived FROM card "
                        f"JOIN board ON board.id = card.board WHERE card.owner = ? AND card.state IN ('open', 'doing') "
                        f"AND board.room IN ({marks}) ORDER BY card.id", (who, *rooms))]

    def _board_concerns(self, e, content, who) -> bool:
        """Wakes me: a human changes something; a card is assigned to me or taken from me; someone else changes state or text of
        my card; a board is archived on which I have a card in “doing”. Nothing else."""
        if e["author"] == who:
            return False
        if e["human"]:
            return True
        kind = e["kind"]
        if kind == "card_new":
            return content.get("owner") == who
        if kind == "card_owner":
            return who in (content.get("old"), content.get("new"))
        if kind in ("card_state", "card_text"):
            return content.get("owner") == who
        if kind == "board_archive":
            return who in content.get("doing", [])
        return False

    def _board_event_dict(self, e, who) -> dict:
        content = json.loads(e["content"])
        d = {"event": e["kind"], "id": e["id"], "room": e["room"], "board": e["board"], "author": e["author"], "time": _iso(e["time"]),
             "content": content, "concerns_me": self._board_concerns(e, content, who)}
        if e["card"] is not None:
            d["card"] = e["card"]
        return d

    # — Waiting —
    def _concerns(self, z, who, mention_only: bool) -> bool:
        if z["kind"] == "human":
            return True
        to = json.loads(z["recipients"])
        if who in to:
            return True
        if z["reply_to"] is not None and self.db.execute(
                "SELECT 1 FROM message WHERE id = ? AND author = ?", (z["reply_to"], who)).fetchone():
            return True
        return not to and not mention_only

    def wait(self, who, since, claim_since=None, rooms=None, max_s=WAIT_MAX_S, own=False, board=False, board_since=None):
        """Like _wait; besides, the service remembers who is listening in which room and when that last ended."""
        with self.lock:
            listened = [r for r in self.rooms_of(who) if not rooms or r in rooms]
            for r in listened:
                self._listening.setdefault((who, r), [0, None])[0] += 1
        try:
            return self._wait(who, since, claim_since, rooms, max_s, own, board, board_since)
        finally:
            with self.lock:
                now = self.clock()
                for r in listened:
                    entry = self._listening[(who, r)]
                    entry[0] -= 1
                    entry[1] = now

    def _wait(self, who, since, claim_since, rooms, max_s, own, board=False, board_since=None):
        since = _integer(since, "since", 0)
        board_since = _integer(board_since, "board_since", 0) if board else None
        claim_since = None if claim_since is None else _integer(claim_since, "claim_since")
        try:
            max_s = max(0.0, min(float(max_s), WAIT_MAX_S))
        except (TypeError, ValueError):
            raise ApiError(400, "“max_s” must be a number") from None
        end = time.monotonic() + max_s
        with self.wakeup:
            while True:
                mine = self.rooms_of(who)
                if rooms:
                    for room in rooms:
                        if room not in mine:
                            raise ApiError(403, "not a member of this room")
                    mine = [r for r in mine if r in rooms]
                marks = ",".join("?" * len(mine)) or "NULL"
                only = {z["name"]: bool(z["mention_only"]) for z in self.db.execute(
                    f"SELECT name, mention_only FROM room WHERE name IN ({marks})", mine)}
                messages = []
                for z in self.db.execute(f"SELECT * FROM message WHERE room IN ({marks}) AND id > ? AND (author != ? OR ?) ORDER BY id",
                                         (*mine, since, who, int(bool(own)))):
                    d = self._as_dict(z)
                    d["concerns_me"] = z["author"] != who and self._concerns(z, who, only.get(z["room"], False))
                    messages.append(d)
                events = []
                if claim_since is not None:
                    # a claim or release concerns only whoever wrote the message or was named in its “to”
                    for e in self.db.execute(
                            "SELECT e.*, m.author AS writer, m.recipients AS recipients FROM event e JOIN message m ON m.id = e.message "
                            f"WHERE e.room IN ({marks}) AND e.id > ? AND e.author != ? ORDER BY e.id", (*mine, claim_since, who)):
                        events.append({"event": e["kind"], "id": e["id"], "room": e["room"], "message": e["message"],
                                       "author": e["author"], "until": _iso(e["until"]) if e["until"] else None,
                                       "concerns_me": e["writer"] == who or who in json.loads(e["recipients"])})
                board_events = []
                if board:
                    for e in self.db.execute(f"SELECT * FROM board_event WHERE room IN ({marks}) AND id > ? AND author != ? ORDER BY id",
                                             (*mine, board_since, who)):
                        board_events.append(self._board_event_dict(e, who))
                rest = end - time.monotonic()
                if messages or events or board_events or rest <= 0:
                    claim_last = self.db.execute(f"SELECT COALESCE(MAX(id), 0) FROM event WHERE room IN ({marks})", mine).fetchone()[0]
                    out = {"messages": messages, "events": events, "last": self._last(mine), "claim_last": claim_last}
                    if board:
                        out["board_events"] = board_events
                        out["board_last"] = self.db.execute(
                            f"SELECT COALESCE(MAX(id), 0) FROM board_event WHERE room IN ({marks})", mine).fetchone()[0]
                    return out
                self.wakeup.wait(timeout=rest)


# — HTTP —

PAGE = """<!doctype html>
<html lang="__LANG__"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title><link rel="stylesheet" href="/commplat.css"><link rel="stylesheet" href="/theme.css"></head>
<body>
<section id="login" hidden><h1>__TITLE__</h1>
<form id="loginform"><label>{{Name}} <input name="name" autocomplete="username" required></label>
<label>{{Password}} <input name="password" type="password" autocomplete="current-password" required></label>
<button>{{Sign in}}</button><p id="loginerror" role="alert"></p></form></section>
<section id="room" hidden>
<nav id="roomlist" aria-label="{{Rooms}}"><ul id="rooms"></ul></nav>
<div id="conversation">
<header><strong id="roomname"></strong><span id="read_positions"></span><a id="toadmin" href="/admin" hidden>{{Administration}}</a>
<button type="button" id="tabs" aria-pressed="false">{{Boards}}</button><button id="logout">{{Sign out}}</button></header>
<ol id="history"></ol>
<button type="button" id="newbelow" hidden>{{↓ New below}}</button>
<form id="sendform"><p id="replyline" hidden>{{Reply to}} <span id="replyid"></span> <button type="button" id="replyclear">×</button></p>
<textarea name="text" rows="3" required aria-label="{{Message}}"></textarea><button>{{Send}}</button><p id="senderror" role="alert"></p></form>
<section id="boards" hidden aria-label="{{Boards}}"><p id="boardnotice" role="status"></p>
<div id="boardlist_part"><ul id="boardlist"></ul>
<form id="f_board"><input name="title" required maxlength="200" placeholder="{{New board: title}}" aria-label="{{Title of the new board}}">
<button>{{Create}}</button></form>
<details id="archive"><summary>{{Archived}}</summary><ul id="archivelist"></ul></details></div>
<div id="board" hidden>
<p class="boardhead"><button type="button" id="boardback">‹ {{Boards}}</button> <strong id="boardtitle"></strong>
<button type="button" id="boardrename">{{Change title}}</button> <button type="button" id="boardarchive"></button></p>
<ol id="cards"></ol>
<form id="f_card"><input name="text" required maxlength="2000" placeholder="{{New card: task}}" aria-label="{{Task of the new card}}">
<button>{{Create}}</button></form>
<h3>{{Scratchpad}}</h3><p id="scratchpadhead"></p>
<textarea id="scratchpad" rows="10" aria-label="{{Scratchpad}}"></textarea>
<button type="button" id="scratchpadsave">{{Save}}</button><p id="scratchpaderror" role="alert"></p>
<div id="scratchpadtheirs" hidden><p>{{Saved in the meantime by}} <span id="scratchpadtheirsauthor"></span>, {{version}} <span id="scratchpadtheirsversion"></span>:</p>
<pre id="scratchpadtheirstext"></pre><button type="button" id="scratchpadadopt">{{Take this version}}</button>
<button type="button" id="scratchpadmine">{{Save my text on top of it}}</button></div>
</div></section>
</div>
</section>
<section id="admin" hidden><header><h2>{{Administration}}</h2><a href="/">{{To the rooms}}</a><button id="logout_admin">{{Sign out}}</button></header>
<div id="overview"></div>
<form id="f_room"><h3>{{Create room}}</h3><input name="name" required placeholder="name" aria-label="{{Name of the room}}">
<label><input type="checkbox" name="mention_only"> {{wakes only when mentioned}}</label><button>{{Create}}</button></form>
<form id="f_member"><h3>{{Create member}}</h3><input name="name" required placeholder="name" aria-label="{{Name}}">
<select name="kind" aria-label="{{Kind}}"><option value="agent">{{Agent}}</option><option value="human">{{Human}}</option></select>
<input name="password" type="password" autocomplete="new-password" placeholder="{{Password (human only)}}" aria-label="{{Password}}">
<label><input type="checkbox" name="admin"> {{Administrator}}</label><button>{{Create}}</button></form>
<form id="f_add"><h3>{{Add a member to a room}}</h3><select name="room" class="roomlist" aria-label="{{Room}}"></select>
<select name="name" class="namelist" aria-label="{{Member}}"></select>
<button name="action" value="add">{{Assign}}</button><button name="action" value="remove">{{Remove}}</button></form>
<form id="f_key"><h3>{{New key for an agent}}</h3><select name="name" class="agentlist" aria-label="{{Agent}}"></select>
<button>{{Issue new}}</button></form>
<p id="keyline" hidden><strong>{{Key, visible only now:}}</strong> <code id="key"></code>
{{Put it right away into a file only the agent can read (chmod 600).}} <button type="button" id="keyclear">{{Hide}}</button></p>
<p id="adminnotice" role="status"></p>
</section>
<script src="/app.js"></script>
</body></html>
"""

STYLE = """body{font-family:system-ui,sans-serif;margin:0 auto;max-width:64rem;padding:1rem;line-height:1.4}
#room:not([hidden]){display:grid;grid-template-columns:11rem minmax(0,1fr);gap:1.5rem;align-items:start}
#rooms{list-style:none;padding:0;margin:0;position:sticky;top:.5rem}
#rooms button{width:100%;text-align:left;font:inherit;color:inherit;background:none;border:0;padding:.35rem .5rem;cursor:pointer}
#rooms button[aria-current]{font-weight:600;background:#8882}.unread{color:#c60}
#conversation{display:flex;flex-direction:column;height:calc(100vh - 2rem);height:calc(100dvh - 2rem);min-width:0}
#conversation>header,#sendform,#newbelow{flex:none}#history{flex:1 1 auto;min-height:0;overflow-y:auto;margin:0}
#newbelow{align-self:center;margin:.25rem 0}
@media (max-width:40rem){body{padding:.5rem}#room:not([hidden]){display:flex;flex-direction:column;align-items:stretch;height:calc(100vh - 1rem);height:calc(100dvh - 1rem)}
#conversation>header{flex-wrap:wrap;gap:.25rem .75rem}#read_positions{order:1;flex-basis:100%;font-size:.8em}#logout{margin-left:auto}
#rooms{position:static;display:flex;flex-wrap:wrap;gap:.25rem}#rooms button{width:auto}#conversation{flex:1 1 auto;min-height:0;height:auto}}
header{display:flex;gap:1rem;align-items:center;position:sticky;top:0;background:inherit;padding:.5rem 0}
#history{list-style:none;padding:0}#history li{padding:.4rem 0 .4rem .6rem;border-bottom:1px solid #8884;border-left:3px solid var(--color,transparent)}
.head{font-size:.85em}.head .num,.head .rest{opacity:.75}.num{font-variant-numeric:tabular-nums;cursor:pointer}
:root{--f0:#1559b0;--f1:#b3261e;--f2:#1e6b2a;--f3:#7b1fa2;--f4:#9a4a00;--f5:#00707a;--f6:#a3124f;--f7:#4a5560}
.f0{--color:var(--f0)}.f1{--color:var(--f1)}.f2{--color:var(--f2)}.f3{--color:var(--f3)}
.f4{--color:var(--f4)}.f5{--color:var(--f5)}.f6{--color:var(--f6)}.f7{--color:var(--f7)}.author{font-weight:600;color:var(--color,inherit)}
#boards:not([hidden]){flex:1 1 auto;min-height:0;overflow-y:auto}#boardlist,#archivelist,#cards{list-style:none;padding:0}
#cards li{display:flex;flex-wrap:wrap;gap:.25rem .5rem;align-items:baseline;padding:.35rem 0;border-bottom:1px solid #8884}
.cardtext{flex:1 1 12rem;overflow-wrap:anywhere}.state-done .cardtext,.state-dropped .cardtext{opacity:.6}
.state-dropped .cardtext{text-decoration:line-through}.boardhead{display:flex;flex-wrap:wrap;gap:.5rem;align-items:baseline}
#scratchpadtheirstext{white-space:pre-wrap;overflow-wrap:anywhere;max-height:15rem;overflow:auto;border:1px solid #8884;padding:.5rem}
.text{white-space:pre-wrap;overflow-wrap:anywhere;margin:.2rem 0}.head,#read_positions{overflow-wrap:anywhere}textarea{width:100%;box-sizing:border-box}
"""

SCRIPT = r"""'use strict';
const T = {};
function t(s, f) {                // the text of a template in the page language, fields in {name}; T is empty in English
  return (T[s] ?? s).replace(/\{(\w+)\}/g, (m, k) => (f && k in f ? String(f[k]) : m));   // one pass: values are not expanded again
}
const LOCALE = document.documentElement.lang === 'de' ? 'de-DE' : undefined;   // date format: German, or the browser's own
const STATE_LABELS = {open: t('open'), doing: t('in progress'), done: t('done'), dropped: t('dropped')};   // shown; the API values stay
let me = null, room = null, last = 0, replyTarget = null, running = 0, seen = 0, reported = 0;
let boardsOpen = false, boardId = null, boardLast = 0, members = [], scratchpadVersion = 0, scratchpadLoaded = '', theirs = null, loadLater = false;   // boards: see below; seen: up to here the history stood visible at the bottom; reported: report for it in flight
const $ = (id) => document.getElementById(id);
const ON_ADMIN = location.pathname === '/admin';      // the same page: under /admin only administration
async function api(path, data) {
  const opt = data === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json',
    'X-CommPlat-Csrf': me ? me.csrf : ''}, body: JSON.stringify(data)};
  const a = await fetch(path, opt);
  const j = await a.json().catch(() => ({}));
  if (!a.ok) { const f = new Error(j.error || a.status); f.status = a.status; f.content = j; throw f; }
  return j;
}
function show(n) {
  const li = document.createElement('li'); li.className = 'f' + n.color;
  li.dataset.author = n.author;    // a theme can recolor single authors: #history li[data-author="name"]{--color:…}
  const head = document.createElement('div'); head.className = 'head';
  const num = document.createElement('span'); num.className = 'num'; num.textContent = '[' + n.id + ']';
  num.title = t('reply to this'); num.onclick = () => { replyTarget = n.id; $('replyid').textContent = '[' + n.id + ']'; $('replyline').hidden = false; };
  const author = document.createElement('span'); author.className = 'author'; author.textContent = n.author;
  const rest = document.createElement('span'); rest.className = 'rest';
  rest.append(' · ' + timeText(n.time));
  if (n.reply_to) rest.append(' · ' + t('to [{id}]', {id: n.reply_to}));
  if (n.to && n.to.length) rest.append(' · ' + t('for {names}', {names: n.to.join(', ')}));
  if (n.claimed) rest.append(' · ' + t('taken over by {author}', {author: n.claimed.holder}));
  head.append(num, ' ', author, rest);
  const text = document.createElement('p'); text.className = 'text'; text.textContent = n.text;
  const wasAtBottom = atBottom();
  li.append(head, text); $('history').append(li);
  if (boardsOpen && me && n.author !== me.name) $('tabs').textContent = t('Conversation') + ' ●';   // something new while the boards are open
  if (wasAtBottom) toBottom(); else $('newbelow').hidden = false;   // whoever reads further up is not pulled away
}
function atBottom() { const v = $('history'); return v.scrollHeight - v.scrollTop - v.clientHeight < 40; }
function toBottom() { const v = $('history'); v.scrollTop = v.scrollHeight; $('newbelow').hidden = true; }
$('history').addEventListener('scroll', () => { if (atBottom()) { $('newbelow').hidden = true; markRead().catch(() => {}); } });
$('newbelow').onclick = () => { toBottom(); markRead().catch(() => {}); };
async function markRead() {          // “read” only when someone sees the page and is at the bottom; otherwise the read position would be a false mark
  if (!room || boardsOpen || document.visibilityState !== 'visible' || !atBottom() || seen === last || reported === last) return;
  const upTo = last, mine = running; reported = upTo;
  try { await api('/api/read', {room, read_up_to: upTo}); }          // advance only after success; if it fails, the next occasion reports again
  finally { if (reported === upTo) reported = 0; }
  if (mine === running) seen = Math.max(seen, upTo);    // another room by now: seen belongs to it
  await loadReadPositions();
}
document.addEventListener('visibilitychange', () => { markRead().catch(() => {}); });
async function loadReadPositions() {
  const j = await api('/api/read_positions?room=' + encodeURIComponent(room));
  $('read_positions').textContent = t('read:') + ' ' + Object.entries(j.read_positions).map(([k, v]) => k + ' ' + v + listeningText(j.listening[k])).join(' · ');
  await loadRoomList();
}
function listeningText(l) {              // who is waiting on this room right now; otherwise how long quiet. Nothing: not seen since the start
  if (!l) return '';
  if (l.now) return ' (' + t('listening') + ')';
  if (l.quiet_s === null) return '';
  const s = l.quiet_s;
  const duration = s < 60 ? t('under 1 min') : s < 3600 ? t('{n} min', {n: Math.floor(s / 60)}) : t('{n} h', {n: Math.floor(s / 3600)});
  return ' (' + t('quiet for {duration}', {duration}) + ')';
}
async function loadRoomList() {      // one button per room on the left; ● if there is something newer than my read position
  const mine = running;
  const j = await api('/api/rooms');
  if (mine !== running) return;     // signed out or another room by now: this answer is stale
  const ul = $('rooms');
  const focus = ul.contains(document.activeElement) ? document.activeElement.dataset.room : null;
  ul.textContent = '';
  for (const r of j.rooms) {
    const li = document.createElement('li'), b = document.createElement('button');
    b.type = 'button'; b.textContent = r.name; b.dataset.room = r.name; b.onclick = () => { if (r.name !== room && scratchpadDiscardOk()) openRoom(r.name); };
    if (r.name === room) b.setAttribute('aria-current', 'true');
    if (r.last > r.read_up_to) { const z = document.createElement('span'); z.className = 'unread'; z.title = t('unread'); z.textContent = ' ●'; b.append(z); }
    li.append(b); ul.append(li);
    if (r.name === focus) b.focus();      // rebuilt: the focus stays on the same room
  }
}
async function openRoom(name) {
  if (boardsOpen) { boardId = null; showBoardList(); }
  room = name; last = 0; seen = 0; reported = 0; $('history').textContent = ''; $('newbelow').hidden = true; $('roomname').textContent = name; const mine = ++running;
  loadRoomList().catch(() => {});
  if (boardsOpen) loadBoards().catch(boardError);
  let j;
  do { j = await api('/api/history?room=' + encodeURIComponent(room) + '&since=' + last + '&max=1000');
       j.messages.forEach(show); if (j.messages.length) last = j.messages[j.messages.length - 1].id; }
  while (j.messages.length === 1000);
  await loadReadPositions(); await markRead();
  boardLast = Number.MAX_SAFE_INTEGER;    // first round: fetch only the position of board events, not their history
  while (mine === running) {
    try {
      const w = await api('/api/wait?since=' + last + '&rooms=' + encodeURIComponent(room) + '&max_s=' +
                          (boardLast === Number.MAX_SAFE_INTEGER ? 0 : 50) + '&own=1' + '&board=1&board_since=' + boardLast);
      if (mine !== running) break;
      w.messages.forEach(show); last = Math.max(last, w.last);
      if (w.board_events.length) boardsChanged(w.board_events);
      boardLast = w.board_last;
      if (w.messages.length) await markRead();
      await loadReadPositions();
    } catch (e) { if (e.status === 401) return start(); await new Promise((r) => setTimeout(r, 5000)); }
  }
}
function clearAll() {           // after signing out or an expired session: nothing of the previous user remains
  me = null; room = null; last = 0; seen = 0; reported = 0; replyTarget = null; running++;
  showTab(false); boardId = null; $('boardlist').textContent = ''; $('archivelist').textContent = ''; $('cards').textContent = '';
  $('scratchpad').value = ''; scratchpadLoaded = ''; scratchpadVersion = 0; theirs = null; $('scratchpadtheirs').hidden = true; $('boardnotice').textContent = '';
  $('history').textContent = ''; $('read_positions').textContent = ''; $('replyline').hidden = true; $('newbelow').hidden = true;
  $('admin').hidden = true; $('overview').textContent = ''; $('toadmin').hidden = true;
  $('rooms').textContent = ''; $('roomname').textContent = '';
  $('key').textContent = ''; $('keyline').hidden = true;
}
async function start() {
  try { me = await api('/api/me'); }
  catch (e) { clearAll(); $('login').hidden = false; $('room').hidden = true; return; }
  $('login').hidden = true;
  if (ON_ADMIN) {
    $('room').hidden = true;
    if (!me.admin) { location.replace('/'); return; }
    return loadAdmin().catch((e) => { if (e.status === 401) start(); });     // session expired: back to sign-in
  }
  $('room').hidden = false; $('toadmin').hidden = !me.admin;
  if (room !== null && me.rooms.includes(room)) { loadRoomList().catch(() => {}); }
  else if (me.rooms.length) { openRoom(me.rooms[0]); }
  else { room = null; running++; $('history').textContent = ''; $('read_positions').textContent = ''; $('roomname').textContent = '';
         loadRoomList().catch(() => {}); }
}
async function loadAdmin() {
  if (!me || !me.admin) { $('admin').hidden = true; return; }
  $('admin').hidden = false;
  const u = await api('/api/admin/overview');
  const list = $('overview'); list.textContent = '';
  for (const r of u.rooms) {
    const p = document.createElement('p');
    p.textContent = r.name + (r.mention_only ? ' (' + t('only when mentioned') + ')' : '') + ': ' + (r.members.join(', ') || t('empty'));
    list.append(p);
  }
  const fill = (cls, values) => document.querySelectorAll('.' + cls).forEach((s) => {
    s.textContent = ''; for (const w of values) { const o = document.createElement('option'); o.value = o.textContent = w; s.append(o); } });
  fill('roomlist', u.rooms.map((r) => r.name));
  fill('namelist', u.members.map((m) => m.name));
  fill('agentlist', u.members.filter((m) => m.kind === 'agent').map((m) => m.name));
}
// — Boards: several per room, each with cards (who does what) and a scratchpad —
function timeText(iso) { return new Date(iso).toLocaleString(LOCALE, {dateStyle: 'short', timeStyle: 'short'}); }
function showTab(boards) {     // conversation or boards; the history keeps running in the background
  boardsOpen = boards;
  $('tabs').textContent = boards ? t('Conversation') : t('Boards'); $('tabs').setAttribute('aria-pressed', String(boards));
  $('history').hidden = boards; $('sendform').hidden = boards; $('boards').hidden = !boards;
  if (boards) { $('newbelow').hidden = true; loadBoards().catch(boardError); }
  else { toBottom(); markRead().catch(() => {}); }
}
$('tabs').onclick = () => showTab(!boardsOpen);
function boardError(e) {
  if (e.status === 401) return start();
  $('boardnotice').textContent = (e.content && e.content.detail) || t('Did not work ({status}).', {status: e.status});
}
function boardsChanged(list) {  // board events from /api/wait: reload if open, otherwise mark the tab if it concerns me
  if (boardsOpen) {
    if ($('cards').contains(document.activeElement)) loadLater = true;   // otherwise an open select would collapse
    else loadBoards().catch(() => {});
  } else if (list.some((e) => e.concerns_me)) { $('tabs').textContent = t('Boards') + ' ●'; }
}
$('cards').addEventListener('focusout', (ev) => {
  if (!loadLater || $('cards').contains(ev.relatedTarget)) return;   // from select to select within the list: not yet
  loadLater = false; setTimeout(() => loadBoards().catch(() => {}), 0);
});
async function loadBoards() {
  const mine = running, r = encodeURIComponent(room);
  const [open, archive, ls] = await Promise.all([api('/api/boards?room=' + r), api('/api/boards?room=' + r + '&archive=1'),
                                                 api('/api/read_positions?room=' + r)]);
  if (mine !== running) return;
  members = Object.keys(ls.read_positions).sort();
  fillBoardList($('boardlist'), open.boards); fillBoardList($('archivelist'), archive.boards);
  if (boardId !== null) await showBoard(boardId);
}
function fillBoardList(ul, boards) {
  ul.textContent = '';
  for (const b of boards) {
    const li = document.createElement('li'), k = document.createElement('button');
    k.type = 'button'; k.textContent = 'B' + b.id + ' ' + b.title + ' · ' + t('{n} open', {n: b.cards.open}) + ' · ' + t('{n} in progress', {n: b.cards.doing});
    k.onclick = () => { if (b.id === boardId || scratchpadDiscardOk()) showBoard(b.id).catch(boardError); }; li.append(k); ul.append(li);
  }
  if (!boards.length) { const li = document.createElement('li'); li.textContent = t('(none)'); ul.append(li); }
}
function showBoardList() { $('board').hidden = true; $('boardlist_part').hidden = false; }
$('boardback').onclick = () => {
  if (!scratchpadDiscardOk()) return;
  boardId = null; $('scratchpad').value = ''; scratchpadLoaded = ''; showBoardList(); loadBoards().catch(boardError);
};
function scratchpadDiscardOk() {      // an unsaved text in the scratchpad is only lost after asking
  return $('scratchpad').value === scratchpadLoaded || confirm(t('Your text in the scratchpad is not saved and will be lost. Continue anyway?'));
}
async function showBoard(id) {   // one board; your own unsaved text in the scratchpad is never overwritten
  const mine = running;
  const j = await api('/api/board?id=' + id);
  if (mine !== running) return;
  const newBoard = boardId !== id; boardId = id;
  $('boardlist_part').hidden = true; $('board').hidden = false;
  $('boardtitle').textContent = 'B' + j.board.id + ' ' + j.board.title; $('boardtitle').dataset.title = j.board.title;
  const archived = j.board.status === 'archived';
  $('boardarchive').textContent = archived ? t('Reopen') : t('Archive'); $('boardarchive').dataset.archived = String(archived);
  $('boardrename').hidden = archived; $('f_card').hidden = archived; $('scratchpadsave').hidden = archived;
  const ol = $('cards'); ol.textContent = '';
  for (const k of j.cards) ol.append(cardRow(k, archived));
  const field = $('scratchpad'); field.readOnly = archived;
  if (newBoard || field.value === scratchpadLoaded) {
    field.value = j.scratchpad.text; scratchpadLoaded = j.scratchpad.text; scratchpadVersion = j.scratchpad.version; theirs = null; $('scratchpadtheirs').hidden = true;
  } else if (j.scratchpad.version !== scratchpadVersion) { showTheirVersion(j.scratchpad); }
  $('scratchpadhead').textContent = j.scratchpad.version ? t('Version {n}', {n: j.scratchpad.version}) + ' · ' + j.scratchpad.author + ' · ' + timeText(j.scratchpad.time) : t('still empty');
}
function cardRow(k, archived) {
  const li = document.createElement('li'); li.className = 'state-' + k.state;
  const num = document.createElement('span'); num.className = 'num'; num.textContent = 'C' + k.id;
  const text = document.createElement('span'); text.className = 'cardtext'; text.textContent = k.text;
  const owner = document.createElement('select'); owner.setAttribute('aria-label', t('who does C{id}', {id: k.id}));
  const names = k.owner && !members.includes(k.owner) ? members.concat([k.owner]) : members;   // whoever left the room stays listed
  owner.append(new Option(t('nobody'), '')); for (const n of names) owner.append(new Option(n, n));
  owner.value = k.owner || '';
  const st = document.createElement('select'); st.setAttribute('aria-label', t('State of C{id}', {id: k.id}));
  for (const s of ['open', 'doing', 'done', 'dropped']) st.append(new Option(STATE_LABELS[s], s));
  st.value = k.state; owner.disabled = st.disabled = archived;
  owner.onchange = () => updateCard(k.id, {owner: owner.value || null});
  st.onchange = () => updateCard(k.id, {state: st.value});
  li.append(num, text, owner, st); return li;
}
async function updateCard(id, change) {
  $('boardnotice').textContent = '';
  try { await api('/api/card', {id, ...change}); }
  catch (e) {
    if (e.content && e.content.error === 'taken') {
      if (confirm(t('{author} already has C{id}. Reassign anyway?', {author: e.content.owner, id}))) {
        try { await api('/api/card', {id, ...change, reassign: true}); } catch (e2) { boardError(e2); }
      }
    } else { boardError(e); }
  }
  await showBoard(boardId).catch(boardError);
}
$('f_board').onsubmit = async (ev) => {
  ev.preventDefault(); const f = ev.target; $('boardnotice').textContent = '';
  try { const j = await api('/api/board/new', {room, title: f.elements.title.value}); f.reset(); await showBoard(j.id); }
  catch (e) { boardError(e); }
};
$('f_card').onsubmit = async (ev) => {
  ev.preventDefault(); const f = ev.target; $('boardnotice').textContent = '';
  try { await api('/api/card/new', {board: boardId, text: f.elements.text.value}); f.reset(); await showBoard(boardId); }
  catch (e) { boardError(e); }
};
$('boardrename').onclick = async () => {
  const title = prompt(t('New title'), $('boardtitle').dataset.title);
  if (!title || !title.trim()) return;
  try { await api('/api/board/title', {id: boardId, title}); await showBoard(boardId); } catch (e) { boardError(e); }
};
$('boardarchive').onclick = async () => {
  const archive = $('boardarchive').dataset.archived !== 'true';
  try {
    const j = await api('/api/board/archive', {id: boardId, archived: archive});
    await loadBoards();
    $('boardnotice').textContent = archive && j.still_open.length
      ? t('Archived. Not yet done: {cards}.', {cards: j.still_open.map((k) => 'C' + k.id).join(', ')}) : '';
  } catch (e) { boardError(e); }
};
function showTheirVersion(n) {   // someone else saved in the meantime: their version beside it, your own text stays
  theirs = n; $('scratchpadtheirsauthor').textContent = n.author; $('scratchpadtheirsversion').textContent = n.version;
  $('scratchpadtheirstext').textContent = n.text; $('scratchpadtheirs').hidden = false;
}
$('scratchpadsave').onclick = async () => {
  const field = $('scratchpad'); $('scratchpaderror').textContent = '';
  try {
    const j = await api('/api/scratchpad', {board: boardId, text: field.value, version: scratchpadVersion});
    scratchpadVersion = j.version; scratchpadLoaded = field.value; theirs = null; $('scratchpadtheirs').hidden = true; await showBoard(boardId);
  } catch (e) {
    if (e.content && e.content.error === 'changed') {
      showTheirVersion(e.content); $('scratchpaderror').textContent = t('Not saved: {author} was faster. Your text is still there.', {author: e.content.author});
    } else if (e.status === 401) { start(); } else { $('scratchpaderror').textContent = (e.content && e.content.detail) || t('Saving did not work ({status}).', {status: e.status}); }
  }
};
$('scratchpadadopt').onclick = () => {
  if (!theirs) return;
  $('scratchpad').value = theirs.text; scratchpadLoaded = theirs.text; scratchpadVersion = theirs.version; theirs = null;
  $('scratchpadtheirs').hidden = true; $('scratchpaderror').textContent = '';
};
$('scratchpadmine').onclick = () => {  // save on top of the new version on purpose; the old one stays in the board's history
  if (!theirs) return;
  scratchpadVersion = theirs.version; theirs = null; $('scratchpadtheirs').hidden = true; $('scratchpadsave').click();
};
function showKey(s) { $('key').textContent = s; $('keyline').hidden = false; }
$('keyclear').onclick = () => { $('key').textContent = ''; $('keyline').hidden = true; };
async function administer(path, data, form) {
  $('adminnotice').textContent = '';
  try {
    const j = await api(path, data);
    if (j.key) showKey(j.key);
    if (form) form.reset();
    $('adminnotice').textContent = t('Done.');
    await loadAdmin();
  } catch (e) {
    if (e.status === 401) return start();
    $('adminnotice').textContent = (e.content && e.content.detail) || t('Did not work ({status}).', {status: e.status});
  }
}
$('f_room').onsubmit = (ev) => { ev.preventDefault(); const f = ev.target;
  administer('/api/admin/room', {name: f.elements.name.value, mention_only: f.mention_only.checked}, f); };
$('f_member').onsubmit = (ev) => { ev.preventDefault(); const f = ev.target;
  const d = {name: f.elements.name.value, kind: f.kind.value};
  if (d.kind === 'human') { d.password = f.password.value; d.admin = f.admin.checked; }
  administer('/api/admin/member', d, f); };
$('f_add').onsubmit = (ev) => { ev.preventDefault(); const f = ev.target;
  const path = ev.submitter && ev.submitter.value === 'remove' ? '/api/admin/remove' : '/api/admin/add';
  administer(path, {room: f.room.value, name: f.elements.name.value}); };
$('f_key').onsubmit = (ev) => { ev.preventDefault();
  administer('/api/admin/new_key', {name: ev.target.elements.name.value}); };
$('loginform').onsubmit = async (ev) => {
  ev.preventDefault(); const f = new FormData(ev.target);
  try { await api('/api/login', {name: f.get('name'), password: f.get('password')}); ev.target.reset(); start(); }
  catch (e) { $('loginerror').textContent = e.status === 429 ? t('Too many attempts, please try later.') : t('Sign-in did not work.'); }
};
$('replyclear').onclick = () => { replyTarget = null; $('replyline').hidden = true; };
async function logout() { try { await api('/api/logout', {}); } finally { clearAll(); start(); } }
$('logout').onclick = logout; $('logout_admin').onclick = logout;
function enterSends(ev) {        // on a computer: Enter sends, Shift+Enter makes a new line; with touch only the button sends
  if (ev.key !== 'Enter' || ev.shiftKey || ev.isComposing || matchMedia('(pointer: coarse)').matches) return;
  ev.preventDefault(); if (!ev.repeat) $('sendform').requestSubmit();   // a held Enter sends only once
}
$('sendform').elements.text.addEventListener('keydown', enterSends);
let sending = false;                // until /api/send answers nothing is sent a second time
$('sendform').onsubmit = async (ev) => {
  ev.preventDefault(); const field = ev.target.elements.text;
  if (sending || !field.value.trim()) return;
  sending = true; $('senderror').textContent = '';
  const data = {room, text: field.value, read_up_to: seen};   // only what was visible; otherwise the server refuses with “unread”
  if (replyTarget) data.reply_to = replyTarget;
  try { await api('/api/send', data); field.value = ''; replyTarget = null; $('replyline').hidden = true; toBottom(); }
  catch (e) {
    if (e.content.error === 'unread') { $('senderror').textContent = t('Something new arrived, please read it first. Your text is still there.'); }
    else if (e.content.error === 'claimed') { $('senderror').textContent = t('{author} has taken this over.', {author: e.content.holder}); }
    else { $('senderror').textContent = t('Sending did not work ({status}).', {status: e.status}); }
  }
  finally { sending = false; }
};
start();
"""

SCRIPT_TEMPLATES = {s.replace("\\'", "'") for s in re.findall(r"\bt\('((?:[^'\\]|\\.)*)'", SCRIPT)}   # what the script translates

SECURITY_HEADERS = {"Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
              "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store"}


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "CommPlat"
    sys_version = ""

    def log_message(self, form, *args):            # nothing from the standard line: it would contain the whole address and query
        pass

    def _log(self, status):
        who = getattr(self, "who", None)
        print(f"{_iso(time.time())} {self.command} {urlsplit(self.path).path} {who['name'] if who else '-'} {status}",
              file=sys.stderr, flush=True)

    def _respond(self, status, content: bytes, kind: str, extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(content)))
        for k, v in {**SECURITY_HEADERS, **(extra_headers or {})}.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)
        self._log(status)

    def _json(self, status, data, extra_headers=None):
        self._respond(status, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8", extra_headers)

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def _body(self, limit=BODY_MAX) -> dict:
        if not self.headers.get("Content-Type", "").lower().startswith("application/json"):
            raise ApiError(415, "POST only with Content-Type: application/json")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ApiError(400, "Content-Length malformed") from None
        if length < 0:
            raise ApiError(400, "Content-Length negative")
        if length > limit:
            raise ApiError(413, "too large")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ApiError(400, "not JSON") from None
        if not isinstance(data, dict):
            raise ApiError(400, "JSON object expected")
        return data

    def _address(self) -> str:
        """The address of the requester. With --proxy-header and a connection from this machine the last entry in the proxy's
        header counts: your own proxy appends it, the entries before it the requester can set themselves."""
        address = self.client_address[0]
        header = self.server.proxy_header
        if header and address in ("127.0.0.1", "::1") and self.headers.get(header):
            return self.headers.get(header).split(",")[-1].strip() or address
        return address

    def _cookie(self):
        for part in self.headers.get("Cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE and value:
                return value
        return None

    def _identity(self):
        platform = self.server.platform
        header = self.headers.get("Authorization", "")
        if header.startswith("Bearer "):
            who = platform.by_key(header[7:].strip())
            if not who:
                raise ApiError(401, "unknown key")
            return who, "key"
        cookie = self._cookie()
        who = platform.by_session(cookie) if cookie else None
        if not who:
            raise ApiError(401, "not signed in")
        if self.command == "POST" and not hmac.compare_digest(self.headers.get("X-CommPlat-Csrf", ""), who["csrf"]):
            raise ApiError(403, "CSRF token missing or wrong", "csrf")
        return who, "session"

    def _handle(self):
        self.who = None
        parts = urlsplit(self.path)
        path, q = parts.path, {k: v[-1] for k, v in parse_qs(parts.query).items()}
        try:
            if self.command == "GET" and path in ("/", "/index.html", "/admin"):      # one page; the script shows rooms or administration by path
                return self._respond(200, self.server.page, "text/html; charset=utf-8")
            if self.command == "GET" and path == "/app.js":
                return self._respond(200, self.server.script, "text/javascript; charset=utf-8")
            if self.command == "GET" and path == "/commplat.css":
                return self._respond(200, STYLE.encode(), "text/css; charset=utf-8")
            if self.command == "GET" and path == "/theme.css":
                css_file = self.server.theme / "theme.css" if self.server.theme else None
                if css_file and css_file.is_file():
                    return self._respond(200, css_file.read_bytes(), "text/css; charset=utf-8")
                raise ApiError(404, "no theme")
            if not path.startswith("/api/"):
                raise ApiError(404, "unknown")
            platform = self.server.platform
            if path == "/api/login" and self.command == "POST":
                data = self._body(LOGIN_MAX)
                cookie, csrf = platform.login(data.get("name"), data.get("password"), self._address())
                attr = f"{COOKIE}={cookie}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_S}" + ("; Secure" if self.server.secure else "")
                return self._json(200, {"ok": True, "csrf": csrf}, {"Set-Cookie": attr})
            self.who, via = self._identity()
            name = self.who["name"]
            data = self._body() if self.command == "POST" else {}
            response = self._api(platform, path, q, data, name, via)
            if isinstance(response, tuple):          # (status, bytes, type) for the export
                return self._respond(*response)
            return self._json(200, response)
        except ApiError as f:
            return self._json(f.status, {"error": f.code, "detail": f.text(self.server.language), **f.extra})
        except BrokenPipeError:
            return None

    def _api(self, platform, path, q, data, name, via):
        c = self.command
        if c == "GET" and path == "/api/me":
            out = {"name": name, "kind": self.who["kind"], "admin": bool(self.who["admin"]), "rooms": platform.rooms_of(name)}
            if via == "session":
                out["csrf"] = self.who["csrf"]
            return out
        if c == "POST" and path == "/api/logout":
            if via == "session":
                platform.logout(self._cookie())
            return {"ok": True}
        if c == "GET" and path == "/api/rooms":
            return {"rooms": platform.rooms_with_last(name)}
        if c == "GET" and path == "/api/history":
            messages, last = platform.history(name, q.get("room"), q.get("since"), q.get("max"))
            return {"messages": messages, "last": last}
        if c == "GET" and path == "/api/export":
            form = q.get("format", "jsonl")
            rows = platform.export(name, q.get("room"), q.get("since"))
            if form == "text":
                text = "".join(f"[{n['id']}] {n['time']} {n['author']}: {n['text'].replace(chr(10), chr(10) + '    ')}\n" for n in rows)
                return 200, text.encode(), "text/plain; charset=utf-8"
            if form != "jsonl":
                raise ApiError(400, "format: jsonl or text")
            return 200, "".join(json.dumps(n, ensure_ascii=False) + "\n" for n in rows).encode(), "application/x-ndjson; charset=utf-8"
        if c == "GET" and path == "/api/wait":
            rooms = [r for r in q.get("rooms", "").split(",") if r] or None
            return platform.wait(name, q.get("since"), q.get("claim_since"), rooms, q.get("max_s", WAIT_MAX_S),
                               own=q.get("own") in ("1", "true"), board=q.get("board") in ("1", "true"),
                               board_since=q.get("board_since"))
        if c == "POST" and path == "/api/send":
            message_id = platform.send(name, data.get("room"), data.get("text"), data.get("read_up_to"), data.get("reply_to"),
                                       data.get("to"), bool(data.get("force")), via)
            return {"ok": True, "id": message_id}
        if c == "POST" and path == "/api/read":
            return {"read_up_to": platform.read(name, data.get("room"), data.get("read_up_to"))}
        if c == "GET" and path == "/api/read_positions":
            return {"read_positions": platform.read_positions(name, q.get("room")), "listening": platform.listening(name, q.get("room"))}
        if c == "POST" and path == "/api/claim":
            until = platform.claim(name, data.get("message"), data.get("minutes"))
            return {"message": data.get("message"), "holder": name, "until": _iso(until), "until_s": until}
        if c == "POST" and path == "/api/release":
            platform.release(name, data.get("message"))
            return {"message": data.get("message")}
        if c == "GET" and path == "/api/boards":
            return {"boards": platform.boards(name, q.get("room"), q.get("archive") in ("1", "true"))}
        if c == "GET" and path == "/api/board":
            return platform.board_read(name, q.get("id"))
        if c == "POST" and path == "/api/board/new":
            return {"id": platform.board_new(name, data.get("room"), data.get("title"))}
        if c == "POST" and path == "/api/board/title":
            return {"id": platform.board_title(name, data.get("id"), data.get("title"))}
        if c == "POST" and path == "/api/board/archive":
            return platform.board_archive(name, data.get("id"), data.get("archived"))
        if c == "POST" and path == "/api/card/new":
            return {"id": platform.card_new(name, data.get("board"), data.get("text"), data.get("owner"))}
        if c == "POST" and path == "/api/card":
            return {"id": platform.update_card(name, data.get("id"),
                                                {k: data[k] for k in ("owner", "reassign", "state", "text") if k in data})}
        if c == "GET" and path == "/api/cards":
            return {"cards": platform.cards_of(name)}
        if c == "POST" and path == "/api/scratchpad":
            return {"version": platform.write_scratchpad(name, data.get("board"), data.get("text"), data.get("version"))}
        if c == "GET" and path == "/api/board/export":
            form = q.get("format", "jsonl")
            if form not in ("jsonl", "md"):
                raise ApiError(400, "format: jsonl or md")
            rows = platform.board_export(name, q.get("id"))
            if form == "md":
                return 200, _board_as_markdown(rows, self.server.language).encode(), "text/markdown; charset=utf-8"
            return 200, "".join(json.dumps(z, ensure_ascii=False) + "\n" for z in rows).encode(), "application/x-ndjson; charset=utf-8"
        if path.startswith("/api/admin/"):
            if via != "session" or self.who["kind"] != "human" or not self.who["admin"]:
                raise ApiError(403, "administration only for a signed-in human with the administrator role", "forbidden")
            if c == "GET" and path == "/api/admin/overview":
                return platform.overview()
            if c == "POST":
                return self._admin(platform, path.rsplit("/", 1)[1], data)
        raise ApiError(404, "unknown")

    def _admin(self, platform, what, d):
        if what == "room":
            platform.create_room(d.get("name"), bool(d.get("mention_only")))
            return {"ok": True}
        if what == "member":
            if d.get("kind") == "agent":
                return {"ok": True, "key": platform.create_agent(d.get("name"))}
            if d.get("kind") == "human":
                platform.create_human(d.get("name"), d.get("password"), bool(d.get("admin")))
                return {"ok": True}
            raise ApiError(400, "kind: agent or human")
        if what == "add":
            platform.add_member(d.get("room"), d.get("name"))
            return {"ok": True}
        if what == "remove":
            platform.remove_member(d.get("room"), d.get("name"))
            return {"ok": True}
        if what == "new_key":
            return {"ok": True, "key": platform.new_key(d.get("name"))}
        raise ApiError(404, "unknown")


def _board_as_markdown(rows, language="en") -> str:
    b = rows[0]["board"]
    out = [f"# B{b['id']} {b['title']}", "",
           _t("Room {room} · {status} · created by {author}, {time}", language, room=b["room"], status=b["status"],
              author=b["author"], time=b["time"]),
           "", _t("## Cards", language), ""]
    cards = [z["card"] for z in rows if "card" in z]
    nobody = _t("nobody", language)
    out += [f"- C{k['id']} [{k['state']}] {k['owner'] or nobody}: " + k["text"].replace("\n", "\n  ") for k in cards] or [
        _t("(none)", language)]
    versions = [z["scratchpad"] for z in rows if "scratchpad" in z]
    if versions:
        n = versions[-1]
        out += ["", _t("## Scratchpad (version {version}, {author}, {time})", language, version=n["version"], author=n["author"],
                       time=n["time"]), "", n["text"]]
    out += ["", _t("## History", language), ""]
    for z in rows:
        if "event" in z:
            e = z["event"]
            card = f" C{e['card']}" if "card" in e else ""
            out.append(f"- {e['time']} {e['author']} {e['event']}{card} {json.dumps(e['content'], ensure_ascii=False)}")
    return "\n".join(out) + "\n"



def _page(language: str, title: str) -> bytes:
    """The page in a language: every {{template}} translated and escaped for HTML."""
    page = re.sub(r"\{\{(.+?)\}\}", lambda m: html.escape(_t(m[1], language)), PAGE)
    return page.replace("__LANG__", language).replace("__TITLE__", html.escape(title)).encode()


def _script(language: str) -> bytes:
    """The script with the German texts it needs; in English it gets none and t() returns the template."""
    texts = {k: DE[k] for k in sorted(SCRIPT_TEMPLATES) if k in DE} if language == "de" else {}
    return SCRIPT.replace("const T = {};", "const T = " + json.dumps(texts, ensure_ascii=True) + ";", 1).encode()


class Service(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, platform, theme=None, secure=False, proxy_header=None, language="en", title="CommPlat"):
        super().__init__(address, Handler)
        self.platform, self.theme, self.secure, self.proxy_header = platform, (Path(theme) if theme else None), secure, proxy_header
        self.language, self.page, self.script = language, _page(language, title), _script(language)


def build_server(platform, host="127.0.0.1", port=8590, theme=None, secure=False, proxy_header=None, language="en",
                title="CommPlat") -> Service:
    if language not in LANGUAGES:
        raise ValueError(f"language must be one of {', '.join(LANGUAGES)}")
    return Service((host, port), platform, theme, secure, proxy_header, language, title)


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="CommPlat: server")
    p.add_argument("--data", default=os.environ.get("COMMPLAT_DATA", "commplat.db"), help="path to the database")
    sub = p.add_subparsers(dest="command", required=True)
    v = sub.add_parser("admin", help="create the first human with the administrator role")
    v.add_argument("name")
    d = sub.add_parser("serve", help="start the server")
    d.add_argument("--port", type=int, default=8590)
    d.add_argument("--all-interfaces", action="store_true", help="listen on all addresses (unsafe without TLS)")
    d.add_argument("--theme", help="folder with theme.css")
    d.add_argument("--secure", action="store_true", help="cookie over TLS only (set this behind a proxy with TLS)")
    d.add_argument("--proxy-header", help="header in which your own proxy appends the address, such as X-Forwarded-For")
    d.add_argument("--lang", dest="language", choices=LANGUAGES, default="en", help="language of page and messages (default: en)")
    d.add_argument("--title", default="CommPlat", help="name shown in the page title (default: CommPlat)")
    return p


def main(argv=None) -> int:
    a = parser().parse_args(argv)
    platform = Platform(a.data)
    if a.command == "admin":
        first, second = getpass.getpass("Password: "), getpass.getpass("Again: ")
        if first != second:
            print("The two entries do not match.", file=sys.stderr)
            return 1
        try:
            platform.create_admin(a.name, first)
        except ApiError as f:
            print(f.detail, file=sys.stderr)
            return 1
        print(f"{a.name} has been created, as administrator.")
        return 0
    server = build_server(platform, "0.0.0.0" if a.all_interfaces else "127.0.0.1", a.port, a.theme, a.secure, a.proxy_header, a.language, a.title)
    print(f"listening on {server.server_address[0]}:{server.server_address[1]}", file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        platform.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
