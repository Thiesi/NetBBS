"""
Filesystem-backed storage for uploaded file bytes.

Design doc §9: file areas are node-local in Phase 1, not synced across
NetBBS Link. Bytes live on the filesystem, not as SQLite blobs -- keeps
the database itself small and lets the filesystem handle what it's
already good at, rather than working against SQLite's blob-storage
overhead.

Laid out by content hash (sha256), sharded two hex characters deep to
avoid one huge flat directory (a well-worn content-addressable-storage
pattern -- e.g. git's own object store) -- `<root>/<aa>/<aabbccdd...>`. A
useful side effect, not the primary motivation: two uploads with
identical bytes share one stored blob regardless of filename, area, or
uploader, since the storage path is derived purely from content.

A file appears at that path whole or not at all (issue #1619): it is written
under `.incoming` and renamed. A node older than that rule may have left a
half-written file behind, so one already there is only trusted once its size
matches.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from pathlib import Path

from netbbs.storage.database import Database


def storage_root(db: Database) -> Path:
    """
    Filesystem root for this node's uploaded file bytes, derived from its
    database path -- keeps a node's data (DB + files) rooted at one
    predictable location without a separate config setting.
    """
    return db.path.parent / f"{db.path.stem}_files"


def compute_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def storage_path_for(db: Database, sha256: str) -> Path:
    return storage_root(db) / sha256[:2] / sha256


def store_bytes(db: Database, data: bytes) -> tuple[str, Path]:
    """
    Write `data` to content-addressed storage, returning its sha256 and
    the path it was written to.

    Writes nothing when identical content is already stored -- see
    `_reuse_stored_file`.

    For a caller that already has the complete content as one in-memory
    `bytes` object (dev scripts, most tests). A caller receiving content
    incrementally over the wire (GitHub issue #34's streaming Zmodem
    upload path) should use `new_incoming_temp_path`/
    `move_temp_file_into_storage` instead, so the full content is never
    held in memory here either.
    """
    sha256 = compute_sha256(data)
    path = storage_path_for(db, sha256)
    if not _reuse_stored_file(path, len(data)):
        temp_path = new_incoming_temp_path(db)
        try:
            temp_path.write_bytes(data)
            # On disk before the rename and before the caller's database row:
            # a received network file is dropped from its spool after this.
            with temp_path.open("r+b") as handle:
                os.fsync(handle.fileno())
            path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(temp_path, path)
        except BaseException:
            temp_path.unlink(missing_ok=True)
            raise
        sync_directory(path.parent)
    return sha256, path


def _reuse_stored_file(path: Path, size: int) -> bool:
    """Whether the content is already stored whole, so that `path` can be
    used as it is.

    Its modification time is renewed, because clean-up (`netbbs.files.gc`)
    spares recent files: one that lay unused for months would otherwise be
    deleted before its new database row exists. A file that can't be renewed
    (just deleted, or owned by another account) is not reused; the caller
    puts a fresh copy in its place.
    """
    try:
        if path.stat().st_size != size:
            return False
        os.utime(path)
    except OSError:
        return False
    return True


def sync_directory(directory: Path) -> None:
    """Make a rename into `directory` durable. Windows can't open a directory."""
    if os.name == "nt":
        return
    handle = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def _incoming_dir(db: Database) -> Path:
    """A staging subdirectory *inside* `storage_root` (GitHub issue
    #34), not the platform temp directory (`tempfile.gettempdir()`):
    `move_temp_file_into_storage` finishes with `Path.replace()`, an
    atomic rename that POSIX only guarantees within a single filesystem
    -- staging here, alongside the final content-addressed layout,
    guarantees that rename is always same-filesystem regardless of
    where the platform temp directory happens to be mounted (a real
    concern on this project's NetBSD deployment target, where `/tmp` is
    commonly its own `tmpfs`/`mfs` mount, separate from a node's data
    volume)."""
    return storage_root(db) / ".incoming"


def new_incoming_temp_path(db: Database) -> Path:
    """
    A fresh, not-yet-existing path under `_incoming_dir` for a caller to
    stream not-yet-hashed content into (GitHub issue #34) -- e.g.
    `netbbs.net.zmodem.receive_file`'s streaming receive path, via
    `netbbs.net.file_flow._handle_upload`. The filename itself carries
    no meaning (unlike the final content-addressed path, its location
    is arbitrary staging); a random UUID avoids any collision between
    concurrent uploads on the same node.
    """
    directory = _incoming_dir(db)
    directory.mkdir(parents=True, exist_ok=True)
    return directory / uuid.uuid4().hex


def move_temp_file_into_storage(db: Database, temp_path: Path, sha256: str) -> Path:
    """
    The streaming counterpart to `store_bytes`: places an already-
    written, already-hashed temp file (from `new_incoming_temp_path`)
    into content-addressed storage without ever reading its content
    back into memory here (GitHub issue #34) -- `store_bytes` needs the
    complete bytes up front specifically to compute the hash; a
    streaming caller already computed it incrementally while writing,
    so only a placement step remains.

    The temp file is discarded when identical content is already stored
    (`_reuse_stored_file`). `Path.replace()`, not a copy, for the actual
    placement -- an atomic, same-filesystem rename (guaranteed by
    `new_incoming_temp_path` staging under this same `storage_root`),
    not a second full read-and-write of the content.
    """
    path = storage_path_for(db, sha256)
    if _reuse_stored_file(path, temp_path.stat().st_size):
        temp_path.unlink(missing_ok=True)
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    os.replace(temp_path, path)
    return path


def purge_incoming_staging(db: Database) -> int:
    """
    Remove every regular file left behind under the `.incoming` staging
    directory (GitHub issue #34, reopened a third time) — meant to be
    called exactly once, at node startup, before any session is
    accepted.

    `receive_file`'s own `except BaseException` cleanup (see
    `netbbs.net.zmodem`) only runs for an ordinary Python exception or
    task cancellation — it can't run at all for an abrupt process
    kill, crash, or power loss mid-upload, which leaves a UUID-named
    partial file behind with no code path left to ever clean it up:
    the existing content-addressed blob GC (`netbbs.files.gc`)
    deliberately only recognizes 64-character sha256 filenames, so it
    already, correctly, never touches anything under `.incoming`.
    Left unaddressed, repeated interrupted uploads across crashes/
    restarts could accumulate indefinitely and eventually exhaust the
    data volume.

    Safe to call unconditionally at startup specifically *because* it
    runs before any session is accepted: nothing can have a
    legitimately in-progress upload yet at that point, so every
    regular file already present under `.incoming` is guaranteed
    left over from some previous run that never finished cleanly.
    Calling this while uploads could genuinely be in flight (it is
    not meant to be, and nothing in this codebase does) would be
    unsafe -- it does not distinguish an in-progress transfer's temp
    file from an abandoned one.

    Deliberately conservative about anything that isn't a plain
    regular file: a symlink or a directory is skipped rather than
    followed or recursively deleted, since nothing legitimate should
    ever put one there — if something unexpected did, silently
    destroying it is worse than leaving it for a human to look at.

    Returns how many files were actually removed, for the caller to
    log if useful.
    """
    directory = _incoming_dir(db)
    if not directory.is_dir():
        return 0
    removed = 0
    for entry in directory.iterdir():
        if entry.is_symlink():
            continue
        if entry.is_file():
            entry.unlink()
            removed += 1
    return removed


def read_bytes(path: Path) -> bytes:
    return path.read_bytes()
