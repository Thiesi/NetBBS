"""
User account creation, password login, and keypair (challenge-response)
login.
"""

from __future__ import annotations

import asyncio
import base64
import re
import sqlite3
import unicodedata
import weakref
from dataclasses import dataclass
from enum import IntFlag, auto
from typing import Callable, TypeVar

import nacl.signing
import nacl.utils

from netbbs.auth.passwords import hash_password, verify_password
from netbbs.identity.keys import fingerprint_from_verify_key, verify_signature
from netbbs.storage.database import Database
from netbbs.timeutil import utc_now_iso

# Length of the random nonce a client must sign to prove keypair
# ownership during login. 32 bytes gives a large enough search space that
# nonce-guessing isn't a realistic attack, while staying short enough to
# send over a slow telnet link without noticeable delay.
_CHALLENGE_BYTES = 32

# Argon2id's memory cost is deliberately high. Limit simultaneous password
# hashing/verifications so moving the work off the event loop cannot turn an
# authentication burst into unbounded CPU and memory use. Semaphores are kept
# per event loop: this module is exercised by tests using multiple
# asyncio.run() calls, and asyncio synchronization primitives must not be
# reused across loops after they have been contended.
_MAX_CONCURRENT_PASSWORD_WORK = 2
_PASSWORD_WORK_SEMAPHORES: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = weakref.WeakKeyDictionary()

# A fixed, valid Argon2id hash used when a password login names an account
# which does not exist or has no password. Verifying against this hash makes
# those failure paths perform the same dominant work as a wrong password for
# a real password-enabled account, removing the easy timing oracle. The
# plaintext used to generate it is irrelevant and deliberately not secret.
_DUMMY_PASSWORD_HASH = (
    "$argon2id$v=19$m=65536,t=2,p=1$ZFFJMU96RU91Y05idy4zdg$"
    "Nm72fCF0ym4VXOndcrqRhBXpr/aXC+uHQ3D2nD6CUOs"
)

_T = TypeVar("_T")

# The top of the user_level range, reserved for SysOps (design doc).
# A level, not a separate flag/table, so it composes with the existing
# meets_level/require_level gating everywhere else already uses levels.
# 255 rather than some lower number was a deliberate choice (Thiesi's
# own) to make it visually unmistakable as "the top of the range" rather
# than just another elevated tier.
SYSOP_LEVEL = 255

LEVEL_RANGE_MESSAGE = f"levels run from 0 to {SYSOP_LEVEL}"


def is_valid_level(level: int) -> bool:
    """Whether `level` is one an account may hold: 0 to `SYSOP_LEVEL`."""
    return 0 <= level <= SYSOP_LEVEL

# The reserved username self-service registration is triggered by
# (design doc) -- typed at Telnet/web's ordinary username
# prompt, or connected as directly over SSH to trigger keyboard-
# interactive registration (see netbbs.net.ssh._NetBBSSSHServer). Kept
# here, not in netbbs.net.login_flow, so _validate_username can refuse
# it as a real account name (below) without an import cycle -- this is
# the one module every registration/login call site already imports.
NEW_ACCOUNT_SENTINEL = "new"
RESERVED_USERNAMES = {NEW_ACCOUNT_SENTINEL}

#: Suffix marking a door's posting identity (issue #520). A door posts under
#: a *label*, not an account, and that label federates as `local_user_id`, so
#: it has to satisfy `_USERNAME_PATTERN` -- which means it is shaped exactly
#: like a handle and could be claimed by one. Refused here, forward-only: an
#: existing database may already hold such a name (the grammar allowed it
#: until now), and retroactively enforcing that needs its own migration and
#: audit pass rather than being a side effect of this feature -- the same
#: reasoning `_USERNAME_PATTERN`'s own comment above records. What actually
#: protects the door path is `netbbs.doors.outbound`'s check that a minted
#: label is free at the moment outbound is switched on.
DOOR_LABEL_SUFFIX = ".door"
BOT_LABEL_SUFFIX = ".bot"

# Self-service registration's own minimum, deliberately stricter than
# admin-created accounts (netbbs.net.admin_users._create_user_password_field
# enforces no minimum at all) -- a SysOp vetting each account by hand is
# a different trust boundary than anyone on the network choosing their
# own password, so the extra floor only applies to the self-service path.
# The first SysOp chooses their own too, so it applies there as well
# (issue #1640). It is checked only when a password is chosen: a shorter one
# from before keeps working.
MIN_REGISTRATION_PASSWORD_LENGTH = 8
PASSWORD_TOO_SHORT = f"Password must be at least {MIN_REGISTRATION_PASSWORD_LENGTH} characters."
# How often signup asks again for a password that was too short or typed
# differently the second time. The user name is kept meanwhile.
REGISTRATION_PASSWORD_TRIES = 5


class AuthError(Exception):
    """
    Raised for account-creation or login failures.

    Deliberately generic for anything reaching an actual login attempt —
    doesn't distinguish "no such user" from "wrong password" or "wrong
    signature" — to avoid username enumeration via error-message content.
    Password login also equalizes the dominant Argon2 verification work for
    unknown, key-only, and password-enabled accounts; smaller storage and
    key-comparison timing differences are outside this exception's scope.
    Code that legitimately needs a finer-grained reason (e.g. a SysOp admin
    tool) should query the storage layer directly instead of relying on this
    exception's message.
    """


class UserManagementError(Exception):
    """
    Raised by SysOp user-management operations (level changes, disable/
    enable, hard delete) for failures that need a specific, actionable
    message — unlike `AuthError`, which is deliberately generic for
    anything reaching a real login attempt. Callers here are already
    authenticated, trusted SysOps, not anonymous connections probing for
    account existence, so there's no enumeration concern to protect
    against by staying vague.
    """


@dataclass(frozen=True)
class User:
    id: int
    username: str
    user_level: int
    fingerprint: str | None
    created_at: str
    last_login_at: str | None
    # Trailing, defaulted so existing direct User(...) construction call
    # sites (e.g. tests/test_permissions.py's _make_user) keep working
    # unmodified. NULL/None = not disabled (design doc).
    disabled_at: str | None = None
    # True while a self-registered account is still awaiting SysOp
    # approval (design doc) -- always False for accounts
    # created via the admin screen/CLI, and for every account that
    # existed before this column was added (migration default 0).
    pending_approval: bool = False
    # A narrow, SysOp-grantable permission independent of the four
    # moderator scope tiers (design doc §18) --
    # verifying a real-world fact about a person isn't authority over
    # any specific board/area/channel. See netbbs.attestation.
    can_verify_identity: bool = False
    # `StaffPermission` bits (design doc §5.6, issue #836): day-to-day node
    # work a SysOp hands to an account below 255. 0 for everyone else.
    staff_permissions: int = 0
    # Issue #992: logins counted for the promotion rules, which session
    # history cannot do (it keeps a few rows per account), and whether a
    # person has set this account's level, which takes it out of them.
    login_count: int = 0
    level_set_by_hand: bool = False

    def has_staff(self, permission: "StaffPermission") -> bool:
        return bool(self.staff_permissions & int(permission))


class StaffPermission(IntFlag):
    """Account-wide staff permissions (design doc §5.6, issue #836).

    Granted by a SysOp to an account below level 255, independent of its
    level. A holder acts only on accounts below 255 that hold none of
    these bits (`_require_account_authority`), so no staff member can
    reach the SysOp, another staff member, or themselves.
    """

    APPROVE_ACCOUNTS = auto()
    MANAGE_ACCOUNTS = auto()
    MODERATE_ALL = auto()


#: The Co-SysOp preset (design doc §5.6): every staff permission. A preset,
#: not a role -- the account then holds exactly these bits.
CO_SYSOP_PRESET = StaffPermission.APPROVE_ACCOUNTS | StaffPermission.MANAGE_ACCOUNTS | StaffPermission.MODERATE_ALL

STAFF_PERMISSION_LABELS: dict[StaffPermission, str] = {
    StaffPermission.APPROVE_ACCOUNTS: "approve accounts",
    StaffPermission.MANAGE_ACCOUNTS: "manage accounts",
    StaffPermission.MODERATE_ALL: "moderate everything",
}


def describe_staff_permissions(mask: int) -> str:
    """`mask` in words, in the fixed order above; `"none"` for 0."""
    names = [label for flag, label in STAFF_PERMISSION_LABELS.items() if mask & int(flag)]
    return ", ".join(names) if names else "none"


class UsernameRetiredError(AuthError):
    """The requested username belonged to a deleted account and is held (issue #594).

    `str()` is word for word what a taken username produces, on purpose. Both
    self-service registration paths print the exception to a remote caller, and
    registration must not become an oracle for who used to have an account
    here. A SysOp surface shows `sysop_detail` instead, which says why and
    where to release the name.
    """

    def __init__(self, username: str) -> None:
        super().__init__(username_taken_message(username))
        self.username = username

    @property
    def sysop_detail(self) -> str:
        return (
            f"{self.username!r} belonged to a deleted account. This node has run NetBBS Link, "
            "where a username is the account's identity: whoever registers it next would "
            "inherit the old account's Link mail address, the authorship of its carried "
            "posts, and whatever other nodes recorded about it. Release it first under "
            "Users -> Retired names if that is what you intend."
        )


class PendingApprovalError(AuthError):
    """The credentials were right, but the account still awaits a SysOp's
    approval (issue #835).

    Raised only once the password or signature has been verified, so the
    caller has proven the account is theirs. `str()` stays the generic
    "login failed" for any caller that only knows `AuthError`.
    """

    def __init__(self, username: str) -> None:
        super().__init__("login failed")
        self.username = username


@dataclass(frozen=True)
class RetiredUsername:
    username: str
    retired_at: str
    # Issue #1306: the account renamed away from this name, under its name
    # now; `None` for a name held for a deleted account.
    renamed_to: str | None = None


def _password_work_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    semaphore = _PASSWORD_WORK_SEMAPHORES.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(_MAX_CONCURRENT_PASSWORD_WORK)
        _PASSWORD_WORK_SEMAPHORES[loop] = semaphore
    return semaphore


