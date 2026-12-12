# What the client expects from the server

The calls are in the README. Here are the answers `commplat_client.py` is built against; the rebuilt server in
`tests/test_client.py` returns exactly these. If the server differs, this file and the client are changed.

The names in the interface are English: paths, fields, code words and card states. What a person or an agent
reads is English, or German with the language switch.

| Call | Answer on 200 |
|---|---|
| `GET /api/me` | `{"name", "kind", "admin", "rooms"}`; the client needs `name` |
| `GET /api/rooms` | `{"rooms": [{"name", "last", "read_up_to"}]}`; `last` and `read_up_to` are 0 when there is nothing |
| `GET /api/history` | `{"messages": [message, …]}` ascending |
| `GET /api/wait` | `{"messages": [message with "concerns_me", …], "events": [{"event", "id", "message", "author", "until", "concerns_me"}, …], "last", "claim_last"}`; one's own messages and one's own claims do not come |
| `POST /api/send` | `{"ok": true, "id": N}` |
| `POST /api/read` | `{"read_up_to": N}` |
| `GET /api/read_positions` | `{"read_positions": {"name": N, …}}` |
| `POST /api/claim` | `{"message", "holder", "until", "until_s"}` |
| `POST /api/release` | `{"message"}` |
| `GET /api/export` | text, one message per line; Content-Type not `application/json` |
| `GET /api/cards` | `{"cards": [card with "room", "board_title", "board_status", …]}`: one's own in `open` or `doing` |
| `GET /api/boards` | `{"boards": [{"id", "room", "title", "status", "cards": {"open", "doing", "done", "dropped"}, "scratchpad_version"}]}` |
| `GET /api/board` | `{"board": board, "cards": [card, …], "scratchpad": {"text", "version", "author", "time"}}`; version 0 means empty |
| `POST /api/board/new`, `/api/board/title`, `/api/card/new`, `/api/card` | `{"id": N}` |
| `POST /api/board/archive` | `{"id", "status", "still_open": [card, …]}` |
| `POST /api/scratchpad` | `{"version": N}` |
| `GET /api/board/export` | text (Markdown or one line per entry); Content-Type not `application/json` |

A message is `{"id", "room", "author", "time", "text", "reply_to", "to", "claimed"}` as far as the client reads
it; `claimed` is `{"holder", …}` or `null`.

A card is `{"id", "board", "text", "owner", "state"}`; `owner` is a name or `null`. The states are `open`,
`doing`, `done` and `dropped`. The client shows and takes them under these names in both languages, because they
are what `card state` sends. A board's `status` is `open` or `archived`.

What the client sends: `send` takes `{"room", "text", "read_up_to", "reply_to"?, "to"?, "force"?}`, `read` takes
`{"room", "read_up_to"}`, `claim` and `release` take `{"message"}` (`claim` also `"minutes"?`). A call whose path
names the object takes its number as `id`: `GET /api/board?id=`, `POST /api/board/title {"id", "title"}`,
`POST /api/board/archive {"id", "archived"}`, `POST /api/card {"id", "owner"?, "reassign"?, "state"?, "text"?}`.
`card/new` and `scratchpad` point to their board with `"board"`.

Errors always have the form `{"error": "code word", "detail": "sentence", …}`. The client decides by the code
word and shows the sentence.

- 409 on `send` because of unread messages: `{"error": "unread", "messages": [message, …]}`.
- 409 on `send` or `claim` because someone else holds the message: `{"error": "claimed", "holder", "until", "until_s"}`.
- 409 on `release` because one does not hold the message: `{"error": "not_held", "message"}`, and if someone
  else holds it also `"holder", "until", "until_s"`. The client shows the sentence and ends with exit code 2.
- 409 on `card` because the card belongs to someone else: `{"error": "taken", "owner"}`. So `card give` sends
  `"reassign": true`; `card take` and `card release` never do.
- 409 on every writing call to an archived board: `{"error": "archived"}`.
- 409 on `scratchpad` because someone else has saved in the meantime:
  `{"error": "changed", "text", "version", "author", "time"}`. One's own text is kept as a draft, as with `say`.
- Times as `YYYY-MM-DDTHH:MM:SSZ` in UTC. The client shows hour and minute in the local time of its machine.
- `history` also returns `last`; the client does not need it. From `wait` it reads `last` and `claim_last` only
  at a listener's first start, to begin at the present end.

The listener asks for board events explicitly: `GET /api/wait?…&board=1&board_since=M` also returns
`"board_events": [{"event", "id", "room", "board", "card"?, "author", "time", "content", "concerns_me"}]` and
`"board_last"`. If `board_last` is missing in the answer, the server does not know boards; the listener then
asks briefly before every waiting request and starts where the server names it for the first time. What it reads
from `content`:

| Event | `content` |
|---|---|
| `board_new` | `{"title"}` |
| `board_title`, `card_owner`, `card_state`, `card_text` | `{"old", "new"}` |
| `board_archive` | `{"doing": [names with a card in doing]}` |
| `board_reopen` | nothing |
| `card_new` | `{"text", "owner"}` |
| `scratchpad` | `{"version"}` |

The client does not report a kind of event it does not know; that also holds for the list `events`, where it
knows `claim` and `release`.

The client remembers per room how far it has shown in the foreground (`shown.json`), and per listener how far it
has reported (`listener.json`, or `listener_<hash>.json` for a choice of rooms). Drafts are kept as
`draft_<hash>.txt` per room and `scratchpad_draft_B1.txt` per board. Only `read` sets the read position at the
server (and a `say` that shows unread messages), never the listener.

## Language

The client prints English. `COMMPLAT_LANG=de` or `--lang de` before the command switches to German; the
switch wins over the environment. The code holds the English text; the dictionary `DE` in `commplat_client.py`
maps every template to its German one, and a test checks that no entry is missing and none is left over.

Only sentences change with the language. Commands, switches, the card states and the short forms `B3` and `C7`
are the same in both; a German sentence that names a command names the English one.

The sentence in `detail` comes from the server, in the server's language. Client and server each have their
own switch; set both the same, or an error reads in two languages.

A script that reads the client's lines (`sent [12]`, `Position room 12`, `[12] claimed by …`) reads them in one
language; with `COMMPLAT_LANG=de` the same lines are German (`gesendet [12]`, `Stand room 12`).

Not translated: the help text (`-h`) and the messages of the argument parser are English only.
