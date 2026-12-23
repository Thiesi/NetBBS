"""Issue #1628: two processes open a database that still needs upgrading.

The service restarts while someone opens `python -m netbbs.admin`, and both
bring the same file up to date. Each used to read the schema version before it
held the write lock and never again, so the later one repeated migrations the
other had finished: it failed to start, and for some starting versions it left
the file at an older version than its schema, which no build could open.

Two real processes race on real files here. The forced tests then put the
other opener exactly where it hurts, between this one's version read and its
write lock, for every starting version.
"""

from __future__ import annotations

import contextlib
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import netbbs
import netbbs.storage.database as database_module
from netbbs.storage.database import Database
from netbbs.storage.migrations import MIGRATIONS

LATEST = len(MIGRATIONS)

#: Schema versions the real processes start from: a file neither has created,
#: 6.0.0's, 7.14.0's (both could be ruined), and one migration behind.
RACED_VERSIONS = (0, 63, 106, LATEST - 1)

_OPENER = """
import pathlib, sys
from netbbs.storage.database import Database
print("ready", flush=True)
for line in sys.stdin:
    try:
        Database(pathlib.Path(line.rstrip("\\n"))).close()
        print("opened", flush=True)
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}", flush=True)
"""


@pytest.fixture(autouse=True)
def _really_migrate(monkeypatch):
    # Not the shipped list object, so a brand-new file runs the migrations
    # instead of being copied from the suite's template.
    monkeypatch.setattr(database_module, "MIGRATIONS", list(MIGRATIONS))


@pytest.fixture(scope="module")
def old_schemas(tmp_path_factory):
    """One database file per schema version, `v0.db` to the latest, each made
    by the migrations themselves."""
    folder = tmp_path_factory.mktemp("schemas")
    with pytest.MonkeyPatch.context() as patch:
        growing = folder / "growing.db"
        for version in range(LATEST + 1):
            patch.setattr(database_module, "MIGRATIONS", MIGRATIONS[:version])
            Database(growing).close()
            shutil.copyfile(growing, folder / f"v{version}.db")
    yield folder
    shutil.rmtree(folder, ignore_errors=True)


def _state(path: Path):
    """The file's schema version and its whole schema."""
    with contextlib.closing(sqlite3.connect(path)) as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        return version, connection.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall()


def _before_each_lock(monkeypatch, action):
    """Call `action(n)` when the next database opened asks for the write lock
    for the nth time: its version read is done, and the lock not yet taken.
    SQLite reports a statement just before running it.

    Returns the list of calls that ran to their end, for the test to check:
    sqlite3 swallows an exception raised in here."""
    configure = Database._configure_pragmas
    asked = [0]
    ran = []

    def configure_and_watch(self):
        configure(self)
        # A lock that is held is met at once, not after the usual 5 s.
        self.connection.execute("PRAGMA busy_timeout = 1")
        monkeypatch.setattr(Database, "_configure_pragmas", configure)

        def trace(statement):
            if statement.startswith("BEGIN IMMEDIATE"):
                asked[0] += 1
                action(asked[0])
                ran.append(asked[0])

        self.connection.set_trace_callback(trace)

    monkeypatch.setattr(Database, "_configure_pragmas", configure_and_watch)
    return ran


def _open_error(path: Path) -> str | None:
    try:
        Database(path).close()
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def _discard(path: Path) -> None:
    # Windows keeps a file whose failed open has not been collected yet.
    with contextlib.suppress(PermissionError):
        path.unlink()


@contextlib.contextmanager
def _write_lock(path: Path):
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        yield holder


# -- two real processes -------------------------------------------------------


