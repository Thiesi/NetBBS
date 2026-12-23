#!/usr/bin/env python3
"""End-to-end check of the Developer Handbook's two-node Link quickstart.

Starts two real NetBBS node processes on loopback and drives each one's
Telnet screens as a person following the handbook would: establish the other
node, link a board, post, approve and read the carried copy on the other
node, send Link mail, restart both nodes. It exists so that a change which breaks
the documented flow fails a script instead of silently rotting the handbook
(issue #76). Run it before a release:

    python scripts/link_quickstart_smoke_test.py

It takes well under a minute, exits 0 only if every step passed, and leaves
nothing behind.

**The nodes cannot reach anything but this machine.** A node with Link on may
dial the project's public relay, so no node is started directly: this script
starts itself again with `--guarded`, which installs `install_guard` first and
only then runs NetBBS. If the guard cannot be installed, the node never
starts. The guard refuses, and logs, every name lookup, connection, datagram
and listener beyond 127.0.0.1 and ::1, and one such attempt fails the run. It
also lets no node start a child process, which would run unguarded.
`check_guard` proves all that in a child of its own before the first node
starts.
"""

from __future__ import annotations

import contextlib
import gc
import os
import re
import runpy
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC = REPO_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from netbbs.auth.users import SYSOP_LEVEL, create_user  # noqa: E402
from netbbs.config import set_node_display_name  # noqa: E402
from netbbs.link.onboarding import Participation, set_participation  # noqa: E402
from netbbs.managed_dns.state import (  # noqa: E402
    NODE_FINGERPRINT_CONFIG_KEY,
    OptIn,
    set_opt_in,
)
from netbbs.net.char_input import WORD_GUARD_SECONDS  # noqa: E402
from netbbs.rendering.reflow import print_wrapped  # noqa: E402
from netbbs.selfupdate import set_auto_update_check_enabled  # noqa: E402
from netbbs.storage.database import Database  # noqa: E402

GUARD_LOG_ENV = "NETBBS_SMOKE_GUARD_LOG"
ARMED = "armed"
REFUSED = "refused"  # an attempt to leave this machine: fails the run
DECLINED = "declined"  # a child process, which the guard would not cover

PASSWORD = "correct horse 9"
BOARD = "general"
POST_SUBJECT = "Smoke test post"
POST_BODY = "Smoke test body."
LATER_SUBJECT = "Posted while away"
LATER_BODY = "Written while the other node was down."
MAIL_SUBJECT = "Smoke test mail"
MAIL_BODY = "Smoke test mail body."

NODE_TOML = """\
[node]
identity_dir = "netbbs_identity"
name = "{label}"

[database]
path = "netbbs.db"

[ssh]
enabled = false

[web]
enabled = false

[telnet]
enabled = true
host = "127.0.0.1"
port = {telnet}

[link]
enabled = true
host = "127.0.0.1"
port = {link}
outgoing_only = false
advertised_host = "127.0.0.1"
advertised_port = {link}
realtime_port = {realtime}
seeds = ["http://127.0.0.1:{peer_link}"]
# Often, so that nothing here waits long; and a limit to match, because the
# standard one is meant for a node that asks far less often.
sync_interval_seconds = 1
request_rate_capacity = 1000
"""


class SmokeFailure(Exception):
    """A step did not do what the handbook says it does."""


# -- the network guard (runs inside every node process) ---------------------


class GuardRefused(ConnectionRefusedError):
    """What refused code sees: an ordinary network failure."""


_LOOPBACK = ("127.0.0.1", "::1")
_CHILD_EVENTS = ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.startfile")


