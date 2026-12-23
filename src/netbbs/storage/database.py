"""
Per-node SQLite database wrapper.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path

from netbbs.storage.migrations import MIGRATIONS

_logger = logging.getLogger(__name__)

#: How long an open that has migrations to run waits for another process's
#: write lock while the schema version stands still (issue #1628). Every
#: migration the other process finishes starts the wait again, so this bounds
#: one migration, not the whole upgrade: one that rewrites a large table can
#: hold the lock far longer than the 5 s busy timeout.
_UPGRADE_WAIT_SECONDS = 300.0


class DatabaseIntegrityError(Exception):
    """Raised by `Database.check_integrity` when `PRAGMA integrity_check`
    finds a genuinely corrupted file -- distinct from `Database.
    __init__`'s own plain `RuntimeError` for a too-new schema version,
    which is a build mismatch, not corruption."""


class Database:
    """
    Thin wrapper around a single node's SQLite connection.

    One `Database` instance = one node's local SQLite file, with
    **exactly one `sqlite3.Connection`, shared for the whole node's
    lifetime and used synchronously.** WAL mode's real-world benefit
    (readers and writers on *separate* connections not blocking each
    other) does not apply within a single connection: every
    `self.connection.execute(...)` call here is a direct, synchronous
    DB-API call with no `await` around it, so it runs to completion —
    and blocks the entire asyncio event loop, not just the calling
    coroutine — before any other session's coroutine gets to run.
    Concurrent *sessions* using this node are not concurrent *database
    access*; they're serialized by Python's own cooperative scheduling,
    the same as any other synchronous call made from a coroutine. This
    is fine at today's declared scale (design doc §14: dozens–low
    hundreds of users, small fast queries), but scaling meaningfully
    beyond that would need a bounded connection pool, database actor, or
    off-loop execution for expensive queries — a genuinely separate,
    larger design question this project has deliberately not taken on.

    WAL mode is still worth keeping despite the above: it *does* help
    the one place multiple independent connections against the same
    file realistically exist today — an admin/dev script (e.g.
    `scripts/create_test_board.py`) opened against a database file
    while the node process is also running against it, a second OS
    process rather than a second coroutine in this one. `busy_timeout`
    (below) is what actually keeps that scenario from surfacing as a
    raw "database is locked" error.
    """

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(str(path))
        self.connection.row_factory = sqlite3.Row
        self._configure_pragmas()
        # For a migration that rewrites stored text the way the application
        # now reads it: issue #711 reindexes post bodies as plain text.
        self.connection.create_function("netbbs_plain_post_body", 1, _plain_post_body, deterministic=True)
        # For the migration that freezes carried posts' verified names: the
        # Link trust subject a `user@<home node>` author label names.
        self.connection.create_function(
            "netbbs_link_user_subject_id", 1, _link_user_subject_id, deterministic=True
        )
        self._apply_migrations()

    def _configure_pragmas(self) -> None:
        # See this class's docstring for what WAL does and doesn't buy
        # with a single shared connection -- kept for the separate-
        # process case (an admin script run against a live node's
        # database file), not for concurrency between sessions within
        # this one process/connection.
        self._enable_wal()
        # SQLite ignores declared foreign keys by default unless this is
        # set on every connection that needs them enforced.
        self.connection.execute("PRAGMA foreign_keys = ON")
        # NORMAL is the standard, well-understood trade-off for WAL mode:
        # WAL's own crash-safety guarantees make FULL's extra fsyncs
        # unnecessary overhead here.
        self.connection.execute("PRAGMA synchronous = NORMAL")
        # Retry for up to 5s before raising "database is locked", rather
        # than SQLite's default of failing immediately -- the concrete
        # fix for the separate-process contention case described above.
        # 5000ms is a conservative, commonly-used default; not
        # separately benchmarked against this project's actual access
        # patterns, since the scenario it protects is occasional
        # (an admin script, not routine node operation), not a hot path.
        self.connection.execute("PRAGMA busy_timeout = 5000")

    def _enable_wal(self) -> None:
        """Switch the file to WAL, which it then stays in.

        Two processes creating one database can both try the switch. SQLite
        refuses the second at once, without its busy handler, because waiting
        inside the statement could deadlock (issue #1628). Asking again does
        not, and finds the file switched."""
        deadline = time.monotonic() + 5.0
        while True:
            try:
                self.connection.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as exc:
                if not _is_busy(exc) or time.monotonic() >= deadline:
                    raise
            time.sleep(0.01)

    def _supported_schema_version(self) -> int:
        """The file's schema version; `RuntimeError` if this build is too old for it."""
        version = self.connection.execute("PRAGMA user_version").fetchone()[0]
        if version > len(MIGRATIONS):
            raise RuntimeError(
                f"database schema version {version} is newer than this "
                f"NetBBS build supports ({len(MIGRATIONS)})"
            )
        return version

    def _apply_migrations(self) -> None:
        """Bring the schema up to this build, one transaction per migration.

        Another process may be doing the same (the service restarts while
        someone opens `netbbs.admin`), so a version read before the write lock
        is held is only a guess (issue #1628). Each migration checks it again
        under the lock and does nothing if it has moved; this then carries on
        from the version found, and waits while the other holds the lock."""
        version = self._supported_schema_version()
        if version == len(MIGRATIONS):
            return

        self.connection.create_function("netbbs_require_schema_version", 2, _require_schema_version)
        waiting_since = time.monotonic()
        announced = False
        while version < len(MIGRATIONS):
            try:
                self._apply_migration(version)
                found = version + 1
            except sqlite3.Error as exc:
                # The version tells what went wrong. It moved: another process
                # ran this migration. It did not, and the lock was taken: one
                # may be running it now. Anything else is a real failure.
                found = self._supported_schema_version()
                if found == version:
                    if not _is_busy(exc):
                        raise
                    waited = time.monotonic() - waiting_since
                    if waited >= _UPGRADE_WAIT_SECONDS:
                        raise sqlite3.OperationalError(
                            f"database is locked: another process has kept it locked for {waited:.0f} "
                            f"seconds, so it could not be upgraded from schema version {version} "
                            f"to {len(MIGRATIONS)}"
                        ) from exc
                    if not announced:
                        _logger.warning(
                            "Waiting for another process to release the database at %s before upgrading it",
                            self.path,
                        )
                        announced = True
                    continue
            version = found
            waiting_since = time.monotonic()

    def _apply_migration(self, version: int) -> None:
        """Run the migration that takes the schema from `version` to the next,
        or raise `sqlite3.Error` with nothing changed."""
        # executescript() commits any transaction which was already open,
        # so the transaction must be part of the script itself, and so must
        # the version check. Updating user_version before COMMIT keeps both
        # schema changes and the recorded version in the same atomic unit.
        script = (
            "BEGIN IMMEDIATE;\n"
            f"SELECT netbbs_require_schema_version(user_version, {version}) FROM pragma_user_version;\n"
            f"{MIGRATIONS[version].sql}\n"
            f"PRAGMA user_version = {version + 1};\n"
            "COMMIT;"
        )
        try:
            self.connection.executescript(script)
        except sqlite3.Error:
            # A failing statement leaves the explicit transaction open.
            # Roll it back so no earlier statement in this migration is
            # retained and the connection remains usable by callers/tests.
            if self.connection.in_transaction:
                self.connection.rollback()
            raise

    def check_integrity(self) -> None:
        """
        Runs SQLite's own `PRAGMA integrity_check` against this
        connection (design doc §13.11, issue #60) -- deliberately not
        called from `__init__`, and not something most callers should
        ever need to call at all: a full-database scan on *every*
        `Database()` construction would tax every admin script and this
        project's entire test suite (thousands of constructions) for a
        check only the one long-lived node process actually needs, once,
        at its own startup (`netbbs.__main__.run`'s one real call site).

        Raises `DatabaseIntegrityError`, naming every problem found (a
        healthy database returns exactly one row, the literal string
        `"ok"` -- anything else, including more than one row, describes
        a real problem), rather than letting corruption surface later as
        a confusing raw `sqlite3` error the first time some unlucky
        query happens to touch the damaged page.
        """
        rows = self.connection.execute("PRAGMA integrity_check").fetchall()
        problems = [row[0] for row in rows if row[0] != "ok"]
        if problems:
            raise DatabaseIntegrityError(
                f"database at {self.path} failed integrity check: " + "; ".join(problems)
            )

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


def _is_busy(exc: sqlite3.Error) -> bool:
    """Whether SQLite gave up because another connection holds a lock. The low
    byte is the primary code; the rest says which kind of busy it was."""
    return (getattr(exc, "sqlite_errorcode", None) or 0) & 0xFF == sqlite3.SQLITE_BUSY


def _require_schema_version(found: int, expected: int) -> None:
    """The SQL function a migration's script calls first, under the write
    lock: raising is what stops the rest of the script from running."""
    if found != expected:
        raise RuntimeError(f"schema version is {found}, not {expected}")


def _plain_post_body(body: str | None) -> str | None:
    """`netbbs.rendering.post_body.plain_post_body`, as the SQL function
    `netbbs_plain_post_body` migrations may call. Imported late: storage
    sits below rendering and needs it only here."""
    if body is None:
        return None
    from netbbs.rendering.post_body import plain_post_body

    return plain_post_body(body)


def _link_user_subject_id(author_label: str | None) -> str | None:
    """`TrustSubject.user(home, user).subject_id` for a carried author label
    `user@<home node fingerprint>`, as the SQL function
    `netbbs_link_user_subject_id` migrations may call; `None` for a label
    with no `@` or an empty half. Imported late, as `_plain_post_body` is."""
    if author_label is None:
        return None
    local_user_id, separator, home = author_label.rpartition("@")
    if not separator or not local_user_id or not home:
        return None
    from netbbs.link.trust import TrustSubject

    return TrustSubject.user(home, local_user_id).subject_id