async def _run_password_work(function: Callable[..., _T], *args: object) -> _T:
    """
    Run one expensive Argon2 operation off-loop under the shared bound.

    The slot is released by the worker's completion callback, not by the
    awaiting session task. This matters when a client disconnects and its task
    is cancelled: `asyncio.to_thread` cannot stop work already running in the
    thread, so releasing the slot on caller cancellation would allow more than
    the configured number of Argon2 operations to overlap.
    """
    semaphore = _password_work_semaphore()
    await semaphore.acquire()
    try:
        worker = asyncio.create_task(asyncio.to_thread(function, *args))
    except BaseException:
        semaphore.release()
        raise

    def release_slot(completed: asyncio.Task[_T]) -> None:
        semaphore.release()
        # Mark a worker exception as retrieved even if its original session
        # task was cancelled and therefore no longer awaits the result.
        if not completed.cancelled():
            completed.exception()

    worker.add_done_callback(release_slot)
    return await asyncio.shield(worker)


def create_user(
    db: Database,
    username: str,
    *,
    password: str | None = None,
    verify_key: nacl.signing.VerifyKey | None = None,
    user_level: int = 0,
    pending_approval: bool = False,
) -> User:
    """
    Register a new local user account synchronously.

    This API remains synchronous for command-line/admin callers. Async callers
    must use `create_user_async`, which performs the expensive password hash in
    the bounded worker path before returning to the event-loop thread for all
    SQLite work.

    `pending_approval` (design doc) is set by self-service
    registration (`netbbs.net.login_flow._register_new_account`,
    `netbbs.net.ssh._NetBBSSSHServer`) when the node's `registration_mode`
    (`netbbs.config`) is `APPROVAL_REQUIRED` -- always `False`
    for every other caller (the admin screen, the standalone CLI, dev
    bootstrap scripts), which is exactly the default.
    """
    if password is None and verify_key is None:
        raise AuthError("a new account needs a password, a keypair, or both")

    password_hash = hash_password(password) if password is not None else None
    return _create_user_with_password_hash(
        db,
        username,
        password_hash=password_hash,
        verify_key=verify_key,
        user_level=user_level,
        pending_approval=pending_approval,
    )


async def create_user_async(
    db: Database,
    username: str,
    *,
    password: str | None = None,
    verify_key: nacl.signing.VerifyKey | None = None,
    user_level: int = 0,
    pending_approval: bool = False,
) -> User:
    """Async account creation with bounded off-loop Argon2 hashing. See
    `create_user`'s docstring for `pending_approval`."""
    if password is None and verify_key is None:
        raise AuthError("a new account needs a password, a keypair, or both")

    password_hash = (
        await _run_password_work(hash_password, password)
        if password is not None
        else None
    )
    return _create_user_with_password_hash(
        db,
        username,
        password_hash=password_hash,
        verify_key=verify_key,
        user_level=user_level,
        pending_approval=pending_approval,
    )


#: Conservative, easy-to-reason-about grammar (GitHub issue #26):
#: ASCII letters/digits plus '_', '-', '.'. Deliberately excludes ':'
#: (the delimiter netbbs.chat.hub.ParticipantId's string encoding
#: predecessor used to be parsed against) along with every other
#: punctuation/control/whitespace character, rather than trying to
#: enumerate a denylist of exactly what's unsafe. No schema-level CHECK
#: constraint was added alongside this -- an existing database could
#: already contain a username that predates this rule, and retroactively
#: enforcing it at the schema level would need its own migration/audit
#: pass, not a side effect of this fix.
_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")
_MAX_USERNAME_LENGTH = 32


def _validate_username(username: str) -> None:
    """The one central username grammar check (GitHub issue #26),
    enforced at `_create_user_with_password_hash` -- the single choke
    point every account-creation path (`create_user`,
    `create_user_async`, and therefore the in-BBS admin screen and the
    standalone CLI alike) already funnels through, so there's no
    separate validator to keep in sync across callers."""
    # Length first (issue #835): a 300-character paste is "too long",
    # whatever characters it also happens to contain.
    if len(username) > _MAX_USERNAME_LENGTH:
        raise AuthError(f"usernames can be at most {_MAX_USERNAME_LENGTH} characters (that one has {len(username)})")
    # "ASCII letters", not "letters" (issue #835): a caller who typed
    # "Tintenfaß" was told only letters were allowed, and ß is a letter.
    if not username or not _USERNAME_PATTERN.match(username):
        raise AuthError(
            "usernames may only contain ASCII letters (A-Z, no accents or umlauts), digits, "
            f"'_', '-', and '.' (got {username!r})"
        )
    # Case-insensitive, matching the NOCASE uniqueness index below --
    # "New" must be refused exactly as "new" is, or self-service
    # registration's sentinel (design doc) could be shadowed by
    # a real account a case away from the trigger word.
    if username.lower() in RESERVED_USERNAMES:
        raise AuthError(f"{username!r} is a reserved username and cannot be registered")
    if username.lower().endswith(DOOR_LABEL_SUFFIX):
        raise AuthError(
            f"usernames may not end in {DOOR_LABEL_SUFFIX!r} — that suffix is reserved "
            "for doors which post to a board"
        )
    if username.lower().endswith(BOT_LABEL_SUFFIX):
        raise AuthError(
            f"usernames may not end in {BOT_LABEL_SUFFIX!r} — that suffix is reserved for chat bots"
        )


def username_taken_message(username: str) -> str:
    """What a caller is told when `username` belongs to someone -- or
    once did (see `UsernameRetiredError`, which must read word for word
    the same)."""
    return f"the username {username!r} is already taken"


#: Names a caller may not register for themselves (issue #835). In Open
#: mode an account is live the moment it exists, so "sysop" could post
#: and mail as the node's operator straight away. Self-service only: a
#: SysOp creating an "admin" account by hand is making that choice on
#: purpose. Compared by `username_skeleton`, so "Sys0p" and "s.y.s.o.p"
#: are the same name.
SELF_SERVICE_RESERVED_USERNAMES = frozenset({
    "sysop", "cosysop", "admin", "administrator", "root", "moderator", "mod",
    "staff", "support", "system", "operator", "postmaster", "guest", "netbbs",
})

# Characters a reader takes for one another at a glance, folded onto one
# representative. Only what the username grammar allows can occur.
_SKELETON_FOLD = str.maketrans({
    "0": "o", "1": "l", "i": "l", "|": "l", "3": "e", "4": "a", "5": "s", "7": "t",
    "8": "b", "9": "g", "2": "z",
})


def username_skeleton(name: str) -> str:
    """A form of `name` under which names that read the same compare
    equal (issue #835): case folded, the separators '_', '-' and '.'
    dropped, and look-alike characters (0/o, 1/l/i, 5/s, rn/m, vv/w)
    folded together. "InkWell", "lnk_well" and "1NKWELL" share one."""
    # Separators first (Claude review): "r.nod" must fold to "mod" too, and
    # would not if the digraphs were matched before the dot came out.
    folded = "".join(ch for ch in name.casefold() if ch not in "_-.")
    folded = folded.replace("rn", "m").replace("vv", "w")
    return folded.translate(_SKELETON_FOLD)


_RESERVED_SKELETONS = frozenset(username_skeleton(word) for word in SELF_SERVICE_RESERVED_USERNAMES)


# Cyrillic and Greek letters that render like Latin ones, folded onto the
# Latin letter they look like. Free text can contain them, usernames cannot,
# so only `presentation_skeleton` needs this. Capitals are folded before
# casefolding and small letters after it, because a capital and its small
# letter can look like different Latin letters (Claude review): Greek "Η"
# reads as H, its small "η" as n.
_SCRIPT_CAPITAL_FOLD = str.maketrans({
    "А": "A", "В": "B", "Е": "E", "Ё": "E", "З": "3", "І": "I", "Ї": "I", "Ј": "J", "К": "K",
    "М": "M", "Н": "H", "О": "O", "Р": "P", "С": "C", "Т": "T", "У": "Y", "Х": "X", "Ѕ": "S",
    "Ԁ": "D", "Ԛ": "Q", "Ԝ": "W",
    "Α": "A", "Β": "B", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I", "Κ": "K", "Μ": "M", "Ν": "N",
    "Ο": "O", "Ρ": "P", "Τ": "T", "Υ": "Y", "Χ": "X",
})
_SCRIPT_FOLD = str.maketrans({
    "а": "a", "в": "b", "е": "e", "ё": "e", "з": "3", "і": "i", "ї": "i", "ј": "j", "к": "k",
    "м": "m", "н": "h", "о": "o", "п": "n", "р": "p", "с": "c", "т": "t", "у": "y", "х": "x",
    "ѕ": "s", "ԁ": "d", "ԛ": "q", "ԝ": "w",
    "α": "a", "β": "b", "ε": "e", "η": "n", "ι": "i", "κ": "k", "ν": "v", "ο": "o", "ρ": "p",
    "τ": "t", "υ": "u", "χ": "x",
})


def presentation_skeleton(text: str) -> str:
    """`username_skeleton` for free text a caller chooses to be shown as
    -- a chat alias, a display name (issue #843). Accents are dropped,
    Cyrillic and Greek look-alikes become Latin, and everything but
    letters and digits goes, spaces and brackets included, before the
    username folding runs. "Ink Well", "InkWeII" and "Іnkwell" (a
    Cyrillic І) all read as "InkWell"."""
    decomposed = unicodedata.normalize("NFKD", text)
    bare = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    latin = bare.translate(_SCRIPT_CAPITAL_FOLD).casefold().translate(_SCRIPT_FOLD)
    return username_skeleton("".join(ch for ch in latin if ch.isalnum()))


def _reads_as_staff_title(skeleton: str) -> bool:
    """Whether a name, already reduced to its skeleton, reads as one of
    the staff titles in `SELF_SERVICE_RESERVED_USERNAMES` or contains
    "sysop" anywhere."""
    return skeleton in _RESERVED_SKELETONS or "sysop" in skeleton


