"""
SSH transport (design doc).

Mirrors `netbbs.net.telnet`'s shape — a `Session` implementation plus a
server class with `start`/`serve_forever`/`stop`/`port` — so
`netbbs.__main__` can run Telnet and SSH side by side against the same
`handle_session` callback; nothing above the transport layer needs to
know which one a given connection arrived through.

Character-mode input reuses `netbbs.net.char_input` — see that module's
docstring for why. `asyncssh`'s own client-visible line editor is
disabled server-wide (`line_editor=False` at server construction) so raw
bytes reach `SSHSession` exactly the way Telnet's character-mode
negotiation already delivers them to `TelnetSession`: no client-side
line editing or echo to lean on either way, server does both itself.
Sessions run in binary mode (`encoding=None`) for the same reason
`TelnetSession` never lets anything but its own `read_byte`/UTF-8
reconstruction decode multi-byte characters — decoding a raw byte at a
time as text would corrupt every non-ASCII character.

Both password and Ed25519 public-key auth are supported
(design doc) — the latter finally exercises the
already-implemented keypair login path via any standard SSH client, no
NetBBS-aware client needed. SSH's own protocol already proves possession
of the private key before `validate_public_key` is ever called, so this
doesn't reuse `netbbs.auth.authenticate_keypair` (that exists for a
hypothetical custom challenge/response client) — see
`netbbs.auth.users.authorize_public_key`'s docstring for the full
reasoning.
"""

from __future__ import annotations

import asyncio
import logging
import os
import stat
from collections import deque
from pathlib import Path
from typing import Awaitable, Callable

import asyncssh
import nacl.signing
from asyncssh.constants import MSG_IGNORE

from netbbs.auth.users import (
    MIN_REGISTRATION_PASSWORD_LENGTH,
    PASSWORD_TOO_SHORT,
    REGISTRATION_PASSWORD_TRIES,
    NEW_ACCOUNT_SENTINEL,
    AuthError,
    PendingApprovalError,
    authenticate_password_async,
    authorize_public_key,
    create_user_async,
    self_service_username_problem,
)
from netbbs.auth.signup_answers import get_registration_question, save_signup_answer
from netbbs.config import RegistrationMode, get_registration_mode
from netbbs.net import char_input
from netbbs.net.new_account_banner_after import load_new_account_banner_after
from netbbs.net.new_account_banner_before import load_new_account_banner_before
from netbbs.net.session import (
    CLIENT_DISCONNECT_ERRORS,
    Session,
    SessionClosedError,
    clamp_terminal_size,
    wait_until_drained,
)
from netbbs.net.signup_text import pending_approval_notice, username_problem_line
from netbbs.staff import approvers_away_line
from netbbs.net.throttle import LoginThrottle
from netbbs.net.welcome_banner import load_welcome_banner
from netbbs.net.banner_fields import banner_fields
from netbbs.rendering.art_slots import fill_field_slots
from netbbs.net.terminal_detect import (
    ANSWERBACK_REQUEST,
    POSITION_REQUEST,
    classify_terminal_types,
    clean_terminal_type,
    describe_detection,
    take_answerback,
    take_position_report,
    terminal_shows_sixteen_colors,
    terminal_supports_truecolor,
    terminal_wraps_immediately,
)
from netbbs.rendering import strip_ansi
from netbbs.rendering.charset import ASCII, UTF8, map_text
from netbbs.rendering.pipe_codes import PastedColor
from netbbs.storage.database import Database
from netbbs.welcome_letter import send_welcome_letter

_logger = logging.getLogger(__name__)

# How many names a caller may try at the kbdint "Desired username" prompt
# before the attempt ends (issue #835) -- the same three tries Telnet/web
# signup gives (`netbbs.net.login_flow._REGISTRATION_MAX_ATTEMPTS`).
_REGISTRATION_USERNAME_TRIES = 3

# The answerback probe (issue #1560): the longest a terminal that answers
# neither ENQ nor the cursor position request holds up the first screen.
# Every modern terminal answers the second, which ends the wait after one
# round trip, so this is only reached by one that does not.
_ANSWERBACK_PROBE_SECONDS = 0.5
# Bound on what the probe reads: an answerback plus a position report is
# a few dozen bytes, and anything past that is the caller typing.
_MAX_PROBE_BYTES = 128

# Bound on `SSHServer.stop()` waiting for already-admitted connections to
# drop on their own before it aborts them. Same number as
# `ShutdownConfig.background_task_drain_seconds`, and `netbbs.__main__`
# passes that configured value in; this default only covers direct
# constructions (tests, tooling).
DEFAULT_STOP_TIMEOUT_SECONDS = 5.0

# Real-world report (ReLink, 2026-09-04): a caller's client vanished
# without a TCP FIN (laptop asleep, Wi-Fi gone) and nothing on this side
# noticed -- asyncssh sends no keepalives unless asked. The connection
# then held a node slot until the kernel's own retransmission timeout
# gave up (about nine minutes on macOS, longer on Linux), and a shutdown
# started in that window waited the whole time for it (see `stop`).
# Transport-level keepalives make a dead peer visible within
# `interval * count_max` (about ninety seconds) instead. Deliberately
# not an operator setting: the default is right for every deployment
# (an idle live client answers keepalives for free, and NAT mappings
# benefit from the traffic), so there's nothing a SysOp would tune.
SSH_KEEPALIVE_INTERVAL_SECONDS = 30.0
SSH_KEEPALIVE_COUNT_MAX = 3


