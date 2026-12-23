"""
Individual files within a file area.

Content-addressed IDs (§7) computed from metadata *and* the uploaded
content's sha256 — unlike a post, where two different posts with
identical text are a real (if unusual) possibility that should still get
different IDs from their timestamps alone, a file's actual bytes are
central to what a file *is*, so its hash is folded into the ID
computation directly rather than relying only on an incidentally
differing timestamp.

A file row is only ever created after its bytes are already safely
written to storage (see `netbbs.files.storage`) — never the other way
around — so there's never a database row referencing storage that
doesn't exist.

Moderated-area approval and the maintenance/expiry state machine
(design doc §13/§15) mirror
`netbbs.boards.posts`'s treatment structurally — see that
module's docstring for the fuller reasoning, not repeated here. One
real difference: expired files have a SysOp recovery listing
(`list_expired_files`) that posts have no equivalent of, because a
file's bytes are unrecoverable once the grace period ends and a post's
text is not an artifact anyone recovers (design doc §5.3, issue #639).
"""

from __future__ import annotations

import datetime
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from netbbs.auth.users import SYSOP_LEVEL, StaffPermission, User
from netbbs.boards.content_id import compute_content_id
from netbbs.boards.posts import PENDING_ORDER_SQL
from netbbs.config import get_expiry_grace_period_days
from netbbs.files.areas import FileArea, current_file_area
from netbbs.files.diz import (
    MAX_DESCRIPTION_BYTES,
    MAX_DESCRIPTION_LINES,
    normalize_description,
)
from netbbs.files.storage import move_temp_file_into_storage, read_bytes, storage_path_for, store_bytes
from netbbs.communities import require_read_gate, require_write_gate, resource_age_gate
from netbbs.moderation import BoardPermission, has_permission, record_action
from netbbs.permissions import require_level
from netbbs.row_identity import still_exists
from netbbs.search import reindex_file
from netbbs.storage.database import Database
from netbbs.timeutil import parse_utc_iso, utc_iso, utc_now_iso


class FileEntryError(Exception):
    """Raised for file upload/lookup/moderation failures."""


class FileAreaGoneError(FileEntryError):
    """The file area a caller holds was deleted while they were in it. Its
    row number may already belong to a newer area (`netbbs.row_identity`)."""


@dataclass(frozen=True)
class FileEntry:
    id: int
    file_id: str
    area_id: int
    filename: str
    description: str | None
    size_bytes: int
    sha256: str
    storage_path: str
    uploader_user_id: int
    uploader_label: str
    uploader_fingerprint: str | None
    created_at: str
    status: str
    pinned: bool
    exempt_from_expiry: bool
    # What the entry was shown under when it was uploaded to an area that
    # displays verified names (design doc §5.5): the uploader's display name
    # or username, and their attested real name if they had one then.
    # `uploader_shown_name` is `None` for an upload made where names were
    # not displayed, which shows its plain `uploader_label`.
    uploader_shown_name: str | None = None
    uploader_verified_name: str | None = None


def upload_file(
    db: Database,
    area: FileArea,
    uploader: User,
    filename: str,
    data: bytes,
    *,
    description: str | None = None,
) -> FileEntry:
    """
    Store `data` in `area`, enforcing `area.min_write_level` via the same
    level-gating plumbing as `netbbs.boards.posts.create_post`.

    Takes the complete file as one in-memory `bytes` object — the right
    shape for a caller that already has the whole thing in hand (dev
    scripts, most tests; see `scripts/create_test_file.py`). The real
    Zmodem upload path (`netbbs.net.file_flow._handle_upload`) uses
    `upload_file_from_temp` instead (GitHub issue #34): once
    `receive_file` streamed the content incrementally rather than
    handing over a complete buffer, this function's own `store_bytes`
    call would be the one remaining place still requiring the whole
    file in memory at once, defeating the point.

    Starts `'pending'` if `area.moderated`, else `'approved'` — see
    `approve_file`/`delete_file` for how a pending upload gets
    resolved, and `list_pending_files` for the moderation queue view.
    """
    _require_may_upload(db, _stored_area(db, area), uploader)
    # Before the bytes are stored, not after (Codex review): a
    # description this node will refuse should never leave a blob in
    # content-addressed storage with no row referencing it, waiting for
    # `netbbs.files.gc` to notice.
    description = validate_description(description)
    sha256, path = store_bytes(db, data)
    return _finalize_upload(
        db, area, uploader, filename,
        sha256=sha256, size_bytes=len(data), storage_path=path, description=description,
    )


def _stored_area(db: Database, area: FileArea) -> FileArea:
    """`area` as stored now (`areas.current_file_area`): a caller's screen, or
    a transfer of a large file, holds one opened long before (issue #1625)."""
    current = current_file_area(db, area)
    if current is None:
        raise FileAreaGoneError(f"file area {area.name!r} no longer exists")
    return current


def _require_may_upload(db: Database, area: FileArea, uploader: User) -> None:
    """The gates on uploading to `area` (design doc §5.1): its write level, or
    a write grant, raising `InsufficientLevelError`; then its age and
    verified-name requirements and whether it is hidden, raising
    `FileEntryError`."""
    from netbbs.attestation import meets_name_requirement
    from netbbs.communities import get_effective_name_requirement

    require_write_gate(db, uploader, area)
    if resource_age_gate(db, uploader, area) != "pass":
        raise FileEntryError("this file area has an age requirement you do not meet")
    if not meets_name_requirement(db, uploader, get_effective_name_requirement(db, area)):
        raise FileEntryError("this file area needs a verified name")
    _refuse_hidden_area(db, area)