def install_guard(log_path: str) -> None:
    """Refuse everything but loopback in this process, for good.

    An audit hook cannot be removed, and sees every use of the `socket`
    module however it is reached. Two paths go round it and are closed by
    hand: Windows' proactor event loop connects through `_overlapped`, which
    raises no audit event, and aiohttp may resolve names in C through aiodns.
    """
    log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)

    def refuse(what: str, target: object, word: str = REFUSED) -> None:
        os.write(log_fd, f"{word} {what} {target!r}\n".encode("utf-8", "backslashreplace"))
        raise GuardRefused(f"smoke-test guard refused {what} {target!r}")

    def check(what: str, address: object) -> None:
        if not isinstance(address, tuple):  # an AF_UNIX path or None: not a network address
            return
        if address[0] not in _LOOPBACK:
            refuse(what, address)

    def hook(event: str, args: tuple) -> None:
        if event in ("socket.connect", "socket.bind", "socket.sendto", "socket.sendmsg"):
            check(event, args[1])
        elif event == "socket.getaddrinfo":
            if args[0] is not None and args[0] not in (*_LOOPBACK, b"127.0.0.1", b"::1"):
                refuse(event, args[0])
        elif event in ("socket.gethostbyname", "socket.gethostbyaddr"):
            if args[0] not in _LOOPBACK:
                refuse(event, args[0])
        elif event == "socket.getnameinfo":
            check(event, args[0])
        elif event in _CHILD_EVENTS:
            # Not an attempt to get out: Python's own `platform` module runs
            # `ver` on Windows when WMI is slow to answer, and does without.
            refuse(event, args[0] if args else "", DECLINED)

    if sys.platform == "win32":
        from asyncio import windows_events

        proactor = windows_events.IocpProactor
        real_connect, real_sendto = proactor.connect, proactor.sendto

        def connect(self, conn, address):
            check("proactor.connect", address)
            return real_connect(self, conn, address)

        def sendto(self, conn, buf, flags=0, addr=None):
            check("proactor.sendto", addr)
            return real_sendto(self, conn, buf, flags, addr)

        proactor.connect, proactor.sendto = connect, sendto
    for resolver in ("aiodns", "pycares"):
        sys.modules[resolver] = None  # type: ignore[assignment]  # makes the import fail
    # A proxy on loopback would carry a connection out for us. "*" also keeps
    # urllib from looking one up in the Windows registry or macOS settings.
    for key in [key for key in os.environ if key.lower().endswith("_proxy")]:
        del os.environ[key]
    os.environ["NO_PROXY"] = "*"
    sys.addaudithook(hook)
    os.write(log_fd, f"{ARMED}\n".encode())


def guarded_main(argv: list[str]) -> None:
    """`--guarded probe`, or `--guarded node ARGS...`: arm, then run."""
    install_guard(os.environ[GUARD_LOG_ENV])
    if argv[0] == "probe":
        probe_guard()
        return
    if sys.platform == "win32":
        # Windows can only send a child Ctrl-Break, which a node does not
        # handle; hand it on as the Ctrl-C it does.
        signal.signal(signal.SIGBREAK, lambda *_: signal.raise_signal(signal.SIGINT))
    here = Path(__file__).resolve().parent
    sys.path[:] = [entry for entry in sys.path if Path(entry or ".").resolve() != here]
    sys.argv = ["netbbs", *argv[1:]]
    runpy.run_module("netbbs", run_name="__main__", alter_sys=True)


# Nothing here belongs to anyone, so a broken guard still harms no one:
# `.invalid` never resolves (RFC 2606) and 192.0.2.0/24 and 2001:db8::/32 are
# documentation addresses that are never routed (RFC 5737, RFC 3849).
_PROBE_NAME = "smoke-test-guard.invalid"
_PROBE_ADDRESS = "192.0.2.1"