def _drop_ignore_padding_before_auth(conn: asyncssh.SSHServerConnection) -> None:
    """
    Stop asyncssh putting an empty SSH_MSG_IGNORE in front of every packet
    it sends while the caller is still authenticating (issue #964, finding
    13).

    asyncssh sends that IGNORE ahead of each encrypted packet past key
    exchange. Cryptlib's client, which SyncTERM 1.9 uses, reads handshake
    packets in a loop that skips IGNORE, DEBUG and USERAUTH_BANNER and gives
    up once the loop has run more than three times, counting the packet
    that ends it (session/ssh2_rd.c, `readHSPacketSSH2`). The pre-auth
    banner therefore reached it as IGNORE, BANNER, IGNORE, FAILURE, and
    SyncTERM failed with "Error -30 activating session". Without the
    padding it's BANNER, FAILURE.

    The padding is a countermeasure for CBC ciphers' predictable IVs, and
    this server offers none: asyncssh's defaults here are ChaCha20-Poly1305,
    AES-GCM and AES-CTR only. Once authentication completes it is left
    exactly as asyncssh does it.

    The IGNORE is sent from inside the send of the packet it precedes, by
    the same method, looked up on the instance: `_send_packet` since
    asyncssh 2.26, `send_packet` before. A wrapper on the instance sees it
    while that outer send is in progress.
    """
    method = "_send_packet" if hasattr(conn, "_send_packet") else "send_packet"
    send_packet = getattr(conn, method, None)
    if send_packet is None or not hasattr(conn, "_auth_complete"):
        return
    sending: list[bool] = []

    def send_without_preauth_padding(pkttype: int, *args, **kwargs) -> None:
        if pkttype == MSG_IGNORE and sending and not conn._auth_complete:
            return
        sending.append(True)
        try:
            send_packet(pkttype, *args, **kwargs)
        finally:
            sending.pop()

    setattr(conn, method, send_without_preauth_padding)


#: Whether file mode bits say who can read a file here (not on Windows).
_POSIX_MODES = os.name != "nt"


def _write_private_host_key(key: asyncssh.SSHKey, path: Path) -> None:
    """Save a new host key owner-only (0600), atomically (issue #976).

    asyncssh's own `write_private_key` opens the file with a plain
    `open()`, so the key took the process umask's mode -- world-readable
    under the common 022 -- and any local account could read it and
    pose as this node to SSH callers. The same temp-then-rename shape as
    `netbbs.managed_dns.credential.save_credential`: the temp file is
    created 0600, so the key is never readable by anyone else, even
    briefly."""
    tmp_path = path.with_name(path.name + ".tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0),
                 stat.S_IRUSR | stat.S_IWUSR)
    try:
        # O_CREAT's mode is ignored when a stale temp file already exists.
        if hasattr(os, "fchmod"):
            os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(key.export_private_key())
    finally:
        if fd >= 0:
            os.close(fd)
    tmp_path.replace(path)


def _restrict_host_key(path: Path) -> None:
    """Take group and other access away from an existing host key.

    A key written before issue #976, or restored from a backup taken
    then, kept the umask's mode. Fixed at the next start, and logged so
    the SysOp knows the key was readable and can judge whether to rotate
    it. POSIX only: Windows mode bits do not describe who can read a
    file.

    A key this process may read but not change (owned by another
    account, on a read-only mount) is left as it is and logged: the
    listener started with it before, and still does."""
    if not _POSIX_MODES:
        return
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if not mode & (stat.S_IRWXG | stat.S_IRWXO):
            return
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError as exc:
        _logger.warning(
            "SSH host key %s is readable by other accounts and could not be "
            "restricted to its owner: %s; make it owner-only (0600) by hand", path, exc,
        )
        return
    _logger.warning(
        "SSH host key %s was readable by other accounts (mode %04o); "
        "restricted it to its owner (0600)", path, mode,
    )


def ensure_host_key(db: Database) -> Path:
    """
    Load this node's persistent SSH host key, generating and saving one
    on first use if it doesn't exist yet.

    Rooted alongside the node's database file (`<db_path>_ssh_host_key`)
    — same pattern as `netbbs.files.storage.storage_root` rooting file
    storage relative to `db.path` — so a node's data (DB, uploaded files,
    now its SSH host identity) stays predictably co-located without a
    separate config setting. Deliberately a dedicated key, not the
    node's existing Ed25519 identity keypair (`netbbs.identity`): reusing
    that would tie two independent concerns (this node's future Link
    identity vs. its SSH host identity) together for no real benefit, and
    SSH host keys have their own well-established file-format/rotation
    conventions separate from `netbbs.identity`'s.
    """
    path = db.path.parent / f"{db.path.stem}_ssh_host_key"
    if not path.exists():
        key = asyncssh.generate_private_key("ssh-ed25519")
        _write_private_host_key(key, path)
        _logger.info("generated new SSH host key at %s", path)
    else:
        _restrict_host_key(path)
    return path


#: Size of the RSA host key a node generates (issue #964). 3072 bits is
#: NIST's recommendation beyond 2030 and what OpenSSH generates by default.
RSA_HOST_KEY_BITS = 3072

#: The only signature algorithms the RSA host key is offered under. SHA-1
#: `ssh-rsa` is deprecated and never offered.
RSA_HOST_KEY_ALGORITHMS = (b"rsa-sha2-512", b"rsa-sha2-256")


def ensure_rsa_host_key(db: Database) -> Path:
    """This node's RSA SSH host key (`<db_path>_ssh_host_key_rsa`),
    generated on first use, the same way as the Ed25519 one.

    A second key because some classic BBS clients cannot use Ed25519
    (issue #964): SyncTERM's Cryptlib-based builds, before 2026-04, knew
    only `ecdsa-sha2-nistp256`, `rsa-sha2-256` and `ssh-rsa` host keys, and
    a node offering only `ssh-ed25519` failed there with "Error -20
    activating session". RSA is the one both Cryptlib's table and every
    other client always have."""
    path = db.path.parent / f"{db.path.stem}_ssh_host_key_rsa"
    if not path.exists():
        key = asyncssh.generate_private_key("ssh-rsa", key_size=RSA_HOST_KEY_BITS)
        _write_private_host_key(key, path)
        _logger.info("generated new RSA SSH host key at %s", path)
    else:
        _restrict_host_key(path)
    return path


def ensure_host_keys(db: Database) -> list[Path]:
    """Every host key this node serves, most preferred first: Ed25519,
    then RSA. A node from before issue #964 gains its RSA key on its first
    start after upgrading; its Ed25519 key, and so its fingerprint for
    existing callers, stays the same."""
    return [ensure_host_key(db), ensure_rsa_host_key(db)]