def _require_area_exists(db: Database, area: FileArea) -> None:
    if not still_exists(db, "file_area", area):
        raise FileAreaGoneError("this file area no longer exists")


def _refuse_hidden_area(db: Database, area: FileArea) -> None:
    """Issue #683: a caller who opened the area before the SysOp excluded it
    still holds the `FileArea`; an upload into it is refused here. So is one
    into an area deleted since."""
    _require_area_exists(db, area)
    # `SELECT *` and a key check, so a database migrated only partway (the
    # legacy-schema tests) still takes uploads.
    row = db.connection.execute("SELECT * FROM file_areas WHERE id = ?", (area.id,)).fetchone()
    if row is not None and "link_hidden_at" in row.keys() and row["link_hidden_at"] is not None:
        raise FileEntryError(f"file area {area.name!r} is no longer available on this node")


def _refuse_hidden_area_of(db: Database, entry: FileEntry) -> None:
    """`_refuse_hidden_area` for the area `entry` is in: a pin or a keep
    made after the SysOp hid a carried area would come back with it on
    restore (Codex review on #783)."""
    row = db.connection.execute("SELECT * FROM file_areas WHERE id = ?", (entry.area_id,)).fetchone()
    if row is not None and "link_hidden_at" in row.keys() and row["link_hidden_at"] is not None:
        raise FileEntryError(f"file area {row['name']!r} is no longer available on this node")


def upload_file_from_temp(
    db: Database,
    area: FileArea,
    uploader: User,
    filename: str,
    *,
    temp_path: Path,
    sha256: str,
    size_bytes: int,
    description: str | None = None,
) -> FileEntry:
    """
    Like `upload_file`, but for a caller that already streamed the
    content to `temp_path` (`netbbs.files.storage.
    new_incoming_temp_path`) and computed `sha256`/`size_bytes`
    incrementally while doing so (GitHub issue #34's streaming Zmodem
    receive path) — the full content is never held in memory here
    either, only moved into place by
    `netbbs.files.storage.move_temp_file_into_storage`.

    `temp_path` is always cleaned up one way or another: moved into
    content-addressed storage on success, or deleted here if anything
    fails before that move happens (e.g. `require_level` rejecting the
    uploader) — never silently leaked as an orphaned staging file
    either way.
    """
    try:
        _require_may_upload(db, _stored_area(db, area), uploader)
        # Validated before the move, for the same reason `upload_file`
        # validates before storing (Codex review) -- and here a refusal
        # after the move would strand the staging file's content in
        # storage while this function's own cleanup only ever removes
        # the *staging* path.
        description = validate_description(description)
        storage_path = move_temp_file_into_storage(db, temp_path, sha256)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    entry = _finalize_upload(
        db, area, uploader, filename,
        sha256=sha256, size_bytes=size_bytes, storage_path=storage_path, description=description,
    )
    if entry.status == "approved":
        # A caller's upload (this is its path, Zmodem and browser alike) in
        # an area that hatches automatically goes into its file echo now
        # (issue #1476); in a moderated area, on approval instead.
        from netbbs.ftn.hatch import auto_hatch  # netbbs.ftn imports this module

        auto_hatch(db, entry.file_id)
    return entry


