# NetBBS Developer Handbook

This handbook has three entry points: **write a door**, **integrate NetBBS Link**,
or **contribute to NetBBS**. It describes the current implementation and points
to the exact source, fixtures, and normative decisions needed to go further.

[All documentation](README.md) · [User handbook](NetBBS-User-Handbook.md) ·
[SysOp handbook](NetBBS-SysOp-Handbook.md)

## Contents

- [Choose your integration boundary](#choose-your-integration-boundary)
- [Set up a development checkout](#set-up-a-development-checkout)
- [Developing a native door](#developing-a-native-door)
- [Door launch metadata](#door-launch-metadata)
- [Door outbound posting](#door-outbound-posting)
- [Developing a chat bot](#developing-a-chat-bot)
- [Implementing NetBBS Link](#implementing-netbbs-link)
- [Two-node Link exercise](#two-node-link-exercise)
- [Contributing to NetBBS](#contributing-to-netbbs)
- [Node configuration reference](#node-configuration-reference)
- [Validation and release work](#validation-and-release-work)

## Choose your integration boundary

| Target | Interface | Starting reference |
| --- | --- | --- |
| A game or interactive external application | Supervised process, terminal streams, launch JSON, optional classic drop files | [Door runtime](../src/netbbs/doors/runtime.py), [Retro Trivia](../src/netbbs/doors/bundled/retro_trivia.py) |
| A door posting results to a message board | SysOp-enabled file-drop hook, door-specific label and allowlist | [Outbound implementation](../src/netbbs/doors/outbound.py) |
| A chat bot speaking in channels | Supervised process, JSON lines on stdin/stdout, SysOp grants per instance | [Bot API](NetBBS-bot-api.md), [botkit](../src/netbbs/bots/botkit.py), [Tally](../src/netbbs/bots/tally.py) |
| Another implementation of a NetBBS Link node | Signed events, authenticated HTTP operations, separate Noise real-time transport | [Events](../src/netbbs/link/events.py), [protocol](../src/netbbs/link/protocol.py), [transport](../src/netbbs/link/transport.py) |
| A change inside NetBBS | Domain functions and owned session/network flows | [Architecture and product design](NetBBS-design-doc.md), [engineering record](NetBBS-worklog.md) |

NetBBS Link is a peer protocol, not a general anonymous REST API for driving
a BBS. A door does not need to implement Link merely to publish game results;
use the outbound hook. NetBBS has no general external plugin API granting
arbitrary access to accounts, private mail, or administration.

Current compatibility identifiers are **door API 5**, durable **Link envelope
version 1**, and **real-time Link protocol version 4**. They version different
contracts; none is interchangeable with the package version. Link v1 is still
a pre-freeze protocol. Independent interoperability is unclaimed pending
[issue #71](https://github.com/Thiesi/NetBBS/issues/71).

## Set up a development checkout

Use Python 3.11+; NetBSD is the production design target and mainstream Linux
is supported. Windows is useful for development but does not exercise POSIX
signals, PTYs, descriptor inheritance, or production file permissions.

From a source checkout:

```sh
git clone https://github.com/Thiesi/NetBBS.git
cd NetBBS
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e ".[dev]"
python -m netbbs --version
```

On Windows PowerShell, create the environment with `py -m venv .venv`, then
use `.venv\Scripts\python.exe` for the commands instead of activation. The
`dev` extra includes pytest, the SSH dependency, and aiohttp. It is not
required for an operator installation.

Keep test state separate from a real node. To explore the UI locally, create
a disposable database through `python -m netbbs.admin --db /absolute/test/netbbs.db`,
then start `python -m netbbs` with a test TOML file. Set distinct database,
identity, and game-save paths and bind listeners to loopback. Use the
[SysOp handbook](NetBBS-SysOp-Handbook.md#first-account-and-configuration)
for the bootstrap procedure. Do not use production credentials or identity
directories for experiments.

## Developing a native door

### First exercise

1. Read [Retro Trivia](../src/netbbs/doors/bundled/retro_trivia.py): its
   `_load_door_info`, input helpers, `out_line`/`out_prompt`, and main loop
   show a complete stdlib-only application. Run the installed example with
   `python -m netbbs.doors.bundled.retro_trivia` in a real terminal.
2. Register that bundled example through **Content ▸ Doors ▸ Gallery**
   and play it over the caller transports you intend to support.
3. For your own program, use the **native-stdio** or **native-python-module**
   template. Set the absolute interpreter/executable, argv, and persistent
   installation directory. Keep minimum play level 255 until tested.
4. Read the launch JSON named by `NETBBS_DOOR_INFO`, select a supported API
   version, and honor the published geometry and display preferences.
5. Test normal quit, timeout, disconnect, repeated launches, and save recovery
   before opening the registration to callers.

See [the installation guide](NetBBS-door-guide.md#native-doors) for distributing
a packaged door to a SysOp. A separate game virtual environment avoids letting
your dependencies change the BBS environment.

### Input, output, and process lifetime

With the native stdio profile, standard input and output carry the caller's
terminal stream. Flush prompts; a buffered prompt the caller cannot see
cannot receive an answer. Handle end-of-input and broken output promptly.
Standard error is diagnostic output, not text shown to callers; the SysOp
can inspect a bounded recent excerpt.

Default encoding is UTF-8; CP437 translation is available for legacy profiles.
Do not assume ASCII byte count equals displayed width. Sanitize untrusted text
before adding ANSI, wrap by display columns, and use the reported dimensions.
Do not interpret the presence of a color capability as a reason to make
meaning depend on color alone.

For POSIX programs requiring a controlling terminal, choose the **PTY**
endpoint. For a socket-aware DOOR32 program, choose **socketpair**; the inherited
descriptor is private to the door bridge, not the caller's connection.
`DOOR32.SYS` names comm type 2, Telnet, and NetBBS is the Telnet peer on that
descriptor whatever the caller is connected with: it answers the door's Telnet
commands and keeps them off the caller's screen. A data byte `0xFF` is doubled
in both directions, and Enter arrives as the caller typed it.
A Linux executable is not a NetBSD executable, and a POSIX descriptor is not
a Windows Winsock handle.

NetBBS launches an argv vector without a shell. Profile arguments support
`{node_dir}`, `{install_dir}`, `{node}`, `{door_sys}`, and `{door32}`;
use doubled braces for literal braces. Shell pipelines, redirection, or
variable expansion in an argument do not become shell operations.

Unprofiled doors start in a disposable working directory. A native profile with
`install_dir` uses that persistent directory as its working directory, while
metadata and drop files remain in a separate disposable launch directory.
Never infer the metadata path from the current working directory.

The child inherits a deliberately narrow environment, plus approved profile
environment entries. Native profiles also receive `NETBBS_DOOR_NODE` and
`NETBBS_DOOR_NODE_DIR`; a profile supplies `TERM=ansi` unless overridden.
Use absolute interpreter and data paths rather than depending on a login shell.

Default resource limits include 300 CPU seconds, 256 MiB address space,
a 3,600-second wall-clock limit, and a five-second stop grace. Profile settings
may change them; a zero CPU/wall limit removes that particular ceiling subject
to the host's hard limits. CPU time is not elapsed session time. The two
ceilings end a run differently: the wall-clock limit sends `SIGTERM` (`SIGHUP`
first to a door on a PTY) and waits out the stop grace, while the CPU limit is
`SIGKILL` with no warning, because the soft and hard limits are set equal and
no `SIGXCPU` precedes it. A door
cannot save at the CPU ceiling; a door that must never be cut that way runs
with the ceiling raised or removed, and with no hard CPU limit on the service
itself, since a zero profile value only lifts the door to whatever hard limit
the service inherited.
The POSIX process-count limit is 256, or the host's hard limit if that is
lower. It applies to the real UID, not just one door: everything the node's
user runs counts, on Linux each thread. At the limit, a door can't start
another process or thread.
On shutdown/disconnect/timeout, NetBBS terminates and reaps owned processes,
escalating after the grace period. Save important progress during play, not
only at normal exit.

**Trust boundary:** a native door runs under the service account and can access
that account's files and network. The subprocess model and resource ceilings
are not a filesystem sandbox. Do not document a private temporary directory
as protection for the node's keys or database.

### Persistence and concurrency

Keep persistent data outside the temporary launch directory. For a profiled
third-party door, the installation directory is the usual root; document any
additional paths and how to back them up. Identify a player using the stable
`user_id` together with `node_id` if data can be shared between nodes. A node
never gives a deleted account's `user_id` to a new account. Two exceptions:
restoring an older backup, and an id freed before the node had this rule
(issue #1131) with no record of it in the moderation log.
Handles and display names can change. These fields are identifiers, not
credentials or evidence of user privileges.

Write saves atomically and validate them before replacing a usable generation.
Use appropriate locking or transactions for shared state. The profile's
`max_sessions` controls admission; raising it does not implement concurrent
game logic. Explain to the SysOp whether a world is per node, per player,
or shared across installations.

Voidrunner demonstrates persistent per-player careers and recovery; War Dialer
demonstrates a shared SQLite world. Both are considerably larger examples than
Retro Trivia. Their established save/ownership formats are not a generic
door API to reuse blindly. See the [game operations reference](NetBBS-door-guide.md)
for their maintenance and backup boundaries.

### Resize and browser behavior

For a native profile following the caller's geometry, PTYs receive terminal
size changes as `SIGWINCH`, and a single resize may deliver it more than once
(the kernel's own signal to the foreground group plus NetBBS's explicit one to
the process group), so a handler must be idempotent: read the current size and
redraw rather than count signals. Native stdio/socket profiles opt in with
`resize_signal`; NetBBS republishes the JSON dimensions atomically and sends
`SIGUSR1` on POSIX. Read the file again after notification and redraw. A
fixed-width profile,
a DOS profile, or an unprofiled launch does not acquire dynamic resizing
merely because the JSON contains dimensions.

The browser transport enters an explicit bounded raw door mode and restores
ordinary BBS mode on return. Send terminal bytes through the door endpoint;
a door should not manipulate the browser's NetBBS control protocol.
Check text decoding, control keys, backspace, and resizing in an actual browser
as well as a terminal client.

### Companion service and distribution

A profile can declare one long-lived companion service using the door's
executable and its own argv. It runs in `install_dir`, starts with the node
or on the first caller, and has PID or Unix-socket health checking.
Its memory/stop-grace settings are separate from a caller's limits; it has no
per-session CPU-seconds ceiling. NetBBS bounds restart attempts and exposes
service controls and diagnostics to the SysOp.

Ship a profile JSON alongside your package. The Compatibility screen accepts a
complete template (`executable_path`, `args`, `profile`) or a bare profile.
Use the installed [presets](../src/netbbs/doors/presets) and
[profile parser](../src/netbbs/doors/profiles.py) as the schema reference.
Document all path substitutions, installation permissions, runtime requirements,
service readiness, save locations, and safe backup/shutdown procedures.
See [companion-service setup](NetBBS-door-guide.md#doors-with-a-companion-service)
for the full profile shape and operator controls.

## Door launch metadata

### `door_info.json`

Every **native** door -- stdio, PTY or socket -- is given the path to a small
JSON file in `NETBBS_DOOR_INFO`. It is the NetBBS-native alternative to the
classic drop files, and such a door may use either or both.

Two kinds of registration deliberately get none of it:

- A **DOS** door. `NETBBS_DOOR_INFO` is set in the emulator's *host*
  environment and names a host path; nothing inside the guest sets it, and a
  DOS path could not reach it anyway. Give a DOS game the classic
  [drop files](NetBBS-door-guide.md#register-and-test-inside-netbbs) instead — which is what the
  DOS templates configure, and what a DOS-era program can actually read.
- A **remote** (RLogin or BBSLink) registration. NetBBS launches no process for it, so
  there is no environment to carry a path and no filesystem in common. The
  RFC 1282 handshake conveys only the configured local and remote identity
  strings and a terminal type; everything else about that caller stays on
  this side of the connection. A BBSLink registration is the same: it sends
  the caller's user number and nothing else about them.

| Field | Meaning |
| --- | --- |
| `door_api` | Contract version, currently `5`. Refuse a version you do not understand rather than probing for fields. |
| `handle` | The caller's NetBBS handle. |
| `user_id` | Their stable numeric id on this node, never reused for another account. |
| `terminal_width`, `terminal_height` | Current geometry; rewritten mid-run if the caller resizes and the door opted in (see the resize section above). |
| `color_depth` | `truecolor`, `256` or `16`. `16` is a classic BBS terminal that shows only the 16 ANSI colours: draw with SGR 30-37/40-47 and bold for bright. NetBBS rewrites 256-colour and truecolor codes to the nearest of the 16 for such a caller anyway, so a door that ignores the value still shows, only less finely. |
| `unicode_style` | The caller's own NetBBS glyph preference, so a door can match what they already chose. |
| `charset` | What the caller's terminal can show: `utf-8`, `cp437` or `ascii`. NetBBS converts the door's output to it, and a character the set lacks becomes the nearest substitute, or `?`. `unicode_style` cannot tell you this, because it is true on a CP437 terminal too, so check `charset` before drawing with characters outside CP437, such as quadrant blocks. Added within `door_api` 5 in NetBBS 7.42.0: an older node omits it, so keep today's behaviour as the fallback. |
| `quadrants` | Whether the caller's terminal shows the quarter blocks, U+2596–U+259F: true only for a `utf-8` terminal whose caller has them on. A UTF-8 font can lack them (PuTTY's default fonts do), and the caller's **Quarter blocks** preference says so: NetBBS turns it off for PuTTY's answerback, and the caller can set it either way. When it is false, NetBBS replaces each quarter block with the nearest half or full block, so draw with half blocks yourself for a finer picture. Added within `door_api` 5 in NetBBS 7.43.0: an older node omits it, so fall back on `charset`. |
| `transport` | `telnet`, `ssh`, `web`, `local`, or `unknown`. Key decoding and latency assumptions differ, particularly for the browser terminal. |
| `timezone` | The node's display timezone as an IANA name, for in-game clocks. Node-wide: NetBBS has no per-caller timezone. |
| `datetime_format` | The node's date and time display format, a Python `strftime` pattern such as the default `%d.%m.%Y %H:%M`, so a door can show dates the way the rest of the node does. It only ever uses `%Y %m %d %H %M %S %y %I %p %A %a %B %b %Z %z %%`, and NetBBS validates it, so it is safe to hand to `strftime`. It may contain `%Z` or `%z`, so format an aware time converted to `timezone`, not a naive one. Node-wide, like `timezone`. Added within `door_api` 5 in NetBBS 7.41.0: an older node omits it, so keep a fallback such as a profile setting of your own. |
| `node_name` | The node's display name, which a SysOp may change at any time. |
| `node_id` | A stable, opaque per-node identifier which survives a rename. Key a door's world on this, not on `node_name`. Not a credential. |
| `session_limit_seconds` | The effective wall-clock cap for *this* launch — the tighter of the profile's limit and any lower bound the launch itself imposes — so a door can warn before it is cut off. Absent when nothing bounds the run. |
| `outbound` | Present **only** if a SysOp switched this door's outbound hook on: `label` (the name its posts appear under), `directory` (where to drop a request, relative to the file's own directory), `results` (absolute path where outcomes are kept across launches; for a door in a VM, a copy under `/mnt/node` taken at launch), `boards` (every board it may name), `posts_per_hour`, `channels` (every chat channel it may speak in; since `door_api` 4) and `chat_lines_per_hour`, and `events` while the SysOp has game events switched on (since `door_api` 5). See [Door outbound posting](#door-outbound-posting) and [Game events and standings](#game-events-and-standings). |

Treat every field as optional and absence as "unknown": that is how the file
stays compatible as it grows. Two notes on what is deliberately **not** there.
`node_fingerprint` (the Link identity) is not published yet — the node's own
identity is not held in the database, so supplying it would mean threading it
into the door runtime; `node_id` is what a door keying its world on the node
needs today. And nothing here is a credential or a privilege: no password, no
email, no user level, no IP address. A door learns who the caller says they
are, not what they may do.

The version field is the contract discriminator. For supported versions, allow
documented optional fields to be absent and ignore unknown additive fields.
A field may also be added within a version, without a `door_api` bump, when
a door that ignores it loses nothing: `datetime_format`, `charset` and
`quadrants` arrived that way in `door_api` 5. Such a field is documented with the NetBBS release that first
sends it, and is absent on older nodes.
Require whichever identity or capability fields your own feature actually
needs, and fail clearly if they are unavailable. The implementation currently
publishes `unicode_style` as a boolean.

The bundled War Dialer may additionally receive `war_dialer_owner`; it is a
private world-ownership convention, not a general authentication facility.

## Door outbound posting

The hook is opt-in per registered door and publishes under a persistent,
distinct door label. The playing caller does not lend their account or level
to the request. The SysOp chooses permitted boards and chat channels, and two
per-door hourly ceilings: six board posts and thirty chat lines by default.
Normal board moderation still applies, and a channel's moderators can mute a
door in their channel. A door posts and chats only while every caller may play
it (its minimum play level is 0): while it is gated, every request is refused
with a reason saying so, even though `outbound.boards` and `outbound.channels`
still list its allowed targets.

A live node with Link identity can queue a successful linked-board post for
federation. A standalone admin launch has no live Link context. SysOp
compatibility tests are rehearsals: they publish nothing, and each request is
answered with what would have happened.
This interface posts to message boards and speaks one-line messages in chat
channels; it does not send private mail or perform administrative operations.

### Request and result contract

A door learns about its hook from `door_info.json` (see
[Door launch metadata](#door-launch-metadata)). The `outbound`
key is **absent** when the hook is off, which is the only supported way to
test for it:

```json
"outbound": {
  "label": "Karst41.door",
  "directory": "outbound",
  "results": "/home/netbbs/.netbbs/door-outbound/3",
  "boards": ["Chronicle"],
  "posts_per_hour": 6,
  "channels": ["lobby"],
  "chat_lines_per_hour": 30
}
```

If `"rehearsal": true` is present, a SysOp is *testing* this door rather than
a caller playing it. The drop directory works exactly as it always does, so
your posting path is exercised, but nothing written is published and nothing
counts against the rate ceiling. Each request is still answered, with
`"status": "rehearsal"` and a `"would"` field saying what a real session would
have got -- `"posted"` (with the `board`) or `"rejected"` (with the `reason`).
Say so rather than reporting a post you did not make.

`directory` is relative to the directory holding `door_info.json`, and NetBBS
has already created it. To post, write one JSON file there:

```json
{"board": "Chronicle", "subject": "Season 1 closes", "body": "..."}
```

- Write it under a temporary name and **rename it into place** with a `.json`
  extension. NetBBS ignores anything not ending in `.json`, so a half-written
  file is never read. The check is case-insensitive, so `POST.JSON` counts.
  Use your language's atomic rename — `Path.replace` in Python, `rename(2)`
  in C.
- Keep a request under about 216 KB. A larger one is refused unread rather
  than loaded into the BBS process.
- `board` may be omitted if exactly one board is allowlisted. With more than
  one, a request that names none is refused rather than guessed at.
- `subject` must be non-empty; `body` may be empty.

To speak in a chat channel instead, name a `channel` (and no `board`):

```json
{"channel": "lobby", "body": "Sector 7 has fallen to the Kessari."}
```

- `channel` is required, with or without its `#`. It must be one of
  `outbound.channels`.
- `body` is **one line**. Surrounding whitespace, including a trailing
  newline, is dropped; a line break inside it is refused -- send each line as
  its own request. Control characters (escape sequences among them) are
  removed before anyone sees the line. At most 4000 bytes of UTF-8.
- `kind` may be omitted or `"message"`; nothing else is accepted.
- The line appears in the channel as the door's label, styled so callers can
  tell it from a person, and reaches Link peers carrying the channel. It is
  delivered to the people in the channel within about two seconds, like a
  board post, and stays in the channel's scrollback.
- Chat lines count against `chat_lines_per_hour`, never against
  `posts_per_hour`, and the reverse.
- A channel's moderators can `/mute <label>` your door there, for a time or
  indefinitely. While muted, lines to that channel are refused; the channel
  stays in `outbound.channels`, because the mute ends on its own.

A chat line cannot be taken back once sent: chat has no retraction, and on a
Linked channel the line has already gone to every peer. Send what you would
be content to leave standing.

Requests are picked up while the door runs -- up to 16 every two seconds, so
a single request is answered within about two seconds and a burst of 100 takes
about 13 seconds -- and once more when it exits. A pick-up answers requests
in the order of their names, so a door that numbers its requests should
zero-pad the numbers (`say0009` before `say0010`); otherwise `say10` is
answered before `say9`, and when a ceiling is reached it is the later line
that gets through. For each one, NetBBS
removes the request and writes a result into the directory named by
`outbound.results` -- an absolute path outside the working directory, because
the working directory is deleted the moment the run ends and a result left
there could never be read after it. A running door can poll that directory for
the outcome of what it just posted.

Each request is answered exactly once: NetBBS takes it out of the drop
directory before reading it, so reusing a request name for a later request is
fine -- it is a new request with a receipt of its own.

Result files are named `<launch>.<sequence>.<your request name>.result.json`,
where `<launch>` differs for every run and `<sequence>` for every answer. Do
not construct that name: read the directory, parse each file, and match on the
`request` field it carries. This
is what lets two sessions of the same door run at once without one
overwriting the other's outcome — which matters for any door that permits
more than one player at a time. A receipt is renamed into place whole, but a
read can still fail for a moment just after, on Windows especially (a virus
scanner may hold the new file): treat a failed read as "not yet" and try again
on your next poll.

```json
{"status": "posted", "post_id": "...", "board": "Chronicle", "moderated": true,
 "request": "chronicle", "at": "2026-09-12T18:04:11.502133Z"}
{"status": "rejected", "reason": "board 'Private' is not allowlisted for this door",
 "request": "chronicle", "at": "2026-09-12T18:04:11.502133Z"}
{"status": "posted", "channel": "lobby", "request": "say", "at": "2026-09-26T20:41:07.118420Z"}
```

If a SysOp switched the hook off while your door was running, its requests are
simply dropped and no result is written — there would be nowhere you could
find one, since the next launch has no `outbound` block at all. That absent
block is how you learn the hook is off.

A refusal is never queued for later — a post held back and published after a
SysOp revoked the allowlist is the surprise the switch exists to prevent. Your
door can read the result later in the same session, or on its next launch;
`"moderated": true` means the post is waiting for the SysOp's approval rather
than already visible.

Reasons you can expect to see, and what they mean for the door:

| `reason` contains | What happened |
| --- | --- |
| `not switched on` | The SysOp has not enabled outbound. Stop trying. |
| `no board is allowlisted` | Enabled, but nothing is allowed yet. |
| `not allowlisted for this door` | The board name is wrong, or was revoked. |
| `matches more than one` | Two allowlisted boards differ only by case; spell one exactly. |
| `more than one allowlisted board` | Name a board in the request. |
| `rate limit reached` | Try again later; the ceiling is in `posts_per_hour`, or `chat_lines_per_hour` for a chat line. |
| `no chat channel is allowlisted` | No channel is allowed yet. |
| `board or a channel, not both` | A request named both; send two requests. |
| `must be one line` | The chat body held a line break. |
| `at most 4000 bytes` | The chat line was too long. |
| `muted this door` | A moderator of that channel muted your door there. Stop sending to it until the mute ends. |
| `bridged to MRC` | The channel was bridged to MRC after it was allowed; doors never speak there. |
| `larger than` | The request exceeded the size limit and was not read. |
| `requests in one session` | You wrote more in one session than a drain answers. |
| `were not seen` | Your drop directory held more entries than one drain looks at. This receipt's `request` is empty: it answers for the directory, not one file. |
| `switch it on again` | The account that enabled the hook is gone, so it has lapsed until a SysOp vouches for the door again. |

Results are bounded receipts, not an indefinitely retained event stream. A
missing receipt is not proof of publication or rejection. Persist your own
request identifier in your game data and choose request filenames accordingly.
Do not promise exactly-once delivery after a crash or retry merely because
result files have unique launch prefixes.

Backup and restore carry receipts with the node. A restore replaces the
receipts on disk with the ones belonging to the database it restores, so a
receipt never survives into a generation that never issued its post, and a
`"posted"` receipt in an archive names a post that archive's database snapshot
contains — unless the post had since been deleted, which a running node shows you
just the same (deleting a board takes its posts and leaves the receipts). A
restored node can also hold a published post whose receipt is missing, the same
case as a pruned receipt. Neither direction is proof: a missing receipt is not
grounds on its own for publishing again, and a receipt is a record of what was
published, not of what is still there.

Name your requests as ordinary filenames. A receipt is named after the request
it answers, so a request name holding a path separator — legal on the POSIX
target — makes a receipt that is one file there and a path on another platform.
Backups leave those out rather than carry a name that does not travel.

### Game events and standings

Since `door_api` 5 a door can report what a caller earned -- a rank, a
top-tier achievement, a season's medals, a capture, a perfect round, or a
new season of the game itself -- and a top-ten standings table. Nothing is published when you report it: NetBBS keeps
the event in a bounded journal, and a chat bot the SysOp granted your door
announces it, in a sentence NetBBS words, in the channel the SysOp chose.
`!top <door>` answers your standings. Both go through the same drop directory
and receipts as a board post.

`outbound.events` is present only while the SysOp has game events switched on
for your door, a switch of its own beside posting:

```json
"events": {
  "types": ["rank", "achievement", "medal", "capture", "perfect", "season"],
  "events_per_hour": 12,
  "title_max": 80,
  "standings_rows": 10
}
```

An event names the type, the caller's `user_id` from `door_info.json` and a
short title:

```json
{"event": {"type": "rank", "user_id": 12, "title": "Merchant Captain"}}
{"event": {"type": "medal", "user_ids": [7, 12, 31], "title": "Season 4"}}
{"event": {"type": "season", "title": "7 missions, through November"}}
```

| `type` | `title` | What a bot says |
| --- | --- | --- |
| `rank` | the rank reached | `Nib reached Merchant Captain in Voidrunner.` |
| `achievement` | the achievement's name | `Vex earned the achievement "Untouched" in Voidrunner.` |
| `medal` | the season, with `user_ids` (1-3, gold first) instead of `user_id` | `Season 4 of War Dialer closed: gold Vex, silver Quill, bronze Nib.` |
| `capture` | what was captured | `Quill captured the Kowloon exchange in War Dialer.` |
| `perfect` | optional: the round's topic | `Mara answered every question in a Retro Trivia round (Arcade Classics).` |
| `season` | what the new season holds, with no `user_id` | `A new Lunar Lander season begins: 7 missions, through November.` |

- The set is fixed: another `type` is refused, and you cannot word the line.
  The handle is looked up when the bot announces, so a renamed caller shows
  under their new name. Send a type only when `types` lists it: `season`
  arrived within `door_api` 5 in NetBBS 7.43.0, and an older node refuses it.
- A `season` event names nobody, so it is never dropped for consent and is
  refused if it carries a `user_id`. It counts against `events_per_hour` like
  any other. Send one when a season starts, not on every launch.
- `title` is one plain line of at most 80 characters; control characters and
  line breaks become spaces.
- **Report only what was earned live, in this session.** A save upgraded to a
  new version of your game may unlock past achievements the first time it
  opens; report none of those, or the channel gets a burst of old news.
- A caller who switched "Game results announced in chat" off in their profile
  is left out of the event, and an event left naming nobody is answered
  `{"status": "dropped"}`: not stored and not counted against the ceiling.
  The same goes for the guest account, and for a disabled or pending one. A
  `medal` keeps each remaining caller's place: bronze stays bronze when silver
  is left out.
- Events count against `events_per_hour`, never against the board or chat
  ceilings. A request is at most 2048 bytes as written.
- A season's close may name callers other than the player. Each is checked on
  their own.

A standings snapshot is your game's own top ten, as your game ranks it:

```json
{"standings": {"title": "Hall of Fame", "rows": [
  {"user_id": 7, "value": "182,400 cr", "label": "Legend of the Frontier"},
  {"user_id": 12, "value": "96,150 cr"}
]}}
```

- `title` is at most 40 characters; `rows` at most 10, each with a `user_id`,
  a `value` of at most 24 characters and an optional `label` of at most 40. A
  caller appears once.
- Each snapshot replaces the last; write a new one when the order changes, or
  `"rows": []` after a season reset. It is not counted against a ceiling. A
  request is at most 8192 bytes as written.
- `!top` leaves out callers who may not be named and numbers the rest from 1,
  so keep sending your full top ten.

The receipts: `{"status": "accepted", "type": "rank", "named": 1, "event_id": 41}`,
`{"status": "accepted", "standings": 2}`, `{"status": "dropped", "reason":
"..."}`, or `"rejected"` with one of these reasons:

| `reason` contains | What happened |
| --- | --- |
| `game events are not switched on` | The SysOp has not switched events on. Stop reporting. |
| `limited to callers at level` | Not every caller may play your door, so nothing is announced. |
| `must be one of` | An unknown `type`. |
| `needs 'user_id'`, `needs 'user_ids'` | The subject is missing or not an account id. |
| `no account has user_id` | That account does not exist on this node. |
| `rate limit reached` | Over `events_per_hour`. |
| `at most` | A field or the request was too long. |
| `one of a board post, a chat line, an event or standings` | A request held more than one of `board`, `channel`, `event`, `standings`. |

In a rehearsal (a guest's call on a bundled door, or a SysOp's test) the
receipt is `{"status": "rehearsal", "would": "accepted", ...}` and nothing is
stored.

## Developing a chat bot

A chat bot is a program the node starts and supervises; it speaks as
`<Name>.bot` through JSON lines on stdin and stdout, with only the grants the
SysOp gives its instance. The [bot API](NetBBS-bot-api.md) is the contract.

1. Read [botkit](../src/netbbs/bots/botkit.py), the standard-library helper
   that owns the handshake, action ids and result callbacks, dispatch by event
   type and ordered state saves. Import it as `netbbs.bots.botkit`, or copy
   the one file next to your bot for an interpreter without NetBBS.
2. Read the two examples written on it: [Baud](../src/netbbs/bots/baud.py)
   (addressed commands, queries, reminders on ticks, announcements) and
   [Tally](../src/netbbs/bots/tally.py) (whole-channel reading, where a bot
   says rather than replies).
3. Create an instance in the SysOp console with your program under
   **Program arguments**, and run it with the editor's **Try** field. Try runs
   the draft against a scratch database, state and channel, shows each event,
   action and result and the program's stderr, and rehearses model requests.
   See [Writing a bot](NetBBS-bot-api.md#writing-a-bot).
4. Enable it in a real channel only once it behaves in Try.

The host passes no `PYTHONPATH`, and the working directory is the instance's
state directory: give absolute paths. Stderr is discarded outside Try.

## Implementing NetBBS Link

### Scope and reading order

Read [design sections 7–12](NetBBS-design-doc.md#section-map)
for identity, events, synchronization, linked-resource lifecycle, mail,
files, and trust. The design reference specifies meaning; exact serializers,
validators, and fixtures pin the current wire format.

The implemented protocol supports linked message boards, channel messages,
file catalogues/on-demand chunks, ordinary home-node-encrypted mail, trust
signals, real-time chat/presence, and Link Communities (design reference
§6.5). Board origin transfer and origin-authorized post moderation exist. Do
not infer channel/file-area origin succession, Community origin transfer,
client-side mail decryption from a generic event envelope. Delegated Link
moderation, channel origin succession and cross-node `/dm` chats are their
own event and frame types (design reference §16, issues #1357 and #1368).

### Canonical bytes and signed identities

Durable event content uses an envelope containing `netbbs_protocol`,
`object_type`, and `payload`. The object type is part of the signed and
hashed bytes, providing domain separation. Wire dictionaries also carry
type-specific signature/content-ID fields: use each event's `to_dict`/
`from_dict` and builder/verifier pair rather than signing an arbitrary
serialization of the whole transport dictionary.

The binding canonicalization rules are:

- Normalize every string, including object keys, to Unicode NFC.
- Reject duplicate wire keys and keys colliding after normalization.
- Sort object keys by Unicode codepoint order at every nesting level.
- Use compact JSON separators and ASCII escaping (`ensure_ascii=True` in
  the reference implementation), then UTF-8 bytes. Non-ASCII characters are
  escaped, including surrogate pairs where required.
- Forbid floats. Integers must be within ±(2^53−1); booleans remain booleans.
- Distinguish absent fields from explicit JSON null. Follow each event's schema.
- Hash those bytes with the reference BLAKE2b content-ID parameters; do not
  substitute an identity fingerprint or a file-blob hash.

Reference: [canonicalizer](../src/netbbs/boards/content_id.py),
[event envelope and strict JSON parser](../src/netbbs/link/events.py), and
[canonical vectors](../tests/fixtures/link_canonical_vectors.json).
Reproducing the vectors is necessary for canonical-format compatibility,
but it does not alone prove protocol interoperability.

Node root keys authorize/revoke operational signing and transport keys.
Verify the transition chain and the currently authorized key before trusting
a message. User and node identities are distinct. Friendly names and managed
DNS names are presentation/routing claims; the fingerprint remains the
authority for peer identity, trust, and durable attribution.

Ordinary linked contributions use `node_vouched_user`: the home node vouches
for the author. The existence of other author-tier names in the design does
not mean their signing/decryption workflows are implemented.

### HTTP operations

All paths below have prefix `/link/v1`. The braces are path parameters.

| Method and path | Purpose |
| --- | --- |
| POST `/hello` | Mutual identity/endpoint exchange |
| POST `/events/{fingerprint}` | Push signed events |
| POST `/peers/{fingerprint}` | Authenticated peer discovery |
| POST `/inventory/{fingerprint}` | Signed bounded catch-up request |
| POST `/trust-pull/{fingerprint}` | Pull authorized trust material |
| POST `/trust-deposit/{fingerprint}` | Leave one's own signed trust objects with the node that relays for it |
| POST `/attestation-bundle` | Deliver an issuer's sealed attestation snapshot; the bundle authenticates itself |
| POST `/identities/{fingerprint}` | Fetch the hello bundles held for named fingerprints |
| POST `/file-chunk/{fingerprint}` | Request bounded file bytes and signed response metadata |
| POST `/relay-consent/{fingerprint}` | Negotiate relay consent |
| POST `/relay-mailbox/{fingerprint}/deposit` | Deposit relayed work for an unreachable recipient |
| POST `/relay-mailbox/pickup` | Authenticated pickup by the recipient |

The unauthenticated GET peers route exists only in compatibility/test contexts
with policy enforcement off; it is not the live-node discovery API.
HTTP success does not replace event verification.

Start with `HelloMessage`, `LinkNode.build_hello`/`handle_hello`, and
`LinkServer` in [protocol.py](../src/netbbs/link/protocol.py) and
[transport.py](../src/netbbs/link/transport.py). Follow the corresponding
`dial_*`, `request_*`, signing, verification, and `from_dict` functions
for each operation you implement. Do not assume all requests have the same
outer shape or authentication fields.

Inventory requests bind requester, intended responder, timestamp, and nonce
to the signature. Verified admission, clock-skew/replay checks, and trust
policy remain necessary even for an empty inventory. A hello exchanges identity
state; it does not transfer all resource history.

Implement bounded request sizes, response reads, resource counts, pending
events, retry storage, and replay caches. A single oversized event cannot be
allowed to block a queue indefinitely. Consult current source constants rather
than assuming a nominal event-count batch fits the transport byte limit.

### Event acceptance, storage, and catch-up

A receiver verifies format, signature, origin/author authority, trust policy,
and chain/dependency state before applying an event. A valid signature alone
does not authorize a moderation action or origin transfer. Unknown or incompatible
objects must follow the specified rejection/compatibility behavior, not become
unvalidated pass-through content.

Accepted events, local materialization, and search/unread projections are
different layers. Persist enough state to reconstruct them after restart.
A carried board must produce local readable posts, not merely retain envelopes.
Order chains by their dependencies, not solely by timestamps.

Inventory and pull transfer missed board/channel/file-area events through
carriers. A board's pre-promotion local history is not backfilled by promotion.
File-area synchronization carries metadata; bytes are fetched separately,
checked against signed descriptors and hashes, and may be unavailable after
the origin withdraws the file. A withdrawal is not a generic permission for
a peer to delete arbitrary local data.

Use [link storage](../src/netbbs/link/store.py),
[board bridge](../src/netbbs/link/boards.py), and
[synchronization](../src/netbbs/link/sync.py) alongside the protocol reference.
Inspect caller paths as well as builders: a defined primitive is not proof
that the live node exposes a workflow.

### Real-time transport

Real-time records use a separate versioned protocol over
`Noise_XX_25519_ChaChaPoly_BLAKE2s`. Authenticate the Noise static key against
the node's authorized transport identity and validate the encrypted version
advertisement before accepting application records. Bind an outbound session
to the fingerprint you intended to reach.

Length-prefixed ciphertext records are bounded to 65,535 bytes. Use the framing,
handshake, and record validators in [transport.py](../src/netbbs/link/transport.py)
and [protocol.py](../src/netbbs/link/protocol.py), including their timeout and
resource limits. The real-time listener is distinct from the HTTP endpoint;
do not send Noise bytes to an HTTP route.

Live relay proxies raw bytes below Noise. Endpoints still authenticate each
other; a relay does not acquire the endpoint's identity. One- and two-relay
paths are implemented. Live subscriptions carry chat/presence and bounded
scrollback-on-join, alongside asynchronous durable synchronization.
A session has one active chat surface; background simultaneous memberships
are not implemented. Cross-node invitation chats use the `direct_chat_*`
frames, sent only to peers advertising `direct_chat_v1` (issue #1368).

### Interoperability evidence

Work in this order: canonical vectors; key/signature verification; mutual hello;
one linked resource and signed post; catch-up after restart/partition; malformed
or unauthorized traffic; then optional file, mail, trust, relay, and live features.

The [Link protocol tests](../tests/test_link_protocol.py),
[transport tests](../tests/test_link_transport.py), and
[sync tests](../tests/test_link_sync.py) provide executable examples.
The normative design and [readiness gate](NetBBS-phase4-readiness.md)
describe the broader adversarial cases. Record which features, versions,
platforms, and independent implementations you exercised. Passing Python
tests or canonical vectors alone is not a claim of public federation readiness.

## Two-node Link exercise

Use separate disposable directories, databases, identities, ports, and game
paths. Install the development dependencies above. This exercise is for
loopback; the SysOp handbook covers deployment.

Create `node-a/netbbs.toml` with:

```toml
[node]
identity_dir = "netbbs_identity"
name = "node-a"

[database]
path = "netbbs.db"

[ssh]
enabled = false

[telnet]
enabled = true
host = "127.0.0.1"
port = 2323

[link]
enabled = true
host = "127.0.0.1"
port = 7862
outgoing_only = false
advertised_host = "127.0.0.1"
advertised_port = 7862
seeds = ["http://127.0.0.1:7863"]
sync_interval_seconds = 5
```

For node B, use name `node-b`, Telnet port 2324, Link/advertised port 7863,
and seed `http://127.0.0.1:7862`. Configuring both seeds makes the intended
two-way exchange explicit without relying on discovery scheduling.

1. Run `python -m netbbs.admin --db node-a/netbbs.db` and repeat for node B.
   Create a SysOp in each and set distinct public **Node name** values through
   onboarding/Settings. TOML `[node] name` is the identity-file label, not that
   public name. Decline managed DNS and reliable-node participation for this
   isolated exercise; explicit `[link] enabled = true` still enables the local
   pair.
2. In two separate terminals using the environment's interpreter, change to
   `node-a` or `node-b` and run `python -m netbbs --config netbbs.toml`.
   The full-peer warning is expected for these loopback configurations.
3. Connect to each Telnet port and open **Operations ▸ Link status**. Confirm the
   peer identities, then **Establish** the other node under **Peers** on both
   sides: until then nothing is exchanged. Record the fingerprints before
   testing restart.
4. On A, create a board through **Content ▸ Message boards**, then use its
   **Link this board** action. Review and save the settings shown by the
   current editor. Post a new message after promotion.
5. On B, inspect/carry the linked resource as needed, approve the post in the
   board's **Queue** (an author new to B needs approval), and browse it.
   Confirm author identity and body, not merely an incremented event count.
   Posts created before promotion remain local.
6. Send mail from A to the account on B, using B's full fingerprint as the node
   address to avoid naming ambiguity. Read the delivered mail on B and inspect
   the acknowledgement/delivery state on A.
7. Stop and restart A. Its fingerprint and peer state should persist. Repeat
   with B offline during a post, then verify catch-up after B returns.

The existing [quickstart smoke script](../scripts/link_quickstart_smoke_test.py)
walks this flow with two real node processes and a scripted Telnet caller, in
about half a minute. It picks free ports, keeps its nodes from reaching anything
but loopback, and removes everything it made. Inspect its actual assertions
before treating a run as evidence for a changed UI.

## Contributing to NetBBS

### Architecture and ownership

Read [AGENTS.md](../AGENTS.md), the
[design reference](NetBBS-design-doc.md), current issues, and the
[engineering record](NetBBS-worklog.md) before substantial changes.

| Package/surface | Responsibility |
| --- | --- |
| `auth`, `identity` | Accounts, authentication, key identities |
| `boards`, `files`, `chat`, `mail` | Synchronous local domain behavior |
| `communities`, `permissions`, `moderation` | Grouping, effective access, grants, audit |
| `storage` | SQLite, immutable migrations, database execution lanes |
| `net` | Sessions, terminal flows, transport orchestration |
| `rendering` | ANSI, display-column wrapping, screen/editor primitives |
| `link` | Federation protocol, persistence, distribution, local-domain bridges |
| `mrc` | Separate external chat bridge |
| `doors` | Registry, profiles, process/endpoints, services, bundled games |
| `web/` at repository root | Public project website |
| `src/netbbs/web/` | Browser caller transport and packaged assets |
| `services/` | Separately deployed project services, not automatically installed with the BBS |

Domain functions remain synchronous and `db`-first. Async flows dispatch database
work through the owning `DatabaseLane`; do not run blocking SQLite work on
the event loop or share a connection across arbitrary threads. Keep local domains
independent of Link: bridge modules may call local domains, not the reverse.

Use transactions for multi-row invariants and real connections for contention
tests. Shipped migrations are immutable. Test table rebuilds with realistic
foreign-key children; a successful empty-database migration is insufficient.

The creator of an async task owns cancellation, gathering, and failure retrieval
on every exit path. Cleanup failures must not mask the original exception.
Bound resources influenced by callers/peers and make exhaustion visible.

### Terminal and interaction contracts

Ordinary output uses `Session.write_line` and prompts use `write_prompt`.
Wrap by display columns, accounting for wide/combining characters, tabs, and
cursor controls. Sanitize untrusted segments before styling; never sanitize
a completed trusted ANSI composition. Fixed artwork uses preformatted output
but must still fit or wrap.

Screens reached by a hotkey show content first and provide a way back without
writing. Collect multi-field edits in a draft; save once. A rejecting save must
raise the editor's designated error so the draft stays open. See design
[section 3.5](design/03-caller-interface.md#35-interaction-model-for-screens-issue-282)
for confirmation and draft behavior.

A screen never spells its breadcrumb (issue #1246). A screen that leads to
further screens names itself with `@located("Outbox")`, or with
`with entered(session, name):` for a name known only at run time (a board, a
user). It draws its own frame with `own=True`: `crumbs(session, own=True)` for
`screen_title`, or `own=True` on `pick_item`, `edit_resource_draft` and
`_detail_title`. Everything it opens draws as its child by default. A screen
that opens nothing names nothing. `tests/test_location.py` refuses a typed
`breadcrumb=` anywhere in `netbbs.net`, and it walks every SysOp gallery screen
to check that each sits beside or under the screen that opened it.

A few keys mean the same on every hotkey screen (issue #1158, §3.5 "Keys that
work everywhere"): `B` and Esc go back, `<` `>` turn a page, `/` finds, and
`?`, F1 and Ctrl-H show help. A new screen:

- never gives one of them another meaning. `DetailAction` refuses them (and
  digits) as hotkeys;
- answers help. A hotkey read returns `HELP_KEY`, a structured read
  `EditorKey(CTRL, "h")`. `help_overlay.show_menu_help` builds the page from
  the screen's own menu entries and a sentence about the screen. A
  `show_detail` panel only passes `help_title` and `help_about`;
- pages with `char_input.page_step`, not letters.

`tests/test_reserved_keys_enforced.py` checks the first two across the source.
A key-reading function that is a question rather than a screen (a yes/no, an
editor's "Save, Discard or Cancel?") goes on its exception list, with the
reason.

Two more rules from the same issue (§3.5). A menu, action-bar or one-key
question key is its label's very first letter (`[R]ecent callers`, never
`P[r]evious callers`); a collision is resolved by rewording a label, and
`tests/test_first_letter_keys.py` checks it across the source. A list row or a
settings field is chosen by a two-digit number instead of a letter: read it
with `netbbs.net.row_numbers.read_row_number`, and give a `FieldSpec` no key
at all, since `edit_resource_draft` numbers fields by their position.

For bundled door presentation, inspect real renders, not just width tests.
[door_gallery.py](../scripts/door_gallery.py) renders the vendored War Dialer,
Voidrunner and Lunar Lander, for website captures and bump checks. A game's own presentation
contract lives in its repository's `docs/design.md`.

The four bundled games are developed in their own repositories,
[Thiesi/Voidrunner](https://github.com/Thiesi/Voidrunner),
[Thiesi/RetroTrivia](https://github.com/Thiesi/RetroTrivia),
[Thiesi/WarDialer](https://github.com/Thiesi/WarDialer) and
[Thiesi/LunarLander](https://github.com/Thiesi/LunarLander), each with its own
suite and design notes. NetBBS ships one tagged release of each single file:
`scripts/vendor_door.py <door> <tag>` downloads it, checks it against the
release's checksums and the tagged commit, and records its origin in
`src/netbbs/doors/bundled/VENDORED.json`, and `tests/test_vendored_doors.py`
refuses a copy that differs from that record. Fix a door upstream, release it,
and vendor the release; never edit the copy. NetBBS keeps the tests of how it
hosts the doors: the drop file, the save directory, resize signals, guest
calls, the backup and the War Dialer administration wrapper. The suite pins the
names NetBBS imports: `_default_save_dir`, `PilotBusy` and
`maintenance_session` from Voidrunner for its backup gate, and
`inspect_world`, `world_session`, `administer_world`, `WorldStateError` and
`_event_plain` from War Dialer for its backup and SysOp controls. NetBBS imports
nothing from Retro Trivia or Lunar Lander; it checks Lunar Lander's records by
their SQLite application ID and schema version.

### Documentation changes

Handbooks describe current behavior for their audience. Put durable product
or protocol decisions in the design reference, engineering constraints in the
worklog, and implementation history in commits/PRs. Do not copy entire reference
sections into multiple audience guides or promote historical release claims
into current guarantees.

The [website source and maintenance guide](../web/README.md) distinguishes
repository edits from deployment. Preserve real capture bytes and LF endings.

## Node configuration reference

The startup parser lives in [net/nodeconfig.py](../src/netbbs/net/nodeconfig.py).
This is separate from [config.py](../src/netbbs/config.py), which stores
database-backed settings. CLI overrides TOML; live settings are not all TOML
options. A TOML file requires explicit `--config`; it is not auto-discovered.
Use `python -m netbbs --help` for the complete installed CLI.

| TOML table | Key settings and defaults |
| --- | --- |
| `[database]` | `path = "netbbs.db"` |
| `[node]` | `identity_dir = "netbbs_identity"`; `name` labels generated key identities, not the public display name |
| `[ssh]` | Enabled on `0.0.0.0:2222` |
| `[telnet]` | Disabled; default bind `127.0.0.1:2323` |
| `[web]` | Disabled; default bind `127.0.0.1:8080`; `public_url` sets the external transfer-link base |
| `[link]` | Explicit `enabled` overrides stored participation; `outgoing_only = true`, HTTP port 7862, real-time port defaults to HTTP port + 1000 |
| `[throttle]` | Cross-connection login-attempt controls |
| `[shutdown]` | Caller warning delay and bounded background-task drain |
| `[managed_dns]` | `service_url` points the node at a different managed netbbs.org service (https-only away from loopback; a node already registered elsewhere pauses rather than carrying its credential across); unset means the shipped address in `netbbs.managed_dns.state.DEFAULT_SERVICE_URL`. `admin_token` is the service's `MANAGED_DNS_ADMIN_TOKEN`, for the one node whose operator runs the service; config file only, and its presence puts the service-administration screen on that node's SysOp console |

Every `[link]` policy key (seeds, sync interval, relay consent and capacity,
peer and carried-resource caps, catalogue and transfer limits, request rate,
diagnostic retention, live-relay bounds), all of `[throttle]` and all of
`[shutdown]` can also be set from **Settings ▸ Operating limits**
(`netbbs.net.policy_settings`, issue #730). Per key: an explicit TOML or CLI
value wins (`NodeConfig.explicit_keys` records which keys were supplied), then
a console value stored in `node_config` as `policy.<section>.<name>`, then the
default. `netbbs.__main__.run` resolves this once, before anything reads the
config, and records the result under `policy_startup_snapshot` so the console
can show what the config file decided. Bind addresses, ports, paths and
`[managed_dns]` stay config-only.

Link configuration additionally includes seeds, sync interval, advertised
addresses, relay consent/capacity, real-time listener settings, peer/carried-resource
caps, request rate/burst, and trust transport limits. The field definitions,
TOML loader, and validation in `LinkConfig`/`NodeConfig` are the complete
reference for accepted names and ranges. Every section is checked in one place,
`_checked_sections`, against the types of the config dataclasses: an unknown
section or setting, or a value of the wrong type, is refused. Read [nodeconfig tests](../tests/test_nodeconfig.py) for
precedence, invalid values, and compatibility cases.

Use distinct state paths for concurrent test nodes. Relative paths are relative
to the process working directory, not automatically to the TOML file's directory.
Bundled-game environment overrides need the same isolation; otherwise two test
nodes under one OS account can unintentionally share a default save directory.

## Validation and release work

Run focused tests that exercise the changed behavior through real boundaries.
For example, from the active development environment:

```sh
python -m pytest tests/test_link_canonical_vectors.py tests/test_link_protocol.py
python -m pytest tests/test_doors_runtime.py tests/test_doors_resize.py tests/test_doors_outbound.py
```

Choose the relevant command, rather than running both for unrelated changes.
For the full suite, use `python -m pytest -n auto --dist worksteal`, then
`python -m pytest -m timing_sensitive` for the tests a parallel run skips.
Before a release, also run
`python -m pytest -n auto --dist worksteal --clock-offset-days 365`: it moves
the calendar a year ahead and finds tests that will expire.
Run `python scripts/link_quickstart_smoke_test.py` then as well.
Windows skips the tests for POSIX features, so run the suite on NetBSD, too.
[Issue #1644](https://github.com/Thiesi/NetBBS/issues/1644) records a full run
there: the system, the versions, the results and what else was tried by hand.
A PR needs its targeted tests; the full check runs once before each release
(see `AGENTS.md`). On Windows, `-p no:cacheprovider --basetemp=.test-tmp/pytest`
can avoid sandbox/temp permission problems. Use that one name: each run replaces
it, while pytest never cleans a new name, so the suite refuses any other basetemp
inside the checkout. `python scripts/clean_scratch.py` removes test scratch, and
`--report` counts it across every worktree without deleting anything.

For doors, inspect [runtime tests](../tests/test_doors_runtime.py),
[resize tests](../tests/test_doors_resize.py),
[service tests](../tests/test_doors_services.py), and
[outbound tests](../tests/test_doors_outbound.py). POSIX-specific coverage must
run on an appropriate host; Windows skips are not passing POSIX evidence.
The [door guide's matrix](NetBBS-door-guide.md#what-is-supported-and-what-has-been-verified)
records the bounded host/game profiles.

For release work, build with `python -m build`, install the wheel into an
isolated environment outside the checkout, and verify version, packaged assets,
bootstrap, and a real caller path. Preserve required extras. Do not treat an
editable install as evidence that wheel assets are present. Build from a fresh
checkout, which `.gitattributes` makes LF on every platform, and run
`python scripts/check_release_line_endings.py dist/*` on the artifacts before
publishing: it fails on any text member with a CRLF.

Use repository-local checks and review; hosted CI is not a requirement for
this project's workflow. Record actual test results and remaining manual
checks in the PR/issue. Do not describe an infrastructure waiver as a pass.
Public federation, balance, human usability, target-host compatibility, and
disaster recovery each need the corresponding operational evidence.