def _server_host_keypairs(paths: list[Path]) -> list:
    """The host keys to hand to asyncssh, with the RSA key restricted to
    `RSA_HOST_KEY_ALGORITHMS`: asyncssh would otherwise also offer the
    SHA-1 `ssh-rsa` and ssh.com variants for it."""
    keypairs = asyncssh.load_keypairs([str(path) for path in paths])
    for keypair in keypairs:
        if keypair.algorithm == b"ssh-rsa":
            keypair.host_key_algorithms = RSA_HOST_KEY_ALGORITHMS
            keypair.sig_algorithms = RSA_HOST_KEY_ALGORITHMS
    return keypairs


class SSHSession(Session):
    transport_name = "ssh"
    """A single SSH client's shell session, wrapping an
    `asyncssh.SSHServerProcess`."""

    def __init__(self, process: asyncssh.SSHServerProcess):
        self._process = process
        # GitHub issue #25: the username SSH's own protocol-level
        # handshake already authenticated this connection as --
        # asyncssh records it via `set_extra_info(username=...)`
        # itself the moment `validate_password`/`validate_public_key`
        # succeeds (see asyncssh.connection), well before a process/
        # session like this one is ever created. `netbbs.net.
        # login_flow.handle_ssh_session` reads this to skip straight
        # to the authenticated session instead of prompting for
        # credentials Telnet/web's `_login()` would ask for -- SSH
        # already has proof, asking again would be a second,
        # redundant credential exchange.
        self.authenticated_username: str | None = process.get_extra_info("username") or None
        width, height, _pixwidth, _pixheight = process.term_size
        # A client that didn't request a PTY (width/height both 0) keeps
        # the Session base class's 80x24 default instead — same
        # "conservative default, update in place if we learn better"
        # approach TelnetSession uses for NAWS. Clamped through the same
        # shared ceiling every transport uses (GitHub issue #33).
        if width > 0:
            self.terminal_width, _ = clamp_terminal_size(width, self.terminal_height)
        if height > 0:
            _, self.terminal_height = clamp_terminal_size(self.terminal_width, height)
        peer = process.get_extra_info("peername")
        self.peer_address = peer[0] if peer else None
        # Unlike Telnet's NAWS-style fire-and-forget negotiation,
        # asyncssh already awaits the client's pty-req (and any env
        # requests bundled with it) before this process factory ever
        # runs, so the client's forwarded environment is available here
        # synchronously -- no lazy-resolution problem. Only an explicit
        # COLORTERM is trusted; TERM alone (e.g. "xterm-256color") only
        # proves 256-color support, not truecolor. Many SSH clients don't
        # forward any env vars at all, in which case this stays at the
        # Session base class's conservative `False` default.
        colorterm = process.env.get("COLORTERM")
        self.supports_truecolor = colorterm in ("truecolor", "24bit")
        if self.supports_truecolor:
            self.truecolor_diagnostic = f"SSH environment reported COLORTERM={colorterm}; truecolor available"
        elif colorterm:
            self.truecolor_diagnostic = f"SSH environment reported COLORTERM={colorterm}; using 256-color"
        else:
            self.truecolor_diagnostic = "SSH client did not forward COLORTERM; using 256-color"
        # The PTY request's terminal type decides the character set (design
        # doc §3.2, issue #929): SyncTERM sends `syncterm` over SSH too. SSH
        # clients are otherwise modern, so an unrecognised name keeps UTF-8,
        # and the caller is asked after login.
        get_terminal_type = getattr(process, "get_terminal_type", None)
        terminal_type = clean_terminal_type((get_terminal_type() if get_terminal_type is not None else None) or "")
        self.terminal_types = (terminal_type,) if terminal_type else ()
        charset, self.charset_certain = classify_terminal_types(self.terminal_types)
        self.output_charset = self.detected_charset = charset if charset is not None else UTF8
        self.terminal_wraps_immediately = terminal_wraps_immediately(self.terminal_types)
        # A terminal that shows truecolor but forwards no COLORTERM, such as
        # SyncTERM (issue #986). An explicit COLORTERM above still decides.
        if not colorterm and terminal_supports_truecolor(self.terminal_types):
            self.supports_truecolor = True
            self.truecolor_diagnostic = (
                f"SSH terminal type {terminal_type!r} shows truecolor (no COLORTERM sent); truecolor available"
            )
        # 16 colours only for a terminal that names itself a classic BBS
        # one (issue #1348): SSH clients are otherwise modern.
        self.sixteen_colors = self.detected_sixteen_colors = not colorterm and terminal_shows_sixteen_colors(
            self.terminal_types, unrecognised=False,
        )
        _logger.info(describe_detection(
            "SSH", self.peer_address, names=self.terminal_types,
            outcome="PTY request" if terminal_type else "no PTY terminal type",
            charset=self.output_charset, certain=self.charset_certain, sixteen_colors=self.sixteen_colors,
        ))
        # Bytes the answerback probe read that were the caller's, served
        # before anything read later.
        self._early_input: deque[int] = deque()

    async def probe_answerback(self, timeout: float = _ANSWERBACK_PROBE_SECONDS) -> None:
        """Ask the terminal for its answerback (issue #1560), before the
        first screen. SSH has no exchange of its own to time this by, so a
        cursor position request follows ENQ: a terminal answers both in
        order, and the position report ends the wait after one round trip.
        `timeout` bounds it for a terminal that answers neither. Only a
        UTF-8 terminal is asked, since only there do quarter blocks
        depend on the font; bytes the caller typed meanwhile are kept."""
        if self.output_charset != UTF8 or not self.terminal_types:
            return
        await self._send_raw(ANSWERBACK_REQUEST + POSITION_REQUEST)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        received = bytearray()
        reported = False
        while len(received) < _MAX_PROBE_BYTES:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                data = await asyncio.wait_for(self._process.stdin.read(1), timeout=remaining)
            except asyncio.TimeoutError:
                break
            except asyncssh.TerminalSizeChanged as exc:
                self._resized(exc)
                continue
            except asyncssh.BreakReceived:
                continue
            except (asyncssh.DisconnectError, *CLIENT_DISCONNECT_ERRORS):
                # Gone: the first read after this says so (review on #1563).
                break
            if not data:
                # End of input. Unlike a timeout this repeats at once, so
                # retrying would spin until the deadline (review on #1563).
                break
            self.note_input()
            received.append(data[0])
            reported, _ = take_position_report(bytes(received))
            if reported:
                break
        _, rest = take_position_report(bytes(received))
        answerback, rest = take_answerback(rest)
        self._early_input.extend(rest)
        if answerback is not None:
            self.answerback = answerback
            self.detected_quadrants = self.quadrant_blocks = False
            _logger.info("SSH caller %s answerback %r: no quarter blocks", self.peer_address or "?", answerback)
        elif not reported:
            _logger.debug("SSH caller %s answered no cursor position request", self.peer_address or "?")

    async def _send_text(self, text: str) -> None:
        # Same CRLF normalization TelnetSession.write performs, and the
        # same reasoning for why: rendering utilities produce bare '\n'
        # internally, and Session.write_line only appends '\r\n' once at
        # the end.
        normalized = text.replace("\r\n", "\n").replace("\n", "\r\n")
        # Already mapped to the session's character set by `Session.write`.
        data = normalized.encode(self.output_charset, errors="replace")
        try:
            self._process.stdout.write(data)
            await self._process.stdout.drain()
        except (*CLIENT_DISCONNECT_ERRORS, asyncssh.DisconnectError) as exc:
            raise SessionClosedError("client disconnected during write") from exc

    async def _send_raw(self, data: bytes) -> None:
        # No escaping needed, unlike TelnetSession.write_raw's IAC
        # doubling — an SSH channel in binary mode (see this module's
        # docstring re: encoding=None) is already 8-bit clean with no
        # transport-level byte reserved for anything.
        try:
            self._process.stdout.write(data)
            await self._process.stdout.drain()
        except (*CLIENT_DISCONNECT_ERRORS, asyncssh.DisconnectError) as exc:
            raise SessionClosedError("client disconnected during write") from exc

    async def read_line(
        self,
        echo: bool = True,
        history: char_input.InputHistory | None = None,
        completer: char_input.Completer | None = None,
        *,
        live_buffer: char_input.LiveInputBuffer | None = None,
        lock: asyncio.Lock | None = None,
        list_candidates: char_input.CandidateListPrinter | None = None,
        initial: str = "",
        cancellable: bool = False,
        viewport: int | Callable[[], int] | None = None,
        viewport_owns_row: bool = False,
        pasted_color: PastedColor | None = None,
        navigate: char_input.Navigate | None = None,
    ) -> str:
        # live_buffer/lock/list_candidates pass straight through to
        # char_input.read_line unchanged -- see that function's
        # docstring.
        return await char_input.read_line(
            self, self.write, echo, history, completer,
            live_buffer=live_buffer, lock=lock, list_candidates=list_candidates,
            initial=initial, cancellable=cancellable, viewport=viewport, viewport_owns_row=viewport_owns_row,
            pasted_color=pasted_color,
            navigate=navigate,
        )

    async def read_key(self, echo: bool = True) -> str:
        return await char_input.read_key(self, self.write, echo)

    async def read_any_key(self, echo: bool = True) -> str:
        """See the `Session.read_any_key` docstring — the actual logic
        lives in `netbbs.net.char_input.read_any_key`."""
        return await char_input.read_any_key(self, self.write, echo)

    async def read_editor_key(
        self, *, distinguish_ctrl_h: bool = False, pasted_color: PastedColor | None = None
    ) -> char_input.EditorKey:
        return await char_input.read_editor_key(
            self, distinguish_ctrl_h=distinguish_ctrl_h, pasted_color=pasted_color
        )

    async def discard_buffered_enter(self) -> None:
        await char_input.discard_buffered_enter(self)

    async def discard_buffered_input(self) -> None:
        await char_input.discard_buffered_input(self)

    paces_art = True

    async def take_waiting_key(self, timeout: float) -> bool:
        return await char_input.take_waiting_key(self, timeout)

    def arm_word_guard(self) -> None:
        char_input.arm_word_guard(self)

    def arm_enter_guard(self, *, tail_only: bool = False) -> None:
        char_input.arm_enter_guard(self, tail_only=tail_only)

    async def close(self) -> None:
        self._process.exit(0)

    # -- char_input.ByteSource ------------------------------------------

    async def _receive_byte(self) -> int | None:
        """
        Read and return the next actual DATA byte from the client, or
        `None` if what was read was purely an SSH transport-level action
        (a terminal resize, a break signal) with no data significance —
        callers should just loop and call this again. The direct SSH
        analogue of `TelnetSession.read_byte`'s IAC/negotiation handling.
        """
        if self._early_input:
            return self._early_input.popleft()
        try:
            data = await self._process.stdin.read(1)
        except asyncssh.TerminalSizeChanged as exc:
            self._resized(exc)
            return None
        except asyncssh.BreakReceived:
            return None
        except (asyncssh.DisconnectError, *CLIENT_DISCONNECT_ERRORS) as exc:
            raise SessionClosedError("client disconnected during read") from exc

        if not data:
            raise SessionClosedError("client disconnected during read")
        self.note_input()
        return data[0]

    async def _receive_byte_with_timeout(self, timeout: float) -> int | None:
        """Bounded peek, matching `TelnetSession.read_byte_with_timeout`
        — see that method's docstring."""
        if self._early_input:
            return self._early_input.popleft()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return None
            try:
                data = await asyncio.wait_for(self._process.stdin.read(1), timeout=remaining)
            except asyncio.TimeoutError:
                return None
            except asyncssh.TerminalSizeChanged as exc:
                # Kept, and the peek waits on: a window change is not input.
                self._resized(exc)
                continue
            except (asyncssh.BreakReceived, asyncssh.DisconnectError, *CLIENT_DISCONNECT_ERRORS):
                return None
            if not data:
                return None
            self.note_input()
            return data[0]

    def _resized(self, exc: asyncssh.TerminalSizeChanged) -> None:
        """Take the caller's new window size. Every read that can meet a
        window change keeps it: one dropped by a timed wait (issue #1575) stayed lost
        until the next resize, so a door opened at the size the caller
        logged on with."""
        if exc.width > 0:
            self.terminal_width, _ = clamp_terminal_size(exc.width, self.terminal_height)
        if exc.height > 0:
            _, self.terminal_height = clamp_terminal_size(self.terminal_width, exc.height)