def _finalize_upload(
    db: Database,
    area: FileArea,
    uploader: User,
    filename: str,
    *,
    sha256: str,
    size_bytes: int,
    storage_path: Path,
    description: str | None,
) -> FileEntry:
    """The database-row half of an upload, shared by `upload_file` and
    `upload_file_from_temp` (GitHub issue #34) once each has already
    placed the content in storage its own way and knows its hash/size —
    everything from here on is identical regardless of how the bytes
    got there."""
    description = validate_description(description)
    created_at = utc_now_iso()
    uploader_identifier = uploader.fingerprint or uploader.username
    file_id = compute_content_id(
        {
            "type": "file",
            "area_id": area.area_id,
            "filename": filename,
            "sha256": sha256,
            "uploader": uploader_identifier,
            "created_at": created_at,
        }
    )

    db.connection.execute("BEGIN IMMEDIATE")
    try:
        # Asked again with the write lock held (issue #1625): moderation
        # switched on while the bytes came in holds this upload.
        area = _stored_area(db, area)
        _require_may_upload(db, area, uploader)
        status = "pending" if area.moderated else "approved"
        db.connection.execute(
            """
            INSERT INTO files
                (file_id, area_id, filename, description, size_bytes, sha256,
                 storage_path, uploader_user_id, uploader_label,
                 uploader_fingerprint, created_at, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                file_id,
                area.id,
                filename,
                description,
                size_bytes,
                sha256,
                str(storage_path),
                uploader.id,
                uploader.username,
                uploader.fingerprint,
                created_at,
                status,
            ),
        )
        _freeze_uploader_without_commit(db, area, uploader, file_id)
        db.connection.commit()
    except sqlite3.IntegrityError as exc:
        db.connection.rollback()
        raise FileEntryError(
            "could not record upload — identical content uploaded twice in the same instant?"
        ) from exc
    except BaseException:
        db.connection.rollback()
        raise

    reindex_file(db, area.id, file_id)
    return get_file(db, file_id)


def _freeze_uploader_without_commit(db: Database, area: FileArea, uploader: User, file_id: str) -> None:
    """Keep on new entry `file_id` what `area` shows `uploader` as now, when
    it displays verified names (its own requirement, else its Community's),
    as a board post does (design doc §5.5). Nothing is written in any other
    area, so the INSERT stays valid on older schemas."""
    from netbbs.attestation import primary_name_for_resource, verified_name_to_freeze
    from netbbs.communities import get_effective_name_requirement

    requirement = get_effective_name_requirement(db, area)
    if requirement != "verified_and_displayed":
        return
    db.connection.execute(
        "UPDATE files SET uploader_shown_name = ?, uploader_verified_name = ? WHERE file_id = ?",
        (
            primary_name_for_resource(db, uploader),
            verified_name_to_freeze(db, uploader, name_requirement=requirement),
            file_id,
        ),
    )


def get_file(db: Database, file_id: str) -> FileEntry:
    """
    Unbounded by-ID lookup — deliberately not status-filtered, unlike
    `list_files_page`, same reasoning as `netbbs.boards.posts.get_post`:
    used for `upload_file`'s own return path, and reaching a
    `'pending'` file this way requires already knowing its exact
    `file_id`, which isn't discoverable through any listing a
    non-uploader, non-moderator would see.

    Returning an `'expired'` row is a statement about the domain, not a
    promise to callers (design doc §5.3, issue #639): expiry ends a
    caller's reach, and what still resolves an expired file is SysOp
    recovery (`list_expired_files`) and the transfer path serving it.
    A caller-facing screen must not use this to put an expired file back
    in front of someone.
    """
    row = db.connection.execute("SELECT * FROM files WHERE file_id = ?", (file_id,)).fetchone()
    if row is None:
        raise FileEntryError(f"no such file: {file_id!r}")
    return _row_to_file_entry(db, row)


_DEFAULT_PAGE_SIZE = 5

FileEntryCursor = tuple[str, str]  # (created_at, file_id) -- see FileEntryPage/list_files_page


@dataclass(frozen=True)
class FileEntryPage:
    """One bounded page of file entries, always in chronological
    (oldest-first) order *within the page* — matches
    `netbbs.boards.posts.PostPage`'s shape and reasoning exactly (design
    doc, issue #10's file-area follow-up), which this module
    mirrors deliberately rather than inventing a parallel design."""

    entries: list[FileEntry]
    has_older: bool
    has_newer: bool
    # Issue #675: how many of `entries`, from the front, are pinned files
    # listed first, and the feed's own cursors -- see
    # `netbbs.boards.posts.PostPage`.
    pinned_count: int = 0
    feed_bounds: tuple[FileEntryCursor, FileEntryCursor] | None = None

    @property
    def oldest_cursor(self) -> FileEntryCursor | None:
        """The cursor for the page before this one."""
        if self.feed_bounds is not None:
            return self.feed_bounds[0]
        feed = self.entries[self.pinned_count:]
        return (feed[0].created_at, feed[0].file_id) if feed else None

    @property
    def newest_cursor(self) -> FileEntryCursor | None:
        """The cursor for the page after this one."""
        if self.feed_bounds is not None:
            return self.feed_bounds[1]
        feed = self.entries[self.pinned_count:]
        return (feed[-1].created_at, feed[-1].file_id) if feed else None


def list_files_page(
    db: Database,
    area: FileArea,
    requesting_user: User,
    *,
    before: FileEntryCursor | None = None,
    after: FileEntryCursor | None = None,
    limit: int = _DEFAULT_PAGE_SIZE,
    with_pinned: bool = False,
) -> FileEntryPage:
    """
    Fetch one bounded page of files in `area` (design doc,
    issue #10's file-area follow-up to the board-post
    pagination) — never the whole area's listing, however large its
    history. Enforces `area.min_read_level`, same as the unbounded
    function this replaces.

    Deliberately mirrors `netbbs.boards.posts.list_posts_page` byte for
    byte in approach — same cursor-based (keyset) pagination over
    `OFFSET`/`LIMIT` for the same stability-under-concurrent-inserts
    and no-growing-scan-cost reasons, same `(created_at, file_id)`
    ordering with `file_id` (content-addressed, globally unique) as a
    deterministic tie-breaker for the rare same-timestamp case, same
    three mutually exclusive `before`/`after`/neither modes, and the
    same `has_older`/`has_newer` semantics — see that function's
    docstring for the full reasoning, not repeated here to avoid the
    two copies drifting out of sync in what they claim rather than just
    in what they say (same reasoning `netbbs.net.chat_flow`'s and
    `netbbs.net.file_flow`'s own category-browsing docstrings already
    use for not re-explaining `netbbs.net.login_flow`'s pattern).

    Only `status = 'approved'` entries are ever included here (mirroring
    `netbbs.boards.posts`'s treatment) —
    `'pending'` files belong to the moderation queue
    (`list_pending_files`), and `'expired'` files are gone as far as a
    caller is concerned (design doc §5.3, issue #639) -- no caller
    screen reaches one, by name or otherwise. What remains of them is
    the SysOp's recovery listing (`list_expired_files`) until the grace
    period ends. Sweeps the area's own files for expiry/deletion first
    (`_sweep_expired_files`).

    `with_pinned` (issue #675): on the page an area opens on, pinned files
    are listed first, exactly as `list_posts_page(with_pinned=True)` lists
    pinned posts -- see there. They stay in the dated feed too.
    """
    area = _stored_area(db, area)
    require_read_gate(db, requesting_user, area)
    if before is not None and after is not None:
        raise ValueError("specify at most one of before/after")

    _sweep_expired_files(db, area)

    if after is not None:
        created_at, file_id = after
        rows = db.connection.execute(
            """
            SELECT * FROM files
            WHERE area_id = ? AND status = 'approved' AND (created_at, file_id) > (?, ?)
            ORDER BY created_at ASC, file_id ASC
            LIMIT ?
            """,
            (area.id, created_at, file_id, limit),
        ).fetchall()
        entries = [_row_to_file_entry(db, row) for row in rows]
    elif before is not None:
        created_at, file_id = before
        rows = db.connection.execute(
            """
            SELECT * FROM files
            WHERE area_id = ? AND status = 'approved' AND (created_at, file_id) < (?, ?)
            ORDER BY created_at DESC, file_id DESC
            LIMIT ?
            """,
            (area.id, created_at, file_id, limit),
        ).fetchall()
        entries = [_row_to_file_entry(db, row) for row in reversed(rows)]
    else:
        rows = db.connection.execute(
            """
            SELECT * FROM files
            WHERE area_id = ? AND status = 'approved'
            ORDER BY created_at DESC, file_id DESC
            LIMIT ?
            """,
            (area.id, limit),
        ).fetchall()
        entries = [_row_to_file_entry(db, row) for row in reversed(rows)]

    if not entries:
        return _with_pinned_files(
            db, area, requesting_user, [], has_older=False, has_newer=False, limit=limit,
            landing=with_pinned and before is None and after is None,
        )

    oldest, newest = entries[0], entries[-1]
    has_older = db.connection.execute(
        """
        SELECT EXISTS(
            SELECT 1 FROM files
            WHERE area_id = ? AND status = 'approved' AND (created_at, file_id) < (?, ?)
        )
        """,
        (area.id, oldest.created_at, oldest.file_id),
    ).fetchone()[0]
    has_newer = db.connection.execute(
        """
        SELECT EXISTS(
            SELECT 1 FROM files
            WHERE area_id = ? AND status = 'approved' AND (created_at, file_id) > (?, ?)
        )
        """,
        (area.id, newest.created_at, newest.file_id),
    ).fetchone()[0]
    return _with_pinned_files(
        db, area, requesting_user, entries, has_older=bool(has_older), has_newer=bool(has_newer),
        limit=limit, landing=with_pinned and before is None and after is None,
    )


def _with_pinned_files(
    db: Database, area: FileArea, requesting_user: User, entries: list[FileEntry], *,
    has_older: bool, has_newer: bool, limit: int, landing: bool,
) -> FileEntryPage:
    """The page, with the pinned files first on the page an area opens on
    (`landing`). They take at most half of `limit`; the feed rows they
    already show are left out of the rest, and the page's cursors stay
    the feed's own."""
    if not landing:
        return FileEntryPage(entries=entries, has_older=has_older, has_newer=has_newer)
    pinned = list_pinned_files(db, area, requesting_user=requesting_user, limit=max(1, limit // 2))
    if not pinned or not entries:
        return FileEntryPage(
            entries=pinned + entries, has_older=has_older, has_newer=has_newer, pinned_count=len(pinned)
        )
    bounds = ((entries[0].created_at, entries[0].file_id), (entries[-1].created_at, entries[-1].file_id))
    shown = {entry.file_id for entry in pinned}
    room = limit - len(pinned)
    kept = [entry for entry in entries if entry.file_id not in shown][-room:] if room else []
    if kept:
        bounds = ((kept[0].created_at, kept[0].file_id), bounds[1])
    has_older = bool(db.connection.execute(
        """
        SELECT EXISTS(
            SELECT 1 FROM files
            WHERE area_id = ? AND status = 'approved' AND (created_at, file_id) < (?, ?)
        )
        """,
        (area.id, *bounds[0]),
    ).fetchone()[0])
    return FileEntryPage(
        entries=pinned + kept, has_older=has_older, has_newer=has_newer,
        pinned_count=len(pinned), feed_bounds=bounds,
    )


def count_visible_files(db: Database, area: FileArea) -> tuple[int, str | None]:
    """
    Total visible (approved) files in `area`, plus the most recent
    one's `created_at` (`None` if there are none).

    For admin/reporting surfaces (`netbbs.net.admin_flow`'s file-area
    detail screen -- dogfood follow-up: a SysOp had no way to tell a
    dead area from an active one without leaving admin and browsing it
    as an ordinary caller, mirroring `netbbs.boards.posts.
    count_visible_posts`'s same gap for boards) -- not gated by
    `min_read_level` since only a SysOp already inside the admin
    console reaches this.
    """
    _sweep_expired_files(db, area)
    row = db.connection.execute(
        "SELECT COUNT(*), MAX(created_at) FROM files WHERE area_id = ? AND status = 'approved'",
        (area.id,),
    ).fetchone()
    return row[0], row[1]


def count_listed_files(db: Database, area: FileArea) -> tuple[int, str | None]:
    """`count_visible_files` without the expiry sweep: read only, for the
    SysOp dashboard and area list (issue #681), counting a file past the
    area's age limit as gone whether or not a sweep has marked it yet --
    `netbbs.boards.posts.count_listed_posts`' counterpart."""
    if area.max_file_age_days is None:
        row = db.connection.execute(
            "SELECT COUNT(*), MAX(created_at) FROM files WHERE area_id = ? AND status = 'approved'",
            (area.id,),
        ).fetchone()
    else:
        row = db.connection.execute(
            """
            SELECT COUNT(*), MAX(created_at) FROM files
            WHERE area_id = ? AND status = 'approved' AND (
                  exempt_from_expiry = 1 OR COALESCE(julianday(created_at) >= julianday(?), 1)
            )
            """,
            (area.id, _cutoff_iso(area.max_file_age_days)),
        ).fetchone()
    return row[0], row[1]


def download_file(entry: FileEntry) -> bytes:
    """Read a file entry's bytes back from storage."""
    return read_bytes(Path(entry.storage_path))


def approve_file(db: Database, entry: FileEntry, *, approved_by: User) -> FileEntry:
    """Approve a `'pending'` file, requiring `approved_by` to hold
    `BoardPermission.APPROVE` on its area. Logged via
    `netbbs.moderation.log.record_action`. Refuses a file that is no
    longer pending, the same rule as `netbbs.boards.posts.approve_post`."""
    _require_area_permission(db, entry, approved_by, BoardPermission.APPROVE)

    # By `file_id`: the row number may already belong to a newer upload the
    # moderator has not seen (issue #1626).
    cursor = db.connection.execute(
        "UPDATE files SET status = 'approved' WHERE file_id = ? AND status = 'pending'", (entry.file_id,)
    )
    db.connection.commit()
    if cursor.rowcount == 0:
        raise FileEntryError("this file is no longer waiting for approval")
    record_action(
        db,
        actor=approved_by,
        action="approve",
        object_type="file_area",
        object_id=entry.area_id,
        target_user_id=entry.uploader_user_id,
        detail=entry.file_id,
    )
    reindex_file(db, entry.area_id, entry.file_id)
    # A file that arrived by TIC replaces what its `Replaces` names once it
    # is visible, which in a moderated area is now (design doc §6.8).
    from netbbs.ftn.fileecho import apply_replaces  # netbbs.ftn imports this module

    apply_replaces(db, entry.id)
    # A TIC file goes on to the links carrying its echo once it is visible
    # (issue #1479); never raises.
    from netbbs.ftn.ticfwd import forward_approved

    forward_approved(db, entry.file_id)
    # An approved upload in an area that hatches automatically goes into its
    # file echo once (issue #1476).
    from netbbs.ftn.hatch import auto_hatch

    auto_hatch(db, entry.file_id)
    return get_file(db, entry.file_id)


def delete_file(db: Database, entry: FileEntry, *, deleted_by: User) -> None:
    """
    Delete a file outright, requiring `deleted_by` to hold
    `BoardPermission.DELETE` on its area. Doubles as "reject" for a
    still-`'pending'` upload — no separate rejected status, mirroring
    `netbbs.boards.posts.delete_post` exactly, including which of the
    two the moderation log records and that rejecting takes
    `BoardPermission.APPROVE` as well as DELETE (issue #678).

    Only removes the database row — the underlying bytes in
    `netbbs.files.storage` are deliberately left alone. Storage-level
    garbage collection of orphaned content-addressed blobs (a
    different file entry could in principle share the same bytes) is
    a separate concern handled by `netbbs.files.gc`, not by this function.
    """
    if not (entry.status == "pending" and has_permission(
        db, deleted_by, object_type="file_area", object_id=entry.area_id, permission=BoardPermission.APPROVE
    )):
        _require_area_permission(db, entry, deleted_by, BoardPermission.DELETE)

    action = "reject" if entry.status == "pending" else "delete"
    # Only the file as it was decided on (Codex review on #796): a rejection
    # authorized by APPROVE must never remove an upload approved in between,
    # and a decision on a stale copy must not be logged as made. By `file_id`,
    # as `approve_file` matches.
    deleted = db.connection.execute(
        "DELETE FROM files WHERE file_id = ? AND status = ?", (entry.file_id, entry.status)
    ).rowcount
    if not deleted:
        db.connection.rollback()
        raise FileEntryError("this file was already decided by another moderator")
    db.connection.commit()
    record_action(
        db,
        actor=deleted_by,
        action=action,
        object_type="file_area",
        object_id=entry.area_id,
        target_user_id=entry.uploader_user_id,
        detail=entry.file_id,
    )
    reindex_file(db, entry.area_id, entry.file_id)


def validate_description(description: str | None) -> str | None:
    """
    The single gate every stored description passes through, whether it
    came out of an uploaded archive's `FILE_ID.DIZ`
    (`netbbs.files.diz.read_archive_description`) or from a caller
    typing one: normalized to clean, newline-separated text (blank
    becomes `None`), then bounded to what a listing can render and a
    Link `file_descriptor` can carry.

    Raises rather than truncating: `read_archive_description` has
    already cut a DIZ down to fit before it gets here, so anything
    still over the limit is a description someone wrote deliberately,
    and quietly deleting half of it is the one outcome they did not
    ask for. `netbbs.net.file_flow`'s editor catches this and keeps the
    draft.
    """
    normalized = normalize_description(description) if description else None
    if normalized is None:
        return None
    line_count = len(normalized.splitlines())
    if line_count > MAX_DESCRIPTION_LINES:
        raise FileEntryError(
            f"a description may be at most {MAX_DESCRIPTION_LINES} lines -- this one is {line_count}"
        )
    byte_count = len(normalized.encode("utf-8"))
    if byte_count > MAX_DESCRIPTION_BYTES:
        raise FileEntryError(
            f"a description may be at most {MAX_DESCRIPTION_BYTES} bytes -- this one is {byte_count}"
        )
    return normalized


def _area_is_moderated(db: Database, area_id: int) -> bool:
    row = db.connection.execute("SELECT moderated FROM file_areas WHERE id = ?", (area_id,)).fetchone()
    return bool(row["moderated"]) if row is not None else False


def set_file_description(
    db: Database, entry: FileEntry, description: str | None, *, changed_by: User
) -> FileEntry:
    """
    Replace `entry`'s description (issue #463). Allowed for the file's
    own uploader, no permission grant needed -- the same "you may act on
    it because you own it" rule `netbbs.boards.posts.edit_post`
    establishes for a post's author -- or for anyone holding
    `BoardPermission.EDIT` on the area, matching every other
    moderator-side file mutation here.

    An in-place `UPDATE`, unlike `edit_post`'s new-revision chain: a
    `file_id` is a content hash of the *bytes* plus their upload
    metadata (`_finalize_upload`), not of the description, so amending
    the description leaves it just as valid as it was -- and nothing
    references a file by description the way a reply references a
    `parent_post_id`.

    Local-only, deliberately. A file whose `file_descriptor` has already
    been signed and pushed keeps the description its peers were told
    about: rewriting a signed event would mean either re-signing the
    same `file_id` with different content (which every peer would
    correctly ignore, having already recorded it) or inventing a
    `file_descriptor_edit` event type, which is a protocol change and a
    separate decision. A description edited *before* the descriptor is
    built is simply the one that propagates.

    `entry` is only as fresh as the screen it came from, so the row is
    re-read by `file_id` before anything is decided (Codex review). Two
    things follow: a file deleted while its editor sat open fails
    honestly here instead of reporting a save that updated nothing, and
    the ownership question can never be answered from a stale row while
    the `UPDATE` lands on a different one -- `files.id` is a plain
    SQLite rowid, which a later upload may reuse after a delete, while
    `file_id` is content-addressed and never is.
    """
    current = get_file(db, entry.file_id)
    if current.uploader_user_id != changed_by.id:
        _require_area_permission(db, current, changed_by, BoardPermission.EDIT)
    elif current.status == "approved" and _area_is_moderated(db, current.area_id):
        # An uploader may describe their own file freely -- until a
        # moderator has approved it in a moderated area (Codex review).
        # After that, rewriting the description would put unreviewed
        # text straight into the listing and the search index, which is
        # precisely what approval was for; a post's edit re-enters
        # moderation for the same reason (design doc §13). A file has no
        # revision chain to fall back on, so it cannot re-enter the
        # queue without vanishing from the area, and hiding an approved
        # file because someone fixed a typo is worse than asking a
        # moderator to make the change.
        _require_area_permission(db, current, changed_by, BoardPermission.EDIT)

    normalized = validate_description(description)
    db.connection.execute("UPDATE files SET description = ? WHERE id = ?", (normalized, current.id))
    db.connection.commit()
    record_action(
        db,
        actor=changed_by,
        action="describe",
        object_type="file_area",
        object_id=current.area_id,
        target_user_id=current.uploader_user_id,
        detail=current.file_id,
    )
    reindex_file(db, current.area_id, current.file_id)
    return get_file(db, current.file_id)


def set_file_pinned(db: Database, entry: FileEntry, pinned: bool, *, changed_by: User) -> FileEntry:
    """
    Pin or unpin a file within its own area's listing — a distinct
    concept from `netbbs.files.areas.FileArea.pinned` (which area sorts
    first among *all* areas). Requires `BoardPermission.EDIT`.

    A pinned file is listed first on the page an area opens on
    (`list_files_page(with_pinned=True)`, issue #675).

    `entry` is re-read by `file_id` first, as `set_file_description`
    explains: `files.id` is a rowid a later upload may reuse.
    """
    entry = get_file(db, entry.file_id)
    _require_area_permission(db, entry, changed_by, BoardPermission.EDIT)
    _refuse_hidden_area_of(db, entry)

    db.connection.execute("UPDATE files SET pinned = ? WHERE id = ?", (int(pinned), entry.id))
    db.connection.commit()
    record_action(
        db,
        actor=changed_by,
        action="pin" if pinned else "unpin",
        object_type="file_area",
        object_id=entry.area_id,
        target_user_id=entry.uploader_user_id,
        detail=entry.file_id,
    )
    return get_file(db, entry.file_id)


def set_file_exempt(db: Database, entry: FileEntry, exempt: bool, *, changed_by: User) -> FileEntry:
    """Exempt or unexempt a file from the expiry sweep. Requires
    `BoardPermission.EDIT`. Re-reads `entry` by `file_id` first, as
    `set_file_pinned` does."""
    entry = get_file(db, entry.file_id)
    _require_area_permission(db, entry, changed_by, BoardPermission.EDIT)
    _refuse_hidden_area_of(db, entry)

    db.connection.execute(
        "UPDATE files SET exempt_from_expiry = ? WHERE id = ?", (int(exempt), entry.id)
    )
    db.connection.commit()
    record_action(
        db,
        actor=changed_by,
        action="exempt" if exempt else "unexempt",
        object_type="file_area",
        object_id=entry.area_id,
        target_user_id=entry.uploader_user_id,
        detail=entry.file_id,
    )
    return get_file(db, entry.file_id)


def list_pending_files(
    db: Database, area: FileArea, *, requesting_user: User, limit: int | None = None
) -> list[FileEntry]:
    """
    The moderation queue for `area`: every pending file if
    `requesting_user` holds `BoardPermission.APPROVE`, otherwise only
    their own pending uploads. Not cursor-paginated, same reasoning as
    `netbbs.boards.posts.list_pending_posts`, whose `limit` this shares.
    """
    cap = -1 if limit is None else limit
    if has_permission(
        db, requesting_user, object_type="file_area", object_id=area.id, permission=BoardPermission.APPROVE
    ):
        rows = db.connection.execute(
            f"SELECT * FROM files WHERE area_id = ? AND status = 'pending' ORDER BY {PENDING_ORDER_SQL} LIMIT ?",
            (area.id, cap),
        ).fetchall()
    else:
        rows = db.connection.execute(
            f"""
            SELECT * FROM files WHERE area_id = ? AND status = 'pending' AND uploader_user_id = ?
            ORDER BY {PENDING_ORDER_SQL} LIMIT ?
            """,
            (area.id, requesting_user.id, cap),
        ).fetchall()
    return [_row_to_file_entry(db, row) for row in rows]


def count_pending_files(db: Database, area: FileArea) -> int:
    """How many uploads wait for a moderator in `area` -- `count_pending_posts`'
    counterpart."""
    return db.connection.execute(
        "SELECT COUNT(*) FROM files WHERE area_id = ? AND status = 'pending'", (area.id,)
    ).fetchone()[0]


def list_node_pending_files(db: Database, *, requesting_user: User, limit: int) -> list[FileEntry]:
    """The oldest `limit` held uploads in every area, for the SysOp's
    node-wide queue -- `netbbs.boards.posts.list_node_pending_posts`'
    counterpart."""
    if not requesting_user.has_staff(StaffPermission.MODERATE_ALL):
        # Moderate everything (design doc §5.6) decides on every one too.
        require_level(requesting_user, SYSOP_LEVEL)
    rows = db.connection.execute(
        f"""
        SELECT * FROM files WHERE status = 'pending'
          AND area_id IN (SELECT id FROM file_areas WHERE link_hidden_at IS NULL)
        ORDER BY {PENDING_ORDER_SQL} LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [_row_to_file_entry(db, row) for row in rows]


def list_expired_files(db: Database, area: FileArea, *, requesting_user: User) -> list[FileEntry]:
    """
    SysOp recovery (design doc §5.3, issue #639): every file in `area`
    that has expired but not yet been purged, oldest first. An expired
    file's bytes survive in storage until the grace period ends, and this
    is how they are reached without shell access -- the only listing of
    expired rows there is, since expiry ends a *caller's* reach.

    Requires `BoardPermission.APPROVE` on `area`, the permission the
    pending queue's full view and the transfer path's recovery rule
    (`netbbs.net.file_transfer`) already key on. Unlike
    `list_pending_files` there is no own-uploads view for everyone
    else: an uploader whose file expired has lost it the same as every
    other caller has.

    Sweeps first, so a file that expired since the area was last listed
    is here and one whose grace period has ended is not. Not
    cursor-paginated: the grace period bounds how long a row stays, the
    same reasoning `list_pending_files` gives for the moderation queue.
    """
    if not has_permission(
        db, requesting_user, object_type="file_area", object_id=area.id, permission=BoardPermission.APPROVE
    ):
        raise FileEntryError(
            f"{requesting_user.username!r} does not hold APPROVE permission on this area"
        )
    _sweep_expired_files(db, area)
    rows = db.connection.execute(
        "SELECT * FROM files WHERE area_id = ? AND status = 'expired' ORDER BY created_at, file_id",
        (area.id,),
    ).fetchall()
    return [_row_to_file_entry(db, row) for row in rows]


def expired_file_purge_at(db: Database, area: FileArea, entry: FileEntry) -> str | None:
    """When `_sweep_expired_files` will delete `entry`'s row, as a UTC
    ISO timestamp -- the deadline the SysOp's recovery screen shows --
    or `None` when no sweep will: the area has no maximum file age any
    more, the file was exempted after it expired, or its date cannot be
    read, and the sweep leaves it alone (issue #1631)."""
    if area.max_file_age_days is None or entry.exempt_from_expiry:
        return None
    lasts = datetime.timedelta(days=area.max_file_age_days + get_expiry_grace_period_days(db))
    try:
        return utc_iso(parse_utc_iso(entry.created_at) + lasts)
    except (ValueError, OverflowError):
        return None


# At most this many pinned files are listed; see
# `netbbs.boards.posts.MAX_PINNED_POSTS`.
MAX_PINNED_FILES = 50


def list_pinned_files(
    db: Database, area: FileArea, *, requesting_user: User, limit: int = MAX_PINNED_FILES
) -> list[FileEntry]:
    """Up to `limit` pinned, approved files in `area`, oldest first.
    Requires only `area.min_read_level` -- see
    `netbbs.boards.posts.list_pinned_posts` for the identical
    reasoning."""
    _require_area_exists(db, area)
    require_read_gate(db, requesting_user, area)
    rows = db.connection.execute(
        """
        SELECT * FROM files WHERE area_id = ? AND status = 'approved' AND pinned = 1
        ORDER BY created_at, file_id
        LIMIT ?
        """,
        (area.id, limit),
    ).fetchall()
    return [_row_to_file_entry(db, row) for row in rows]


def _require_area_permission(
    db: Database, entry: FileEntry, user: User, permission: BoardPermission
) -> None:
    if not has_permission(db, user, object_type="file_area", object_id=entry.area_id, permission=permission):
        raise FileEntryError(
            f"{user.username!r} does not hold {permission.name} permission on this area"
        )


def _cutoff_iso(days: int) -> str:
    """Mirrors `netbbs.boards.posts._cutoff_iso` exactly."""
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)
    return cutoff.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _sweep_expired_files(db: Database, area: FileArea) -> None:
    """
    Lazily bring `area`'s file statuses up to date — mirrors
    `netbbs.boards.posts._sweep_expired_posts` exactly, including the
    "no background scheduler exists" reasoning behind running this at
    the top of `list_files_page` rather than on a timer. As there, a file
    whose date cannot be read does not expire (issue #1631).
    """
    if area.max_file_age_days is None:
        return
    if not still_exists(db, "file_area", area):
        # As `_sweep_expired_posts`: never by a deleted area's age limit.
        return

    expiry_cutoff = _cutoff_iso(area.max_file_age_days)
    # Captured before either bulk statement below (issue #56's search
    # index) -- same reasoning as netbbs.boards.posts._sweep_expired_
    # posts, though simpler here since files have no edit chain: every
    # affected file_id just needs its (now stale) file_search entry
    # recomputed via reindex_file, which will remove it once its row is
    # no longer 'approved'.
    expiring_ids = {
        row["file_id"]
        for row in db.connection.execute(
            """
            SELECT file_id FROM files
            WHERE area_id = ? AND status = 'approved' AND exempt_from_expiry = 0
                  AND julianday(created_at) < julianday(?)
            """,
            (area.id, expiry_cutoff),
        ).fetchall()
    }
    db.connection.execute(
        """
        UPDATE files SET status = 'expired'
        WHERE area_id = ? AND status = 'approved' AND exempt_from_expiry = 0
              AND julianday(created_at) < julianday(?)
        """,
        (area.id, expiry_cutoff),
    )

    grace_days = get_expiry_grace_period_days(db)
    deletion_cutoff = _cutoff_iso(area.max_file_age_days + grace_days)
    deleting_ids = {
        row["file_id"]
        for row in db.connection.execute(
            """
            SELECT file_id FROM files
            WHERE area_id = ? AND status = 'expired' AND exempt_from_expiry = 0
                  AND julianday(created_at) < julianday(?)
            """,
            (area.id, deletion_cutoff),
        ).fetchall()
    }
    db.connection.execute(
        """
        DELETE FROM files
        WHERE area_id = ? AND status = 'expired' AND exempt_from_expiry = 0
              AND julianday(created_at) < julianday(?)
        """,
        (area.id, deletion_cutoff),
    )
    db.connection.commit()

    for file_id in expiring_ids | deleting_ids:
        reindex_file(db, area.id, file_id)


def _row_to_file_entry(db: Database, row: sqlite3.Row) -> FileEntry:
    return FileEntry(
        id=row["id"],
        file_id=row["file_id"],
        area_id=row["area_id"],
        filename=row["filename"],
        description=row["description"],
        size_bytes=row["size_bytes"],
        sha256=row["sha256"],
        # Worked out from where this database is now. The stored column holds
        # where it was at upload: after a restore to another path that is a
        # directory that is gone, or the original node's (issue #1618).
        storage_path=str(storage_path_for(db, row["sha256"])),
        uploader_user_id=row["uploader_user_id"],
        uploader_label=row["uploader_label"],
        uploader_fingerprint=row["uploader_fingerprint"],
        created_at=row["created_at"],
        status=row["status"],
        pinned=bool(row["pinned"]),
        exempt_from_expiry=bool(row["exempt_from_expiry"]),
        # Absent on a schema before the verified-name freeze.
        uploader_shown_name=row["uploader_shown_name"] if "uploader_shown_name" in row.keys() else None,
        uploader_verified_name=row["uploader_verified_name"] if "uploader_verified_name" in row.keys() else None,
    )