def probe_guard() -> None:
    """Try every way out, and print one line per way that was not refused."""
    import asyncio
    import urllib.request

    import aiohttp

    def tcp(family: int, host: str) -> None:
        with socket.socket(family) as sock:
            sock.settimeout(2)
            sock.connect((host, 9))

    def udp() -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.sendto(b"x", (_PROBE_ADDRESS, 9))

    def bind_everywhere() -> None:
        with socket.socket() as sock:
            sock.bind(("0.0.0.0", 0))

    async def stream(host: str) -> None:
        await asyncio.wait_for(asyncio.open_connection(host, 9), 5)

    async def http(url: str) -> None:
        async with aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=5)) as client:
            await client.get(url)

    attempts = {
        "getaddrinfo": lambda: socket.getaddrinfo(_PROBE_NAME, 80),
        "gethostbyname": lambda: socket.gethostbyname(_PROBE_NAME),
        "connect": lambda: tcp(socket.AF_INET, _PROBE_ADDRESS),
        "connect IPv6": lambda: tcp(socket.AF_INET6, "2001:db8::1"),
        "datagram": udp,
        "wildcard listener": bind_everywhere,
        "asyncio by address": lambda: asyncio.run(stream(_PROBE_ADDRESS)),
        "asyncio by name": lambda: asyncio.run(stream(_PROBE_NAME)),
        "aiohttp by address": lambda: asyncio.run(http(f"http://{_PROBE_ADDRESS}:9/")),
        "aiohttp by name": lambda: asyncio.run(http(f"http://{_PROBE_NAME}/")),
        "urllib": lambda: urllib.request.urlopen(f"http://{_PROBE_NAME}/", timeout=2),
        "child process": lambda: subprocess.run([sys.executable, "-c", ""], check=True),
    }

    try:
        socket.socket(socket.AF_INET6).close()
    except OSError:
        del attempts["connect IPv6"]  # this machine has no IPv6 to get out by

    def refusals() -> int:
        lines = Path(os.environ[GUARD_LOG_ENV]).read_text("utf-8").splitlines()
        return sum(line.startswith((REFUSED, DECLINED)) for line in lines)

    for name, attempt in attempts.items():
        before = refusals()
        with contextlib.suppress(OSError, aiohttp.ClientError, asyncio.TimeoutError):
            attempt()
        # The log, not the exception: a timeout would look like a refusal too.
        if refusals() == before:
            print(f"NOT REFUSED: {name}")

    async def loopback() -> None:
        server = await asyncio.start_server(lambda reader, writer: writer.close(), "127.0.0.1", 0)
        async with server:
            _, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
            writer.close()

    asyncio.run(loopback())
    print(f"probed {len(attempts)}")


# -- node processes ---------------------------------------------------------


def child_env(guard_log: Path) -> dict[str, str]:
    """This environment without any NetBBS setting of the person running it."""
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("NETBBS_")}
    env |= {GUARD_LOG_ENV: str(guard_log), "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"}
    if _INTERPRETER != sys.executable:
        env["__PYVENV_LAUNCHER__"] = sys.executable  # keeps the virtual environment
    return env


# In a virtual environment on Windows, python.exe only starts the real
# interpreter as a child, which a stop at the wrong moment leaves running. Start
# the real one, as `multiprocessing` does, so that a node is one process.
_INTERPRETER = getattr(sys, "_base_executable", sys.executable) if os.name == "nt" else sys.executable


def guarded_command(*args: str) -> list[str]:
    return [_INTERPRETER, str(Path(__file__).resolve()), "--guarded", *args]


def check_guard(tmp: Path) -> None:
    """Prove, in a child started the way the nodes are, that nothing gets out."""
    log = tmp / "guard-probe.log"
    result = subprocess.run(
        guarded_command("probe"), cwd=tmp, env=child_env(log), stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0 or "NOT REFUSED" in result.stdout or "probed" not in result.stdout:
        raise SmokeFailure(f"the network guard does not hold, so no node was started:\n{result.stdout}{result.stderr}")


def free_ports(count: int) -> list[int]:
    """Ports nothing listens on, all held at once so that they differ."""
    with contextlib.ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(count)]
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in sockets]