class _NetBBSSSHServer(asyncssh.SSHServer):
    """
    Per-connection SSH auth handler.

    A fresh instance is created per connection (asyncssh's
    `server_factory` contract), so `db` — shared, one per node — is
    captured via the closure `netbbs.net.ssh.create_ssh_server` builds,
    not stored as a class attribute.

    `throttle` is `netbbs.net.login_flow`'s cross-connection
    `LoginThrottle` (design doc, issue #3), shared with
    Telnet/web. Only the per-source/per-username/global token-bucket
    check (`allow_attempt`) applies here — the concurrent-
    unauthenticated-session cap and idle-timeout pieces of the same
    issue are Telnet/web-specific (see `netbbs.net.login_flow.
    handle_session`); SSH's equivalent is asyncssh's own `login_timeout`
    (see `SSHServer.start` below), which owns this connection's
    handshake lifecycle in a way this per-attempt callback doesn't.
    """

    def __init__(
        self,
        db: Database,
        throttle: LoginThrottle | None,
        *,
        on_connection_made: Callable[[asyncssh.SSHServerConnection], None] | None = None,
        on_connection_lost: Callable[[asyncssh.SSHServerConnection], None] | None = None,
    ):
        self._db = db
        self._throttle = throttle
        # `SSHServer.stop` needs every live connection, authenticated or
        # not, so it can abort the ones that don't close on their own --
        # a connection still in its auth handshake (a port scanner
        # holding the socket open, say) never reaches the session
        # registry at all, so the registry can't be the source of truth
        # here; the listener that admitted the connection is.
        self._on_connection_made = on_connection_made
        self._on_connection_lost = on_connection_lost
        self._peer_address: str | None = None
        # Multi-round keyboard-interactive registration state (design
        # doc) -- see get_kbdint_challenge/validate_kbdint_
        # response below. None whenever no registration attempt (a kbdint
        # auth try against the reserved NEW_ACCOUNT_SENTINEL username) is
        # currently in progress on this connection.
        self._registration_step: str | None = None
        self._registration_username: str = ""
        self._registration_password: str = ""
        self._registration_username_tries = 0
        self._registration_password_tries = 0
        self._registration_question: str | None = None
        # Caps registration to exactly one attempt per connection (see
        # get_kbdint_challenge below). Without this, asyncssh's client-
        # side auth loop re-offers keyboard-interactive again after
        # every failed round -- kbdint_auth_supported/get_kbdint_
        # challenge are stateless from asyncssh's own point of view, so
        # nothing else stops a client from immediately retrying the
        # whole username/password/confirm exchange in a loop within the
        # same connection, defeating the "one attempt, then reconnect"
        # design this class's own docstring above describes.
        self._registration_attempted = False
        self._conn: asyncssh.SSHServerConnection | None = None

    def connection_made(self, conn: asyncssh.SSHServerConnection) -> None:
        peer = conn.get_extra_info("peername")
        self._peer_address = peer[0] if peer else None
        self._conn = conn
        _drop_ignore_padding_before_auth(conn)
        if self._on_connection_made is not None:
            self._on_connection_made(conn)

    def connection_lost(self, exc: Exception | None) -> None:
        if self._conn is not None and self._on_connection_lost is not None:
            self._on_connection_lost(self._conn)

    def begin_auth(self, username: str) -> bool:
        # Dogfood follow-up: unlike Telnet/web (`netbbs.net.login_flow.
        # handle_session` prints `load_welcome_banner` before ever
        # prompting for credentials), SSH authenticates at the protocol
        # layer with no interactive screen of its own -- a client
        # connecting to an unfamiliar server saw a bare "Permission
        # denied" and nothing else, with no hint that this is a NetBBS
        # node or that `ssh new@host` self-registers. asyncssh's
        # `send_auth_banner` (called from here, its own documented hook
        # for this) is the only channel available before auth completes.
        # Fires once per distinct username on this connection (asyncssh's
        # own userauth-request handling only calls this the first time a
        # given username is seen), so a client retrying the same failed
        # username doesn't see it again mid-connection.
        #
        # Design-doc correction (issue #136 claimed this already showed
        # truecolor -- it never actually called `load_welcome_banner` at
        # all, SSH/web parity was aspirational, not implemented): now
        # sends the real welcome banner here, the same content Telnet/
        # web show pre-login, rather than a hand-typed "NetBBS" literal.
        # Always the non-truecolor rendering -- unlike `SSHSession.
        # __init__`'s own `supports_truecolor` detection (reads the
        # client's forwarded `COLORTERM`), that environment only arrives
        # with a later pty-req/session-channel request *after* auth
        # succeeds, so it's genuinely unavailable this early. The exact
        # same "capability negotiation hasn't completed yet" problem
        # Telnet's own pre-login banner has.
        assert self._conn is not None  # connection_made always runs first
        # Field slots (issue #929) are filled here too, so a SysOp's
        # {node} or {time} never reaches an SSH caller as a raw token.
        lines = [fill_field_slots(load_welcome_banner(self._db, truecolor=False, unicode_style=False), banner_fields(self._db))]
        registration_open = get_registration_mode(self._db) != RegistrationMode.CLOSED
        if registration_open:
            lines.append(f"New here? Connect as {NEW_ACCOUNT_SENTINEL!r} to register.")
        # GitHub issue #177's own "before" banner, shown once per distinct
        # username on this connection (this method's own docstring) --
        # naturally exactly once for the whole registration attempt,
        # since a connection gets only one. `send_auth_
        # banner` here, not the kbdint challenge's own `instruction`
        # field below -- this is the exact same proven mechanism
        # `load_welcome_banner` above already uses for real multi-line
        # content pre-auth, unlike a kbdint instruction string whose
        # rendering is more client-dependent.
        if registration_open and username.strip().lower() == NEW_ACCOUNT_SENTINEL:
            before_banner = load_new_account_banner_before(self._db)
            if before_banner:
                lines.append(before_banner)
        # Dogfood report, issue #203: `truecolor=False` above only
        # covers *color depth* -- it doesn't help at all, because
        # `SSH_MSG_USERAUTH_BANNER` (this method's whole mechanism) is
        # shown during authentication, before any pty/terminal channel
        # exists. Plenty of real clients (PuTTY among them) render this
        # specific banner through a display path that never runs an
        # ANSI parser over it at all -- not a color-depth problem, so no
        # color depth fixes it; the observed symptom was literal escape
        # bytes on screen. `strip_ansi` removes every sequence this
        # banner's own content can contain (the built-in banner's
        # `colored()`/`gradient_text()` output, or a SysOp's own custom
        # `.ans`-file/before-banner text) so every client sees readable
        # plain text here instead -- the one call site in the app where
        # dropping color entirely is the *more* reliable choice, not a
        # downgrade. `load_welcome_banner`'s and `load_new_account_
        # banner_before`'s colored renderings remain exactly as they
        # were for every other caller (Telnet/web pre-login, and SSH's
        # own post-auth welcome screen).
        # Sent before any channel, and so before any terminal type, exists:
        # ASCII is the one character set every client shows (issue #929).
        self._conn.send_auth_banner(map_text(strip_ansi("\r\n".join(lines)), ASCII) + "\r\n")
        return True

    def password_auth_supported(self) -> bool:
        return True

    async def validate_password(self, username: str, password: str) -> bool:
        # asyncssh awaits this directly on the event loop during the SSH
        # handshake, same as netbbs.net.login_flow's Telnet/web login —
        # must go through the bounded off-loop path too, or a burst of SSH
        # password attempts blocks the loop on Argon2 just as much as the
        # Telnet path used to (issue #2).
        if self._throttle is not None and not self._throttle.allow_attempt(
            source=self._peer_address, username=username
        ):
            # Rejected before the expensive Argon2 work runs at all —
            # the whole point of checking the budget first (issue #3).
            return False
        try:
            await authenticate_password_async(self._db, username, password)
        except PendingApprovalError as exc:
            # The password was right (issue #835). A bare "Permission
            # denied" made the caller think they had mistyped it; an auth
            # banner is the one thing SSH can show before auth succeeds.
            if self._conn is not None:
                self._conn.send_auth_banner(
                    map_text(pending_approval_notice(exc.username, approvers_away_line(self._db)), ASCII) + "\r\n"
                )
            return False
        except AuthError:
            return False
        return True

    def public_key_auth_supported(self) -> bool:
        return True

    async def validate_public_key(self, username: str, key: asyncssh.SSHKey) -> bool:
        # Only Ed25519 is meaningful here — that's the only algorithm
        # netbbs.auth.users stores public keys as (see netbbs.identity).
        # A client offering an RSA/ECDSA key simply isn't a match for any
        # account; nothing to convert or compare.
        if key.get_algorithm() != "ssh-ed25519":
            return False

        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

        raw = key.pyca_key.public_bytes(Encoding.Raw, PublicFormat.Raw)
        try:
            authorize_public_key(self._db, username, nacl.signing.VerifyKey(raw))
        except AuthError:
            return False
        return True

    # -- self-service registration via keyboard-interactive auth
    # (design doc) --------------------------------------------
    #
    # SSH has no notion of "create an account, then continue as it" --
    # the authenticated identity for a connection is fixed to whatever
    # username the whole auth attempt used (asyncssh records it once,
    # at the moment validate_password/validate_public_key/this succeeds
    # -- see SSHSession.authenticated_username's docstring), and a
    # registration exchange happens *during* auth, before any of those
    # succeed. So registration here always ends by *failing* the auth
    # attempt on purpose, after showing a final message -- the client
    # must reconnect using the new username to actually log in. This is
    # an inherent SSH protocol property, not a workaround limitation
    # (see the design doc for the full reasoning,
    # and netbbs.net.login_flow._register_new_account for Telnet/web's
    # equivalent, which *can* hand the connection straight into a live
    # session since it has no such constraint).
    #
    # Only ever engages for the reserved NEW_ACCOUNT_SENTINEL username
    # (get_kbdint_challenge returns False for anything else, meaning
    # kbdint simply isn't offered for that attempt) -- never conditioned
    # on whether some *other* specific username exists, so this can't
    # become a new username-enumeration oracle the way validate_password/
    # validate_public_key's existing anti-enumeration discipline already
    # guards against (see netbbs.auth.users.AuthError's docstring).
    #
    # Which auth methods a client actually tries, and in what order, is
    # the *client's* choice, not something this server controls --
    # kbdint is simply offered alongside password/public-key whenever
    # NEW_ACCOUNT_SENTINEL is the connecting username. Most OpenSSH
    # clients try keyboard-interactive before password by default, so
    # `ssh new@host` reaches this flow with no extra flags; a client
    # configured to skip kbdint (e.g. `-o PreferredAuthentications=
    # password`) instead just sees an ordinary failed login for that
    # reserved name -- documented, not fixable from the server side.

    def kbdint_auth_supported(self) -> bool:
        # False once a registration attempt has already run on this
        # connection (see _registration_attempted's own comment) --
        # asyncssh's server re-consults this every time it rebuilds the
        # list of auth methods a client may still continue with (e.g.
        # after each failed attempt), so this is what actually stops
        # the client from being offered keyboard-interactive again and
        # retrying the whole exchange in a loop. get_kbdint_challenge's
        # own matching check is a second, redundant guard for the same
        # invariant, not the only one -- a client could otherwise still
        # send a fresh MSG_USERAUTH_REQUEST for kbdint directly (Method
        # availability and per-request handling are separate asyncssh
        # hooks; both need to agree).
        return not self._registration_attempted

    async def get_kbdint_challenge(
        self, username: str, lang: str, submethods: str
    ) -> bool | tuple[str, str, str, list[tuple[str, bool]]]:
        if self._registration_attempted:
            return False
        # Set unconditionally, even for a non-sentinel username that's
        # about to be refused below -- without this, a client stuck
        # offering only keyboard-interactive (no password/public key)
        # would see kbdint_auth_supported keep advertising the method
        # after every refusal and simply resend the same request
        # forever, since nothing else here changes between attempts.
        # One kbdint challenge per connection, successful or not, is
        # the actual invariant this whole class enforces.
        self._registration_attempted = True
        if username.strip().lower() != NEW_ACCOUNT_SENTINEL:
            return False
        if get_registration_mode(self._db) == RegistrationMode.CLOSED:
            # `closed` mode hides registration entirely --
            # simply never offering the keyboard-interactive challenge
            # means an asyncssh client sees 'new' fail like any other
            # nonexistent username, the SSH-side equivalent of Telnet/
            # web's hidden prompt option.
            return False
        self._registration_step = "username"
        return (
            "NetBBS Registration",
            "Create a new NetBBS account. This SSH connection ends after "
            "registration -- reconnect with your new username to log in.",
            "",
            [("Desired username: ", True)],
        )

    async def validate_kbdint_response(
        self, username: str, responses: list[str]
    ) -> bool | tuple[str, str, str, list[tuple[str, bool]]]:
        step = self._registration_step
        if step == "username":
            candidate = responses[0].strip()
            if not candidate:
                return await self._finish_registration("Cancelled: no username given.")
            # Spent here, before the name is checked (issue #835):
            # saying a name is taken must cost what creating the account
            # used to. See `login_flow._register_new_account`.
            if self._throttle is not None and not self._throttle.allow_attempt(
                source=self._peer_address, username=candidate
            ):
                return await self._finish_registration(
                    "Too many registration attempts. Please try again later."
                )
            # Refused before the password prompts (issue #835), and asked
            # again in place, the way Telnet/web signup retries.
            problem = self_service_username_problem(self._db, candidate)
            if problem is not None:
                self._registration_username_tries += 1
                if self._registration_username_tries >= _REGISTRATION_USERNAME_TRIES:
                    return await self._finish_registration(
                        f"{username_problem_line(problem)} Reconnect to try again."
                    )
                return ("", username_problem_line(problem), "", [("Desired username: ", True)])
            self._registration_username = candidate
            return self._ask_registration_password()
        if step == "password":
            if len(responses[0]) < MIN_REGISTRATION_PASSWORD_LENGTH:
                return await self._registration_password_slip(PASSWORD_TOO_SHORT)
            self._registration_password = responses[0]
            self._registration_step = "confirm"
            return ("", "", "", [("Confirm password: ", False)])
        if step == "confirm":
            return await self._complete_registration(responses[0])
        if step == "answer":
            return await self._create_registered_account(responses[0] if responses else "")
        # step in (None, "done"): no registration in progress, or the
        # message-only round from _finish_registration already ran --
        # either way, fail the auth attempt outright.
        return False

    def _ask_registration_password(self, problem: str = "") -> tuple[str, str, str, list[tuple[str, bool]]]:
        self._registration_step = "password"
        return ("", problem, "", [(f"Password (min {MIN_REGISTRATION_PASSWORD_LENGTH} characters): ", False)])

    async def _registration_password_slip(self, problem: str) -> tuple[str, str, str, list[tuple[str, bool]]]:
        """Ask for the password again and keep the user name, as Telnet and
        web signup do (issue #1640, `login_flow._choose_password`)."""
        self._registration_password_tries += 1
        if self._registration_password_tries >= REGISTRATION_PASSWORD_TRIES:
            return await self._finish_registration(f"{problem} Reconnect to try again.")
        return self._ask_registration_password(problem)

    async def _complete_registration(
        self, confirm: str
    ) -> bool | tuple[str, str, str, list[tuple[str, bool]]]:
        username = self._registration_username
        self._registration_step = None

        if self._registration_password != confirm:
            return await self._registration_password_slip("Passwords did not match.")
        # Asked again: the name may have been taken while the caller typed
        # passwords. See `login_flow._register_new_account`.
        problem = self_service_username_problem(self._db, username)
        if problem is not None:
            return await self._finish_registration(f"{username_problem_line(problem)} Reconnect to try again.")

        # Issue #835 (F072): the SysOp's optional question, one more kbdint
        # round, asked only when an approver will read the answer. See
        # `login_flow._register_new_account`.
        if get_registration_mode(self._db) == RegistrationMode.APPROVAL_REQUIRED:
            question = get_registration_question(self._db)
            if question is not None:
                self._registration_question = question
                self._registration_step = "answer"
                return (
                    "", f"The SysOp asks: {strip_ansi(question)}", "",
                    [("Your answer (optional, Enter to skip): ", True)],
                )
        return await self._create_registered_account("")

    async def _create_registered_account(
        self, answer: str
    ) -> tuple[str, str, str, list[tuple[str, bool]]]:
        username = self._registration_username
        password = self._registration_password
        question = self._registration_question
        self._registration_step = None
        self._registration_question = None

        require_approval = get_registration_mode(self._db) == RegistrationMode.APPROVAL_REQUIRED
        try:
            new_user = await create_user_async(
                self._db, username, password=password, pending_approval=require_approval
            )
        except AuthError as exc:
            return await self._finish_registration(f"Could not create account: {exc}")
        if question is not None:
            save_signup_answer(self._db, new_user.id, question=question, answer=answer)
        # Issue #1352, as on Telnet and the web: the welcome letter waits
        # for an account that can sign in, and comes on approval otherwise.
        if not require_approval:
            send_welcome_letter(self._db, new_user)

        # GitHub issue #177's own "after" banner -- covers both successful
        # outcomes below (immediate vs. pending-approval), matching
        # Telnet/web's own `_register_new_account` scoping decision, and
        # never reached for any of the fixable-failure `_finish_
        # registration` calls above this point. Prepended to the same
        # kbdint `instruction` field the initial "Create a new NetBBS
        # account..." challenge already used successfully -- there's no
        # `send_auth_banner`-equivalent hook available this late (that
        # mechanism is pre-auth-only, called from `begin_auth`); this is
        # the one channel `_finish_registration` has for showing the
        # caller anything at all before the connection ends.
        after_banner = load_new_account_banner_after(self._db)
        after_prefix = f"{after_banner}\r\n" if after_banner else ""
        if require_approval:
            return await self._finish_registration(
                f"{after_prefix}Account {username!r} created. "
                f"{pending_approval_notice(username, approvers_away_line(self._db))}"
            )
        return await self._finish_registration(
            f"{after_prefix}Account {username!r} created. Reconnect as {username!r} to log in."
        )

    async def _finish_registration(self, message: str) -> tuple[str, str, str, list[tuple[str, bool]]]:
        """
        A message-only kbdint round (empty prompt list) -- asyncssh
        displays `message` to the client, then calls
        `validate_kbdint_response` once more with empty responses to
        continue (see this class's own docstring block above on why
        that next call must fail the attempt rather than succeed).
        """
        self._registration_step = "done"
        return ("", message, "", [])


