"""
Node backup and restore (design doc §13.4/§13.10, issue #60's first
operational slice, hardened by issue #75).

A node's recoverable state includes `db_path`-relative artifacts, not
just the database: content blobs (`netbbs.files.storage`), node
identity (`netbbs.link.node_identity`), the SSH host key
(`netbbs.net.ssh`), the managed-DNS registration credential
(`netbbs.managed_dns.credential`, design doc §16 Decision 7, issue
#201), the welcome banner (`netbbs.net.welcome_banner`), the main-menu
masthead (`netbbs.net.main_menu_banner`, issue #161), the logoff banner
(`netbbs.net.logoff_banner`, issue #177), the two new-account banners
(`netbbs.net.new_account_banner_before`/`_after`, issue #177), the
three submenu mastheads (`netbbs.net.board_list_banner`/`file_area_
banner`/`chat_channel_picker_banner`, issue #176), and the door
outbound receipts (`netbbs.doors.outbound`, issue #556) and bot API state
(`netbbs.bots.state`, issue #1210) all live at
derived paths alongside the database, each with no independent config
field of its own. A backup covering only the database silently loses
the SSH host key (every client gets a MITM warning after restore) and,
far more seriously, the Link node identity -- root-key custody is
explicitly "part of ordinary node backup and restore" (design doc
§4.5), not a separate ceremony. This module treats these as one
atomic backup operation, never a DB-only one.

Door receipts have a generation of their own to respect.
A receipt records what became of one door's post request, and
a `"posted"` one names a `post_id` in the database beside it -- so it
is captured *before* the database snapshot, the same direction the
Voidrunner component is captured for the same reason. That ordering
can leave a post in the snapshot whose receipt is missing, which the
door contract already covers ("a missing receipt is not proof of
publication"); the reverse -- a receipt naming a post the restored
database never had -- is the one a door could act on, and this ordering
rules out for every post the node still had. A post the node itself
deleted is the exception, and not one this ordering could repair:
`delete_board` removes its board's posts outright and leaves the
receipts, so the live node is already holding a receipt for a post its
own database no longer has. The archive reproduces that pair rather
than inventing or tidying it -- a backup restores the node it was taken
from. Restore replaces the live receipts wholesale with the archive's
own, including replacing them with nothing when the archive predates
this component: receipts from a newer generation beside an older
database claim post IDs that database never had.

Lunar Lander's pilot records (issue #1542) are one SQLite file in the node's
own `<db>.doors/lunar_lander/`. When it exists, a checksummed snapshot taken
with SQLite's backup API is captured before the database, for the same reason
as the game components below, and restore puts it back beside the restored
database with no destination to name. An archive without the component
restores the absence: newer records beside an older database would credit
landings to user IDs that database never issued, so the live directory moves
into the rollback generation instead.

When its save directory exists, Voidrunner adds a checksummed component
containing careers, recovery copies, and scores. Capture it while game
sessions are closed, before the node database snapshot, so its user IDs
cannot be newer than that snapshot. Restore requires an explicit game
destination and stages that component on the destination filesystem.

Deliberately path-based, not `Database`-based: a backup must be safely
takeable against a live, running node, and opening a second `Database`
handle (migration-check side effects, a second long-lived WAL-mode
connection) is unnecessary work this module has no need for -- it only
ever needs `sqlite3.Connection.backup()` (via
`netbbs.selfupdate.snapshot_database`, reused rather than reinvented)
and plain filesystem copies. `_validate_backup_source`'s DB check is
the one deliberate exception -- opening a real `Database` there is the
point, see that function's own docstring.

Ordering is load-bearing, not just convention: the database snapshot is
always taken *before* the content blobs are copied. `netbbs.files.
entries` only ever creates a `files` row after its bytes are already
durably written to storage -- so every blob a given DB snapshot's rows
reference was already on disk before that snapshot was even taken.
Copying blobs afterward is guaranteed to include all of them, plus
possibly a few newer, still-unreferenced ones from uploads that landed
in between (harmless -- an orphaned blob `netbbs.files.gc` could still
reclaim, never a dangling reference). The two exceptions, a file deleted
on the node while the backup runs and one already missing or damaged on
the disk, are told apart and recorded (`_check_stored_files`, issue
#1620). Reversing the order would risk
the opposite, genuinely broken case: a DB snapshot referencing a blob
the copy hadn't reached yet.

The live SysOp Backup screen and the standalone `python -m netbbs.backup
create` CLI both call `create_backup`.  The screen chooses a fresh,
timestamped destination under `<db-stem>_backups/` beside the database;
the CLI remains the path-selectable, cron-schedulable entry point.  Restore
stays CLI-only because it must replace node state while the node is stopped.
There is still no built-in scheduler: recurring backups remain an external
operator/cron responsibility.

**Restore (design doc §13.10, issue #75) validates everything before
touching a live path, stages a full copy, then switches via atomic
renames** -- never restores by copying directly onto a live path.
Interrupting a restore leaves either the previous generation (rolled
back automatically, best-effort) or a state file at `db_path.parent /
".netbbs-restore-state.json"` naming exactly what's where, never a
silent mixture. See `restore_backup`'s own docstring for the full
sequence.

**Explicitly deferred, not part of this slice**: encrypting backup
contents at rest (identity material is already unencrypted-by-default
on a live node -- see §4.5 -- and this tool preserves whatever it finds
rather than changing that policy); off-site/remote transport of a
completed backup directory; retention/rotation of old backups (this
now includes the rollback generation a successful restore leaves
behind -- an explicit operator/cron cleanup step, same boundary); and
any form of automatic scheduling.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from netbbs import __version__
from netbbs.config import get_config
from netbbs.digits import is_ascii_number
from netbbs.link.node_identity import NodeIdentity, NodeIdentityError
from netbbs.managed_dns.credential import (
    credential_path_for as _managed_dns_credential_path_for,
    previous_credential_path_for as _managed_dns_previous_credential_path_for,
    save_credential as _save_managed_dns_credential,
    transition_credential_path_for as _managed_dns_transition_credential_path_for,
)
from netbbs.operational_history import record_operational_run
from netbbs.rendering.reflow import print_wrapped, terminal_wrapped
from netbbs.rendering.sanitize import sanitize_text
from netbbs.selfupdate import snapshot_database
from netbbs.storage.database import Database
from netbbs.storage.migrations import MIGRATIONS
from netbbs.timeutil import utc_now_iso

_MANIFEST_FILENAME = "manifest.json"
_LEGACY_DB_FILENAME = "netbbs.db"
_FILES_DIRNAME = "files"
_IDENTITY_DIRNAME = "identity"
_VOIDRUNNER_DIRNAME = "voidrunner"
_VOIDRUNNER_REGATTA_DIRNAME = "regatta"
_WAR_DIALER_DIRNAME = "war-dialer"
_LUNAR_LANDER_DIRNAME = "lunar-lander"
_DOOR_INSTALLS_DIRNAME = "door-installs"
_DOOR_OUTBOUND_DIRNAME = "door-outbound"
_BOT_STATE_DIRNAME = "bot-state"
_BOT_STATE_MAX_INSTANCES = 64
_BOT_STATE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,23}")
_WAR_DIALER_MAX_WORLDS = 64
_WAR_DIALER_MAX_BYTES = 512 * 1024 * 1024
#: Pilot records are one row per pilot and one per landing kept, so this is
#: an upper bound on a file that should stay a few hundred kilobytes.
_LUNAR_LANDER_MAX_BYTES = 256 * 1024 * 1024
_LUNAR_LANDER_APPLICATION_ID = 0x4C4C0001
#: Every records schema this build knows, and exactly the tables each has.
#: Schema 2 (Lunar Lander v0.5.0, issue #1561) adds achievements and
#: programs; schema 3 (issue #1577) adds ghosts and tours. Lunar Lander
#: upgrades an older file in place on its first open, only adding tables,
#: so a restored older backup is fine under a newer game.
_LUNAR_LANDER_TABLES = {
    1: frozenset({"pilots", "scores"}),
    2: frozenset({"pilots", "scores", "counters", "achievements", "programs", "program_missions"}),
    3: frozenset({"pilots", "scores", "counters", "achievements", "programs", "program_missions",
                  "ghosts", "tours"}),
}
_VOIDRUNNER_MAX_FILES = 10_000
_VOIDRUNNER_MAX_FILE_BYTES = 4 * 1024 * 1024
_VOIDRUNNER_MAX_TOTAL_BYTES = 512 * 1024 * 1024
#: One directory per door that has ever had its outbound hook switched on.
#: Nothing removes one when a door is deleted, so this is an accumulation
#: bound rather than a count of doors; 64 of them on one node means stale
#: directories to clear, not a node this tool should quietly half-cover.
_DOOR_OUTBOUND_MAX_DOORS = 64
#: What a receipt can be, on the way in from an untrusted archive. NetBBS
#: writes a few hundred bytes of JSON; the per-door count is generous
#: against `netbbs.doors.outbound.RESULTS_KEPT` so an archive written by a
#: build with a different retention still validates. The two together bound
#: what a restore will stage.
_DOOR_OUTBOUND_MAX_RECEIPTS = 1024
_DOOR_OUTBOUND_MAX_RECEIPT_BYTES = 64 * 1024
#: How many entries either listing below will enumerate before giving up.
#: `sorted(iterdir())` materializes a whole directory before any retention
#: bound can apply, and a door writes into this tree -- the same reasoning
#: `netbbs.doors.outbound._MAX_REQUESTS_SCANNED` already applies to the drop
#: directory, at the same multiple of what is kept.
_DOOR_OUTBOUND_SCAN_FACTOR = 4
#: A door id is a SQLite rowid, so nineteen digits is all of them.
_DOOR_ID_PATTERN = re.compile(r"[0-9]{1,19}")
_INBOUND_SPOOLS = (".ftn-inbound", ".qwknet-inbound")  # `netbbs.inbound_spool`
_RESERVED_BACKUP_ENTRIES = (_MANIFEST_FILENAME, _FILES_DIRNAME, _IDENTITY_DIRNAME)

# node_config keys (netbbs.config's generic key-value store) -- same
# reasoning as netbbs.selfupdate's own last-check bookkeeping: purely
# for the SysOp Backup screen, never required for restore.
_LAST_BACKUP_AT_CONFIG_KEY = "last_backup_at"
_LAST_BACKUP_PATH_CONFIG_KEY = "last_backup_path"

_RESTORE_STAGING_PREFIX = ".netbbs-restore-staging-"
_RESTORE_ROLLBACK_PREFIX = ".netbbs-restore-rollback-"
_RESTORE_STATE_FILENAME = ".netbbs-restore-state.json"
_MANAGED_DNS_SNAPSHOT_ATTEMPTS = 3


class BackupError(Exception):
    """Raised for any backup/restore failure."""


def _validate_database_filename(filename: object) -> str:
    """Return a safe, backup-root-relative database filename.

    The value is persisted in the manifest and therefore untrusted on
    restore. Keep it to one ordinary filename so it cannot escape the
    backup directory or collide with another reserved top-level artifact.
    """
    if (
        not isinstance(filename, str)
        or not filename
        or filename in {".", ".."}
        or "/" in filename
        or "\\" in filename
        or filename in _RESERVED_BACKUP_ENTRIES
    ):
        raise BackupError(f"invalid database filename in backup: {filename!r}")
    return filename


def _database_filename_from_manifest(manifest: dict) -> str:
    # Backups created before custom database filenames were preserved always
    # stored their snapshot under this legacy canonical name.
    return _validate_database_filename(manifest.get("database_filename", _LEGACY_DB_FILENAME))


def default_backup_destination(db_path: Path, *, created_at: str | None = None, root: Path | None = None) -> Path:
    """Return a fresh, human-readable destination for an in-session backup.

    Managed backups live beside the database under ``<db-stem>_backups``,
    or under ``root`` when the SysOp configured a destination (issue #727).
    A numeric suffix avoids reusing an existing directory when two backups
    share a timestamp; :func:`create_backup` remains the final atomic guard
    against a concurrent creator winning the same path.
    """
    raw_created_at = (created_at or utc_now_iso()).replace("Z", "+00:00")
    instant = datetime.fromisoformat(raw_created_at)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    timestamp = instant.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if root is None:
        root = db_path.parent / f"{db_path.stem}_backups"
    base = root / f"backup-{timestamp}"
    destination = base
    suffix = 2
    while destination.exists():
        destination = root / f"{base.name}-{suffix}"
        suffix += 1
    return destination


def _storage_root_for(db_path: Path) -> Path:
    """Mirrors `netbbs.files.storage.storage_root`'s own one-line
    formula, duplicated rather than imported: that function takes a
    live `Database`, and this module deliberately never opens one for
    the reason its own docstring gives."""
    return db_path.parent / f"{db_path.stem}_files"


def _door_outbound_root_for(db_path: Path) -> Path:
    """The live door outbound receipts root (issue #556).

    Imported rather than mirrored, unlike the derived paths below it: their
    counterparts need a live `Database` this module deliberately never opens,
    while `results_root` was given the node path for exactly this caller. The
    component restores into this directory and doors read it by the same
    formula, so the two must not be able to drift apart.
    """
    from netbbs.doors.outbound import results_root

    return results_root(db_path)


def _bot_state_root_for(db_path: Path) -> Path:
    from netbbs.bots.state import state_root
    return state_root(db_path)


def _ssh_host_key_path_for(db_path: Path) -> Path:
    """Mirrors `netbbs.net.ssh.ensure_host_key`'s own derived path."""
    return db_path.parent / f"{db_path.stem}_ssh_host_key"


def _ssh_rsa_host_key_path_for(db_path: Path) -> Path:
    """Mirrors `netbbs.net.ssh.ensure_rsa_host_key`'s own derived path
    (issue #964)."""
    return db_path.parent / f"{db_path.stem}_ssh_host_key_rsa"


def _welcome_banner_path_for(db_path: Path) -> Path:
    """Mirrors `netbbs.net.welcome_banner.banner_path`'s own derived
    path."""
    return db_path.parent / f"{db_path.stem}_welcome_banner.ans"


def _main_menu_banner_path_for(db_path: Path) -> Path:
    """Mirrors `netbbs.net.main_menu_banner.main_menu_banner_path`'s
    own derived path (issue #161)."""
    return db_path.parent / f"{db_path.stem}_main_menu_banner.ans"


def _logoff_banner_path_for(db_path: Path) -> Path:
    """Mirrors `netbbs.net.logoff_banner.logoff_banner_path`'s own
    derived path (issue #177)."""
    return db_path.parent / f"{db_path.stem}_logoff_banner.ans"


def _new_account_banner_before_path_for(db_path: Path) -> Path:
    """Mirrors `netbbs.net.new_account_banner_before.
    new_account_banner_before_path`'s own derived path (issue #177)."""
    return db_path.parent / f"{db_path.stem}_new_account_banner_before.ans"


def _new_account_banner_after_path_for(db_path: Path) -> Path:
    """Mirrors `netbbs.net.new_account_banner_after.
    new_account_banner_after_path`'s own derived path (issue #177)."""
    return db_path.parent / f"{db_path.stem}_new_account_banner_after.ans"


def _board_list_banner_path_for(db_path: Path) -> Path:
    """Mirrors `netbbs.net.board_list_banner.board_list_banner_path`'s
    own derived path (issue #176)."""
    return db_path.parent / f"{db_path.stem}_board_list_banner.ans"


def _file_area_banner_path_for(db_path: Path) -> Path:
    """Mirrors `netbbs.net.file_area_banner.file_area_banner_path`'s
    own derived path (issue #176)."""
    return db_path.parent / f"{db_path.stem}_file_area_banner.ans"


def _chat_channel_picker_banner_path_for(db_path: Path) -> Path:
    """Mirrors `netbbs.net.chat_channel_picker_banner.
    chat_channel_picker_banner_path`'s own derived path (issue #176)."""
    return db_path.parent / f"{db_path.stem}_chat_channel_picker_banner.ans"


def _extra_artifact_paths(db_path: Path) -> tuple[Path, ...]:
    """Known node paths, including optional artifacts absent from an archive."""
    return (
        _ssh_host_key_path_for(db_path),
        _ssh_rsa_host_key_path_for(db_path),
        _welcome_banner_path_for(db_path),
        _main_menu_banner_path_for(db_path),
        _logoff_banner_path_for(db_path),
        _new_account_banner_before_path_for(db_path),
        _new_account_banner_after_path_for(db_path),
        _board_list_banner_path_for(db_path),
        _file_area_banner_path_for(db_path),
        _chat_channel_picker_banner_path_for(db_path),
    )


def _runtime_reserved_paths(db_path: Path) -> list[Path]:
    """Runtime namespaces remain reserved even when not captured by a backup."""
    parent = db_path.parent
    pat = parent / f"{db_path.stem}_github_pat"
    credentials = (_managed_dns_credential_path_for(db_path), _managed_dns_previous_credential_path_for(db_path),
                   _managed_dns_transition_credential_path_for(db_path), pat)
    return [
        parent / "netbbs.log", *(parent / f"netbbs.log.{index}" for index in range(1, 6)),
        pat, *(Path(str(path) + ".tmp") for path in credentials),
        parent / "doors", parent / "door-nodes", parent / f"{db_path.name}_drafts",
        parent / f"{db_path.stem}_backups",
        _bot_state_root_for(db_path),
        *(Path(str(path) + ".draft") for path in _extra_artifact_paths(db_path) if path.suffix == ".ans"),
    ]


def _sha256_of_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _capture_inbound_spools(storage_root: Path, files_destination: Path) -> None:
    """Network files received and not yet sorted into the database (issue
    #1621). A running node finishes them at any moment, so one that is gone
    by the time it is read is no error."""
    for name in _INBOUND_SPOOLS:
        spool = storage_root / name
        if not spool.is_dir():
            continue
        for item in sorted(spool.glob("*.in")):
            try:
                content = item.read_bytes()
            except FileNotFoundError:
                continue
            (files_destination / name).mkdir(parents=True, exist_ok=True)
            (files_destination / name / item.name).write_bytes(content)


def _copy_stored_file(source: Path, target: Path) -> str | None:
    """Copy one file and return the sha256 of what was read, or None when the
    file is gone: a running node deletes files at any moment."""
    digest = hashlib.sha256()
    try:
        with source.open("rb") as reader, target.open("wb") as writer:
            for chunk in iter(lambda: reader.read(1024 * 1024), b""):
                digest.update(chunk)
                writer.write(chunk)
        with contextlib.suppress(FileNotFoundError):  # read whole, then deleted
            shutil.copystat(source, target)
    except OSError as exc:
        if os.path.exists(source):
            raise BackupError(f"could not copy {source}: {exc.strerror or exc}") from exc
        target.unlink(missing_ok=True)
        return None
    return digest.hexdigest()


def _capture_stored_files(storage_root: Path, destination: Path) -> None:
    """Copy the file storage, leaving out stored files whose content does not
    match their name: a restore refuses an archive that holds one, and one
    damaged file must not make the whole backup useless.
    `_check_stored_files` reports it."""
    def copy(source: str, target: str) -> None:
        captured = _copy_stored_file(Path(source), Path(target))
        name = os.path.basename(target)
        if captured is not None and _is_content_addressed_name(name) and captured != name:
            os.unlink(target)

    shutil.copytree(
        storage_root, destination, dirs_exist_ok=True, copy_function=copy,
        ignore=shutil.ignore_patterns(".incoming", *_INBOUND_SPOOLS),
    )


@dataclass(frozen=True)
class _FileEntry:
    """One entry of a file area, as a database snapshot lists it."""

    filename: str
    area: str
    size: int
    sha256: str

    def __str__(self) -> str:
        return f'"{sanitize_text(self.filename)}" in file area "{sanitize_text(self.area)}"'

    def path_in(self, files_root: Path) -> Path:
        return files_root / self.sha256[:2] / self.sha256


def _file_entries(snapshot: Path) -> list[_FileEntry]:
    with contextlib.closing(_open_snapshot(snapshot)) as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='files'").fetchone():
            return []  # older than file areas
        return [_FileEntry(*row) for row in connection.execute(
            "SELECT f.filename, coalesce(a.name, '?'), f.size_bytes, f.sha256 "
            "FROM files f LEFT JOIN file_areas a ON a.id = f.area_id ORDER BY f.id")]


def _check_stored_files(db_path: Path, snapshot: Path, files_root: Path) -> dict:
    """What the manifest says about files the database lists and the backup
    lacks: `problems`, missing or damaged on this node's disk, and
    `deleted_meanwhile`, content the node gave up while the backup ran.

    The live database is asked before the disk is looked at again. An entry
    it still has got its content before it got its row, so content still
    absent then is a fault."""
    absent = [entry for entry in _file_entries(snapshot) if not entry.path_in(files_root).is_file()]
    if not absent:
        return {"problems": [], "deleted_meanwhile": []}
    with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as live:
        still_listed = {row[0] for row in live.execute("SELECT DISTINCT sha256 FROM files")}
    problems, deleted = [], set()
    for entry in absent:
        if entry.sha256 not in still_listed:
            deleted.add(entry.sha256)
            continue
        source, target = entry.path_in(_storage_root_for(db_path)), entry.path_in(files_root)
        if os.path.exists(source):
            target.parent.mkdir(parents=True, exist_ok=True)
        captured = _copy_stored_file(source, target)
        if captured == entry.sha256:
            continue
        target.unlink(missing_ok=True)
        problems.append({"file": entry.filename, "area": entry.area, "sha256": entry.sha256,
                         "state": "missing" if captured is None else "damaged"})
    return {"problems": problems, "deleted_meanwhile": sorted(deleted)}


def _is_content_addressed_name(name: str) -> bool:
    """Whether `name` looks like one of `netbbs.files.storage`'s own
    sha256 blob filenames -- the identical shape `netbbs.files.gc.
    _is_content_addressed_name` already checks, duplicated rather than
    imported for the same "this module stays path-based, not reaching
    into a domain module" reasoning the rest of this file already
    follows. Anything else found under a `files/` tree is left alone,
    not treated as a corruption finding -- unexpected content GC itself
    already handles conservatively, not this module's job to judge."""
    return len(name) == 64 and all(c in "0123456789abcdef" for c in name)


def _read_optional_file(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _managed_dns_credential_generation(db_path: Path) -> tuple[bytes | None, ...]:
    """One ordered view of all mutable managed-DNS credential artifacts."""
    return tuple(_read_optional_file(path) for path in (
        _managed_dns_credential_path_for(db_path),
        _managed_dns_previous_credential_path_for(db_path),
        _managed_dns_transition_credential_path_for(db_path),
    ))


def _open_snapshot(path: Path) -> sqlite3.Connection:
    """Open a finished database copy that nobody writes to.

    A snapshot keeps the live database's WAL mode, and even a read-only
    connection to such a file leaves `-wal` and `-shm` files beside it.
    `immutable` says there is nothing to coordinate with, so none are made.
    Never use it on a live database."""
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)


def _managed_dns_config_generation(connection: sqlite3.Connection) -> tuple[tuple[str, str], ...]:
    """The managed-DNS configuration stored in one SQLite generation."""
    try:
        return tuple(connection.execute(
            "SELECT key, value FROM node_config WHERE key GLOB 'managed_dns_*' ORDER BY key"
        ))
    finally:
        connection.close()


def _snapshot_database_and_managed_dns_credentials(
    db_path: Path, destination: Path, database_filename: str,
) -> None:
    """Capture the database and its three mutable DNS secrets coherently.

    Credential swaps are journaled and each individual file write is atomic,
    but the database and three files cannot be replaced in one filesystem
    transaction. Double-collect both sides around SQLite's online snapshot and
    retry whenever a transition overlaps the collection window.
    """
    staged_snapshot = destination / f".{database_filename}.managed-dns-snapshot"
    credential_paths = (
        _managed_dns_credential_path_for(db_path),
        _managed_dns_previous_credential_path_for(db_path),
        _managed_dns_transition_credential_path_for(db_path),
    )
    for _attempt in range(_MANAGED_DNS_SNAPSHOT_ATTEMPTS):
        before_credentials = _managed_dns_credential_generation(db_path)
        staged_snapshot.unlink(missing_ok=True)
        snapshot_database(db_path, staged_snapshot)
        captured_credentials = _managed_dns_credential_generation(db_path)
        snapshot_config = _managed_dns_config_generation(_open_snapshot(staged_snapshot))
        live_config = _managed_dns_config_generation(
            sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True))
        after_credentials = _managed_dns_credential_generation(db_path)
        if (
            before_credentials == captured_credentials == after_credentials
            and snapshot_config == live_config
        ):
            staged_snapshot.replace(destination / database_filename)
            for source_path, contents in zip(credential_paths, captured_credentials, strict=True):
                if contents is not None:
                    _save_managed_dns_credential(
                        destination / source_path.name, contents.decode("utf-8")
                    )
            return
    staged_snapshot.unlink(missing_ok=True)
    raise BackupError(
        "managed-DNS state kept changing while the backup was captured; retry shortly"
    )


def voidrunner_save_directory(db_path: Path | None = None) -> tuple[Path, str]:
    """Where this node's Voidrunner saves live, and how that was decided.

    The second element is the provenance -- `"node"` when the node
    recorded it, `"guess"` when nothing was recorded and this process's
    own home was used. (`"operator"` is the third value the manifest
    carries; it belongs to `--voidrunner-save-dir` and never originates
    here.)

    Issue #555. The door resolves its save directory from `Path.home()`
    of whatever process launched it, which is right for a door and wrong
    for this CLI: a node started by `examples/netbbs.rc` runs with
    `HOME=<state dir>`, while a SysOp running the documented backup
    command from their own shell has their own HOME. The two resolve
    `Path.home()` differently, so the backup looked somewhere the node
    never writes, found nothing, and printed "Voidrunner: no save
    directory found at ..." -- which reads as a fact about the node,
    exits 0, and leaves every career out of the archive that exists to
    be the rollback point before an upgrade.

    The node records the answer at startup
    (`netbbs.doors.runtime.record_voidrunner_save_dir`), so the first
    thing tried is the node's own word for it. Falling back to this
    process's `Path.home()` keeps a database written by an older version
    working; the returned provenance says the location was guessed rather
    than read, so a caller can report a guess as a guess instead of
    presenting it as a finding.

    Since issue #648 the default is `<db path>.doors/voidrunner/`, derived
    from an argument this module already has, the way War Dialer's world has
    been since v7.0.0. So a node that recorded nothing still has an answer
    that is not a guess when that directory exists; only a database with
    neither falls back to this process's home, as before.
    """
    if db_path is not None and db_path.exists():
        try:
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                row = conn.execute(
                    "SELECT value FROM node_config WHERE key = 'voidrunner_save_dir'"
                ).fetchone()
        except sqlite3.Error:
            row = None
        if row is not None and row[0]:
            return Path(row[0]).resolve(), "node"
    from netbbs.doors.runtime import node_voidrunner_save_dir

    if db_path is not None and node_voidrunner_save_dir(db_path).is_dir():
        return node_voidrunner_save_dir(db_path), "node"
    from netbbs.doors.bundled.voidrunner import _default_save_dir
    return _default_save_dir().resolve(), "guess"


@contextlib.contextmanager
def _voidrunner_maintenance(directory: Path):
    from netbbs.doors.bundled.voidrunner import PilotBusy, maintenance_session
    try:
        with maintenance_session(directory):
            yield
    except PilotBusy as exc:
        raise BackupError("Voidrunner is active or undergoing maintenance; close its sessions and retry.") from exc
    except OSError as exc:
        raise BackupError(f"Voidrunner storage operation failed: {exc}") from exc


def _voidrunner_files(root: Path, *, archive: bool = False) -> list[Path]:
    """Only the game's retained files belong in the supported component.

    Since Voidrunner v3.0.0 each month's Regatta keeps its careers and score
    records in `regatta/<YYYY-MM>/`, laid out like the save directory itself
    but without its locks or the pre-`scores/` leaderboard.
    """
    result: list[Path] = []
    _voidrunner_career_files(root, root, result, archive=archive, top_level=True)
    names = [path.as_posix().casefold() for path in result]
    if len(set(names)) != len(names):
        raise BackupError("Voidrunner backup contains case-colliding filenames.")
    return sorted(result, key=lambda path: path.as_posix())


def _voidrunner_career_files(directory: Path, root: Path, result: list[Path], *, archive: bool,
                             top_level: bool) -> None:
    for entry in directory.iterdir():
        shown = entry.relative_to(root).as_posix()
        if entry.is_symlink():
            raise BackupError(f"Voidrunner data contains a symbolic link: {shown}")
        if entry.name == "scores" and entry.is_dir():
            for score in entry.iterdir():
                if score.is_symlink():
                    raise BackupError(f"Voidrunner data contains a symbolic link: {score.relative_to(root).as_posix()}")
                if not archive and score.is_file() and score.name.startswith(".") and score.name.endswith(".tmp"):
                    continue
                if score.is_symlink() or not score.is_file() or not re.fullmatch(r"[0-9]+\.json", score.name):
                    raise BackupError(f"Unsupported Voidrunner score entry: {score.relative_to(root).as_posix()}")
                result.append(score.relative_to(root))
                if len(result) > _VOIDRUNNER_MAX_FILES:
                    raise BackupError("Voidrunner backup exceeds its file count limit.")
        elif top_level and entry.name == _VOIDRUNNER_REGATTA_DIRNAME and entry.is_dir():
            for month in entry.iterdir():
                if month.is_symlink():
                    raise BackupError(f"Voidrunner data contains a symbolic link: {month.relative_to(root).as_posix()}")
                if not month.is_dir() or not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", month.name):
                    raise BackupError(f"Unsupported Voidrunner data entry: {month.relative_to(root).as_posix()}")
                _voidrunner_career_files(month, root, result, archive=archive, top_level=False)
        elif (not archive and entry.is_file() and
                re.fullmatch(r"\.(?:[0-9]+|maintenance)\.lock|\..+\.tmp" if top_level else r"\..+\.tmp", entry.name)):
            continue
        elif entry.is_file() and ((top_level and entry.name == "leaderboard.json") or
                re.fullmatch(r"[0-9]+(?:(?:\.previous|\.recovery-[a-zA-Z0-9_-]+)?\.json|\.corrupt-[0-9]+)", entry.name)):
            result.append(entry.relative_to(root))
        else:
            raise BackupError(f"Unsupported Voidrunner data entry: {shown}")
        if len(result) > _VOIDRUNNER_MAX_FILES:
            raise BackupError("Voidrunner backup exceeds 10000 files.")


def _capture_voidrunner(directory: Path, destination: Path, checksums: dict) -> dict | None:
    if not directory.exists():
        return None
    if not directory.is_dir():
        raise BackupError("The configured Voidrunner save directory is not a directory.")
    if destination.resolve().is_relative_to(directory.resolve()):
        raise BackupError("A backup destination cannot be inside the Voidrunner save directory.")
    with _voidrunner_maintenance(directory):
        files = _voidrunner_files(directory)
        output = destination / _VOIDRUNNER_DIRNAME
        output.mkdir()
        total = 0
        for relative in files:
            with (directory / relative).open("rb") as handle:
                raw = handle.read(_VOIDRUNNER_MAX_FILE_BYTES + 1)
            total += len(raw)
            if len(raw) > _VOIDRUNNER_MAX_FILE_BYTES or total > _VOIDRUNNER_MAX_TOTAL_BYTES:
                raise BackupError("Voidrunner backup exceeds its file or total size limit.")
            target = output / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            checksums[f"voidrunner/{relative.as_posix()}"] = hashlib.sha256(raw).hexdigest()
        return {"version": 1, "source_directory": str(directory),
                "files": [relative.as_posix() for relative in files]}


def _validate_voidrunner_component(source: Path, manifest: dict) -> bool:
    metadata = manifest.get("voidrunner")
    root = source / _VOIDRUNNER_DIRNAME
    if metadata is None:
        legacy_database = _database_filename_from_manifest(manifest).casefold() == _VOIDRUNNER_DIRNAME
        if root.exists() and not (legacy_database and root.is_file()):
            raise BackupError("Voidrunner component has no coverage manifest.")
        return False
    if _database_filename_from_manifest(manifest).casefold() == _VOIDRUNNER_DIRNAME:
        raise BackupError("Voidrunner component collides with the database snapshot filename.")
    if (not isinstance(metadata, dict) or type(metadata.get("version")) is not int or metadata["version"] != 1
            or not isinstance(metadata.get("files"), list) or not root.is_dir() or root.is_symlink()):
        raise BackupError("Invalid Voidrunner coverage manifest.")
    actual = _voidrunner_files(root, archive=True)
    names = [path.as_posix() for path in actual]
    if metadata["files"] != names:
        raise BackupError("Voidrunner backup files do not match their coverage manifest.")
    total = 0
    for path in actual:
        key = f"voidrunner/{path.as_posix()}"
        size = (root / path).stat().st_size
        total += size
        if size > _VOIDRUNNER_MAX_FILE_BYTES or total > _VOIDRUNNER_MAX_TOTAL_BYTES:
            raise BackupError("Voidrunner backup exceeds its file or total size limit.")
        if key not in manifest.get("checksums", {}):
            raise BackupError(f"Voidrunner backup is missing checksum for {key}.")
    return True


#: Opt-in: whether a backup also copies each door's installation directory.
#: Off by default and deliberately so -- those directories are operator-owned
#: game installations outside NetBBS's own state, they can be arbitrarily
#: large, and including them changes what a backup costs for every door.
DOOR_INSTALLS_CONFIG_KEY = "backup_door_installs"


def door_installs_included(db) -> bool:
    from netbbs.config import get_config
    return get_config(db, DOOR_INSTALLS_CONFIG_KEY, "0") == "1"


def set_door_installs_included(db, included: bool) -> None:
    from netbbs.config import set_config
    set_config(db, DOOR_INSTALLS_CONFIG_KEY, "1" if included else "0")
    db.connection.commit()


def _door_install_sources(db_path: Path) -> list[tuple[str, Path]]:
    """Each door's installation directory, read-only, when the SysOp opted in.

    Returns (door name, directory) pairs. Directories are de-duplicated by
    resolved path, and one nested inside another already being captured is
    dropped rather than copied twice.
    """
    from netbbs.doors.registry import list_doors
    node = db_path.resolve()
    connection = sqlite3.connect(node.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        db = SimpleNamespace(path=node, connection=connection)
        if not door_installs_included(db):
            return []
        found: list[tuple[str, Path]] = []
        for door in list_doors(db):
            if door.profile is None or not door.profile.install_dir:
                continue
            directory = Path(door.profile.install_dir).resolve()
            if not directory.is_dir():
                raise BackupError(
                    f"Door {door.name!r} has installation directory {directory}, which does not exist. "
                    "Create it, correct the door, or turn off backing up door installation directories.")
            if not os.access(directory, os.R_OK | os.X_OK):
                raise BackupError(
                    f"Cannot read door {door.name!r}'s installation directory {directory}. "
                    "Fix its permissions, or turn off backing up door installation directories.")
            found.append((door.name, directory))
    except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
        raise BackupError(f"Cannot discover door installation directories: {exc}") from exc
    finally:
        connection.close()
    unique: list[tuple[str, Path]] = []
    for name, directory in sorted(found, key=lambda pair: str(pair[1])):
        if any(directory == kept or directory.is_relative_to(kept) for _, kept in unique):
            continue
        unique.append((name, directory))
    return unique


def _ignore_special_files(directory, names):
    """Names in `directory` which are neither a regular file, a directory nor
    a symlink -- sockets, FIFOs and device nodes. Backing up a game
    installation means its data, and a live socket cannot be copied at all.
    """
    skipped = set()
    for name in names:
        path = Path(directory) / name
        try:
            if path.is_symlink() or path.is_file() or path.is_dir():
                continue
        except OSError:
            # Unreadable is not the same as special; leave it to the copy,
            # which reports it against the door rather than silently dropping.
            continue
        skipped.add(name)
    return skipped


def _capture_door_installs(db_path: Path, destination: Path) -> dict | None:
    """Copy opted-in door installations verbatim beside the node's own state.

    Symlinks are copied as symlinks rather than followed: a game installation
    is operator-owned content, and following a link out of it would pull
    unrelated host data into the backup.

    Recorded by file count and total size rather than per-file checksums --
    these trees are not node state NetBBS can validate or restore, and a large
    installation would otherwise bloat the manifest with thousands of entries.
    """
    sources = _door_install_sources(db_path)
    if not sources:
        return None
    output = destination / _DOOR_INSTALLS_DIRNAME
    output.mkdir()
    captured = []
    for index, (name, directory) in enumerate(sources, 1):
        if destination.resolve() == directory or destination.resolve().is_relative_to(directory):
            raise BackupError(
                f"A backup destination cannot be inside door {name!r}'s installation directory {directory}.")
        target = output / str(index)
        # Sockets, FIFOs and device nodes are not data and cannot be copied:
        # `copytree` raises on a live Unix socket and aborts the whole backup.
        # A door service's health socket lives inside its installation
        # directory by documented convention, so this is the ordinary case
        # rather than an exotic one -- and the pathname can outlive the
        # service, so halting it first is not enough.
        shutil.copytree(directory, target, symlinks=True, ignore=_ignore_special_files)
        files = [path for path in target.rglob("*") if path.is_file() and not path.is_symlink()]
        captured.append({"key": str(index), "door_name": name, "source_path": str(directory),
                         "file_count": len(files), "total_bytes": sum(path.stat().st_size for path in files)})
    return {"version": 1, "installations": captured}


def _war_dialer_sources(db_path: Path) -> list[Path]:
    """Discover registered overrides plus a retained node-default world, read-only."""
    from netbbs.doors.registry import list_doors
    from netbbs.doors.runtime import war_dialer_world_path, war_dialer_path_problem
    node = db_path.resolve()
    paths = {node.parent / (node.name + ".doors") / "war-dialer.db"}
    connection = sqlite3.connect(node.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        db = SimpleNamespace(path=node, connection=connection)
        for door in list_doors(db):
            path = war_dialer_world_path(db, door)
            if path is not None:
                if problem := war_dialer_path_problem(door, path):
                    raise BackupError(problem)
                paths.add(path)
        if override := os.environ.get("WAR_DIALER_DB_PATH"):
            paths.add(Path(override).expanduser().resolve())
    except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
        raise BackupError(f"Cannot discover War Dialer worlds: {exc}") from exc
    finally:
        connection.close()
    if len(paths) > _WAR_DIALER_MAX_WORLDS:
        raise BackupError("War Dialer backup exceeds 64 configured worlds.")
    return sorted((path for path in paths if path.exists()), key=str)


def door_data_left_behind(db_path: Path) -> bool:
    """Whether a backup of this node would capture door data even with no
    door registered: a Voidrunner save directory, a retained War Dialer
    world, a `WAR_DIALER_DB_PATH` override, Lunar Lander records, or door
    outbound receipts --
    the same places `create_backup` looks. The Backup screen says "no door
    data" only when this is False (issue #845)."""
    from netbbs.doors.runtime import LUNAR_LANDER_RECORDS, node_lunar_lander_dir

    node = db_path.resolve()
    override = os.environ.get("WAR_DIALER_DB_PATH")
    return (
        voidrunner_save_directory(db_path)[0].is_dir()
        or (node.parent / (node.name + ".doors") / "war-dialer.db").exists()
        or (node_lunar_lander_dir(db_path) / LUNAR_LANDER_RECORDS).exists()
        or bool(override and Path(override).expanduser().exists())
        or _door_outbound_root_for(db_path).is_dir()
    )


def _war_dialer_owner(node: Path) -> str | None:
    return _war_dialer_owner_in(sqlite3.connect(node.resolve().as_uri() + "?mode=ro", uri=True))


def _war_dialer_owner_in(connection: sqlite3.Connection) -> str | None:
    with contextlib.closing(connection) as conn:
        row = conn.execute("SELECT value FROM node_config WHERE key='war_dialer_owner'").fetchone()
        return row[0] if row else None


def _inspect_war_dialer(path: Path, owner: str | None) -> int:
    from netbbs.doors.bundled import war_dialer as wd
    if not path.is_file() or path.is_symlink() or path.stat().st_size > _WAR_DIALER_MAX_BYTES:
        raise BackupError(f"War Dialer world is not a regular database within the 512 MiB limit: {path}")
    try:
        status = wd.inspect_world(path)
        if owner is None or status["owner"] != owner:
            raise BackupError("War Dialer world does not belong to this node's user-ID namespace. "
                              "For an unbound legacy world, verify user ownership and launch it once through its owning node.")
        return status["schema"]
    except (sqlite3.Error, wd.WorldStateError, ValueError) as exc:
        raise BackupError(f"War Dialer world cannot be read: {exc}") from exc


@contextlib.contextmanager
def _war_dialer_maintenance(path: Path):
    from netbbs.doors.bundled import war_dialer as wd
    try:
        with wd.world_session(path, maintenance=True):
            yield
    except (wd.WorldStateError, sqlite3.Error, OSError) as exc:
        raise BackupError(f"War Dialer maintenance unavailable at {path}: {exc}") from exc


def _capture_war_dialer(db_path: Path, destination: Path, checksums: dict) -> dict | None:
    paths = _war_dialer_sources(db_path)
    if not paths:
        return None
    owner = _war_dialer_owner(db_path)
    output = destination / _WAR_DIALER_DIRNAME
    output.mkdir()
    worlds = []
    for index, path in enumerate(paths, 1):
        key = str(index)
        with _war_dialer_maintenance(path):
            _inspect_war_dialer(path, owner)
            snapshot = output / (key + ".db")
            snapshot_database(path, snapshot)
            with contextlib.closing(sqlite3.connect(snapshot)) as saved:
                saved.execute("PRAGMA journal_mode=DELETE")
            version = _inspect_war_dialer(snapshot, owner)
        checksums[f"{_WAR_DIALER_DIRNAME}/{key}.db"] = _sha256_of_file(snapshot)
        worlds.append({"key": key, "source_path": str(path), "schema_version": version})
    return {"version": 1, "owner": owner, "worlds": worlds}


def _validate_war_dialer_component(source: Path, manifest: dict) -> None:
    metadata = manifest.get("war_dialer")
    root = source / _WAR_DIALER_DIRNAME
    if metadata is None:
        # Case-folded, and the entry must be the snapshot file itself: the
        # same latent alias the door outbound component had, in the same
        # shape the Voidrunner validator already uses.
        legacy_database = _database_filename_from_manifest(manifest).casefold() == _WAR_DIALER_DIRNAME
        if root.exists() and not (legacy_database and root.is_file()):
            raise BackupError("War Dialer component has no coverage manifest.")
        return
    if (not isinstance(metadata, dict) or metadata.get("version") != 1
            or not isinstance(metadata.get("worlds"), list) or not 1 <= len(metadata["worlds"]) <= _WAR_DIALER_MAX_WORLDS
            or not root.is_dir() or root.is_symlink()):
        raise BackupError("Invalid War Dialer coverage manifest.")
    owner = _war_dialer_owner_in(_open_snapshot(source / _database_filename_from_manifest(manifest)))
    if metadata.get("owner") != owner or owner is None:
        raise BackupError("War Dialer component owner does not match the node database snapshot.")
    expected = set()
    for index, world in enumerate(metadata["worlds"], 1):
        if not isinstance(world, dict) or world.get("key") != str(index):
            raise BackupError("Invalid War Dialer world key in manifest.")
        name = str(index) + ".db"
        expected.add(name)
        relative = f"{_WAR_DIALER_DIRNAME}/{name}"
        if relative not in manifest.get("checksums", {}):
            raise BackupError("War Dialer snapshot has no checksum.")
        if _inspect_war_dialer(root / name, owner) != world.get("schema_version"):
            raise BackupError("War Dialer schema does not match its manifest.")
    if {path.name for path in root.iterdir()} != expected:
        raise BackupError("War Dialer files do not match their coverage manifest.")


def _lunar_lander_records(db_path: Path) -> Path | None:
    """The node's own Lunar Lander records file, or `None` when it has none.

    Refuses a symlinked directory or file rather than following it out of
    the node's own tree, the way the other door components do."""
    from netbbs.doors.runtime import LUNAR_LANDER_RECORDS, node_lunar_lander_dir

    directory = node_lunar_lander_dir(db_path)
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise BackupError(f"Lunar Lander records directory is not a plain directory: {directory}")
    records = directory / LUNAR_LANDER_RECORDS
    if records.is_symlink():
        raise BackupError(f"Lunar Lander records are a symbolic link, not a database: {records}")
    return records if records.exists() else None


def _inspect_lunar_lander(path: Path) -> int:
    """Check `path` is Lunar Lander's own records database; return its schema.

    Read-only, so inspecting never creates or changes a file."""
    if not path.is_file() or path.is_symlink() or path.stat().st_size > _LUNAR_LANDER_MAX_BYTES:
        raise BackupError(f"Lunar Lander records are not a regular database within the 256 MiB limit: {path}")
    try:
        with contextlib.closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            identity = conn.execute("PRAGMA application_id").fetchone()[0]
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    except sqlite3.Error as exc:
        raise BackupError(f"Lunar Lander records cannot be read: {path}: {exc}") from exc
    if identity != _LUNAR_LANDER_APPLICATION_ID or tables != _LUNAR_LANDER_TABLES.get(version):
        raise BackupError(f"{path} is not a Lunar Lander records database this build knows "
                          f"(application id {identity:#x}, schema {version}). Move it aside to back up the node.")
    if integrity != "ok":
        raise BackupError(f"Lunar Lander records failed SQLite integrity checking: {path}")
    return version


def _capture_lunar_lander(db_path: Path, destination: Path, checksums: dict) -> dict | None:
    records = _lunar_lander_records(db_path)
    if records is None:
        return None
    _inspect_lunar_lander(records)
    output = destination / _LUNAR_LANDER_DIRNAME
    output.mkdir()
    snapshot = output / records.name
    # The backup API, not a file copy: the door has no maintenance lock and
    # may commit a landing while this runs. A snapshot is one generation.
    try:
        snapshot_database(records, snapshot)
        with contextlib.closing(sqlite3.connect(snapshot)) as saved:
            saved.execute("PRAGMA journal_mode=DELETE")
    except sqlite3.Error as exc:
        raise BackupError(f"Lunar Lander records could not be snapshotted: {records}: {exc}") from exc
    version = _inspect_lunar_lander(snapshot)
    checksums[f"{_LUNAR_LANDER_DIRNAME}/{records.name}"] = _sha256_of_file(snapshot)
    return {"version": 1, "source_path": str(records), "schema_version": version}


def _validate_lunar_lander_component(source: Path, manifest: dict) -> None:
    from netbbs.doors.runtime import LUNAR_LANDER_RECORDS

    metadata = manifest.get("lunar_lander")
    root = source / _LUNAR_LANDER_DIRNAME
    if metadata is None:
        # A node database named `lunar-lander`, archived under its own name
        # when there were no records to capture, is not this component.
        legacy_database = _database_filename_from_manifest(manifest).casefold() == _LUNAR_LANDER_DIRNAME
        if root.exists() and not (legacy_database and root.is_file()):
            raise BackupError("Lunar Lander component has no coverage manifest.")
        return
    if (not isinstance(metadata, dict) or metadata.get("version") != 1
            or not root.is_dir() or root.is_symlink()):
        raise BackupError("Invalid Lunar Lander coverage manifest.")
    _refuse_unlisted_entries(root, {LUNAR_LANDER_RECORDS}, "Lunar Lander files")
    if f"{_LUNAR_LANDER_DIRNAME}/{LUNAR_LANDER_RECORDS}" not in manifest.get("checksums", {}):
        raise BackupError("Lunar Lander snapshot has no checksum.")
    if _inspect_lunar_lander(root / LUNAR_LANDER_RECORDS) != metadata.get("schema_version"):
        raise BackupError("Lunar Lander schema does not match its manifest.")


def _is_capturable_receipt_name(name: str, suffix: str) -> bool:
    """A receipt this tool will carry between platforms.

    `_write_result` builds a receipt's name from the door's own request
    filename, and a door on the POSIX target may legally call a request
    `foo\\bar.json`. The resulting receipt is a perfectly good file there and
    a path with a directory in it on Windows, so an archive must not contain
    one: capture and validation ask the same question here rather than capture
    taking a name that validation then refuses, which used to fail the whole
    backup over one door's odd filename.
    """
    return (name.endswith(suffix) and name not in {".", ".."}
            and "/" not in name and "\\" not in name)


def _door_outbound_receipts(directory: Path, kept: int) -> tuple[list[Path], int, int]:
    """One door's receipts, the newest `kept` of them, and what was left behind.

    Only what NetBBS itself wrote and can read back: a regular file named the
    way `_write_result` names one, within the size such a file has. A door
    runs as the BBS user and can put anything here, and the half-written
    `.part` of an interrupted write is already an ordinary case. None of that
    is node state, so it is left alone rather than captured or treated as
    corruption -- the same judgment `_is_content_addressed_name` makes about
    the blob tree -- but it is counted, so an archive never silently claims to
    hold more than it does.

    Returned as `(receipts, skipped, pruned)`: what the node discarded while
    this ran is a different fact about the archive from what was never a
    receipt, and reporting both as one number would describe a receipt this
    backup lost as a door's stray file.

    `kept` mirrors the door module's own retention rule instead of inventing a
    second one: anything past it is what the next drain would prune anyway.
    Enumeration stops well before that, at a multiple of it, and through
    `scandir` rather than `iterdir`: the latter orders a whole directory before
    any bound can apply, and a door is what fills this one.
    """
    from netbbs.doors.outbound import RESULT_SUFFIX

    receipts: list[tuple[float, str, Path]] = []
    skipped = pruned = 0
    limit = _DOOR_OUTBOUND_SCAN_FACTOR * kept
    try:
        with os.scandir(directory) as entries:
            for scanned, entry in enumerate(entries, 1):
                if scanned > limit:
                    raise BackupError(
                        f"Door outbound receipts at {directory} hold more than {limit} entries, "
                        f"where this node keeps {kept}. Receipts are disposable -- clear what a "
                        "door has left there, then retry.")
                path = Path(entry.path)
                try:
                    if (not _is_capturable_receipt_name(entry.name, RESULT_SUFFIX)
                            or entry.is_symlink() or not entry.is_file()
                            or entry.stat().st_size > _DOOR_OUTBOUND_MAX_RECEIPT_BYTES):
                        skipped += 1
                        continue
                    receipts.append((entry.stat().st_mtime, entry.name, path))
                except FileNotFoundError:
                    pruned += 1
                except OSError as exc:
                    raise BackupError(f"Cannot read door outbound receipt {path}: {exc}") from exc
    except (FileNotFoundError, NotADirectoryError):
        # `disable_outbound` releases a door's whole directory, and a SysOp
        # may switch a hook off while this backup runs. The same judgment the
        # copy below makes: what the node is discarding is not worth failing
        # an archive over.
        return [], 0, 0
    except OSError as exc:
        raise BackupError(f"Cannot read door outbound receipts at {directory}: {exc}") from exc
    # Oldest first out, exactly as `_prune_results` chooses what to keep, and
    # ordered here rather than by the filesystem: `scandir` promises no order.
    receipts.sort()
    skipped += max(0, len(receipts) - kept)
    return [path for _, _, path in receipts[-kept:]], skipped, pruned


def _capture_door_outbound(db_path: Path, destination: Path, checksums: dict) -> dict | None:
    """Capture every door's outbound receipts (issue #556).

    Called before the database snapshot: a `"posted"` receipt names a post
    that was committed before the receipt was written, so capturing receipts
    first guarantees the snapshot taken after them contains every post they
    name.

    Returns metadata whenever the node has a receipts root at all, even an
    empty one. Its presence in the manifest is what tells restore that this
    archive has an opinion about receipts, and "the node had none" is an
    opinion worth restoring: leaving a later generation's receipts in place
    would pair them with a database that never issued those posts.

    Live-safe, like the rest of this module: a receipt is written
    temp-then-rename, so a capture taken while a door is running never copies
    a half-written one, and a receipt a concurrent drain prunes between the
    listing and the copy is counted as pruned rather than failing the whole
    archive. What it is not is one instant: a SysOp who switches a hook off
    between this capture and the database snapshot leaves an archive whose
    receipts are a moment older than its snapshot, the same boundary the game
    components already draw. It is the direction that matters here, and it is
    the one this ordering fixes.

    A symlinked root is followed rather than reported absent -- doors reach it
    through the same symlink, and this is the SysOp's own placement of node
    state, exactly like a symlinked blob tree. (Restore then puts a real
    directory at the node path and preserves the link in the rollback
    generation, since it switches by rename like every other artifact.) A
    symlink *inside* it is a different thing and is still skipped: NetBBS
    never writes one there.
    """
    from netbbs.doors.outbound import RESULTS_KEPT

    root = _door_outbound_root_for(db_path)
    if not root.is_dir():
        return None
    resolved = destination.resolve()
    if resolved == root.resolve() or resolved.is_relative_to(root.resolve()):
        raise BackupError("A backup destination cannot be inside the door outbound receipts directory.")
    doors: list[Path] = []
    skipped = pruned = 0
    limit = _DOOR_OUTBOUND_SCAN_FACTOR * _DOOR_OUTBOUND_MAX_DOORS
    try:
        with os.scandir(root) as entries:
            for scanned, entry in enumerate(entries, 1):
                if scanned > limit:
                    raise BackupError(
                        f"Door outbound receipts at {root} hold more than {limit} entries. "
                        "Receipts are disposable -- remove what belongs to doors this node no "
                        "longer has, then retry.")
                try:
                    if (entry.is_dir() and not entry.is_symlink()
                            and _DOOR_ID_PATTERN.fullmatch(entry.name)):
                        doors.append(Path(entry.path))
                    else:
                        skipped += 1
                except FileNotFoundError:
                    # `disable_outbound` releases a door's whole directory, and
                    # a SysOp can do that between this listing and the metadata
                    # call it needs -- a `DirEntry` stats lazily. The per-door
                    # scan already treats that removal as harmless; failing the
                    # whole backup here would make the two disagree.
                    pruned += 1
    except OSError as exc:
        raise BackupError(f"Cannot read door outbound receipts at {root}: {exc}") from exc
    if len(doors) > _DOOR_OUTBOUND_MAX_DOORS:
        raise BackupError(
            f"Door outbound receipts cover more than {_DOOR_OUTBOUND_MAX_DOORS} doors at {root}. "
            "Receipts are disposable -- remove the directories belonging to doors this node no "
            "longer has, then retry.")
    output = destination / _DOOR_OUTBOUND_DIRNAME
    output.mkdir()
    captured = []
    for entry in sorted(doors, key=lambda path: (int(path.name), path.name)):
        receipts, ignored, gone = _door_outbound_receipts(entry, RESULTS_KEPT)
        skipped += ignored
        pruned += gone
        if not receipts:
            continue
        target = output / entry.name
        target.mkdir()
        names = []
        for path in receipts:
            captured_path = target / path.name
            try:
                shutil.copy2(path, captured_path)
            except FileNotFoundError:
                # A drain running while this backup does can prune a receipt
                # between the listing above and this copy. Losing a receipt
                # the node itself was discarding is the outcome a door already
                # expects; failing an entire archive over it is not. Only that
                # one failure, though -- an unreadable or unwritable receipt is
                # an incomplete archive presented as a complete one.
                captured_path.unlink(missing_ok=True)
                pruned += 1
                continue
            except OSError as exc:
                raise BackupError(f"Cannot capture door outbound receipt {path}: {exc}") from exc
            checksums[f"{_DOOR_OUTBOUND_DIRNAME}/{entry.name}/{path.name}"] = _sha256_of_file(captured_path)
            names.append(path.name)
        if not names:
            # No empty directory the manifest does not account for: the
            # component's own validator refuses one, and rightly.
            target.rmdir()
            continue
        captured.append({"key": entry.name, "source_path": str(entry), "receipts": sorted(names)})
    return {"version": 1, "doors": captured, "skipped": skipped, "pruned": pruned}


def _refuse_unlisted_entries(directory: Path, expected: set[str], what: str) -> None:
    """`directory` holds exactly `expected`, checked while enumerating it.

    An archive is operator-supplied and may be corrupt or hostile, so this
    never materializes a listing the manifest did not describe: the first name
    the manifest does not claim ends the scan, which bounds the work at what
    the manifest itself declares.
    """
    seen = set()
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name not in expected:
                    raise BackupError(f"{what} do not match their coverage manifest.")
                seen.add(entry.name)
    except OSError as exc:
        raise BackupError(f"Cannot read {what.lower()} at {directory}: {exc}") from exc
    if seen != expected:
        raise BackupError(f"{what} do not match their coverage manifest.")


def _validate_door_outbound_component(source: Path, manifest: dict) -> None:
    """Everything this component claims, checked before a live path moves.

    An archive is operator-supplied and its manifest is untrusted on restore,
    so names are checked for being plain filenames rather than paths, entries
    for being real files rather than links, and the tree for holding nothing
    the manifest does not list -- restore switches this directory in whole, so
    an unlisted file in the archive would land beside the node database.
    """
    from netbbs.doors.outbound import RESULT_SUFFIX

    metadata = manifest.get("door_outbound")
    root = source / _DOOR_OUTBOUND_DIRNAME
    if metadata is None:
        # A node database *named* `door-outbound` keeps that name in the
        # archive when this component is absent, exactly as the War Dialer
        # and Voidrunner components already allow for -- case-folded and
        # required to be the snapshot file itself, the shape the Voidrunner
        # validator already uses, because on a case-insensitive filesystem
        # `Door-Outbound` is this very entry.
        legacy_database = _database_filename_from_manifest(manifest).casefold() == _DOOR_OUTBOUND_DIRNAME
        if root.exists() and not (legacy_database and root.is_file()):
            raise BackupError("Door outbound component has no coverage manifest.")
        return
    if _database_filename_from_manifest(manifest).casefold() == _DOOR_OUTBOUND_DIRNAME:
        raise BackupError("Door outbound component collides with the database snapshot filename.")
    if (not isinstance(metadata, dict) or metadata.get("version") != 1
            or not isinstance(metadata.get("doors"), list)
            or len(metadata["doors"]) > _DOOR_OUTBOUND_MAX_DOORS
            or not root.is_dir() or root.is_symlink()):
        raise BackupError("Invalid door outbound coverage manifest.")
    expected_doors = set()
    for door in metadata["doors"]:
        if (not isinstance(door, dict) or not isinstance(door.get("key"), str)
                or not _DOOR_ID_PATTERN.fullmatch(door["key"]) or door["key"] in expected_doors
                or not isinstance(door.get("receipts"), list)
                or not 1 <= len(door["receipts"]) <= _DOOR_OUTBOUND_MAX_RECEIPTS):
            raise BackupError("Invalid door outbound receipt manifest.")
        expected_doors.add(door["key"])
        directory = root / door["key"]
        if not directory.is_dir() or directory.is_symlink():
            raise BackupError("Door outbound component is missing a door's receipt directory.")
        expected_names = set()
        for name in door["receipts"]:
            if not isinstance(name, str) or not _is_capturable_receipt_name(name, RESULT_SUFFIX):
                raise BackupError("Invalid door outbound receipt name in manifest.")
            receipt = directory / name
            if (not receipt.is_file() or receipt.is_symlink()
                    or receipt.stat().st_size > _DOOR_OUTBOUND_MAX_RECEIPT_BYTES):
                raise BackupError("Door outbound receipt is not a regular file within "
                                  f"{_DOOR_OUTBOUND_MAX_RECEIPT_BYTES} bytes: {receipt}")
            if f"{_DOOR_OUTBOUND_DIRNAME}/{door['key']}/{name}" not in manifest.get("checksums", {}):
                raise BackupError("Door outbound receipt has no checksum.")
            expected_names.add(name)
        _refuse_unlisted_entries(directory, expected_names, "Door outbound receipts")
    _refuse_unlisted_entries(root, expected_doors, "Door outbound directories")


def _bot_state_bytes(path: Path) -> bytes:
    from netbbs.bots.state import MAX_STATE_BYTES
    if path.is_symlink() or not path.is_file():
        raise BackupError("Bot state must be a regular file, not a symbolic link.")
    with path.open("rb") as stream:
        raw = stream.read(MAX_STATE_BYTES + 1)
    if len(raw) > MAX_STATE_BYTES:
        raise BackupError("Bot state exceeds 16 KiB.")
    try:
        value = json.loads(raw)
        json.dumps(value, allow_nan=False)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise BackupError("Bot state is not finite JSON.") from exc
    return raw


def _capture_bot_state(db_path: Path, destination: Path, checksums: dict) -> dict | None:
    """Only API-managed state, read atomically before the database snapshot.

    Caller ids in a reminder cannot be newer than the database taken after
    it. External programs' executables/caches are not part of the state API.
    """
    root = _bot_state_root_for(db_path)
    if root.is_symlink():
        raise BackupError("Bot state root must not be a symbolic link.")
    if not root.exists():
        return None
    if not root.is_dir():
        raise BackupError("Bot state root is not a directory.")
    if destination.resolve().is_relative_to(root.resolve()):
        raise BackupError("A backup destination cannot be inside the bot state directory.")
    output = destination / _BOT_STATE_DIRNAME
    output.mkdir()
    instances, seen = [], set()
    with os.scandir(root) as entries:
        for index, entry in enumerate(entries):
            if index >= _BOT_STATE_MAX_INSTANCES:
                raise BackupError("Bot state backup exceeds 64 instance directories; remove obsolete stores first.")
            if (not _BOT_STATE_NAME.fullmatch(entry.name) or entry.is_symlink()
                    or not entry.is_dir(follow_symlinks=False) or entry.name.casefold() in seen):
                raise BackupError("Invalid or case-colliding bot state directory.")
            seen.add(entry.name.casefold())
            state = Path(entry.path) / "state.json"
            if not state.exists() and not state.is_symlink():
                continue  # A new instance may never have stored a value.
            raw = _bot_state_bytes(state)
            saved = output / entry.name / "state.json"
            saved.parent.mkdir()
            saved.write_bytes(raw)
            checksums[f"{_BOT_STATE_DIRNAME}/{entry.name}/state.json"] = hashlib.sha256(raw).hexdigest()
            instances.append(entry.name)
    return {"version": 1, "instances": sorted(instances)}


def _validate_bot_state_component(source: Path, manifest: dict) -> None:
    metadata = manifest.get("bot_state")
    root = source / _BOT_STATE_DIRNAME
    database_named_component = _database_filename_from_manifest(manifest).casefold() == _BOT_STATE_DIRNAME
    if metadata is None:
        if (root.exists() or root.is_symlink()) and not (database_named_component and root.is_file() and not root.is_symlink()):
            raise BackupError("Bot state component has no coverage manifest.")
        return
    if database_named_component:
        raise BackupError("Bot state component collides with the database snapshot filename.")
    if (not isinstance(metadata, dict) or metadata.get("version") != 1
            or not isinstance(metadata.get("instances"), list)
            or len(metadata["instances"]) > _BOT_STATE_MAX_INSTANCES
            or root.is_symlink() or not root.is_dir()):
        raise BackupError("Invalid bot state coverage manifest.")
    names, folded = set(), set()
    for name in metadata["instances"]:
        if not isinstance(name, str) or not _BOT_STATE_NAME.fullmatch(name) or name.casefold() in folded:
            raise BackupError("Invalid bot state instance name.")
        names.add(name)
        folded.add(name.casefold())
        directory = root / name
        if directory.is_symlink() or not directory.is_dir():
            raise BackupError("Bot state instance must be a real directory.")
        _bot_state_bytes(directory / "state.json")
        if f"{_BOT_STATE_DIRNAME}/{name}/state.json" not in manifest.get("checksums", {}):
            raise BackupError("Bot state has no checksum.")
        _refuse_unlisted_entries(directory, {"state.json"}, "Bot state files")
    _refuse_unlisted_entries(root, names, "Bot state directories")


def _discard_incomplete_backup(destination: Path, exc: BaseException) -> None:
    """Remove the destination this run created; the caller re-raises `exc`.

    No prior backup is ever removed here: `create_backup` refuses a
    destination that already exists, so this only ever discards what this run
    made. Whatever stopped it (a rejected session, an unreadable file, a full
    disk) must leave the path free, or the retry the operator is about to make
    cannot use it either.
    """
    try:
        shutil.rmtree(destination)
    except OSError as cleanup:
        raise BackupError(f"{exc} Incomplete backup at {destination} could not be removed: {cleanup}. "
                          "Remove it manually before retrying.") from exc


def _make_private(archive: Path, manifest: dict) -> None:
    """Take every other user's access away from an archive's content (issue
    #1668): the directory's own mode no longer protects a copy made
    elsewhere. Captured door installations keep their modes, which their
    games may depend on."""
    if os.name != "posix":
        return
    kept = archive / _DOOR_INSTALLS_DIRNAME if manifest.get("door_installs") is not None else None
    for directory, subdirectories, files in os.walk(archive):
        here = Path(directory)
        if here == archive and kept is not None and kept.name in subdirectories:
            subdirectories.remove(kept.name)
        for path in (here, *(here / name for name in files)):
            if not path.is_symlink():
                path.chmod(stat.S_IMODE(path.stat().st_mode) & 0o700)


def _write_private(path: Path, text: str) -> None:
    path.touch(mode=0o600)
    path.write_text(text)


def create_backup(*, db_path: Path, identity_dir: Path, destination: Path,
                  voidrunner_save_dir: Path | None = None, trigger: str = "manual") -> Path:
    """
    Create a complete, self-contained backup of one node's recoverable
    state at `destination` (created fresh -- refuses if it already
    exists, rather than silently merging into or overwriting a
    previous backup).

    Safe to run against a live, running node: the database step uses
    SQLite's own online backup API (`netbbs.selfupdate.
    snapshot_database`), the mutable managed-DNS credential set is checked
    against that database generation and retried if it moved, and every
    other artifact is either static once created or already rewritten via
    its own atomic-replace pattern --
    see the module docstring for the accepted exceptions (every banner/
    masthead singleton -- the welcome banner, the main-menu masthead,
    the logoff banner, both new-account banners, and the three submenu
    mastheads -- has no atomicity guarantee on its own writes; a backup
    landing mid-edit could capture a half-written one, purely cosmetic,
    no correctness consequence).

    The manifest's `checksums` (design doc §13.10, issue #75) cover
    every file captured *outside* the content-addressed `files/` tree
    -- the database snapshot, each identity file, the SSH host key, and
    every banner/masthead singleton. The blob tree needs no manifest
    entry at all:
    a blob's own path already *is* its claimed hash
    (`netbbs.files.storage`'s own layout), so restore verifies it by
    recomputing and comparing against the filename, not against
    anything recorded here.

    A stored file the database lists but the disk no longer has whole does
    not stop the backup; `stored_file_warnings` names it afterwards.

    `trigger` is `"manual"` or `"scheduled"` (issue #727). A scheduled run
    leaves its backup-history row to the scheduler, which records one
    outcome per run once retention has finished too.

    Returns `destination`.
    """
    if destination.exists():
        raise BackupError(f"backup destination already exists: {destination}")
    if not db_path.exists():
        raise BackupError(f"no database found at {db_path}")

    database_filename = _validate_database_filename(db_path.name)

    if voidrunner_save_dir is not None:
        # Not "node" (Codex review): the operator named this path, and an
        # archive that claims the node confirmed a directory it never
        # recorded defeats the point of writing the provenance down.
        game_source, game_source_provenance = voidrunner_save_dir.resolve(), "operator"
    else:
        game_source, game_source_provenance = voidrunner_save_directory(db_path)
    if destination.resolve().is_relative_to(game_source):
        raise BackupError("A backup destination cannot be inside the Voidrunner save directory.")
    from netbbs.doors.runtime import node_lunar_lander_dir

    if destination.resolve().is_relative_to(node_lunar_lander_dir(db_path)):
        # A restore moves that whole directory, backups and all.
        raise BackupError("A backup destination cannot be inside the Lunar Lander records directory.")
    destination.mkdir(mode=0o700, parents=True)

    checksums = {}
    try:
        game_metadata = _capture_voidrunner(game_source, destination, checksums)
        if game_metadata is not None:
            # Whether this component's source was the node's own answer or
            # this process's guess, recorded in the archive rather than
            # only in the terminal scrollback of whoever ran the command
            # (Codex review). A restore months later is exactly when
            # "was that the right directory?" becomes unanswerable.
            # Informational, and the manifest version stays 1: nothing
            # about the required shape changed, and both older readers
            # and this module's own validator ignore unknown keys.
            game_metadata["source_provenance"] = game_source_provenance
        war_metadata = _capture_war_dialer(db_path, destination, checksums)
        lunar_metadata = _capture_lunar_lander(db_path, destination, checksums)
        # Before the database snapshot, like the game components above and for
        # a related reason: a receipt must never name a post the snapshot
        # beside it does not contain (issue #556).
        receipt_metadata = _capture_door_outbound(db_path, destination, checksums)
        bot_metadata = _capture_bot_state(db_path, destination, checksums)
        door_metadata = _capture_door_installs(db_path, destination)
        # Also before the snapshot: a received file leaves its spool once the
        # database holds what it brought, so it is in one of the two.
        _capture_inbound_spools(_storage_root_for(db_path), destination / _FILES_DIRNAME)
        if ((game_metadata is not None and database_filename.casefold() == _VOIDRUNNER_DIRNAME)
                or (war_metadata is not None and database_filename.casefold() == _WAR_DIALER_DIRNAME)
                or (lunar_metadata is not None and database_filename.casefold() == _LUNAR_LANDER_DIRNAME)
                or (door_metadata is not None and database_filename.casefold() == _DOOR_INSTALLS_DIRNAME)
                or (receipt_metadata is not None and database_filename.casefold() == _DOOR_OUTBOUND_DIRNAME)
                or (bot_metadata is not None and database_filename.casefold() == _BOT_STATE_DIRNAME)):
            # The live custom filename remains valid. Only its archive name changes;
            # the manifest and explicit restore --db already separate those paths.
            database_filename = _LEGACY_DB_FILENAME
        _snapshot_database_and_managed_dns_credentials(db_path, destination, database_filename)
        checksums[database_filename] = _sha256_of_file(destination / database_filename)
        for credential_path in (
            _managed_dns_credential_path_for(db_path),
            _managed_dns_previous_credential_path_for(db_path),
            _managed_dns_transition_credential_path_for(db_path),
        ):
            captured_path = destination / credential_path.name
            if captured_path.exists():
                checksums[captured_path.name] = _sha256_of_file(captured_path)

        storage_root = _storage_root_for(db_path)
        if storage_root.is_dir():
            _capture_stored_files(storage_root, destination / _FILES_DIRNAME)
        stored_files = _check_stored_files(db_path, destination / database_filename, destination / _FILES_DIRNAME)

        if identity_dir.is_dir():
            shutil.copytree(identity_dir, destination / _IDENTITY_DIRNAME)
            identity_copy = destination / _IDENTITY_DIRNAME
            # Recursive since issue #624: retired signing keys live in a
            # subdirectory, and losing one loses mail sealed to it.
            for entry in sorted(identity_copy.rglob("*")):
                if entry.is_file():
                    relative = entry.relative_to(identity_copy).as_posix()
                    checksums[f"{_IDENTITY_DIRNAME}/{relative}"] = _sha256_of_file(entry)

        for extra_path in _extra_artifact_paths(db_path):
            if extra_path.exists():
                shutil.copy2(extra_path, destination / extra_path.name)
                checksums[extra_path.name] = _sha256_of_file(destination / extra_path.name)

        manifest = {
            "created_at": utc_now_iso(),
            "netbbs_version": __version__,
            "db_user_version": _read_user_version(db_path),
            "database_filename": database_filename,
            "source_db_path": str(db_path),
            "source_identity_dir": str(identity_dir),
            "checksums": checksums,
            "voidrunner": game_metadata,
            # Where this run *looked*, and whether the node told it where to
            # look -- recorded whether or not anything was found (Codex
            # review). A backup is live-safe, so the node may start while one
            # is running: a caller that re-resolves the location afterwards
            # can be told the service path by a database that recorded it
            # half a second ago, and report "no saves at" a directory nothing
            # ever opened. The capture-time answer is the only one that
            # describes this archive, so it travels with it.
            "voidrunner_source": {
                "directory": str(game_source),
                "provenance": game_source_provenance,
            },
            "war_dialer": war_metadata,
            "lunar_lander": lunar_metadata,
            "door_installs": door_metadata,
            "door_outbound": receipt_metadata,
            "bot_state": bot_metadata,
            "stored_files": stored_files,
        }
        # Checked against what was actually written.
        _validate_war_dialer_component(destination, manifest)
        _validate_lunar_lander_component(destination, manifest)
        _validate_door_outbound_component(destination, manifest)
        _validate_bot_state_component(destination, manifest)
        (destination / _MANIFEST_FILENAME).write_text(json.dumps(manifest, indent=2))
        _make_private(destination, manifest)
    except BaseException as exc:
        _discard_incomplete_backup(destination, exc)
        raise

    _record_backup_state(db_path, destination, trigger=trigger)
    return destination


def _stored_file_problems(destination: Path) -> list[dict]:
    """The missing and damaged files a backup's manifest records; none when
    the manifest can't be read or predates the record (issue #1620)."""
    try:
        return list(json.loads((destination / _MANIFEST_FILENAME).read_text())["stored_files"]["problems"])
    except (OSError, ValueError, KeyError, TypeError):
        return []


def stored_file_warnings(destination: Path, *, limit: int | None = None) -> list[str]:
    """What to tell the SysOp about files the backup just made at
    `destination` could not include: a summary, then at most `limit` files by
    name. Empty when it has them all."""
    problems = _stored_file_problems(destination)
    if not problems:
        return []
    one = len(problems) == 1
    lines = [f"{len(problems)} stored file{' is' if one else 's are'} missing or damaged on this node's disk. "
             f"The backup is without {'its' if one else 'their'} content."]
    shown = problems if limit is None else problems[:limit]
    lines.extend(f'"{sanitize_text(item["file"])}" in file area "{sanitize_text(item["area"])}": {item["state"]}'
                 for item in shown)
    if len(shown) < len(problems):
        lines.append(f"...and {len(problems) - len(shown)} more: "
                     f"python -m netbbs.backup verify --from {destination}")
    return lines


def backup_outcome(destination: Path) -> str:
    """How the finished backup at `destination` went, for the backup history."""
    count = len(_stored_file_problems(destination))
    return "succeeded" + (f"; {count} stored file{'' if count == 1 else 's'} missing or damaged" if count else "")


def _read_user_version(db_path: Path) -> int:
    connection = sqlite3.connect(str(db_path))
    try:
        return connection.execute("PRAGMA user_version").fetchone()[0]
    finally:
        connection.close()


def _record_backup_state(db_path: Path, destination: Path, *, trigger: str = "manual") -> None:
    """Best-effort: opening a full `Database` here (unlike the rest of
    this module) is deliberate, since `netbbs.config`'s key-value
    helpers need one -- but a failure to record this bookkeeping must
    never fail the backup that already genuinely succeeded above."""
    try:
        db = Database(db_path)
        try:
            created_at = utc_now_iso()
            with db.connection:
                db.connection.executemany(
                    """
                    INSERT INTO node_config (key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (
                        (_LAST_BACKUP_AT_CONFIG_KEY, created_at),
                        (_LAST_BACKUP_PATH_CONFIG_KEY, str(destination)),
                    ),
                )
            if trigger == "manual":
                record_operational_run(db, "backup", backup_outcome(destination), detail=str(destination))
        finally:
            db.close()
    except Exception:
        return


def get_last_backup_summary(db: Database) -> tuple[str | None, str | None]:
    """`(last_backup_at_iso, last_backup_path)`, either possibly `None`
    if no backup has ever been taken via `create_backup` on this node."""
    return get_config(db, _LAST_BACKUP_AT_CONFIG_KEY), get_config(db, _LAST_BACKUP_PATH_CONFIG_KEY)


def _validate_backup_source(source: Path, *, allow_migrate: bool) -> dict:
    """
    Full validation of a backup directory (design doc §13.10, issue
    #75) -- called *before* any live path is touched, and again
    (pointed at the staging copy, `allow_migrate=True` that time) after
    staging, to catch any corruption the staging copy itself might have
    introduced. Raises `BackupError` describing the specific problem
    found; returns the parsed manifest on success.

    `allow_migrate` controls whether the database snapshot is actually
    opened as a real `netbbs.storage.database.Database` (which applies
    any pending migration and so *mutates* the file) -- `False` for
    `source` itself, since a backup directory must stay byte-identical
    across repeated validation runs (a migrated-in-place snapshot would
    silently invalidate the manifest's own recorded checksum); `True`
    for the disposable staged copy, where migrating it forward as part
    of restore is actively desirable, not just tolerated. Either way,
    `PRAGMA integrity_check` and the schema-version-not-newer-than-this-
    build check (mirroring `Database._apply_migrations`'s own guard,
    without needing a full open to make it) always run.
    """
    manifest = _read_manifest(source)
    for problem in _backup_problems(source, manifest):
        raise BackupError(problem)
    if allow_migrate:
        try:
            Database(source / _database_filename_from_manifest(manifest)).close()
        except Exception as exc:
            raise BackupError(f"database snapshot could not be opened: {exc}") from exc
    for path, actual_hash in _damaged_stored_files(source / _FILES_DIRNAME):
        raise BackupError(
            f"blob {path} does not match its own content hash (expected {path.name}, "
            f"got {actual_hash}) -- backup is corrupt"
        )
    return manifest


def _read_manifest(source: Path) -> dict:
    manifest_path = source / _MANIFEST_FILENAME
    if not manifest_path.exists():
        raise BackupError(f"not a backup directory (no {_MANIFEST_FILENAME}): {source}")
    try:
        manifest = json.loads(manifest_path.read_text())
    except (OSError, ValueError) as exc:
        raise BackupError(f"could not read manifest at {manifest_path}: {exc}") from exc
    if not isinstance(manifest, dict) or not isinstance(manifest.get("checksums", {}), dict):
        raise BackupError(f"could not read manifest at {manifest_path}: not a backup manifest")
    _database_filename_from_manifest(manifest)
    return manifest


def _backup_problems(source: Path, manifest: dict) -> Iterator[str]:
    """Everything outside the stored files that makes a restore refuse this
    backup. A restore stops at the first; `verify_backup` lists them all.
    Changes nothing in `source`."""
    db_snapshot = source / _database_filename_from_manifest(manifest)
    if not db_snapshot.exists():
        yield f"backup is missing its database snapshot: {db_snapshot}"
    for validate in (_validate_voidrunner_component, _validate_war_dialer_component,
                     _validate_lunar_lander_component, _validate_door_outbound_component,
                     _validate_bot_state_component):
        try:
            validate(source, manifest)
        except (BackupError, OSError, sqlite3.Error) as exc:
            yield str(exc)

    for relative_name, expected_hash in manifest.get("checksums", {}).items():
        candidate = source / relative_name
        if not candidate.exists():
            yield f"backup is missing {relative_name!r}, listed in its own manifest"
            continue
        try:
            actual_hash = _sha256_of_file(candidate)
        except OSError as exc:
            yield f"{relative_name!r} cannot be read: {exc.strerror or exc}"
            continue
        if actual_hash != expected_hash:
            yield (
                f"checksum mismatch for {relative_name!r}: backup is corrupt or was modified "
                f"(expected {expected_hash}, got {actual_hash})"
            )

    if db_snapshot.exists():
        try:
            with contextlib.closing(_open_snapshot(db_snapshot)) as connection:
                integrity = connection.execute("PRAGMA integrity_check").fetchone()
                schema_version = connection.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.Error as exc:
            yield f"database snapshot cannot be read: {exc}"
        else:
            if integrity is None or integrity[0] != "ok":
                yield f"database snapshot failed PRAGMA integrity_check: {integrity}"
            if schema_version > len(MIGRATIONS):
                yield (
                    f"database snapshot's schema version ({schema_version}) is newer than this NetBBS "
                    f"build supports ({len(MIGRATIONS)}) -- restore it with a matching or newer build"
                )

    identity_in_backup = source / _IDENTITY_DIRNAME
    if identity_in_backup.is_dir():
        try:
            NodeIdentity.load(identity_in_backup)
        except NodeIdentityError as exc:
            yield f"backed-up node identity does not load cleanly: {exc}"


def _damaged_stored_files(files_root: Path) -> Iterator[tuple[Path, str]]:
    """Each stored file whose content is not what its name says, with the
    hash it has instead."""
    for path in sorted(files_root.rglob("*")):
        if not _is_content_addressed_name(path.name) or not path.is_file():
            continue
        try:
            actual_hash = _sha256_of_file(path)
        except OSError as exc:
            actual_hash = f"nothing readable: {exc.strerror or exc}"
        if actual_hash != path.name:
            yield path, actual_hash


@dataclass(frozen=True)
class BackupCheck:
    """What `verify_backup` found. `deleted_meanwhile` counts files that
    were deleted on the node while the backup was made: listed by its
    database, but no fault."""

    problems: list[str]
    files_listed: int
    deleted_meanwhile: int


def verify_backup(source: Path) -> BackupCheck:
    """Check a whole backup and list everything wrong with it (issue #1620):
    all a restore checks, and that every file the database lists is there,
    whole and unaltered. Changes nothing in `source`. Raises `BackupError`
    when `source` is no backup at all."""
    manifest = _read_manifest(source)
    problems = list(_backup_problems(source, manifest))
    files_root = source / _FILES_DIRNAME
    damaged = {path for path, _actual in _damaged_stored_files(files_root)}
    unnamed = set(damaged)

    snapshot = source / _database_filename_from_manifest(manifest)
    entries = []
    if snapshot.exists():
        try:
            entries = _file_entries(snapshot)
        except sqlite3.Error as exc:
            problems.append(f"the list of stored files cannot be read from the database: {exc}")
    recorded = manifest.get("stored_files")
    recorded = recorded.get("deleted_meanwhile") if isinstance(recorded, dict) else None
    excused = {item for item in recorded if isinstance(item, str)} if isinstance(recorded, list) else set()
    deleted_meanwhile = 0
    for entry in entries:
        path = entry.path_in(files_root)
        where = path.relative_to(source).as_posix()
        if path in damaged:
            unnamed.discard(path)
            size = path.stat().st_size
            detail = f"{size} bytes instead of {entry.size}" if size != entry.size else "its content was altered"
            problems.append(f"{entry} is damaged: {detail} ({where})")
        elif not path.is_file():
            if entry.sha256 in excused:
                deleted_meanwhile += 1
            else:
                problems.append(f"{entry} is missing ({where})")
    problems.extend(f"a stored file that no file area lists is damaged ({path.relative_to(source).as_posix()})"
                    for path in sorted(unnamed))
    return BackupCheck(problems, len(entries), deleted_meanwhile)


def _entries_without_content(source: Path) -> list[_FileEntry]:
    """The files a backup's database lists and the backup does not hold: a
    node restored from it lists them, and nobody can download them."""
    snapshot = source / _database_filename_from_manifest(_read_manifest(source))
    return [entry for entry in _file_entries(snapshot) if not entry.path_in(source / _FILES_DIRNAME).is_file()]


def _require_not_in_use(db_path: Path) -> None:
    try:
        connection = sqlite3.connect(str(db_path), timeout=0)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("ROLLBACK")
        finally:
            connection.close()
    except sqlite3.OperationalError as exc:
        raise BackupError(
            f"refusing to restore over {db_path}: it appears to be in use right now "
            "(could not acquire the database write lock) -- stop the node first"
        ) from exc


def _pid_file_path_for(db_path: Path) -> Path:
    """Mirrors this module's other derived-path helpers. Written by
    `netbbs.__main__` across every exit path (design doc §13.10, issue
    #75); read here to catch an idle-but-running node the transient
    write-lock probe (`_require_not_in_use`) cannot."""
    return db_path.parent / f"{db_path.stem}.pid"


def write_pid_file(db_path: Path) -> None:
    """Called once by `netbbs.__main__` right after its own `Database`
    opens successfully. Overwrites unconditionally -- a stale leftover
    from a previous unclean exit is exactly what this call replaces
    with the truth."""
    _pid_file_path_for(db_path).write_text(str(os.getpid()))


def remove_pid_file(db_path: Path) -> None:
    """Called by `netbbs.__main__` in the same `finally` block that
    already closes its `Database` on every exit path. Missing is not an
    error -- a startup failure before `write_pid_file` ever ran must
    not raise here."""
    _pid_file_path_for(db_path).unlink(missing_ok=True)


def _process_is_running(pid: int) -> bool:
    """Portable, best-effort liveness check. POSIX (design doc §2's
    actual deployment target) uses the standard signal-0 probe; Windows
    (this project's own dev/test environment, not a supported
    deployment target) shells out to `tasklist` rather than adding a
    `psutil` dependency for one narrow check. An undetermined result on
    an unanticipated platform returns `False` (assume not running)
    rather than blocking restore indefinitely on a platform quirk --
    the existing write-lock probe and the documented "stop the node
    first" operator precondition remain the backstops."""
    if pid == os.getpid():
        return True
    if os.name == "posix":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True  # exists, just owned by someone else
        return True
    try:
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True, timeout=5
        )
        return str(pid) in result.stdout
    except (OSError, subprocess.SubprocessError):
        return False


def _require_node_not_running(db_path: Path) -> None:
    """The primary "is this node's process still alive" check (design
    doc §13.10, issue #75) -- catches the idle-but-running case
    `_require_not_in_use`'s transient lock probe cannot. A PID file
    present but pointing at a dead process is treated as a stale
    leftover from an unclean exit, not a hard refusal -- the same
    "operator responsibility, not a load-bearing distributed lock"
    framing this module already applies to a second instance running
    on an entirely different machine."""
    pid = running_node_pid(db_path)
    if pid is not None:
        raise BackupError(
            f"refusing to restore over {db_path}: a node process (PID {pid}) appears to still "
            f"be running, per {_pid_file_path_for(db_path)} -- stop it first"
        )


def running_node_pid(db_path: Path) -> int | None:
    """The PID of the node process serving `db_path`, or `None` if none is running.

    Same best-effort reading as `_require_node_not_running`, for the other
    offline tools that must not act under a live node -- `python -m
    netbbs.admin rotate-key` (issue #624), whose running node would go on
    signing with the key being replaced.
    """
    pid_file = _pid_file_path_for(db_path)
    if not pid_file.exists():
        return None
    try:
        pid = int(pid_file.read_text().strip())
    except ValueError:
        return None
    return pid if _process_is_running(pid) else None


def _restore_state_path_for(db_path: Path) -> Path:
    return db_path.parent / _RESTORE_STATE_FILENAME


def _refuse_if_restore_in_progress(db_path: Path) -> None:
    state_path = _restore_state_path_for(db_path)
    if state_path.exists():
        raise BackupError(
            f"a previous restore did not complete cleanly -- state recorded at {state_path}; "
            "resolve it manually (check the staging/rollback directories it names) before "
            "starting a new restore"
        )


def _write_restore_state(state_path: Path, *, staging_dir: Path, rollback_dir: Path, pending: list[str],
                         external: dict | None = None) -> None:
    payload = json.dumps({
        "started_at": utc_now_iso(),
        "staging_dir": str(staging_dir),
        "rollback_dir": str(rollback_dir),
        "pending_artifacts": pending,
        "external_components": external or {},
    }, indent=2).encode("utf-8")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=state_path.parent, prefix=".restore-state-",
                                         suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, state_path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _restore_switch_plan(
    staging_dir: Path, db_path: Path, identity_dir: Path, database_filename: str,
) -> list[tuple[str, Path | None, Path]]:
    """`(name, staged_path, live_path)` for every artifact this backup
    actually contains, in the same DB/files/identity/extras order
    `create_backup` captures them (design doc §13.4's own ordering
    reasoning) -- SSH host key and artwork take the restored database's
    name, and anything a future `create_backup` adds restores generically,
    keeping its filename."""
    plan: list[tuple[str, Path, Path]] = [("db", staging_dir / database_filename, db_path)]

    staged_files = staging_dir / _FILES_DIRNAME
    if staged_files.is_dir():
        plan.append(("files", staged_files, _storage_root_for(db_path)))

    staged_identity = staging_dir / _IDENTITY_DIRNAME
    if staged_identity.is_dir():
        plan.append(("identity", staged_identity, identity_dir))

    # Absence is a generation too: never leave newer reminders next to an
    # older database, including archives made before bots were supported.
    staged_bots = staging_dir / _BOT_STATE_DIRNAME
    plan.append((_BOT_STATE_DIRNAME, staged_bots if staged_bots.is_dir() else None,
                 _bot_state_root_for(db_path)))

    # The same for Lunar Lander's records (issue #1542): they name user IDs,
    # so an archive without them moves newer ones aside rather than leaving
    # them beside a database that may never have issued those IDs.
    from netbbs.doors.runtime import node_lunar_lander_dir

    staged_lunar = staging_dir / _LUNAR_LANDER_DIRNAME
    plan.append((_LUNAR_LANDER_DIRNAME, staged_lunar if staged_lunar.is_dir() else None,
                 node_lunar_lander_dir(db_path)))

    # Planned whether or not this archive has the component (issue #556):
    # a point-in-time restore must restore the absence of receipts too, or a
    # later generation's receipts survive beside an older database and claim
    # post IDs it never issued. `is_dir()` settles the one archive where this
    # name is not the component -- a node database called `door-outbound`,
    # kept under that name when nothing was captured.
    staged_receipts = staging_dir / _DOOR_OUTBOUND_DIRNAME
    live_receipts = _door_outbound_root_for(db_path)
    if db_path.name.casefold() == _DOOR_OUTBOUND_DIRNAME:
        # A node database named `door-outbound` occupies the exact path its
        # own receipts would live at, so that node has none and cannot have
        # any -- but planning the artifact anyway would rename the database
        # this restore just put there into the rollback directory. Decided by
        # name rather than by comparing the two paths: on a case-insensitive
        # filesystem `Door-Outbound` is that same path while `==` says it is
        # not, and neither path need exist yet when this plan is built.
        if staged_receipts.is_dir():
            raise BackupError(
                "This backup carries door outbound receipts, which live at the same path as a "
                f"database named {db_path.name!r}. Restore the database under another name.")
    else:
        plan.append((_DOOR_OUTBOUND_DIRNAME,
                     staged_receipts if staged_receipts.is_dir() else None,
                     live_receipts))

    # The host key and artwork carry the name of the database they were
    # captured beside. The node looks for them under the name it is restored
    # as, so match on what follows that name (issue #1618).
    by_ending = {path.name[len(db_path.stem):]: path for path in _extra_artifact_paths(db_path)}
    for entry in sorted(staging_dir.iterdir()):
        if entry.name in (*_RESERVED_BACKUP_ENTRIES, _VOIDRUNNER_DIRNAME, _WAR_DIALER_DIRNAME,
                          _LUNAR_LANDER_DIRNAME, _DOOR_OUTBOUND_DIRNAME, _BOT_STATE_DIRNAME,
                          database_filename):
            continue
        if entry.name.endswith((".managed-dns-snapshot-wal", ".managed-dns-snapshot-shm")):
            continue  # left in backups made before issue #1620
        if entry.is_file():
            live_path = next(
                (path for ending, path in by_ending.items() if entry.name.endswith(ending)),
                db_path.parent / entry.name,
            )
            if entry.name.endswith("_managed_dns_credential"):
                live_path = _managed_dns_credential_path_for(db_path)
            elif entry.name.endswith("_managed_dns_previous_credential"):
                live_path = _managed_dns_previous_credential_path_for(db_path)
            elif entry.name.endswith("_managed_dns_credential_transition"):
                live_path = _managed_dns_transition_credential_path_for(db_path)
            plan.append((entry.name, entry, live_path))

    for credential_path in (
        _managed_dns_credential_path_for(db_path),
        _managed_dns_previous_credential_path_for(db_path),
        _managed_dns_transition_credential_path_for(db_path),
    ):
        if not any(live_path == credential_path for _, _, live_path in plan):
            # Point-in-time restore must also restore absence: no newer
            # credential-generation artifact may survive over the snapshot.
            plan.append((credential_path.name, None, credential_path))

    _refuse_overlapping_live_paths(plan)
    return plan


def _overlap_key(path: Path) -> Path:
    """`path` as the strictest filesystem would read it, for comparison only.

    Case-folded as well as `normcase`d: `Door-Outbound` is the derived
    receipts path on a case-insensitive filesystem, `resolve()` keeps whatever
    spelling it was given, and neither target need exist yet when a plan is
    built -- so nothing about the live paths can settle this. Two targets that
    differ only in case are refused even where they could coexist, the same
    conservative answer the database's own name already gets.
    """
    return Path(os.path.normcase(str(path)).casefold())


def _refuse_overlapping_live_paths(plan: list[tuple[str, Path | None, Path]]) -> None:
    """No two artifacts may restore onto the same live path, or into each other.

    Every live path is derived from `db_path` except `identity_dir`, which the
    caller supplies and nothing checks against the rest. A node pointed at its
    own receipts root or blob tree for identity would have had its keys
    switched aside by whichever artifact is planned after them, and the restore
    would have reported success. The artifacts are independent, so "the last
    one wins" is never the answer; refuse before the first switch instead.
    """
    seen: list[tuple[str, Path, Path]] = []
    for name, _staged_path, live_path in plan:
        resolved = live_path.resolve()
        key = _overlap_key(resolved)
        for other_name, other_key, other in seen:
            if key == other_key or key.is_relative_to(other_key) or other_key.is_relative_to(key):
                raise BackupError(
                    f"Restore targets overlap: {name!r} at {resolved} and {other_name!r} at "
                    f"{other} cannot both be restored. Give the node's database, identity "
                    "directory and derived paths separate locations.")
        seen.append((name, key, resolved))


class _SwitchRollbackError(BackupError):
    """The failing artifact could not be put back; retain the restore journal."""


def _game_data_entries(directory: Path) -> list[Path]:
    """Keep the directory and lock inodes stable while maintenance excludes play."""
    return [path for path in sorted(directory.iterdir())
            if path.name != ".maintenance.lock" and not re.fullmatch(r"\.[0-9]+\.lock", path.name)]


def _switch_game(staged_path: Path, live_path: Path, rollback_dir: Path) -> None:
    # One at a time: `mode` applies to the last directory only.
    rollback_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    old = rollback_dir / "voidrunner"
    old.mkdir(mode=0o700)
    live_path.mkdir(parents=True, exist_ok=True)
    moved = []
    try:
        for source, destination in [(path, old / path.name) for path in _game_data_entries(live_path)] + [
                (path, live_path / path.name) for path in _game_data_entries(staged_path)]:
            source.rename(destination)
            moved.append((source, destination))
    except Exception:
        try:
            for source, destination in reversed(moved):
                destination.rename(source)
        except Exception as exc:
            raise _SwitchRollbackError("Could not roll back failing Voidrunner data switch.") from exc
        raise


def _switch_one(name: str, staged_path: Path | None, live_path: Path, rollback_dir: Path) -> None:
    """Roll back even the artifact whose second rename failed."""
    if name == "voidrunner":
        _switch_game(staged_path, live_path, rollback_dir)
        return
    moved = False
    if live_path.exists() or live_path.is_symlink():
        # `exists()` follows links, so a dangling one is invisible to it --
        # and switching absence over a dangling link would leave it in place
        # for its target to come back to, holding a generation this restore
        # replaced.
        rollback_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        live_path.rename(rollback_dir / name)
        moved = True
    try:
        if staged_path is not None:
            if name == _LUNAR_LANDER_DIRNAME:
                # `<db>.doors/` need not exist yet on a fresh target.
                live_path.parent.mkdir(parents=True, exist_ok=True)
            staged_path.rename(live_path)
    except Exception:
        if moved:
            try:
                (rollback_dir / name).rename(live_path)
            except Exception as exc:
                raise _SwitchRollbackError(f"Could not roll back failing artifact {name}.") from exc
        raise


def _rollback_switched(switched: list[tuple[str, Path | None, Path]], rollback_dir: Path) -> None:
    """Best-effort undo for whatever `_switch_one` already completed,
    in reverse order -- the staged content already switched into
    `live_path` is simply discarded (the original backup at `source` is
    never touched by any of this, so nothing is lost); the previous
    generation is renamed back from `rollback_dir`."""
    for name, _staged_path, live_path in reversed(switched):
        if name == "voidrunner":
            for path in _game_data_entries(live_path):
                path.rename(_staged_path / path.name)
            for path in _game_data_entries(rollback_dir / name):
                path.rename(live_path / path.name)
            continue
        if live_path.is_dir() and not live_path.is_symlink():
            shutil.rmtree(live_path)
        elif live_path.exists() or live_path.is_symlink():
            live_path.unlink()
        rolled_back = rollback_dir / name
        if rolled_back.exists() or rolled_back.is_symlink():
            # `exists()` follows links here too, and a previous generation
            # that was a dangling link is still the previous generation.
            rolled_back.rename(live_path)


def _parse_war_dialer_destinations(values: list[str] | None) -> dict[str, Path] | None:
    if values is None:
        return None
    result = {}
    for value in values:
        key, separator, path = value.partition("=")
        if not separator or not is_ascii_number(key) or not path.strip() or key in result:
            raise BackupError("War Dialer destinations must be unique KEY=PATH entries.")
        result[key] = Path(path)
    return result


def _war_dialer_restore_targets(source: Path, manifest: dict, destinations, protected_paths: list[Path]) -> dict[str, Path]:
    metadata = manifest.get("war_dialer")
    if metadata is None:
        if destinations is not None:
            raise BackupError("This backup has no War Dialer component; no world will be changed.")
        return {}
    keys = {world["key"] for world in metadata["worlds"]}
    if isinstance(destinations, Path) and len(keys) == 1:
        destinations = {next(iter(keys)): destinations}
    if not isinstance(destinations, dict) or set(destinations) != keys:
        raise BackupError("Specify --war-dialer-to KEY=PATH for every archived world: " + ", ".join(sorted(keys)))
    result = {}
    claimed_paths = []
    for key in sorted(keys):
        target = Path(destinations[key]).expanduser().resolve()
        footprint = [Path(str(target) + suffix) for suffix in ("", "-wal", "-shm", "-journal", ".sessions")]
        for protected in [*protected_paths, *claimed_paths]:
            protected = protected.resolve()
            for candidate in footprint:
                if candidate.is_relative_to(protected) or protected.is_relative_to(candidate):
                    raise BackupError("War Dialer restore destination overlaps another world, sidecar, component or backup path.")
        claimed_paths.extend(footprint)
        if target.exists():
            _inspect_war_dialer(target, metadata["owner"])
        result[key] = target
    return result


def restore_backup(*, source: Path, db_path: Path, identity_dir: Path,
                   voidrunner_to: Path | None = None,
                   war_dialer_to: Path | dict[str, Path] | None = None) -> Path | None:
    """
    Restore a backup created by `create_backup` into `db_path`/
    `identity_dir` (and their derived sibling paths) -- staged and
    validated (design doc §13.10, issue #75), never by copying directly
    onto a live path.

    Sequence: (1) fully validate `source` -- manifest, checksums,
    database integrity/schema-version/opens cleanly, content-addressed
    blob tree self-check, identity actually loads -- before touching
    anything live; (2) refuse if `db_path` is in active use right now
    (`_require_not_in_use`) or a node process still appears to be
    running per its PID file (`_require_node_not_running`, catching the
    idle case the lock probe alone can't); (3) refuse if a previous
    restore didn't complete cleanly rather than starting a second one
    over it; (4) stage a full copy of `source` next to `db_path` and
    re-validate the staged copy; (5) switch each artifact into place
    with an atomic rename, recording progress in a state file as it
    goes; (6) on any single switch failure, best-effort roll back
    everything already switched and re-raise -- recovering the previous
    generation automatically in the common case, or leaving the state
    file as an explicit, non-silent record if the rollback itself also
    fails.

    Returns the rollback directory holding the previous generation's
    artifacts, or `None` if there was nothing live to preserve (a fresh
    target). Never deleted automatically on success -- an explicit
    operator/cron cleanup step, the same boundary `create_backup`'s own
    deferred-retention list already draws.

    Restoration always resumes the same node identity; there is still
    no supported way to run an old and a restored instance
    simultaneously -- a second instance of the same identity already
    running on a *different* machine remains an accepted, documented
    operator responsibility no PID file on this machine can catch.
    """
    manifest = _validate_backup_source(source, allow_migrate=False)
    if manifest.get("war_dialer") is None:
        node = db_path.resolve()
        existing_worlds = (_war_dialer_sources(node) if node.exists() else
                           [path for path in [node.parent / (node.name + ".doors") / "war-dialer.db"] if path.exists()])
        if existing_worlds:
            raise BackupError("This archive does not cover existing War Dialer worlds. Preserve the current node and worlds, "
                              "then move uncovered worlds and their sidecars aside before restoring this legacy archive. "
                              "Do not reattach them without verifying the restored user-ID namespace.")
    has_game = manifest.get("voidrunner") is not None
    target = None
    if has_game:
        if voidrunner_to is None:
            raise BackupError("This backup contains Voidrunner careers; specify --voidrunner-to for the restored service.")
        target = voidrunner_to.resolve()
        protected_paths = [source, db_path, identity_dir, _storage_root_for(db_path),
                           _restore_state_path_for(db_path), _pid_file_path_for(db_path)]
        protected_paths.extend(_extra_artifact_paths(db_path))
        protected_paths.extend(_runtime_reserved_paths(db_path))
        protected_paths.extend(Path(str(db_path) + suffix) for suffix in ("-wal", "-shm", "-journal"))
        protected_paths.extend(live for _, _, live in _restore_switch_plan(
            source, db_path, identity_dir, _database_filename_from_manifest(manifest)))
        for protected_path in protected_paths:
            protected = protected_path.resolve()
            if target.is_relative_to(protected) or protected.is_relative_to(target):
                raise BackupError("Voidrunner restore target overlaps node or backup paths.")
        if target.exists():
            if not target.is_dir():
                raise BackupError("Voidrunner restore destination is not a directory.")
            _voidrunner_files(target)  # Refuse unrelated data before any live switch.
    elif voidrunner_to is not None:
        raise BackupError("This backup has no Voidrunner component; its save directory will not be changed.")
    war_protected = [source, db_path, identity_dir, _storage_root_for(db_path),
                     _restore_state_path_for(db_path), _pid_file_path_for(db_path),
                     *_extra_artifact_paths(db_path), *_runtime_reserved_paths(db_path)]
    war_protected.extend(Path(str(db_path) + suffix) for suffix in ("-wal", "-shm", "-journal"))
    war_protected.extend(live for _, _, live in _restore_switch_plan(
        source, db_path, identity_dir, _database_filename_from_manifest(manifest)))
    if target:
        war_protected.append(target)
    war_targets = _war_dialer_restore_targets(source, manifest, war_dialer_to, war_protected)
    if db_path.exists():
        _require_not_in_use(db_path)
    from netbbs.doors.runtime import LUNAR_LANDER_RECORDS, node_lunar_lander_dir

    live_records = node_lunar_lander_dir(db_path) / LUNAR_LANDER_RECORDS
    if live_records.is_file() and not live_records.is_symlink():
        # The door has no maintenance lock; its write lock is the only sign
        # a game is still running against these records. A file SQLite cannot
        # read as a database is not one a game holds; the restore moves it
        # into the rollback generation like any other live records.
        try:
            _require_not_in_use(live_records)
        except sqlite3.DatabaseError:
            pass
    _require_node_not_running(db_path)
    _refuse_if_restore_in_progress(db_path)

    token = secrets.token_hex(6)
    staging_dir = db_path.parent / f"{_RESTORE_STAGING_PREFIX}{token}"
    rollback_dir = db_path.parent / f"{_RESTORE_ROLLBACK_PREFIX}{token}"
    state_path = _restore_state_path_for(db_path)
    game_stage = target.parent / f".{target.name}.netbbs-stage-{token}" if target else None
    game_rollback = target.parent / f".{target.name}.netbbs-rollback-{token}" if target else None
    external = ({"voidrunner": {"target": str(target), "staging": str(game_stage),
                                  "rollback": str(game_rollback)}} if target else {})

    war_stages = {key: path.parent / f".{path.name}.netbbs-stage-{token}" for key, path in war_targets.items()}
    war_rollbacks = {key: path.parent / f".{path.name}.netbbs-rollback-{token}" for key, path in war_targets.items()}
    external.update({"war-dialer-" + key: {"target": str(path), "staging": str(war_stages[key]),
                                          "rollback": str(war_rollbacks[key])}
                     for key, path in war_targets.items()})

    def component_rollback(name):
        if name.startswith("war-dialer-"):
            return war_rollbacks[name.split("-")[2]]
        return game_rollback if name == "voidrunner" else rollback_dir

    with contextlib.ExitStack() as leases:
        for path in war_targets.values():
            leases.enter_context(_war_dialer_maintenance(path))
            if path.exists():
                _require_not_in_use(path)
        if target:
            leases.enter_context(_voidrunner_maintenance(target))
        staging_dir.mkdir(mode=0o700, parents=True)
        try:
            # `door-installs` is capture-only: restore never writes it back,
            # so staging it buys nothing and costs plenty. It also actively
            # breaks restore -- the archive stores symlinks as symlinks, and
            # this copy follows them by default, so one dangling absolute link
            # inside a game installation would fail an otherwise valid node
            # restore, and a live one would drag unrelated host data into
            # staging. Excluded at the archive root only.
            # Only when the manifest says this archive actually has the
            # capture-only component. A node whose database is *named*
            # `door-installs` keeps that basename when no installations were
            # captured, and skipping it unconditionally would drop the
            # database snapshot and make a good backup unrestorable.
            skip = ({_DOOR_INSTALLS_DIRNAME}
                    if manifest.get("door_installs") is not None else set())
            # Entry by entry: copying the archive as a whole would give
            # staging the archive's mode, and an older one may be open to
            # everyone.
            for entry in source.iterdir():
                if entry.name in skip:
                    continue
                if entry.is_dir():
                    shutil.copytree(entry, staging_dir / entry.name)
                else:
                    shutil.copy2(entry, staging_dir / entry.name)
            staged_manifest = _validate_backup_source(staging_dir, allow_migrate=True)
            _make_private(staging_dir, {})  # an archive from before it was private
            plan = _restore_switch_plan(staging_dir, db_path, identity_dir,
                                        _database_filename_from_manifest(staged_manifest))
            if target:
                game_stage.mkdir(mode=0o700, parents=True)
                shutil.copytree(staging_dir / _VOIDRUNNER_DIRNAME, game_stage, dirs_exist_ok=True)
                # Verify the final filesystem-local staging copy too.
                for relative in staged_manifest["voidrunner"]["files"]:
                    if _sha256_of_file(game_stage / relative) != staged_manifest["checksums"][f"voidrunner/{relative}"]:
                        raise BackupError("Voidrunner local staging checksum mismatch.")
                plan.append(("voidrunner", game_stage, target))
            for key, path in war_targets.items():
                staged = war_stages[key]
                staged.touch(mode=0o600, exist_ok=False)
                shutil.copy2(staging_dir / _WAR_DIALER_DIRNAME / (key + ".db"), staged)
                expected_hash = staged_manifest["checksums"][f"{_WAR_DIALER_DIRNAME}/{key}.db"]
                if _sha256_of_file(staged) != expected_hash:
                    raise BackupError("War Dialer local staging checksum mismatch.")
                _inspect_war_dialer(staged, staged_manifest["war_dialer"]["owner"])
                # Preserve a live world's WAL generation in the rollback set;
                # it must never be replayed against the restored snapshot.
                for suffix in ("-wal", "-shm", "-journal"):
                    plan.append(("war-dialer-" + key + suffix, None, Path(str(path) + suffix)))
                plan.append(("war-dialer-" + key, staged, path))
            _write_restore_state(state_path, staging_dir=staging_dir, rollback_dir=rollback_dir,
                                 pending=[name for name, _, _ in plan], external=external)
            switched = []
            for name, staged_path, live_path in plan:
                try:
                    _switch_one(name, staged_path, live_path, component_rollback(name))
                    switched.append((name, staged_path, live_path))
                    remaining = [n for n, _, _ in plan if n not in {item[0] for item in switched}]
                    _write_restore_state(state_path, staging_dir=staging_dir, rollback_dir=rollback_dir,
                                         pending=remaining, external=external)
                except _SwitchRollbackError as exc:
                    raise BackupError(f"Restore switch and rollback failed; see {state_path} for manual recovery.") from exc
                except Exception as exc:
                    try:
                        for entry in reversed(switched):
                            root = component_rollback(entry[0])
                            _rollback_switched([entry], root)
                    except Exception:
                        raise BackupError(f"Restore and automatic rollback failed; see {state_path} for manual recovery.") from exc
                    state_path.unlink(missing_ok=True)
                    raise BackupError(f"restore failed while switching {name!r}, automatically rolled back to "
                                      f"the previous generation: {exc}") from exc
            if war_targets:
                try:
                    rollback_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                    _write_private(rollback_dir / "war-dialer-rollback.json", json.dumps(
                        {name: value for name, value in external.items() if name.startswith("war-dialer-")}, indent=2))
                except OSError as exc:
                    raise BackupError(f"Restored data is in place, but rollback metadata could not be written; "
                                      f"see {state_path} before restarting.") from exc
            if game_rollback and game_rollback.exists():
                try:
                    rollback_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                    _write_private(rollback_dir / "voidrunner-rollback.json", json.dumps(external["voidrunner"], indent=2))
                except OSError as exc:
                    raise BackupError(f"Restored data is in place, but rollback metadata could not be written; "
                                      f"see {state_path} for manual recovery before restarting.") from exc
        finally:
            if not state_path.exists():
                # On unresolved failure, retain staging named by the journal.
                for path in war_stages.values():
                    path.unlink(missing_ok=True)
                for path in (staging_dir, game_stage):
                    if path is not None and path.exists():
                        shutil.rmtree(path, ignore_errors=True)
        state_path.unlink(missing_ok=True)
        for path in war_stages.values():
            path.unlink(missing_ok=True)
        for path in (staging_dir, game_stage):
            if path is not None and path.exists():
                shutil.rmtree(path, ignore_errors=True)
    return rollback_dir if rollback_dir.exists() else None


# -- CLI ---------------------------------------------------------------

_DEFAULT_DB_PATH = Path("netbbs.db")
_DEFAULT_IDENTITY_DIR = Path("netbbs_identity")


def _verify_command(source: Path) -> None:
    try:
        check = verify_backup(source)
    except (BackupError, OSError) as exc:
        raise SystemExit(terminal_wrapped(f"verify failed: {exc}", stream=sys.stderr)) from exc
    for problem in check.problems:
        print_wrapped(f"- {sanitize_text(problem)}")
    if check.deleted_meanwhile:
        one = check.deleted_meanwhile == 1
        print_wrapped(f"Not a fault: {check.deleted_meanwhile} listed file{' was' if one else 's were'} deleted on the "
                      f"node while this backup was made, so {'its' if one else 'their'} content is not in it.")
    if check.problems:
        count = len(check.problems)
        raise SystemExit(terminal_wrapped(
            f"verify failed: {count} problem{'' if count == 1 else 's'} in {source}", stream=sys.stderr))
    print_wrapped(f"Backup at {source} is good: the database, every checksum, and the content of "
                  f"{check.files_listed - check.deleted_meanwhile} listed "
                  f"file{'' if check.files_listed - check.deleted_meanwhile == 1 else 's'}.")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m netbbs.backup", description="Back up, verify or restore a NetBBS node's recoverable state."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    create_parser = subparsers.add_parser("create", help="Create a new backup.")
    create_parser.add_argument(
        "--db", type=Path, default=_DEFAULT_DB_PATH, help=f"path to the node's database file (default: {_DEFAULT_DB_PATH})"
    )
    create_parser.add_argument(
        "--identity-dir", type=Path, default=_DEFAULT_IDENTITY_DIR,
        help=f"path to the node's identity directory (default: {_DEFAULT_IDENTITY_DIR})",
    )
    create_parser.add_argument("--to", type=Path, required=True, dest="destination", help="backup destination directory (must not already exist)")

    restore_parser = subparsers.add_parser("restore", help="Restore from a backup.")
    restore_parser.add_argument("--from", type=Path, required=True, dest="source", help="backup directory created by 'create'")
    restore_parser.add_argument(
        "--db", type=Path, default=_DEFAULT_DB_PATH, help=f"path to restore the database to (default: {_DEFAULT_DB_PATH})"
    )
    restore_parser.add_argument(
        "--identity-dir", type=Path, default=_DEFAULT_IDENTITY_DIR,
        help=f"path to restore the identity directory to (default: {_DEFAULT_IDENTITY_DIR})",
    )

    create_parser.add_argument("--voidrunner-save-dir", type=Path,
                               help="Voidrunner source directory (default: service environment or home default)")
    restore_parser.add_argument("--voidrunner-to", type=Path,
                                help="explicit destination for backed-up Voidrunner careers")
    restore_parser.add_argument("--war-dialer-to", action="append", metavar="KEY=PATH",
                                help="explicit destination for each War Dialer world key shown by create")
    verify_parser = subparsers.add_parser(
        "verify", help="Check that a backup is complete and undamaged. Changes nothing.")
    verify_parser.add_argument("--from", type=Path, required=True, dest="source",
                               help="backup directory created by 'create'")
    args = parser.parse_args(argv)

    if args.command == "verify":
        _verify_command(args.source)
    elif args.command == "create":
        try:
            destination = create_backup(db_path=args.db, identity_dir=args.identity_dir, destination=args.destination,
                                        voidrunner_save_dir=args.voidrunner_save_dir)
        except (BackupError, OSError, sqlite3.Error) as exc:
            raise SystemExit(terminal_wrapped(f"backup failed: {exc}", stream=sys.stderr)) from exc
        print_wrapped(f"Backup created at {destination}")
        for index, line in enumerate(stored_file_warnings(destination)):
            print_wrapped(f"  {line}" if index else f"WARNING: {line}")
        war = json.loads((destination / _MANIFEST_FILENAME).read_text()).get("war_dialer")
        for world in war["worlds"] if war else []:
            print_wrapped(f"War Dialer world {world['key']}: included {world['source_path']}.")
        lunar = json.loads((destination / _MANIFEST_FILENAME).read_text()).get("lunar_lander")
        if lunar is not None:
            print_wrapped(f"Lunar Lander: included pilot records from {lunar['source_path']}.")
        receipts = json.loads((destination / _MANIFEST_FILENAME).read_text()).get("door_outbound")
        if receipts is not None:
            total = sum(len(door["receipts"]) for door in receipts["doors"])
            doors = len(receipts["doors"])
            left = receipts.get("skipped") or 0
            gone = receipts.get("pruned") or 0
            print_wrapped(
                f"Door outbound: included {total} receipt{'' if total == 1 else 's'} for "
                f"{doors} door{'' if doors == 1 else 's'}."
                + (f" {left} other entr{'y' if left == 1 else 'ies'} left in place, not "
                   "receipts this node wrote." if left else "")
                + (f" {gone} receipt{'' if gone == 1 else 's'} the node pruned while this "
                   "backup ran." if gone else ""))
        created = json.loads((destination / _MANIFEST_FILENAME).read_text())
        coverage = created.get("voidrunner")
        # From the manifest this run just wrote, never a fresh lookup
        # (Codex review): the database is mutable and the node may have
        # started since, so asking again can describe a directory this
        # backup never inspected.
        looked_in = created.get("voidrunner_source") or {}
        source_directory = looked_in.get("directory", "(unrecorded)")
        provenance = looked_in.get("provenance", "guess")
        if coverage is not None and provenance != "guess":
            print_wrapped(f"Voidrunner: included {len(coverage['files'])} retained files from {source_directory}.")
        elif coverage is not None:
            # Codex review: the nastiest case of all, because it reads as
            # success. The node has recorded nothing, and the fallback
            # path *happens to exist* -- a SysOp who once ran a node from
            # their own shell before setting up the service has exactly
            # this directory, holding exactly the wrong careers. Captured
            # anyway rather than refused: on a single-user node with no
            # service account the guess is simply correct, and taking that
            # away would turn an upgrade into data loss. But it is never
            # allowed to read as a finding.
            print_wrapped(
                f"Voidrunner: included {len(coverage['files'])} retained files from {source_directory} "
                f"-- WARNING, GUESSED LOCATION."
            )
            print_wrapped(
                "  This node has recorded no save directory (it has not started since the version that "
                "records one), so that path came from this shell's own home directory. If the node runs "
                "with a different HOME -- examples/netbbs.rc sets it to the state directory -- these are "
                "not its careers. Start the node once, or re-run with --voidrunner-save-dir."
            )
        elif provenance != "guess":
            # The node named this directory, or the operator did. Either
            # way "nothing there" is a fact about the node rather than
            # about this shell.
            print_wrapped(f"Voidrunner: no saves at {source_directory}.")
        else:
            # Issue #555: the case that used to read exactly like the one
            # above and meant something entirely different. Nothing in the
            # database says where this node keeps its careers -- it has not
            # started since this version -- so the directory below was
            # derived from *this* process's home, which is not necessarily
            # the node's. Saying so is the whole point: the old wording
            # sent an operator away believing a rollback point was complete.
            print_wrapped(
                f"Voidrunner: NOT CAPTURED. This node has recorded no save directory (it has not "
                f"started since the version that records one), so {source_directory} was derived "
                f"from this shell's own home directory, and nothing is there."
            )
            print_wrapped(
                "  If the node runs with a different HOME -- examples/netbbs.rc sets it to the "
                "state directory -- this backup is missing every Voidrunner career. Start the node "
                "once, or re-run with --voidrunner-save-dir pointing at the node's own "
                ".netbbs/voidrunner_saves."
            )
    else:
        try:
            rollback_dir = restore_backup(source=args.source, db_path=args.db, identity_dir=args.identity_dir,
                                          voidrunner_to=args.voidrunner_to,
                                          war_dialer_to=_parse_war_dialer_destinations(args.war_dialer_to))
        except BackupError as exc:
            raise SystemExit(terminal_wrapped(f"restore failed: {exc}", stream=sys.stderr)) from exc
        print_wrapped(f"Restored {args.source} into {args.db} / {args.identity_dir}")
        lost = _entries_without_content(args.source)
        if lost:
            print_wrapped(f"WARNING: this backup lists {len(lost)} file{'' if len(lost) == 1 else 's'} it has no "
                          "content for. Nobody can download these from the restored node:")
            for entry in lost:
                print_wrapped(f"  {entry}")
        if json.loads((args.source / _MANIFEST_FILENAME).read_text()).get("lunar_lander") is not None:
            from netbbs.doors.runtime import node_lunar_lander_dir

            print_wrapped(f"Lunar Lander pilot records restored to {node_lunar_lander_dir(args.db)}.")
        if args.war_dialer_to:
            print_wrapped("War Dialer restored. MANUAL: configure each restored door's world path before restarting; "
                          "the source service must remain stopped. The archived node owns these user IDs.")
        if args.voidrunner_to is not None:
            from netbbs.doors.runtime import node_voidrunner_save_dir

            # The node's own directory needs no setting (issue #648); any other
            # place is one the restored service will not look unless told.
            if args.voidrunner_to.resolve() == node_voidrunner_save_dir(args.db):
                print_wrapped(f"Voidrunner restored to {args.voidrunner_to.resolve()}, the node's own save "
                              "directory. Leave VOIDRUNNER_SAVE_DIR unset for the restored service.")
            else:
                print_wrapped(f"Voidrunner restored to {args.voidrunner_to.resolve()}. MANUAL: configure the restored "
                              "service's VOIDRUNNER_SAVE_DIR to this directory before restarting.")
        if rollback_dir is not None:
            print_wrapped(
                f"Previous generation preserved at {rollback_dir} -- not deleted automatically, "
                "remove it yourself once you're satisfied the restore is good."
            )


if __name__ == "__main__":
    main()
