"""
Received network files, kept on disk until they are settled (issue #1621,
design doc §6.8 and §6.11).

A mailer tells the other side "I have it" as soon as a file has arrived,
and the other side then forgets it. Between that and the posts, letters and
held items made of it lies the whole tossing run, so the file is written
here *before* the answer goes out, and dropped once it is settled. What a
stopped or killed node leaves behind is tossed at the next start; duplicate
checks absorb whatever had already been stored.

One file per item: a line of JSON saying what the tosser needs to know, then
the content. It is written beside its final name, flushed, and renamed, so a
half-written one is never read. The folder lies in the node's file storage,
like `.ftn-outbound`, so a backup takes it along.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import time
import uuid
from pathlib import Path

from netbbs.files.storage import storage_root
from netbbs.storage.database import Database

_logger = logging.getLogger(__name__)

MAX_SPOOL_BYTES = 1024 * 1024 * 1024
"""Only a node that cannot write its database lets items pile up. Past this
the mailer stops answering for files, and the other side keeps them."""
_SUFFIX = ".in"


class SpoolError(OSError):
    """The item could not be kept, so nobody may be told it arrived."""


def spool_dir(db: Database, owner: str) -> Path:
    """`owner` is the mailer: `ftn` or `qwknet`."""
    return storage_root(db) / f".{owner}-inbound"


def keep(directory: Path, details: dict, data: bytes) -> Path:
    """Write one item durably; raises `SpoolError`. Takes the directory, not
    the database, so it can run in a worker thread."""
    name = f"{time.time_ns():020d}-{uuid.uuid4().hex}"
    partial = directory / f"{name}.part"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        used = _bytes_in(directory)
        if used + len(data) > MAX_SPOOL_BYTES:
            raise SpoolError(f"{used} bytes of received files are still waiting to be stored")
        with partial.open("wb") as handle:
            handle.write(json.dumps(details).encode("utf-8") + b"\n")
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        path = directory / f"{name}{_SUFFIX}"
        os.replace(partial, path)
        _sync_directory(directory)
        return path
    except SpoolError:
        raise
    except OSError as exc:
        partial.unlink(missing_ok=True)
        raise SpoolError(f"a received file could not be written: {exc.strerror or exc}") from exc


def _bytes_in(directory: Path) -> int:
    used = 0
    with os.scandir(directory) as entries:
        for entry in entries:
            # Another session settles or keeps files here at the same time, so
            # one may be gone, or renamed, since it was listed.
            with contextlib.suppress(FileNotFoundError):
                if entry.is_file():
                    used += os.stat(entry.path).st_size
    return used


def _sync_directory(directory: Path) -> None:
    """Make the rename itself durable. Windows can't open a directory."""
    if os.name == "nt":
        return
    handle = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def settle(path: Path | None) -> None:
    """Drop an item whose content is stored elsewhere now. One that can't be
    removed is tossed again at the next start, and its content dropped as a
    duplicate, so failing here costs nothing."""
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        _logger.warning("a settled inbound file could not be removed (%s): %s", path.name, exc)


def leftovers(directory: Path) -> list[Path]:
    """What an earlier run left, oldest first. Half-written items were never
    acknowledged, so they are removed. Call it before anything new arrives."""
    if not directory.is_dir():
        return []
    for partial in directory.glob("*.part"):
        partial.unlink(missing_ok=True)
    return sorted(directory.glob(f"*{_SUFFIX}"))


def details_of(path: Path) -> dict | None:
    """What was noted about an item, or None (logged, and left where it is)
    when it can't be read."""
    try:
        with path.open("rb") as handle:
            details = json.loads(handle.readline())
        if not isinstance(details, dict):
            raise ValueError("no details")
    except (OSError, ValueError) as exc:
        _logger.error("a received file left in %s can't be read and stays there: %s", path, exc)
        return None
    return details


def read_content(path: Path) -> bytes:
    with path.open("rb") as handle:
        handle.readline()
        return handle.read()