def presentation_name_problem(
    db: Database, name: str, *, owner: User, protect_every_username: bool
) -> str | None:
    """Why `owner` may not present themselves as `name`, in words for
    that caller, or `None` if they may (issue #843).

    A name that reads as a staff title ("SysOp", "Admin", "InkWell
    sysop") is refused unless `owner` is a SysOp. So is one that reads
    as a SysOp's username, and, with `protect_every_username`, one that
    reads as any other account's username. `owner`'s own username never
    counts against them. Local accounts only: a Link or MRC name is
    shown with its node or network beside it, and is not an alias this
    node grants."""
    skeleton = presentation_skeleton(name)
    if not skeleton:
        return None
    if owner.user_level < SYSOP_LEVEL and _reads_as_staff_title(skeleton):
        return f"{name!r} reads as a staff title"
    for row in db.connection.execute("SELECT id, username, user_level FROM users"):
        if row["id"] == owner.id:
            continue
        is_sysop = row["user_level"] >= SYSOP_LEVEL
        if not (protect_every_username or is_sysop):
            continue
        if username_skeleton(row["username"]) == skeleton:
            if is_sysop:
                return f"{name!r} is too close to the name of this node's SysOp"
            return f"{name!r} is too close to another caller's username"
    return None


def self_service_username_problem(db: Database, username: str) -> str | None:
    """Why a caller may not register `username` for themselves, in words
    for that caller, or `None` if they may (issue #835).

    Checked as soon as the name is typed, before the password prompts,
    so "Tintenfaß", a name already taken, or a 300-character paste is
    refused at once instead of after two password entries. Account
    creation repeats every check that matters; this only moves the
    refusal earlier.

    Saying a name is taken tells the caller it exists. That was already
    so -- creation said it, only later -- and both registration paths
    spend a login-throttle token before calling this, so it is no faster
    an oracle than it was.
    """
    try:
        _validate_username(username)
    except AuthError as exc:
        return str(exc)
    skeleton = username_skeleton(username)
    if _reads_as_staff_title(skeleton):
        return f"{username!r} is reserved on this node"
    taken = db.connection.execute(
        "SELECT 1 FROM users WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone()
    if taken is not None or is_username_retired(db, username):
        return username_taken_message(username)
    for row in db.connection.execute(
        "SELECT username FROM users WHERE user_level >= ?", (SYSOP_LEVEL,)
    ).fetchall():
        if username_skeleton(row["username"]) == skeleton:
            return f"{username!r} is too close to the name of this node's SysOp"
    return None


def _users_has_column(db: Database, column: str) -> bool:
    return any(row["name"] == column for row in db.connection.execute("PRAGMA table_info(users)"))


def _next_user_id(db: Database) -> int | None:
    """An id no account on this node has ever had (issue #1131).

    SQLite alone would give the highest free rowid, so deleting the newest
    account handed its id to the next one, and a door keyed on `user_id`
    gave the deleted player's saves to a stranger. Asked inside the
    creating transaction, so two registrations cannot pick the same id.
    A schema from before the high-water table falls back to SQLite's rule.
    """
    if db.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'user_id_high_water'"
    ).fetchone() is None:
        return None
    return db.connection.execute(
        "SELECT MAX(COALESCE((SELECT MAX(id) FROM users), 0),"
        "           COALESCE((SELECT id FROM user_id_high_water WHERE singleton = 1), 0)) + 1"
    ).fetchone()[0]