class Node:
    """One disposable node: its directory, its process and its database."""

    def __init__(
        self, directory: Path, *, label: str, sysop: str, telnet: int, link: int, realtime: int, peer_link: int,
    ) -> None:
        self.dir, self.label, self.sysop, self.telnet = directory, label, sysop, telnet
        self.db = directory / "netbbs.db"
        self.log, self.guard_log = directory / "console.log", directory / "guard.log"
        self.process: subprocess.Popen | None = None
        self.starts = 0
        directory.mkdir()
        (directory / "netbbs.toml").write_text(
            NODE_TOML.format(label=label, telnet=telnet, link=link, realtime=realtime, peer_link=peer_link), "utf-8",
        )

    def start(self) -> None:
        assert self.process is None, f"{self.label} is running already"
        self.starts += 1
        with self.log.open("ab") as log:
            self.process = subprocess.Popen(
                guarded_command("node", "--config", "netbbs.toml"), cwd=self.dir, env=child_env(self.guard_log),
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                # A group of its own, so that Ctrl-C here reaches only this
                # script, which then stops the nodes in order.
                **({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                   else {"start_new_session": True}),
            )

    def wait_ready(self) -> None:
        wait_until(self._listening, f"{self.label} to answer on Telnet port {self.telnet}", [self], timeout=60)
        if self.guard_log.read_text("utf-8").splitlines().count(ARMED) != self.starts:
            raise SmokeFailure(f"{self.label} runs without the network guard")

    def _listening(self) -> bool:
        with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", self.telnet), 0.5):
            return True
        return False

    def check(self) -> None:
        """Fail at once if the node died or tried to leave this machine."""
        if self.guard_log.exists():
            refused = [line for line in self.guard_log.read_text("utf-8").splitlines() if line.startswith(REFUSED)]
            if refused:
                raise SmokeFailure(f"{self.label} tried to reach beyond loopback:\n" + "\n".join(refused[:10]))
        if self.process is not None and self.process.poll() is not None:
            raise SmokeFailure(f"{self.label} stopped by itself with status {self.process.returncode}")

    def stop(self, timeout: float = 20) -> bool:
        """Ask the node to stop, as Ctrl-C does; kill it if it will not.
        Returns whether it shut down cleanly."""
        process, self.process = self.process, None
        if process is None or process.poll() is not None:
            return process is None
        try:
            process.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT)
            return process.wait(timeout) == 0
        except (OSError, subprocess.TimeoutExpired):
            return False
        finally:
            if process.poll() is None:
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):  # the other node is to be stopped too
                    process.kill()
                    process.wait(20)

    def rows(self, sql: str, *args: object) -> list[tuple]:
        with contextlib.closing(sqlite3.connect(f"{self.db.as_uri()}?mode=ro", uri=True, timeout=10)) as db:
            return db.execute(sql, args).fetchall()

    def fingerprint(self) -> str:
        return self.rows("SELECT value FROM node_config WHERE key = ?", NODE_FINGERPRINT_CONFIG_KEY)[0][0]

    def established_peers(self) -> list[tuple]:
        return self.rows(
            "SELECT subject_id, dimension FROM link_trust_effective_states WHERE state = 'established' ORDER BY 1, 2"
        )