def test_two_processes_upgrading_one_file_both_open_it(old_schemas, tmp_path):
    source = str(Path(netbbs.__file__).resolve().parents[1])
    expected = _state(old_schemas / f"v{LATEST}.db")
    openers = [
        subprocess.Popen(
            [sys.executable, "-c", f"import sys; sys.path.insert(0, {source!r})\n{_OPENER}"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        for _ in range(2)
    ]
    problems = []
    try:
        for opener in openers:
            assert opener.stdout.readline() == "ready\n"
        for attempt in range(3):
            for version in RACED_VERSIONS:
                path = tmp_path / f"from-{version}-{attempt}.db"
                if version:
                    shutil.copyfile(old_schemas / f"v{version}.db", path)
                # Both already wait for a line, so they start together.
                for opener in openers:
                    opener.stdin.write(f"{path}\n")
                    opener.stdin.flush()
                answers = [opener.stdout.readline().strip() for opener in openers]
                if answers != ["opened", "opened"] or _state(path) != expected:
                    problems.append((version, answers, f"left at version {_state(path)[0]}"))
    finally:
        for opener in openers:
            opener.stdin.close()
            opener.wait(timeout=30)
            opener.stdout.close()
    assert not problems, "\n".join(map(str, problems))


# -- a forced overlap ---------------------------------------------------------


def test_the_other_process_finished_the_whole_upgrade_first(old_schemas, tmp_path, monkeypatch):
    """Every starting version. The winner's result is copied in as one
    transaction: running its migrations for real each time would take minutes."""
    expected = _state(old_schemas / f"v{LATEST}.db")
    problems = []
    with contextlib.closing(sqlite3.connect(old_schemas / f"v{LATEST}.db")) as upgraded:
        for version in range(LATEST):
            path = tmp_path / f"v{version}.db"
            shutil.copyfile(old_schemas / f"v{version}.db", path)

            def finish_upgrade(asked):
                if asked == 1:
                    with contextlib.closing(sqlite3.connect(path)) as winner:
                        upgraded.backup(winner)

            ran = _before_each_lock(monkeypatch, finish_upgrade)
            error = _open_error(path)
            assert ran[:1] == [1], "the overlap was never forced"
            if error or _state(path) != expected:
                problems.append((version, error, f"left at version {_state(path)[0]}"))
            _discard(path)
    assert not problems, "\n".join(map(str, problems))


def test_the_other_process_ran_only_the_next_migration_first(old_schemas, tmp_path, monkeypatch):
    """Every starting version again, the winner's migration run for real."""
    problems = []
    for version in range(LATEST):
        path = tmp_path / f"v{version}.db"
        shutil.copyfile(old_schemas / f"v{version}.db", path)
        monkeypatch.setattr(database_module, "MIGRATIONS", MIGRATIONS[:version + 1])
        ran = _before_each_lock(monkeypatch, lambda asked: Database(path).close() if asked == 1 else None)
        error = _open_error(path)
        assert ran[:1] == [1], "the overlap was never forced"
        if error or _state(path) != _state(old_schemas / f"v{version + 1}.db"):
            problems.append((version, error, f"left at version {_state(path)[0]}"))
        _discard(path)
    assert not problems, "\n".join(map(str, problems))


def test_a_newer_build_that_upgraded_first_is_refused_and_keeps_its_version(old_schemas, tmp_path, monkeypatch):
    path = tmp_path / "node.db"
    shutil.copyfile(old_schemas / "v106.db", path)

    def upgrade_with_a_newer_build(asked):
        if asked == 1:
            with contextlib.closing(sqlite3.connect(path)) as newer:
                newer.execute(f"PRAGMA user_version = {LATEST + 1}")

    _before_each_lock(monkeypatch, upgrade_with_a_newer_build)
    with pytest.raises(RuntimeError, match="newer than this NetBBS build supports"):
        Database(path)
    assert _state(path)[0] == LATEST + 1


# -- waiting for the lock -----------------------------------------------------


def test_an_upgrade_outwaits_a_migration_longer_than_the_busy_timeout(old_schemas, tmp_path, monkeypatch, caplog):
    path = tmp_path / "node.db"
    shutil.copyfile(old_schemas / "v106.db", path)
    with _write_lock(path) as other:
        # Twice the busy timeout runs out; before the third try it lets go.
        _before_each_lock(monkeypatch, lambda asked: other.execute("ROLLBACK") if asked == 3 else None)
        Database(path).close()
    assert _state(path) == _state(old_schemas / f"v{LATEST}.db")
    assert [record.message for record in caplog.records if "Waiting for another process" in record.message] == [
        f"Waiting for another process to release the database at {path} before upgrading it"
    ]


def test_the_wait_starts_again_with_every_migration_the_other_finishes(old_schemas, tmp_path, monkeypatch):
    """With no patience at all, only a version that keeps moving keeps this
    one waiting: a long upgrade is not mistaken for a stuck process."""
    monkeypatch.setattr(database_module, "_UPGRADE_WAIT_SECONDS", 0.0)
    path = tmp_path / "node.db"
    start = LATEST - 5
    shutil.copyfile(old_schemas / f"v{start}.db", path)
    with _write_lock(path) as other:
        def finish_one_and_begin_the_next(asked):
            version = start + asked - 1
            if version < LATEST:
                # executescript() ends the open transaction before it starts.
                other.executescript(
                    f"BEGIN IMMEDIATE;\n{MIGRATIONS[version].sql}\nPRAGMA user_version = {version + 1};\nCOMMIT;"
                )
                other.execute("BEGIN IMMEDIATE")

        ran = _before_each_lock(monkeypatch, finish_one_and_begin_the_next)
        Database(path).close()
    assert ran == [1, 2, 3, 4, 5]
    assert _state(path) == _state(old_schemas / f"v{LATEST}.db")


def test_an_upgrade_gives_up_on_a_lock_that_is_never_released(old_schemas, tmp_path, monkeypatch):
    monkeypatch.setattr(database_module, "_UPGRADE_WAIT_SECONDS", 0.05)
    path = tmp_path / "node.db"
    shutil.copyfile(old_schemas / "v106.db", path)
    with _write_lock(path):
        ran = _before_each_lock(monkeypatch, lambda asked: None)
        with pytest.raises(sqlite3.OperationalError, match="another process has kept it locked.*schema version 106"):
            Database(path)
    assert len(ran) > 1
    assert _state(path) == _state(old_schemas / "v106.db")


def test_a_current_database_opens_without_asking_for_the_write_lock(old_schemas, tmp_path, monkeypatch):
    path = tmp_path / "node.db"
    shutil.copyfile(old_schemas / f"v{LATEST}.db", path)
    with _write_lock(path):
        ran = _before_each_lock(monkeypatch, lambda asked: None)
        Database(path).close()
    assert ran == []