SessionHandler = Callable[[Session], Awaitable[None]]


class SSHServer:
    """
    SSH server producing `SSHSession` objects and handing each to a
    caller-supplied `session_handler` coroutine — same shape and
    intended usage as `netbbs.net.telnet.TelnetServer`.
    """

    def __init__(
        self,
        host: str,
        port: int,
        db: Database,
        session_handler: SessionHandler,
        *,
        throttle: LoginThrottle | None = None,
        login_timeout: float | None = None,
        stop_timeout_seconds: float = DEFAULT_STOP_TIMEOUT_SECONDS,
    ):
        self._host = host
        self._port = port
        self._db = db
        self._session_handler = session_handler
        self._throttle = throttle
        self._stop_timeout_seconds = stop_timeout_seconds
        self._connections: set[asyncssh.SSHServerConnection] = set()
        # asyncssh's own login-deadline mechanism — see this class's
        # docstring and _NetBBSSSHServer's for why SSH doesn't reuse
        # netbbs.net.login_flow's idle-timeout/login-deadline logic
        # directly. `None` keeps asyncssh's own built-in default.
        self._login_timeout = login_timeout
        self._acceptor: asyncssh.SSHAcceptor | None = None

    @property
    def port(self) -> int:
        if self._acceptor is None:
            raise RuntimeError("server has not been started yet")
        return self._acceptor.get_port()

    async def start(self) -> None:
        host_keys = _server_host_keypairs(ensure_host_keys(self._db))
        extra_options: dict = {}
        if self._login_timeout is not None:
            extra_options["login_timeout"] = self._login_timeout
        self._acceptor = await asyncssh.create_server(
            lambda: _NetBBSSSHServer(
                self._db,
                self._throttle,
                on_connection_made=self._connections.add,
                on_connection_lost=self._connections.discard,
            ),
            self._host,
            self._port,
            server_host_keys=host_keys,
            process_factory=self._handle_process,
            encoding=None,
            line_editor=False,
            keepalive_interval=SSH_KEEPALIVE_INTERVAL_SECONDS,
            keepalive_count_max=SSH_KEEPALIVE_COUNT_MAX,
            **extra_options,
        )

    async def serve_forever(self) -> None:
        if self._acceptor is None:
            await self.start()
        await self._acceptor.wait_closed()

    async def stop(self) -> None:
        """
        Stop listening and make sure every admitted connection is gone.

        `SSHAcceptor.close()` only stops accepting; connections it already
        admitted stay open. Ending a caller's session only exits its
        *channel* (`SSHSession.close`); the connection underneath stays
        up until the client disconnects -- which a client whose network
        silently vanished never does. Judging the deadline on
        `wait_closed()` is wrong on every supported interpreter: on
        Python 3.12+ it blocks until every admitted connection has
        dropped (the real ~9-minute Ctrl+C hang reported on ReLink), on
        3.11 it returns at once and would leave those connections open.
        So the deadline is judged on the connections this listener
        tracks itself (see `wait_until_drained`): wait briefly for them
        to close on their own, then `abort()` whatever is left -- that
        drops the transport immediately, without the disconnect
        handshake a dead peer could never complete -- and only then
        release the listener.
        """
        if self._acceptor is None:
            return
        self._acceptor.close()
        if not await wait_until_drained(lambda: not self._connections, self._stop_timeout_seconds):
            lingering = list(self._connections)
            _logger.warning(
                "%d SSH connection(s) did not close within %.1fs of shutdown; aborting them",
                len(lingering),
                self._stop_timeout_seconds,
            )
            for conn in lingering:
                conn.abort()
        # `abort()` fires connection_lost on the next loop iteration, which
        # detaches each transport from the listener; bounded only as a
        # defensive ceiling, not because anything is expected to still be
        # attached after the aborts above.
        try:
            await asyncio.wait_for(self._acceptor.wait_closed(), timeout=self._stop_timeout_seconds)
        except asyncio.TimeoutError:
            _logger.error("SSH listener did not release after aborting its connections; continuing")

    async def _handle_process(self, process: asyncssh.SSHServerProcess) -> None:
        session = SSHSession(process)
        try:
            await session.probe_answerback()
            await self._session_handler(session)
        except SessionClosedError:
            # A caller hanging up is routine: one INFO line, no traceback.
            # Only the session's own boundaries produce this; a raw socket
            # error from anything else in the session is a real error.
            _logger.info("SSH caller %s disconnected", session.peer_address or "?")
        except Exception:
            _logger.exception("unhandled error in SSH session handler")
        finally:
            await session.close()