def _create_user_with_password_hash(
    db: Database,
    username: str,
    *,
    password_hash: str | None,
    verify_key: nacl.signing.VerifyKey | None,
    user_level: int,
    pending_approval: bool = False,
) -> User:
    """Persist an account after any expensive password hashing is complete."""
    _validate_username(username)
    if not is_valid_level(user_level):
        raise AuthError(LEVEL_RANGE_MESSAGE)
    if verify_key is not None:
        public_key_b64 = base64.b64encode(bytes(verify_key)).decode("ascii")
        fingerprint = fingerprint_from_verify_key(verify_key)
    else:
        public_key_b64 = None
        fingerprint = None

    created_at = utc_now_iso()

    db.connection.execute("BEGIN IMMEDIATE")
    try:
        # Inside the transaction, so a deletion that retires this name and a
        # registration that asks for it cannot pass each other (issue #594).
        if is_username_retired(db, username):
            raise UsernameRetiredError(username)
        db.connection.execute(
            """
            INSERT INTO users
                (id, username, password_hash, public_key, fingerprint, user_level, created_at, pending_approval)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (_next_user_id(db), username, password_hash, public_key_b64, fingerprint, user_level, created_at,
             int(pending_approval)),
        )
        # Issue #992: a starting level other than 0 is a person's choice, and
        # keeps the promotion rules away like any level set by hand.
        if user_level != 0 and _users_has_column(db, "level_set_by_hand"):
            db.connection.execute(
                "UPDATE users SET level_set_by_hand = 1 WHERE username = ? COLLATE NOCASE", (username,)
            )
        if verify_key is not None:
            new_id = db.connection.execute(
                "SELECT id FROM users WHERE username = ? COLLATE NOCASE", (username,)
            ).fetchone()["id"]
            # The account's first key, mirrored into `users.public_key`/
            # `fingerprint` above and also recorded here in
            # `user_ssh_keys` -- see that table's own migration comment
            # for why both exist. Every key a caller later adds via
            # `add_ssh_key` goes only here, never touching the mirror
            # again once it's already set.
            db.connection.execute(
                "INSERT INTO user_ssh_keys (user_id, label, public_key, fingerprint, created_at) "
                "VALUES (?, 'default', ?, ?, ?)",
                (new_id, public_key_b64, fingerprint, created_at),
            )
    except sqlite3.IntegrityError as exc:
        db.connection.rollback()
        # Named for what actually collided (issue #835): "username or
        # fingerprint already in use" was jargon to a caller who had
        # only typed a name.
        name_taken = db.connection.execute(
            "SELECT 1 FROM users WHERE username = ? COLLATE NOCASE", (username,)
        ).fetchone() is not None
        raise AuthError(
            username_taken_message(username)
            if name_taken or verify_key is None
            else "that key is already registered to another account"
        ) from exc
    except BaseException:
        db.connection.rollback()
        raise
    else:
        db.connection.commit()

    return get_user_by_username(db, username)


def get_user_by_username(db: Database, username: str) -> User:
    row = db.connection.execute(
        "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone()
    if row is None:
        raise AuthError("login failed")  # see AuthError docstring re: enumeration
    return _row_to_user(row)


def account_still_active(db: Database, user: User) -> bool:
    """
    `False` if `user`'s account was disabled or deleted since it was
    last read (GitHub issue #29) — re-fetched fresh from SQLite rather
    than trusting a possibly-stale in-memory `User`, which a concurrent
    disable/delete (from this same process or a completely separate
    `python -m netbbs.admin` invocation) wouldn't otherwise ever update.

    The one shared authoritative revalidation check every long-running
    authenticated loop must call at its own natural per-iteration
    boundary — originally local to `netbbs.net.main_menu._main_menu`
    (the only such boundary that existed at the time), reopened and
    moved here once a second one (`netbbs.net.chat_flow`'s send loop)
    needed the identical policy: a single shared place for "is this
    account still allowed to keep doing authenticated things," not one
    copy per caller silently free to drift out of sync with the
    others. Lives in `netbbs.auth.users` rather than either `net`
    module specifically because `login_flow` already imports from
    `chat_flow` (for `browse_channels`) — putting it in either would
    create an import cycle the other way.
    """
    try:
        current = get_user_by_username(db, user.username)
    except AuthError:
        return False  # deleted
    return current.disabled_at is None


def current_account(db: Database, user: User) -> User | None:
    """
    `user`'s row as stored now, or `None` once the account is disabled
    or deleted -- `account_still_active` for a caller that also needs
    the fresh level and permissions (issue #659: a SysOp's level change
    reaches a live session without a re-login).

    Neither the id nor the name alone identifies the account across a
    hard delete: `users.id` is a plain rowid, so deleting the newest
    account frees its id for the next registration, and a node that has
    never run Link frees the name as well. A row is only this account if
    id, username and creation time all still match -- otherwise the
    session's account is gone, and it must never be handed the
    newcomer's access.
    """
    current = get_user_by_id(db, user.id)
    if (
        current is None
        or current.username != user.username
        or current.created_at != user.created_at
        or current.disabled_at is not None
    ):
        return None
    return current


def list_users(db: Database, *, order_by: str = "alphabetical") -> list[User]:
    """
    Every registered account — the user directory's underlying listing
    (design doc §13). Not paginated, unlike `netbbs.boards.posts.
    list_posts_page`: total registered users is naturally bounded at
    this project's declared scale (§14, dozens-low hundreds), unlike
    posts/files, which can grow unboundedly over time.

    `order_by` (Thiesi's own dogfood-testing report — SysOps wanted more
    than the one fixed order this always used to return) mirrors
    `netbbs.boards.boards.list_boards`'s own `order_by` convention:
    `"alphabetical"` (default, case-insensitive — exactly this
    function's own previously-unconditional behavior, so every existing
    caller that never passes this parameter is unaffected) and its
    reverse `"alphabetical_desc"`; `"registered"` (oldest account first)
    and its reverse `"registered_desc"` (newest first) -- both tie-broken
    by `id` (this table's own autoincrement rowid, assigned in true
    creation order) rather than `created_at` alone: two accounts created
    close enough together can receive an *identical* stored timestamp
    (this project's own test suite caught it -- a fast test run with
    Argon2id downgraded to its cheapest tier, per `tests/conftest.py`,
    can create accounts faster than this platform's own clock
    resolution distinguishes), and `created_at` alone gives SQLite
    nothing to break that tie with, making the result order
    nondeterministic rather than merely "same instant, either order is
    fine"; `"level_asc"`/`"level_desc"` (by `user_level`, ties broken
    alphabetically for a stable order within a tied level either
    direction). The live A/R/L sort-toggle keys on `netbbs.net.
    admin_flow`'s own user-picker screen (a SysOp's own follow-up
    request) are what actually exercise the `_desc` variants -- each
    existed for the first request already, this just rounds the pair
    out.
    """
    order_clause = {
        "alphabetical": "username COLLATE NOCASE ASC",
        "alphabetical_desc": "username COLLATE NOCASE DESC",
        "registered": "created_at ASC, id ASC",
        "registered_desc": "created_at DESC, id DESC",
        "level_asc": "user_level ASC, username COLLATE NOCASE",
        "level_desc": "user_level DESC, username COLLATE NOCASE",
    }.get(order_by)
    if order_clause is None:
        raise ValueError(f"unknown order_by: {order_by!r}")
    rows = db.connection.execute(f"SELECT * FROM users ORDER BY {order_clause}").fetchall()
    return [_row_to_user(row) for row in rows]


def generate_challenge() -> bytes:
    """
    Generate a random nonce for keypair-based login challenge-response.

    A login signature must be over a fresh, unpredictable nonce rather
    than some fixed message — otherwise a signature captured once (e.g.
    over an unencrypted telnet session) could simply be replayed later to
    log in again without the attacker ever holding the private key.
    """
    return nacl.utils.random(_CHALLENGE_BYTES)


def _password_login_row(db: Database, username: str) -> tuple[sqlite3.Row | None, str]:
    row = db.connection.execute(
        "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone()
    stored_hash = (
        row["password_hash"]
        if row is not None and row["password_hash"] is not None
        else _DUMMY_PASSWORD_HASH
    )
    return row, stored_hash


def _finish_password_login(
    db: Database, row: sqlite3.Row | None, password_matches: bool
) -> User:
    if row is None or row["password_hash"] is None or not password_matches:
        raise AuthError("login failed")
    # Same generic failure a wrong password produces -- a disabled
    # account shouldn't be distinguishable from a wrong credential (see
    # AuthError's own anti-enumeration docstring).
    if row["disabled_at"] is not None:
        raise AuthError("login failed")
    # A pending one is told so (issue #835): "Login failed" made callers
    # think they had mistyped the password they had just chosen. Raised
    # only after the password matched, so it tells nobody anything they
    # could not already log in to find out.
    if row["pending_approval"]:
        raise PendingApprovalError(row["username"])
    return _touch_last_login(db, row)


def authenticate_password(db: Database, username: str, password: str) -> User:
    """Log in synchronously with a username/password pair."""
    row, stored_hash = _password_login_row(db, username)
    password_matches = verify_password(password, stored_hash)
    return _finish_password_login(db, row, password_matches)


async def authenticate_password_async(
    db: Database, username: str, password: str
) -> User:
    """
    Log in without blocking the asyncio event loop on Argon2.

    SQLite lookup/update operations deliberately stay on the event-loop thread
    because the current Database owns one synchronous connection. Only the
    CPU- and memory-intensive password verification runs in a worker thread.
    """
    row, stored_hash = _password_login_row(db, username)
    password_matches = await _run_password_work(verify_password, password, stored_hash)
    return _finish_password_login(db, row, password_matches)


def authenticate_keypair(db: Database, username: str, challenge: bytes, signature: bytes) -> User:
    """
    Log in by proving ownership of the account's registered keypair.

    Caller is responsible for having generated `challenge` via
    `generate_challenge()` and sent it to the client immediately before
    this call — this function only verifies the signature, it doesn't
    manage challenge freshness/expiry itself. (A connection-scoped
    challenge with a short timeout is a reasonable place to enforce that,
    once the connection-handling layer exists.)
    """
    row = db.connection.execute(
        "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone()
    if row is None:
        raise AuthError("login failed")

    # Any of the account's registered keys may have produced this
    # signature, not only the primary one mirrored onto `row["public_key"]`
    # -- see `netbbs.storage.migrations`' "Multiple SSH/public keys per
    # account" entry. There's no index that maps a signature back to the
    # key that made it, so this tries each registered key in turn.
    key_rows = db.connection.execute(
        "SELECT public_key FROM user_ssh_keys WHERE user_id = ?", (row["id"],)
    ).fetchall()
    if not any(
        verify_signature(nacl.signing.VerifyKey(base64.b64decode(key_row["public_key"])), challenge, signature)
        for key_row in key_rows
    ):
        raise AuthError("login failed")

    if row["disabled_at"] is not None:
        raise AuthError("login failed")
    if row["pending_approval"]:
        # The signature proved the key, as a matching password does in
        # `_finish_password_login` (issue #835).
        raise PendingApprovalError(row["username"])

    return _touch_last_login(db, row)


def authorize_public_key(db: Database, username: str, verify_key: nacl.signing.VerifyKey) -> User:
    """
    Look up `username` and confirm `verify_key` matches their registered
    public key — no challenge/signature involved, unlike
    `authenticate_keypair`.

    Distinct from `authenticate_keypair` on purpose: that function exists
    for a hypothetical NetBBS-aware client driving our own bespoke
    challenge/signature exchange over a raw connection, which nothing
    actually uses yet (see `netbbs.net.login_flow._login`'s docstring).
    SSH public-key auth is different — proof of private-key possession
    already happens inside the SSH protocol itself, verified by the SSH
    library before this is ever called (see `netbbs.net.ssh`). Calling
    `authenticate_keypair` here would mean asking for a second,
    redundant signature over a challenge nothing generated. This
    function only checks *authorization* ("is this key registered to
    this username"), trusting the transport layer's already-completed
    proof of possession.
    """
    row = db.connection.execute(
        "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone()
    if row is None:
        raise AuthError("login failed")

    # Any registered key authorizes login, not only the primary one
    # mirrored onto `row["public_key"]` -- see `netbbs.storage.migrations`'
    # "Multiple SSH/public keys per account" entry.
    public_key_b64 = base64.b64encode(bytes(verify_key)).decode("ascii")
    key_row = db.connection.execute(
        "SELECT 1 FROM user_ssh_keys WHERE user_id = ? AND public_key = ?",
        (row["id"], public_key_b64),
    ).fetchone()
    if key_row is None:
        raise AuthError("login failed")

    # Generic even while pending, unlike the password and signature paths
    # (issue #835): SSH asks this before the client has signed anything,
    # and a public key is public, so saying "pending" here would tell
    # anyone holding a copy of the key that the account exists.
    if row["disabled_at"] is not None or row["pending_approval"]:
        raise AuthError("login failed")

    return _touch_last_login(db, row)


def touch_last_login(db: Database, user: User) -> User | None:
    """Record that `user` has just signed in and return the refreshed
    row, or `None` if the account is no longer the account `user` names.

    The `User`-shaped counterpart to `_touch_last_login`, which every
    password and key path already reaches through its own `sqlite3.Row`.
    Guest login (issue #531) resolves an account without going through
    either, and skipping this left `last_login_at` stale on an account
    that was signing in daily.

    The `None` is not defensive padding (Codex review): the guest path
    calls this *after* awaiting transport I/O, so a SysOp deleting the
    designated account in that window left `fetchone()` returning
    nothing and `_touch_last_login` subscripting it -- a `TypeError`
    that dropped the caller's whole session instead of the refusal the
    login path already knows how to say. Callers holding a row they
    read in the same breath will simply never see it.

    **What "the same account" is matched on** (issue #581). `users.id`
    is a reusable rowid, so the id alone is not an identity. `created_at`
    was the tiebreaker and is not sufficient on its own: `utc_now_iso()`
    resolves to whatever the platform clock does, and on Windows two
    accounts created in the same tick are stamped with the *same string*
    -- this project's own suite has produced that pair. A guard defeated
    by clock resolution is worth nothing, so `username` is matched too:
    it is `UNIQUE` (and uniquely indexed `COLLATE NOCASE`), nothing in
    this codebase renames an account, and two *live* rows therefore
    cannot share one.

    What remains is a stranger that took the freed id, the same creation
    tick *and* the same name -- which is to say an account deleted and
    re-registered under its own name inside one tick, mid-login. Guest
    login, the only caller, refuses that independently: `delete_user`
    drops the designation in the same transaction as the delete, so
    there is nothing for the replacement to inherit.
    """
    # One transaction across the identity check, the update and the
    # re-read (Codex review). As three separate statements, a delete
    # landing between them left `_touch_last_login` updating no rows and
    # then subscripting a re-fetch that returned nothing -- a
    # `TypeError` that dropped the caller's session instead of the
    # refusal this path knows how to give -- and a replacement inserted
    # in that window could take the login timestamp before eligibility
    # turned it away. `BEGIN IMMEDIATE` is what actually excludes the
    # other writer, which is `delete_user`, which uses the same.
    db.connection.execute("BEGIN IMMEDIATE")
    try:
        row = db.connection.execute(
            "SELECT * FROM users WHERE id = ? AND created_at = ? AND username = ?",
            (user.id, user.created_at, user.username),
        ).fetchone()
        if row is None:
            # Ended explicitly, not left open (Codex review). Returning
            # from inside the `try` skipped both the rollback handler
            # and the `else` commit, so the `BEGIN IMMEDIATE` above
            # stayed active on the shared connection: every later
            # operation that opens its own transaction would fail with
            # "cannot start a transaction within a transaction", and
            # other connections would stay write-locked until something
            # unrelated happened to end it.
            db.connection.rollback()
            return None
        now = utc_now_iso()
        db.connection.execute(
            "UPDATE users SET last_login_at = ? WHERE id = ?", (now, row["id"])
        )
        updated = db.connection.execute(
            "SELECT * FROM users WHERE id = ?", (row["id"],)
        ).fetchone()
    except BaseException:
        db.connection.rollback()
        raise
    else:
        db.connection.commit()
    return _row_to_user(updated)


def _touch_last_login(db: Database, row: sqlite3.Row) -> User:
    now = utc_now_iso()
    db.connection.execute(
        "UPDATE users SET last_login_at = ? WHERE id = ?", (now, row["id"])
    )
    db.connection.commit()
    # Re-fetch rather than patch the in-memory row, so the returned User
    # reflects exactly what's now in the database, not an assumption
    # about which columns `row` already had loaded.
    updated = db.connection.execute(
        "SELECT * FROM users WHERE id = ?", (row["id"],)
    ).fetchone()
    return _row_to_user(updated)


def _row_to_user(row: sqlite3.Row) -> User:
    return User(
        id=row["id"],
        username=row["username"],
        user_level=row["user_level"],
        fingerprint=row["fingerprint"],
        created_at=row["created_at"],
        last_login_at=row["last_login_at"],
        disabled_at=row["disabled_at"],
        pending_approval=bool(row["pending_approval"]),
        can_verify_identity=bool(row["can_verify_identity"]),
        # Absent only while an upgrade test builds its fixture on an older
        # schema; every running node has the column (issue #836).
        staff_permissions=row["staff_permissions"] if "staff_permissions" in row.keys() else 0,
        login_count=row["login_count"] if "login_count" in row.keys() else 0,
        level_set_by_hand=bool(row["level_set_by_hand"]) if "level_set_by_hand" in row.keys() else False,
    )


def _get_user_by_id(db: Database, user_id: int) -> User:
    row = db.connection.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        raise UserManagementError(f"user id {user_id} no longer exists")
    return _row_to_user(row)


def get_user_by_id(db: Database, user_id: int) -> User | None:
    """
    Public, non-raising counterpart to `_get_user_by_id` -- for callers
    that need to look up a live account behind a *denormalized* label
    (e.g. `netbbs.boards.posts.Post.author_label`) and must handle "the
    account no longer exists" as a normal, expected case (the account
    was deleted, but the post's own label survives it -- design doc)
    rather than an error.
    """
    row = db.connection.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _row_to_user(row) if row is not None else None


def count_sysops(db: Database) -> int:
    """
    Number of currently-**usable** SysOp-level accounts: level >=
    `SYSOP_LEVEL`, not disabled, and not still awaiting registration
    approval (GitHub issue #44).

    A pending account can hold a SysOp-level row (e.g. promoted before
    being approved, or created directly against the database) but every
    login path in this module refuses it regardless of level -- so it
    must not count as a SysOp capable of administering the node any
    more than a disabled one does (see `_refuse_if_last_sysop`, and the
    startup guard in `netbbs.__main__.run` which relies on this
    function returning 0 only when no *usable* SysOp exists).
    """
    row = db.connection.execute(
        "SELECT COUNT(*) AS n FROM users "
        "WHERE user_level >= ? AND disabled_at IS NULL AND pending_approval = 0",
        (SYSOP_LEVEL,),
    ).fetchone()
    return row["n"]


def _refuse_if_last_sysop(db: Database, target: User, *, removes_active_sysop: bool) -> None:
    if not removes_active_sysop:
        return
    if target.user_level < SYSOP_LEVEL or target.disabled_at is not None or target.pending_approval:
        return  # target isn't currently a usable SysOp; nothing to protect
    if count_sysops(db) <= 1:
        raise UserManagementError(
            f"cannot proceed: {target.username!r} is the only active SysOp-level "
            "account on this node; this action would leave it with no SysOp"
        )


def is_usable_sysop(user: User) -> bool:
    """Level 255, not disabled, not pending (design doc §4.3) -- the same
    test `count_sysops` counts by."""
    return user.user_level >= SYSOP_LEVEL and user.disabled_at is None and not user.pending_approval


def _require_sysop(db: Database, actor: User) -> None:
    """Refuse unless `actor`, read fresh, is a usable SysOp. For what staff
    can never do (design doc §5.6): grant permissions, delete accounts,
    raise anyone to 255."""
    fresh = get_user_by_id(db, actor.id)
    if fresh is None or not is_usable_sysop(fresh):
        raise UserManagementError("only a SysOp can do that")


def _require_account_authority(db: Database, actor: User, target: User, permission: StaffPermission) -> None:
    """
    Refuse an account action unless `actor` may take it on `target`
    (design doc §5.6, issue #836).

    A usable SysOp may. Otherwise `actor` must hold `permission`, and
    `target` must be below 255 and hold no staff permission: that is what
    keeps a helper from demoting, disabling or locking out the SysOp,
    another staff member, or -- since they hold a staff permission
    themselves -- widening their own account.

    `actor` is read fresh, inside the caller's transaction, so a
    permission revoked a moment ago stops the next action even from a
    screen opened before. `target` must already be the caller's fresh
    row. Every other account is refused: which screen reached these
    functions used to be the only check, and a plain account reaching
    one is a bug to stop here, not an action to audit.
    """
    fresh = get_user_by_id(db, actor.id)
    if fresh is not None and is_usable_sysop(fresh):
        return
    if fresh is None or fresh.disabled_at is not None or fresh.pending_approval or not fresh.has_staff(permission):
        raise UserManagementError("only a SysOp can do that")
    if target.user_level >= SYSOP_LEVEL or target.staff_permissions:
        raise UserManagementError(
            f"{target.username!r} is a SysOp or holds staff permissions -- only a SysOp can change that account"
        )


def require_account_authority(db: Database, actor: User, target: User, permission: StaffPermission) -> None:
    """`_require_account_authority` for account changes kept outside this
    module (issue #1110: a caller's display name and birthdate, in
    `netbbs.attestation`). Same rule, same refusal; `target` must be the
    caller's fresh row, read inside its own transaction."""
    _require_account_authority(db, actor, target, permission)


def _check_level_change(db: Database, current: User, new_level: int, changed_by: User) -> None:
    """Every refusal `set_user_level` makes, against the account as read
    now. Raises `UserManagementError`."""
    if not is_valid_level(new_level):
        raise UserManagementError(LEVEL_RANGE_MESSAGE)
    _require_account_authority(db, changed_by, current, StaffPermission.MANAGE_ACCOUNTS)
    if new_level >= SYSOP_LEVEL:
        # Design doc §5.6: 255 is given only by a SysOp.
        _require_sysop(db, changed_by)
    if new_level >= SYSOP_LEVEL and current.pending_approval:
        # GitHub issue #44: a pending account promoted straight to
        # SysOp level would satisfy the "last SysOp" check below
        # (it's a second level-255 row) while remaining unable to
        # log in at all, letting the node get talked into
        # disabling/demoting/deleting its one actually-usable
        # SysOp. Approve first.
        raise UserManagementError(
            f"cannot promote {current.username!r} to SysOp level while its "
            "registration is still pending approval -- approve the account first"
        )
    _refuse_if_last_sysop(db, current, removes_active_sysop=new_level < SYSOP_LEVEL)


def check_user_level_change(db: Database, target: User, new_level: int, *, changed_by: User) -> None:
    """Raise the `UserManagementError` `set_user_level` would, without
    changing anything: so the console can refuse a change before it
    previews what the change would open (design doc §5.7, issue #1006).
    `set_user_level` checks again when it applies the change."""
    current = _get_user_by_id(db, target.id)
    if new_level != current.user_level:
        _check_level_change(db, current, new_level, changed_by)


def set_user_level(db: Database, target: User, new_level: int, *, changed_by: User) -> User:
    """
    Promote or demote `target` to `new_level`, refusing a demotion
    that would leave the node with no active SysOp.

    GitHub issue #49: the no-op short-circuit, the pending-approval
    promotion refusal, the last-SysOp count, the row update, and the
    audit-log insert all run against a freshly re-fetched `current` row,
    inside one `BEGIN IMMEDIATE` transaction — not against the possibly
    stale `target` this function was called with, and not as a plain
    `SELECT` followed by a separately-committed `UPDATE`. `BEGIN
    IMMEDIATE` acquires SQLite's write lock *before* the count is even
    read, so a second independent connection (this node's own process
    plus `python -m netbbs.admin`, or two admin CLI invocations against
    the same database file) attempting the same kind of change blocks
    (up to `busy_timeout`) until this transaction resolves, rather than
    each independently reading "2 usable SysOps" and both legally
    committing a removal.
    """
    # Deferred import: netbbs.moderation.log imports User from this
    # module for record_action's own type hint, so a module-level import
    # here would be circular.
    from netbbs.moderation.log import record_action_without_commit

    if new_level == target.user_level:
        return target

    db.connection.execute("BEGIN IMMEDIATE")
    try:
        current = _get_user_by_id(db, target.id)
        if new_level == current.user_level:
            db.connection.rollback()
            return current
        _check_level_change(db, current, new_level, changed_by)
        # A level a person sets takes the account out of the promotion
        # rules (issue #992): a demotion must not be undone at the next login.
        db.connection.execute(
            "UPDATE users SET user_level = ?, level_set_by_hand = 1 WHERE id = ?", (new_level, current.id)
        )
        record_action_without_commit(
            db, actor=changed_by,
            action="promote" if new_level > current.user_level else "demote",
            target_user_id=current.id,
            detail=f"user_level {current.user_level} -> {new_level}",
        )
    except BaseException:
        db.connection.rollback()
        raise
    else:
        db.connection.commit()
    return _get_user_by_id(db, target.id)


def promote_automatically(db: Database, target: User, from_level: int, to_level: int, *, reason: str) -> User | None:
    """Raise `target` from `from_level` to `to_level` under a promotion rule
    (design doc §4.3, issue #992), or return `None` when the account no
    longer qualifies as read now: its level moved, a person set it, or it
    is pending, disabled, staff or a SysOp. No account authorizes it: the
    rule is the SysOp's, and the moderation log records it with no actor,
    which the log shows as "(system)". Never reaches 255."""
    from netbbs.moderation.log import record_action_without_commit

    if not 0 <= from_level < to_level < SYSOP_LEVEL:
        raise UserManagementError(f"a promotion rule runs from 0 to {SYSOP_LEVEL - 1}, upward")
    db.connection.execute("BEGIN IMMEDIATE")
    try:
        current = _get_user_by_id(db, target.id)
        if (
            current.user_level != from_level
            or current.level_set_by_hand
            or current.pending_approval
            or current.disabled_at is not None
            or current.staff_permissions
        ):
            db.connection.rollback()
            return None
        db.connection.execute("UPDATE users SET user_level = ? WHERE id = ?", (to_level, current.id))
        record_action_without_commit(
            db, actor=None, action="promote", target_user_id=current.id,
            detail=f"user_level {from_level} -> {to_level} ({reason})",
        )
    except BaseException:
        db.connection.rollback()
        raise
    else:
        db.connection.commit()
    return _get_user_by_id(db, target.id)


def set_automatic_promotion(db: Database, target: User, enabled: bool, *, changed_by: User) -> User:
    """Let the promotion rules reach `target` again, or keep them away
    (issue #992). Setting a level by hand turns them off; this is how a
    SysOp or an account manager turns them back on."""
    from netbbs.moderation.log import record_action

    _require_account_authority(db, changed_by, _get_user_by_id(db, target.id), StaffPermission.MANAGE_ACCOUNTS)
    db.connection.execute("UPDATE users SET level_set_by_hand = ? WHERE id = ?", (int(not enabled), target.id))
    record_action(
        db, actor=changed_by, action="automatic_promotion", target_user_id=target.id,
        detail="promotion rules on" if enabled else "promotion rules off",
    )
    return _get_user_by_id(db, target.id)


def set_user_disabled(db: Database, target: User, disabled: bool, *, changed_by: User) -> User:
    """
    Disable or re-enable login for `target`, refusing a disable that
    would leave the node with no active SysOp.

    See `set_user_level`'s docstring (GitHub issue #49) for why this
    re-fetches `current` and does the count-check/mutation/audit-log
    insert inside one `BEGIN IMMEDIATE` transaction rather than as a
    plain check-then-act sequence.
    """
    from netbbs.moderation.log import record_action_without_commit

    currently_disabled = target.disabled_at is not None
    if disabled == currently_disabled:
        return target

    db.connection.execute("BEGIN IMMEDIATE")
    try:
        current = _get_user_by_id(db, target.id)
        currently_disabled = current.disabled_at is not None
        if disabled == currently_disabled:
            db.connection.rollback()
            return current
        _require_account_authority(db, changed_by, current, StaffPermission.MANAGE_ACCOUNTS)
        _refuse_if_last_sysop(db, current, removes_active_sysop=disabled)
        new_value = utc_now_iso() if disabled else None
        db.connection.execute("UPDATE users SET disabled_at = ? WHERE id = ?", (new_value, current.id))
        record_action_without_commit(
            db, actor=changed_by, action="disable" if disabled else "enable", target_user_id=current.id
        )
    except BaseException:
        db.connection.rollback()
        raise
    else:
        db.connection.commit()
    return _get_user_by_id(db, target.id)


def approve_pending_user(db: Database, target: User, *, approved_by: User) -> User:
    """
    Clear a self-registered account's pending-approval gate (design
    doc), letting it log in -- the SysOp-side counterpart to the
    node's `registration_mode` (`netbbs.config`) being set to
    `APPROVAL_REQUIRED`. A no-op returning `target` unchanged if it isn't actually pending
    (e.g. a double-click on the approve action), mirroring
    `set_user_level`'s own no-op-if-unchanged shape rather than logging
    a meaningless audit row.
    """
    from netbbs.moderation.log import record_action_without_commit

    if not target.pending_approval:
        return target
    db.connection.execute("BEGIN IMMEDIATE")
    try:
        current = _get_user_by_id(db, target.id)
        if not current.pending_approval:
            db.connection.rollback()
            return current
        _require_account_authority(db, approved_by, current, StaffPermission.APPROVE_ACCOUNTS)
        db.connection.execute("UPDATE users SET pending_approval = 0 WHERE id = ?", (current.id,))
        # The signup answer was given for this one decision (issue #835); see
        # `netbbs.auth.signup_answers`.
        db.connection.execute("DELETE FROM signup_answers WHERE user_id = ?", (current.id,))
        record_action_without_commit(
            db, actor=approved_by, action="approve_registration", target_user_id=current.id
        )
    except BaseException:
        db.connection.rollback()
        raise
    else:
        db.connection.commit()
    return _get_user_by_id(db, target.id)


# -- password lifecycle (issue #611) ---------------------------------------


def has_password(db: Database, target: User) -> bool:
    """Whether `target` currently has a password set at all -- a
    key-only account (design doc §4.1) has none. Not a field on `User`
    itself: the hash is never carried around in memory beyond the one
    login or change that needs it."""
    row = db.connection.execute("SELECT password_hash FROM users WHERE id = ?", (target.id,)).fetchone()
    return row is not None and row["password_hash"] is not None


def load_password_hash(db: Database, target: User) -> str | None:
    """`target`'s stored hash, or `None` for a key-only account -- the
    short database half of a current-password check, so the expensive
    half (`verify_password_off_loop`) can run off the database lane."""
    row = db.connection.execute("SELECT password_hash FROM users WHERE id = ?", (target.id,)).fetchone()
    return row["password_hash"] if row is not None else None


def password_matches(db: Database, target: User, password: str) -> bool:
    """
    Verify `password` against `target`'s stored hash without logging
    the account in -- the "prove you know the current one" half of a
    self-service password change (issue #611). Unlike
    `authenticate_password` this never touches `last_login_at` and
    never raises for a disabled or pending account: the caller is
    already inside an authenticated session, and the only question is
    whether the typed password is the account's.

    Verifies against the shared dummy hash when the account has no
    password, so the cost is the same either way (the same timing
    shape `_password_login_row` gives the login prompt) and the answer
    is always False.

    Synchronous, so it hashes on whatever thread calls it. A network-
    facing screen must not run it on the foreground `DatabaseLane`
    (Codex review, PR #613): that lane has one worker, and an Argon2
    verification there stalls every other interactive database
    operation for its duration. Those callers split it --
    `load_password_hash` on the lane, `verify_password_off_loop` on the
    bounded password worker -- which is what `netbbs.net.password_screen`
    does. This convenience is for the local CLI and tests.
    """
    stored_hash = load_password_hash(db, target)
    matches = verify_password(password, stored_hash if stored_hash is not None else _DUMMY_PASSWORD_HASH)
    return matches and stored_hash is not None


async def verify_password_off_loop(password: str, stored_hash: str | None) -> bool:
    """`verify_password` on the bounded password worker (the same
    `_run_password_work` login uses, so the concurrency cap covers this
    path too). `None` verifies against the dummy hash and is always
    False -- the key-only account pays the same cost as a wrong guess."""
    matches = await _run_password_work(
        verify_password, password, stored_hash if stored_hash is not None else _DUMMY_PASSWORD_HASH
    )
    return matches and stored_hash is not None


async def hash_password_off_loop(password: str) -> str:
    """`hash_password` on the bounded password worker -- for a screen
    that then persists the result through `set_password_hash` on the
    database lane, keeping only the short transaction there."""
    return await _run_password_work(hash_password, password)


def set_password(db: Database, target: User, password: str | None, *, changed_by: User) -> User:
    """
    Replace `target`'s password (issue #611), or clear it with `None`
    to make the account key-only. Hashes synchronously, then delegates
    to `set_password_hash`; the local CLI and tests use this, a network-
    facing screen hashes off-loop first (see `password_matches`'s
    docstring) and calls `set_password_hash` itself.

    A blank password is refused rather than stored -- `None` is the one
    spelling of "no password", and it means key-only, not "empty string
    logs in".
    """
    if password == "":
        raise AuthError("a password cannot be blank -- clear it explicitly to make the account key-only")
    return set_password_hash(
        db, target, hash_password(password) if password is not None else None, changed_by=changed_by
    )


def set_password_hash(db: Database, target: User, password_hash: str | None, *, changed_by: User) -> User:
    """
    Persist an already-computed hash as `target`'s password, or `None`
    to clear it.

    The account itself may call it after proving its current password
    (`netbbs.net.password_screen`); that proof is the caller's job. Anyone
    else -- a SysOp from the user detail screen or the local admin CLI, a
    staff member with manage accounts -- is checked here by
    `_require_account_authority` (issue #836). Beyond who asks, clearing
    is refused while the account has no SSH/public key, the same "never
    leave an account with no way back in" rule `remove_ssh_key` applies
    from the other direction. Both checks run inside `BEGIN IMMEDIATE`,
    against the current row, for the same reason that function's
    docstring gives: two concurrent removals each reading "the other
    credential still exists" is how a CHECK constraint gets defeated
    without ever firing.

    Re-fetches by `target.id`, as every setter in this module does. A
    deleted-and-recreated account can in principle inherit a SQLite
    rowid; that is the identity-reuse question issue #594 owns for all
    of them at once, not something this one setter guards on its own
    (Codex review, PR #613).

    The audit row says that the password changed and by whom; it
    carries no detail, because there is nothing about a password worth
    writing down.
    """
    from netbbs.moderation.log import record_action_without_commit

    new_hash = password_hash

    db.connection.execute("BEGIN IMMEDIATE")
    try:
        current = _get_user_by_id(db, target.id)
        if changed_by.id != current.id:
            # The account itself has already proven its current password
            # (`netbbs.net.password_screen`); anyone else is resetting it.
            _require_account_authority(db, changed_by, current, StaffPermission.MANAGE_ACCOUNTS)
        if new_hash is None:
            key_count = db.connection.execute(
                "SELECT COUNT(*) FROM user_ssh_keys WHERE user_id = ?", (current.id,)
            ).fetchone()[0]
            if key_count == 0 and current.fingerprint is None:
                raise AuthError(
                    f"cannot clear {current.username!r}'s password -- this account has no SSH/public "
                    "key and would be locked out of the node entirely. Add a key first."
                )
        db.connection.execute("UPDATE users SET password_hash = ? WHERE id = ?", (new_hash, current.id))
        record_action_without_commit(
            db, actor=changed_by,
            action="set_password" if new_hash is not None else "clear_password",
            target_user_id=current.id,
        )
    except BaseException:
        db.connection.rollback()
        raise
    else:
        db.connection.commit()
    return _get_user_by_id(db, target.id)


@dataclass(frozen=True)
class SshKey:
    id: int
    label: str
    fingerprint: str
    created_at: str


def list_ssh_keys(db: Database, target: User) -> list[SshKey]:
    """Every SSH/public key registered to `target`'s account, oldest
    first -- the actual list `add_ssh_key`/`remove_ssh_key` manage.
    `User.fingerprint` only ever names the primary one; this is the
    source of truth for how many keys an account actually has."""
    rows = db.connection.execute(
        "SELECT id, label, fingerprint, created_at FROM user_ssh_keys WHERE user_id = ? ORDER BY created_at",
        (target.id,),
    ).fetchall()
    return [
        SshKey(id=row["id"], label=row["label"], fingerprint=row["fingerprint"], created_at=row["created_at"])
        for row in rows
    ]


# Code review follow-up (PR #223): with no cap, an authenticated caller
# could grow their own account's key set without bound -- a remotely-
# influenced resource this project's own convention requires an explicit
# limit on (design doc -- "Bound remotely influenced resources"). Every
# registered key also costs a real signature-verification attempt on
# each `authenticate_keypair` call, so an unbounded set makes login
# itself arbitrarily expensive, not just storage. Ten is generous for
# the actual use case (a handful of real devices) while keeping both
# costs bounded.
_MAX_SSH_KEYS_PER_ACCOUNT = 10


def add_ssh_key(
    db: Database, target: User, verify_key: nacl.signing.VerifyKey, *, label: str, changed_by: User
) -> User:
    """
    Register an additional SSH/public key on `target`'s account,
    alongside any it already has, up to `_MAX_SSH_KEYS_PER_ACCOUNT`.

    Dogfood report: a second device (a phone, generated fresh because
    Android's own security model won't let an existing private key be
    copied over) had no way to gain SSH login without the old
    `set_verify_key`'s "attach or *replace*" semantics silently revoking
    whichever key was already on file -- one computer's device kicking
    another's out the moment a phone key was added. `users` now stores
    the full set in `user_ssh_keys` (`netbbs.storage.migrations`'
    "Multiple SSH/public keys per account" entry); this only ever adds,
    never replaces. The very first key an account gets is also mirrored
    onto `users.public_key`/`fingerprint` (that migration's own
    "primary key" concept) -- every key added after that goes only into
    `user_ssh_keys`, leaving the mirror, and everything that still reads
    it (`User.fingerprint`, chat message authorship, the SysOp user-list
    display), unaffected.

    Code review follow-up (PR #223): both the per-account key count and
    whether a primary already exists are now read fresh *inside* the
    `BEGIN IMMEDIATE` transaction, not from the caller-held `target`
    snapshot or a pre-transaction read -- a `target` loaded before a
    concurrent session removed the account's primary key would otherwise
    still show a non-null `target.fingerprint`, skip promoting this new
    key into the mirror, and leave `users.fingerprint` incorrectly NULL
    even though a real key now exists (login still works either way,
    since `authorize_public_key` checks the full set, but every reader
    of `User.fingerprint` -- authorship, identity display -- would
    silently treat the account as keyless).
    """
    from netbbs.moderation.log import record_action_without_commit

    public_key_b64 = base64.b64encode(bytes(verify_key)).decode("ascii")
    fingerprint = fingerprint_from_verify_key(verify_key)
    label = label.strip() or "unlabeled"
    created_at = utc_now_iso()

    db.connection.execute("BEGIN IMMEDIATE")
    try:
        key_count = db.connection.execute(
            "SELECT COUNT(*) FROM user_ssh_keys WHERE user_id = ?", (target.id,)
        ).fetchone()[0]
        if key_count >= _MAX_SSH_KEYS_PER_ACCOUNT:
            raise AuthError(
                f"{target.username!r} already has the maximum of {_MAX_SSH_KEYS_PER_ACCOUNT} "
                "SSH keys -- remove one before adding another"
            )
        db.connection.execute(
            "INSERT INTO user_ssh_keys (user_id, label, public_key, fingerprint, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (target.id, label, public_key_b64, fingerprint, created_at),
        )
        current_fingerprint = db.connection.execute(
            "SELECT fingerprint FROM users WHERE id = ?", (target.id,)
        ).fetchone()["fingerprint"]
        if current_fingerprint is None:
            db.connection.execute(
                "UPDATE users SET public_key = ?, fingerprint = ? WHERE id = ?",
                (public_key_b64, fingerprint, target.id),
            )
        record_action_without_commit(
            db, actor=changed_by, action="add_ssh_key", target_user_id=target.id,
            detail=f"label={label!r} fingerprint={fingerprint}",
        )
    except sqlite3.IntegrityError as exc:
        db.connection.rollback()
        raise AuthError(
            f"could not add a key for {target.username!r} — that key is already registered"
        ) from exc
    except BaseException:
        db.connection.rollback()
        raise
    else:
        db.connection.commit()
    return _get_user_by_id(db, target.id)


def remove_ssh_key(db: Database, target: User, fingerprint: str, *, changed_by: User) -> User:
    """
    Remove one of `target`'s SSH/public keys by `fingerprint`, refusing
    to remove the account's *last* remaining credential (key or
    password) the same way `clear_verify_key` used to for the single-key
    model -- see that function's own former docstring for why: the
    `users` table's CHECK constraint
    (`password_hash IS NOT NULL OR public_key IS NOT NULL`) exists
    precisely so an account is never left with no way back in, and
    `netbbs.admin.__main__`'s own bootstrap flow calls out this exact
    "pubkey-only SysOp with no local recovery path" risk.

    If the removed key was the one mirrored onto `users.public_key`/
    `fingerprint` ("primary" -- see the `user_ssh_keys` migration
    comment), another remaining key (if any) is promoted into that
    mirror; primary-ness beyond "the account has *a* key" carries no
    real meaning here, since every key is equally valid for login
    (`authorize_public_key` checks the full set).

    Code review follow-up (PR #213), still honored here: the row
    changes, the blocklist re-key (`migrate_blocklist_key_to_local_user`
    -- kept for pre-existing fingerprint-keyed blocklist rows from
    before `netbbs.moderation.blocklist.block_user` always keyed local
    accounts by `local_user_id`), and the audit-log insert all run
    inside one `BEGIN IMMEDIATE` transaction, so an audit-insert failure
    can't leave the key removed with no audit trail.

    Code review follow-up (PR #223): the "does a key remain, and if not,
    is there a password" check now happens *inside* that same
    transaction too, not before it. A key-only account with exactly two
    keys, removed by two concurrent callers (the running node and a
    local admin session, e.g. -- two separate database connections),
    could otherwise both read "one other key still exists" before either
    acquired the write lock, both proceed, and leave the account with
    zero keys and no password: a real, permanent lockout the `users`
    table's own CHECK constraint would not have caught (each removal
    individually looked valid against what its own read saw). `BEGIN
    IMMEDIATE` itself provides the serialization -- the second caller's
    transaction blocks until the first commits, then re-reads genuinely
    current state.
    """
    from netbbs.moderation.blocklist import migrate_blocklist_key_to_local_user
    from netbbs.moderation.log import record_action_without_commit

    db.connection.execute("BEGIN IMMEDIATE")
    try:
        removed = db.connection.execute(
            "SELECT id FROM user_ssh_keys WHERE user_id = ? AND fingerprint = ?", (target.id, fingerprint)
        ).fetchone()
        if removed is None:
            raise AuthError(f"{target.username!r} has no SSH key with fingerprint {fingerprint!r}")

        remaining = db.connection.execute(
            "SELECT public_key, fingerprint FROM user_ssh_keys "
            "WHERE user_id = ? AND fingerprint != ? ORDER BY created_at LIMIT 1",
            (target.id, fingerprint),
        ).fetchone()

        if remaining is None:
            password_row = db.connection.execute(
                "SELECT password_hash FROM users WHERE id = ?", (target.id,)
            ).fetchone()
            if password_row is None or password_row["password_hash"] is None:
                raise AuthError(
                    f"cannot remove {target.username!r}'s last SSH key -- this account has no "
                    "password set and would be locked out of the node entirely. Set a password first."
                )

        db.connection.execute("DELETE FROM user_ssh_keys WHERE id = ?", (removed["id"],))
        if remaining is not None:
            db.connection.execute(
                "UPDATE users SET public_key = ?, fingerprint = ? WHERE id = ?",
                (remaining["public_key"], remaining["fingerprint"], target.id),
            )
        else:
            db.connection.execute(
                "UPDATE users SET public_key = NULL, fingerprint = NULL WHERE id = ?", (target.id,)
            )
        migrate_blocklist_key_to_local_user(db, old_fingerprint=fingerprint, local_user_id=target.id)
        record_action_without_commit(
            db, actor=changed_by, action="remove_ssh_key", target_user_id=target.id,
            detail=f"fingerprint={fingerprint}",
        )
    except BaseException:
        db.connection.rollback()
        raise
    else:
        db.connection.commit()
    return _get_user_by_id(db, target.id)


def _refuse_guest_grant(db: Database, target: User, what: str) -> None:
    """Issue #1075: the guest account is every anonymous caller, so `what`
    granted to it would be granted to each of them. Removing is always
    allowed."""
    from netbbs.guest import guest_grant_refusal, is_guest_account  # netbbs.guest imports this module

    if is_guest_account(db, target):
        raise UserManagementError(guest_grant_refusal(target, what))


def set_can_verify_identity(db: Database, target: User, can_verify: bool, *, changed_by: User) -> User:
    """
    Grant or revoke `target`'s identity-verification permission (design
    doc §18) -- a plain per-user boolean, independent
    of `netbbs.moderation.roles`'s four moderator scope tiers, since
    verifying a real-world fact about a person isn't authority over any
    specific board/area/channel. No last-SysOp-style lockout guard is
    needed here (unlike `set_user_disabled`/`delete_user`) -- a SysOp
    always retains the ability to verify regardless of this flag (see
    `netbbs.attestation._require_verifier`), so revoking it from every
    non-SysOp account can never leave a node unable to verify at all.
    """
    from netbbs.moderation.log import record_action

    if target.can_verify_identity == can_verify:
        return target
    # Design doc §5.6: staff cannot grant anything.
    _require_sysop(db, changed_by)
    if can_verify:
        _refuse_guest_grant(db, target, "identity verification")
    db.connection.execute(
        "UPDATE users SET can_verify_identity = ? WHERE id = ?", (int(can_verify), target.id)
    )
    db.connection.commit()
    record_action(
        db, actor=changed_by, action="set_can_verify_identity", target_user_id=target.id,
        detail=f"can_verify_identity={can_verify}",
    )
    return _get_user_by_id(db, target.id)


def set_staff_permissions(
    db: Database, target: User, permissions: StaffPermission | int, *, changed_by: User
) -> User:
    """
    Replace `target`'s staff permissions (design doc §5.6, issue #836) --
    the whole set, so the Co-SysOp preset and a single toggle are the same
    call. Only a usable SysOp may, and only on an account below 255 that is
    not awaiting approval; clearing is always allowed, so a SysOp can tidy
    an account that has since been raised to 255.

    Read and written inside one `BEGIN IMMEDIATE`, like the level and
    disable setters: the staff checks in `_require_account_authority` read
    this column, and a grant racing a staff action must not interleave.
    """
    from netbbs.moderation.log import record_action_without_commit

    new_mask = int(permissions)
    if new_mask & ~int(CO_SYSOP_PRESET):
        raise ValueError(f"unknown staff permission bits in {permissions!r}")
    db.connection.execute("BEGIN IMMEDIATE")
    try:
        current = _get_user_by_id(db, target.id)
        if new_mask == current.staff_permissions:
            db.connection.rollback()
            return current
        _require_sysop(db, changed_by)
        if new_mask and current.user_level >= SYSOP_LEVEL:
            raise UserManagementError(
                f"{current.username!r} is a SysOp already -- staff permissions are for accounts below 255"
            )
        if new_mask and current.pending_approval:
            raise UserManagementError(
                f"{current.username!r} is still awaiting approval -- approve the account first"
            )
        if new_mask:
            _refuse_guest_grant(db, current, "staff permissions")
        db.connection.execute("UPDATE users SET staff_permissions = ? WHERE id = ?", (new_mask, current.id))
        record_action_without_commit(
            db, actor=changed_by, action="set_staff_permissions", target_user_id=current.id,
            detail=(
                f"{describe_staff_permissions(current.staff_permissions)} -> "
                f"{describe_staff_permissions(new_mask)}"
            ),
        )
    except BaseException:
        db.connection.rollback()
        raise
    else:
        db.connection.commit()
    return _get_user_by_id(db, target.id)


def is_username_retired(db: Database, username: str) -> bool:
    """Whether `username` is held for a deleted account, case-insensitively."""
    return db.connection.execute(
        "SELECT 1 FROM retired_usernames WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone() is not None


def list_retired_usernames(db: Database) -> list[RetiredUsername]:
    """Every held username, most recently retired first."""
    if not any(row["name"] == "user_id" for row in db.connection.execute("PRAGMA table_info(retired_usernames)")):
        # A schema from before issue #1306, as migration tests open it.
        return [
            RetiredUsername(row["username"], row["retired_at"])
            for row in db.connection.execute(
                "SELECT username, retired_at FROM retired_usernames ORDER BY retired_at DESC, username"
            ).fetchall()
        ]
    return [
        RetiredUsername(row["username"], row["retired_at"], row["renamed_to"])
        for row in db.connection.execute(
            """SELECT r.username, r.retired_at, u.username AS renamed_to
                 FROM retired_usernames AS r LEFT JOIN users AS u ON u.id = r.user_id
                ORDER BY r.retired_at DESC, r.username"""
        ).fetchall()
    ]


def release_retired_username(db: Database, username: str, *, released_by: User) -> None:
    """Make a held username registrable again. A SysOp's deliberate act.

    Design doc §16, issue #594, Decision 3: a deleted test account, or a
    caller who asked to be removed and came back, is the SysOp's trust
    decision to make. Audited, because what it permits is one account
    inheriting another's Link identity.
    """
    from netbbs.moderation.log import record_action_without_commit

    db.connection.execute("BEGIN IMMEDIATE")
    try:
        row = db.connection.execute(
            "SELECT username FROM retired_usernames WHERE username = ? COLLATE NOCASE", (username,)
        ).fetchone()
        if row is None:
            raise UserManagementError(f"{username!r} is not a retired username, or was already released")
        db.connection.execute(
            "DELETE FROM retired_usernames WHERE username = ? COLLATE NOCASE", (username,)
        )
        record_action_without_commit(
            db, actor=released_by, action="release_retired_username",
            detail=f"released retired username {row['username']!r} for re-registration",
        )
    except BaseException:
        db.connection.rollback()
        raise
    else:
        db.connection.commit()


def deletion_retires_username(db: Database, user: User) -> bool:
    """Whether deleting `user` holds its username afterwards (issue #594).

    One predicate for `delete_user` and for the screen that warns about it,
    so the warning cannot promise something the deletion does not do.

    The node must have ever run Link, because only then can a peer know the
    name. Given that, every account's name is held except one kind: a
    registration still awaiting approval that was never sent Link mail.
    Declining registrations is routine housekeeping on an approval-required
    node, and holding those names would let strangers permanently consume
    names merely by asking for them.

    The exemption rests on `pending_approval` because it is the one state that
    *proves* an account never had a session: it is set only at registration,
    cleared only by approval, every login path refuses it, and
    approval-required registration does not drop the caller into a session.
    `last_login_at IS NULL` proves nothing of the kind. Open registration
    hands a new caller straight into their first session without stamping it,
    so an account that registered, posted on a linked board and never came
    back -- the commonest account a SysOp ever deletes -- has never "logged
    in" by that column (review of #620).

    Link mail is checked because it reaches an account *by name* without the
    account doing anything: `deliver_link_message` resolves the recipient by
    username alone, stores the mail and acknowledges it, so a remote sender
    has been told the name is live. Since issue #818 a pending signup's
    Link mail bounces instead (`recipient_unavailable`), so only mail that
    arrived before that release can make a pending name held.

    Reads only, so it is safe inside `delete_user`'s open transaction.
    Imported here: the Link package imports from this module.
    """
    from netbbs.link.onboarding import link_has_ever_run

    if not link_has_ever_run(db):
        return False
    if not user.pending_approval:
        return True
    return db.connection.execute(
        """SELECT 1 FROM mail_messages
           WHERE recipient_user_id = ? AND link_source_event_id IS NOT NULL LIMIT 1""",
        (user.id,),
    ).fetchone() is not None


def decline_pending_user(db: Database, target: User, *, declined_by: User) -> None:
    """Turn down a signup that is still awaiting approval (issue #835).

    A deletion underneath -- a declined account has nothing worth keeping
    -- but without the permanent-delete ritual, which warns about posts,
    callers history and Link for an account that cannot have any of them.
    Refused if the account was approved in the meantime, so a second
    SysOp's approval is never silently undone by a stale screen.
    """
    delete_user(db, target, deleted_by=declined_by, declining=True)


def acting_person_label(db: Database, user_id: int | None, kept_name: str | None) -> str:
    """Who placed a block, ban, mute, membership or grant, as a screen names
    them: the account's present name, or the name it had when it was
    deleted (issue #1642)."""
    user = get_user_by_id(db, user_id) if user_id is not None else None
    if user is not None:
        return user.username
    return f"{kept_name} (deleted)" if kept_name else "(deleted account)"


def delete_user(db: Database, target: User, *, deleted_by: User, declining: bool = False) -> None:
    """
    Permanently remove `target`'s account, refusing to delete the last
    active SysOp.

    Content authorship (posts/files) survives via each row's already-
    denormalized author/uploader label; `session_history` rows (issue
    #100) similarly survive via their own denormalized `username_label`,
    but whether that label is actually *shown* to an ordinary caller
    keeps whatever `session_history_name_visible` opt-out was in effect
    immediately before deletion (`name_visible_fallback`, issue #111) --
    deleting the account must never silently reveal a name a user had
    already chosen to hide; moderator grants, channel
    membership/invitations and preferences the account held, a block on
    it, and the invitations it sent are cascade-removed; audit-log rows
    are preserved with their actor/target references set to NULL (see
    the migration that adds these ON DELETE behaviors for the full
    table-by-table reasoning) -- all as a single atomic DELETE. The
    blocks, channel bans and mutes, memberships and moderator grants it
    *placed* on others stay in force, and keep its name (issue #1642).

    See `set_user_level`'s docstring (GitHub issue #49) for why this
    re-fetches `current` and does the count-check/log/delete inside one
    `BEGIN IMMEDIATE` transaction rather than as a plain check-then-act
    sequence.
    """
    from netbbs.guest import clear_designation_for_deleted_user
    from netbbs.moderation.log import record_action_without_commit

    db.connection.execute("BEGIN IMMEDIATE")
    try:
        current = _get_user_by_id(db, target.id)
        if declining and not current.pending_approval:
            raise UserManagementError(
                f"{current.username!r} is no longer awaiting approval -- someone approved it meanwhile"
            )
        if declining:
            _require_account_authority(db, deleted_by, current, StaffPermission.APPROVE_ACCOUNTS)
        elif deleted_by.id != current.id:
            # Design doc §5.6: deleting, and so retiring a name, stays with
            # the SysOp. Deleting one's own account is not staff work.
            _require_sysop(db, deleted_by)
        _refuse_if_last_sysop(db, current, removes_active_sysop=True)
        # Issue #531, Codex review. Guest login keys its designation on
        # `(id, created_at)`, and neither is unique on its own -- rowids
        # are reused, and two fast creations can share a timestamp (see
        # `list_users`' own note on sorting by id rather than
        # `created_at`). Dropped here, in the same transaction as the
        # delete, so a recreated account cannot inherit passwordless
        # access however the numbers fall. Imported inside the function:
        # `netbbs.guest` imports from this module.
        clear_designation_for_deleted_user(db, current.id)
        # Logged *before* deleting, not after: on a self-delete
        # (deleted_by == target), record_action's own actor_user_id FK
        # would otherwise reference a row that's already gone. Logging
        # first also means target_user_id naturally goes NULL via the
        # same ON DELETE SET NULL once the row disappears, with detail
        # keeping the username on record either way.
        if declining:
            record_action_without_commit(
                db, actor=deleted_by, action="decline_registration", target_user_id=current.id,
                detail=f"declined signup {current.username!r} (id {current.id})",
            )
        else:
            record_action_without_commit(
                db, actor=deleted_by, action="delete_user", target_user_id=current.id,
                detail=f"deleted user {current.username!r} (id {current.id}, was level {current.user_level})",
            )
        # Issue #594. On the Link an account *is* its username: mail is
        # addressed to it, a carried post's author label is built from it, the
        # trust subject is derived from it, an attestation names it. Freed, all
        # of that passes to the next registrant. Held in this transaction, so
        # there is no moment at which the account is gone and the name is not.
        # Keyed on "ever", not on the Link setting right now: an account
        # deleted in a maintenance window with Link off is still known to
        # peers when Link comes back. Asked of `current`, re-read inside this
        # transaction, not of the caller's possibly stale `target`.
        if deletion_retires_username(db, current):
            db.connection.execute(
                "INSERT OR REPLACE INTO retired_usernames (username, retired_at) VALUES (?, ?)",
                (current.username, utc_now_iso()),
            )
        # Issue #818: each letter's other side keeps its copy, and a letter
        # nobody can see any more goes. Imported inside the function:
        # `netbbs.mail` imports from this module.
        from netbbs.mail import release_mail_of_deleted_account_without_commit

        release_mail_of_deleted_account_without_commit(db, current)
        db.connection.execute("DELETE FROM users WHERE id = ?", (current.id,))
    except BaseException:
        db.connection.rollback()
        raise
    else:
        db.connection.commit()