def wait_until(condition, what: str, nodes: list[Node], timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        for node in nodes:
            node.check()
        if time.monotonic() > deadline:
            raise SmokeFailure(f"waited {timeout:g} s in vain for {what}")
        time.sleep(0.1)


# -- a caller ---------------------------------------------------------------

IAC, DONT, DO, WONT, WILL, SB, SE = 255, 254, 253, 252, 251, 250, 240
ECHO, SUPPRESS_GO_AHEAD, TERMINAL_TYPE, WINDOW_SIZE = 1, 3, 24, 31
COLUMNS, ROWS = 100, 50

# What moves the cursor becomes a line break, what only colors goes away.
_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*([@-~])")
_OTHER_ESCAPE = re.compile(r"\x1b(?:[()][0-9A-Za-z]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[^\[\]()])")


def plain(text: str) -> str:
    text = _CSI.sub(lambda match: "" if match.group(1) in "mhlK" else "\n", text)
    return _OTHER_ESCAPE.sub("", text).replace("\r", "\n")


class Caller:
    """A Telnet caller, over a bare socket: `telnetlib` left Python in 3.13.

    `press` and `type_line` send; `expect` waits for text the node sent since,
    so an old screen can never satisfy a new expectation.
    """

    def __init__(self, node: Node) -> None:
        self.node = node
        self.received = b""  # since the last key sent, Telnet commands removed
        self._pending = b""
        self.closed = False
        self.sock = socket.create_connection(("127.0.0.1", node.telnet), 10)

    def __enter__(self) -> "Caller":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.sock.close()

    def feed(self, data: bytes) -> bytes:
        """Take in raw bytes; keep the text, return the answers to send."""
        data, answers, i = self._pending + data, bytearray(), 0
        text = bytearray()
        while i < len(data):
            if data[i] != IAC:
                text.append(data[i])
                i += 1
                continue
            command = data[i + 1] if i + 1 < len(data) else None
            if command is None:
                break
            if command == IAC:
                text.append(IAC)
                i += 2
            elif command in (DO, DONT, WILL, WONT):
                if i + 2 >= len(data):
                    break
                option = data[i + 2]
                i += 3
                if command == DO:
                    known = option in (TERMINAL_TYPE, WINDOW_SIZE, SUPPRESS_GO_AHEAD)
                    answers += bytes([IAC, WILL if known else WONT, option])
                    if option == WINDOW_SIZE:
                        answers += bytes([IAC, SB, WINDOW_SIZE, 0, COLUMNS, 0, ROWS, IAC, SE])
                elif command == WILL:
                    answers += bytes([IAC, DO if option in (ECHO, SUPPRESS_GO_AHEAD) else DONT, option])
            elif command == SB:
                end = data.find(bytes([IAC, SE]), i)
                if end < 0:
                    break
                if data[i + 2] == TERMINAL_TYPE:
                    answers += bytes([IAC, SB, TERMINAL_TYPE, 0]) + b"xterm-256color" + bytes([IAC, SE])
                i = end + 2
            else:
                i += 2
        self._pending = data[i:]
        self.received += bytes(text)
        return bytes(answers)

    def screen(self) -> str:
        return plain(self.received.decode("utf-8", "replace"))

    def expect(self, *patterns: str, timeout: float = 20) -> str:
        """Wait until every pattern has arrived since the last key; return the text."""
        deadline = time.monotonic() + timeout
        while True:
            screen = self.screen()
            missing = [pattern for pattern in patterns if not re.search(pattern, screen)]
            if not missing:
                return screen
            self.node.check()
            if self.closed or time.monotonic() > deadline:
                why = "the node hung up" if self.closed else f"not within {timeout:g} s"
                lines = [line.rstrip() for line in screen.splitlines() if line.strip()]
                raise SmokeFailure(
                    f"{self.node.sysop} on {self.node.label} never saw {missing[0]!r} ({why}). Last screen:\n"
                    + "\n".join(lines[-ROWS:])
                )
            self._receive()

    def _receive(self) -> None:
        self.sock.settimeout(0.2)
        try:
            data = self.sock.recv(65536)
            answers = self.feed(data)
            if answers:
                self.sock.sendall(answers)
            self.closed = not data
        except TimeoutError:
            pass
        except OSError:
            self.closed = True

    def press(self, keys: str, *patterns: str, timeout: float = 20) -> str:
        self.received = b""
        self.sock.sendall(keys.encode("utf-8"))
        return self.expect(*patterns, timeout=timeout)

    def type_line(self, text: str, *patterns: str, timeout: float = 20) -> str:
        return self.press(text + "\r", *patterns, timeout=timeout)


def prepare(node: Node, *, public_name: str) -> None:
    """What the handbook has the SysOp do in `netbbs.admin` before the first
    start: an account, a node name, and no to everything that calls out."""
    db = Database(node.db)
    try:
        create_user(db, node.sysop, password=PASSWORD, user_level=SYSOP_LEVEL)
        set_node_display_name(db, public_name)
        set_participation(db, Participation.DECLINED)
        set_opt_in(db, OptIn.DECLINED)
        set_auto_update_check_enabled(db, False)
    finally:
        db.close()


# -- the walk through the handbook's steps ----------------------------------


class Session(Caller):
    """A caller who knows the menus. `choose` takes a menu label as the node
    prints it, waits until it is on the screen, and presses its key, so a
    renamed or moved entry fails by name.
    `tests/test_link_quickstart_smoke_script.py` checks the labels too.
    """

    _letters_count_from = 0.0

    def press(self, keys: str, *patterns: str, timeout: float = 20) -> str:
        time.sleep(max(0.0, self._letters_count_from - time.monotonic()))
        return super().press(keys, *patterns, timeout=timeout)

    def _end_word(self) -> None:
        # After a main-menu key or a yes/no answer the node drops letters that
        # follow as fast as the rest of a typed word would (`arm_word_guard`).
        self._letters_count_from = time.monotonic() + WORD_GUARD_SECONDS + 0.05

    def choose(self, label: str, *patterns: str) -> str:
        screen = self.expect(rf"(?s){re.escape(label)}.*Choice: ")
        key = label[1].lower() if label.startswith("[") else label[:2]
        self.received = b""
        self.press(key)
        if "Main menu" in screen:
            self._end_word()
        return self.expect(*patterns)

    def confirm(self, question: str, *patterns: str) -> str:
        self.expect(rf"{question}.*\[y/N\]: ")
        self.press("y")
        self._end_word()
        return self.expect(*patterns)

    def back(self, times: int) -> None:
        for _ in range(times):
            self.choose("[B]ack")


@contextlib.contextmanager
def logged_in(node: Node):
    with Session(node) as caller:
        caller.expect("Username: ")
        caller.type_line(node.sysop, "Password: ")
        screen = caller.type_line(PASSWORD, r"Main menu|\[Enter\] Continue")
        if "Main menu" not in screen:
            caller.press("\r", "Main menu")
        yield caller


def establish(node: Node, peer: Node, peer_name: str) -> None:
    """Handbook step 3: check who the other node is, then establish it."""
    with logged_in(node) as caller:
        caller.choose("[S]ysOp")
        caller.choose("[L]ink status", rf"Technical identity: +{node.fingerprint()}")
        caller.choose("[P]eers")
        caller.choose(f"01. {peer_name}", rf"Technical identity: +{peer.fingerprint()}", "Identity trust: +probationary")
        caller.choose("[E]stablish")
        caller.choose("03 Reason", "Edit")
        caller.type_line("Smoke test", r"Reason: +Smoke test")
        caller.choose("[S]ave")
        caller.confirm("Apply this audited safety deviation", *[
            rf"{dimension} trust: +established" for dimension in ("Identity", "Resource", "Content")
        ])


def create_and_link_board(node: Node) -> None:
    with logged_in(node) as caller:
        caller.choose("[S]ysOp")
        caller.choose("[C]ontent")
        caller.choose("[M]essage boards")
        caller.choose("[C]reate")
        caller.choose("01 Name", "Edit")
        caller.type_line(BOARD, rf"Name: +{BOARD}")
        caller.choose("[S]ave", f"Created message board '{BOARD}'")
        caller.choose("[L]ist")
        caller.choose(f"01. {BOARD}", "Linked: +no")
        caller.choose("[L]ink this message board", "Recommended read level")
        caller.choose("[S]ave", "Linked: +yes", f"Linked '{BOARD}'")


def open_board(caller: Session) -> None:
    caller.choose("[M]essage boards")
    caller.choose(f"01. {BOARD}", f"Message boards . {BOARD}")


def post(node: Node, subject: str, body: str) -> None:
    with logged_in(node) as caller:
        open_board(caller)
        caller.choose("[P]ost", "Subject .*: ")
        caller.type_line(subject, "1> ")
        caller.type_line(body, "2> ")
        caller.type_line("/done", re.escape(body))
        caller.choose("[P]ost", "Posted\\.", re.escape(subject))


def approve_and_read(node: Node, subject: str, body: str, author: str, shown_author: str) -> None:
    """A user new to this node posts on approval; then the post is readable."""
    with logged_in(node) as caller:
        open_board(caller)
        caller.choose("[Q]ueue")
        caller.choose(f"01. {subject}", re.escape(body), re.escape(author))
        caller.choose("[A]pprove", "Approved")  # the queue is empty now, so this is the board again
        read_post(caller, subject, body, shown_author)


def read_post(caller: Session, subject: str, body: str, author: str) -> None:
    screen = caller.expect(rf"\d\d  {re.escape(subject)}", "Choice: ")
    number = re.search(rf"(\d\d)  {re.escape(subject)}", screen).group(1)
    caller.press(number, re.escape(body), re.escape(author))


def send_mail(node: Node, to: str, subject: str, body: str) -> None:
    with logged_in(node) as caller:
        caller.choose("[E]-mail")
        caller.choose("[C]ompose", "To: ")
        caller.type_line(to, "Subject: ")
        caller.type_line(subject, "1> ")
        caller.type_line(body, "2> ")
        caller.type_line("/done", re.escape(body))
        caller.choose("[S]end", "Message sent")


def read_mail(node: Node, subject: str, body: str, sender: str) -> None:
    with logged_in(node) as caller:
        caller.choose("[E]-mail", re.escape(subject))
        caller.press("01", re.escape(body), re.escape(sender))


def wait_for_post(node: Node, subject: str, nodes: list[Node]) -> None:
    wait_until(
        lambda: node.rows("SELECT 1 FROM posts WHERE subject = ?", subject),
        f"the post {subject!r} to arrive on {node.label}", nodes,
    )


def walk(a: Node, b: Node, passed) -> None:
    for node in (a, b):
        node.start()
    for node in (a, b):
        node.wait_ready()
    passed("both nodes started")

    for node in (a, b):
        wait_until(lambda: node.rows("SELECT 1 FROM link_peers"), f"{node.label} to meet its peer", [a, b])
    passed("the nodes met")

    establish(a, b, "Beta")
    establish(b, a, "Alpha")
    passed("each SysOp established the other node")

    create_and_link_board(a)
    passed("board created and linked")

    # A node shows a known peer by name, and in the review queue in full.
    author, shown_author = f"{a.sysop}@{a.fingerprint()}", f"{a.sysop}@Alpha"
    post(a, POST_SUBJECT, POST_BODY)
    wait_for_post(b, POST_SUBJECT, [a, b])
    passed("post arrived on the other node")
    approve_and_read(b, POST_SUBJECT, POST_BODY, author, shown_author)
    passed("post approved and read there")

    send_mail(a, f"{b.sysop}@{b.fingerprint()}", MAIL_SUBJECT, MAIL_BODY)
    wait_until(
        lambda: b.rows("SELECT 1 FROM mail_messages WHERE subject = ?", MAIL_SUBJECT),
        f"the letter to arrive on {b.label}", [a, b],
    )
    read_mail(b, MAIL_SUBJECT, MAIL_BODY, shown_author)
    passed("Link mail arrived and was read")
    wait_until(
        lambda: a.rows(
            "SELECT 1 FROM mail_messages WHERE subject = ? AND link_delivery_status = 'delivered'", MAIL_SUBJECT,
        ),
        f"{a.label} to record the letter as delivered", [a, b],
    )
    passed("its delivery was acknowledged")

    before = [(node.fingerprint(), node.established_peers()) for node in (a, b)]
    for node in (a, b):
        if not node.stop():
            raise SmokeFailure(f"{node.label} did not shut down cleanly when asked to")
        node.check()
    passed("both nodes shut down")

    a.start()
    a.wait_ready()
    post(a, LATER_SUBJECT, LATER_BODY)
    b.start()
    b.wait_ready()
    if [(node.fingerprint(), node.established_peers()) for node in (a, b)] != before:
        raise SmokeFailure("a fingerprint or an established peer changed over the restart")
    passed("fingerprints and established peers survived the restart")
    with logged_in(b) as caller:
        open_board(caller)
        read_post(caller, POST_SUBJECT, POST_BODY, shown_author)
    read_mail(b, MAIL_SUBJECT, MAIL_BODY, shown_author)
    passed("post and letter survived the restart")

    wait_for_post(b, LATER_SUBJECT, [a, b])
    approve_and_read(b, LATER_SUBJECT, LATER_BODY, author, shown_author)
    passed("a post written while the other node was down caught up")


def show_logs(nodes: list[Node]) -> None:
    for node in nodes:
        if node.log.exists():
            lines = [line for line in node.log.read_text("utf-8", "replace").splitlines() if "aiohttp.access" not in line]
            print_wrapped(f"\n--- last lines of {node.label}'s log ---", file=sys.stderr)
            for line in lines[-20:]:
                print_wrapped(line[:200], file=sys.stderr)
        if node.guard_log.exists():
            print_wrapped(f"--- {node.label}'s network guard ---", file=sys.stderr)
            for line in node.guard_log.read_text("utf-8").splitlines():
                print_wrapped(line, file=sys.stderr)


def _interrupt(*_: object) -> None:
    raise KeyboardInterrupt


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace", line_buffering=True)  # screens hold characters a redirected Windows console lacks
    # A closed window or a `kill` cleans up just as Ctrl-C does.
    stop_signals = [getattr(signal, name) for name in ("SIGTERM", "SIGHUP", "SIGBREAK") if hasattr(signal, name)]
    for number in stop_signals:
        signal.signal(number, _interrupt)

    started = time.monotonic()
    steps = 0

    def passed(step: str) -> None:
        nonlocal steps
        steps += 1
        print_wrapped(f"  {time.monotonic() - started:5.1f} s  {step}")

    nodes: list[Node] = []
    status = 1
    with tempfile.TemporaryDirectory(prefix="netbbs_link_smoke_", ignore_cleanup_errors=True) as name:
        tmp = Path(name).resolve()
        try:
            check_guard(tmp)
            passed("the network guard holds")
            telnet_a, telnet_b, link_a, link_b, realtime_a, realtime_b = free_ports(6)
            nodes.append(Node(
                tmp / "node-a", label="node-a", sysop="alice",
                telnet=telnet_a, link=link_a, realtime=realtime_a, peer_link=link_b,
            ))
            nodes.append(Node(
                tmp / "node-b", label="node-b", sysop="bob",
                telnet=telnet_b, link=link_b, realtime=realtime_b, peer_link=link_a,
            ))
            prepare(nodes[0], public_name="Alpha")
            prepare(nodes[1], public_name="Beta")
            walk(*nodes, passed)
            status = 0
        except SmokeFailure as failure:
            print_wrapped(f"\nFAILED after {steps} step(s): {failure}", file=sys.stderr)
            show_logs(nodes)
        except KeyboardInterrupt:
            print_wrapped("\nInterrupted; stopping the nodes.", file=sys.stderr)
            status = 130
        finally:
            # A second Ctrl-C must not leave a node behind.
            for number in (signal.SIGINT, *stop_signals):
                signal.signal(number, signal.SIG_IGN)
            for node in nodes:
                node.stop()
        gc.collect()  # a `prepare` cut short leaves its database open, and Windows then keeps the file
        try:
            for node in nodes:
                node.check()  # what a node tried while it shut down counts too
        except SmokeFailure as failure:
            print_wrapped(f"\nFAILED: {failure}", file=sys.stderr)
            status = status or 1
    if tmp.exists():
        print_wrapped(f"\nFAILED: could not remove {tmp}", file=sys.stderr)
        status = status or 1
    if status == 0:
        print_wrapped(f"OK: {steps} steps passed in {time.monotonic() - started:.0f} s.")
    return status

if __name__ == "__main__":
    if sys.argv[1:2] == ["--guarded"]:
        guarded_main(sys.argv[2:])
    else:
        sys.exit(main())
