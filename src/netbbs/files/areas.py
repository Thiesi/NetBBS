"""
File areas: local-only (design doc §9, §15 phasing) — no Link yet.
"Area" always means *file* area, never "board" (design doc §1's strict
terminology rule). Area IDs are content-addressed (§7) for the same
reason board/channel IDs are: no ID-scheme migration needed when file
areas can become Linked in a later phase.

Categories, pinning, and sort order are built in from the start here,
unlike boards/channels — those got this shape retrofitted, after
shipping without it first. Doing it up front for file
areas avoids repeating that same later migration, consistent with the
project's broader anti-retrofit principle (§2/§13).

Moderator/permission grants (`netbbs.moderation.roles`) and per-area
moderation settings (`moderated`, `max_file_age_days`) layer on top of
the coarse `min_read_level`/`min_write_level` gate here, mirroring
`netbbs.boards.boards` — see `netbbs.files.entries` for where those
settings actually change file behavior.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass

from netbbs.auth.users import User
from netbbs.boards.content_id import compute_content_id
from netbbs.moderation.log import record_action, record_action_without_commit
from netbbs.row_identity import still_exists
from netbbs.storage.database import Database
from netbbs.age_requirement import UNCHANGED, check_age_requirement, row_age_requirement, store_age_requirement
from netbbs.timeutil import utc_now_iso

# Mirrors netbbs.boards.boards._VALID_SORT_ORDERS exactly — the same
# signals are meaningful for file areas as for boards: the SysOp's order
# (the default, issue #839), activity (most recent upload), alphabetical,
# recent (newest area first), and volume (file count).
_VALID_SORT_ORDERS = ("sysop", "activity", "alphabetical", "recent", "volume")

_logger = logging.getLogger(__name__)


def _check_max_file_age(max_file_age_days: int | None) -> None:
    """Same rule as `netbbs.boards.boards._check_max_post_age`: at least
    one day, or `None` for no expiry."""
    if max_file_age_days is not None and max_file_age_days < 1:
        raise FileAreaError(f"maximum file age must be at least 1 day, got {max_file_age_days}")


class FileAreaError(Exception):
    """Raised for file area creation/lookup failures."""


@dataclass(frozen=True)
class FileArea:
    id: int
    area_id: str
    name: str
    description: str | None
    # Nullable (design doc §16) -- see
    # netbbs.boards.boards.Board's own fields for the full
    # Community-inheritance reasoning; identical here.
    min_read_level: int | None
    min_write_level: int | None
    category_id: int | None
    pinned: bool
    created_at: str
    moderated: bool
    max_file_age_days: int | None
    # Age/name-gating (design doc §18) -- nullable,
    # NULL means no gate *and* (§16) "inherit this
    # Community's default" if this area belongs to one, same shape and
    # enforcement point as netbbs.boards.boards.Board's own fields; see
    # netbbs.net.file_flow's browse/upload checks.
    min_age: int | None
    name_requirement: str | None  # None | "verified" | "verified_and_displayed"
    # Zero-or-one, nullable FK (design doc §16), same shape as
    # Board.community_id.
    community_id: int | None
    # The SysOp's order (issue #839), as `Board.position`.
    position: int = 0
    # How `min_age` accepts an age (issue #1082, `netbbs.age_requirement`):
    # None inherits the Community's default, "verified" wants an age
    # attestation rather than a self-entered birthdate.
    age_requirement: str | None = None


def create_file_area(
    db: Database,
    name: str,
    *,
    description: str | None = None,
    min_read_level: int | None = 0,
    min_write_level: int | None = 0,
    category_id: int | None = None,
    pinned: bool = False,
    moderated: bool = False,
    max_file_age_days: int | None = None,
    min_age: int | None = None,
    name_requirement: str | None = None,
    community_id: int | None = None,
    age_requirement: str | None = None,
    creator: User,
) -> FileArea:
    """
    Create a new local file area.

    `min_read_level`/`min_write_level` mirror `netbbs.boards.boards.
    create_board`'s coarse level-gate exactly — design doc §13 confirms
    file areas get the same separate read/write split as boards (unlike
    chat, where access is binary). The richer per-area moderator model
    (`netbbs.moderation.roles`) layers on top, same as boards.

    `moderated` gates whether new uploads start `'pending'` (requiring a
    holder of `BoardPermission.APPROVE` to approve them) or go straight
    to `'approved'` — see `netbbs.files.entries.upload_file`.
    `max_file_age_days` is this area's own maintenance/expiry threshold;
    `None` means retain indefinitely, the default.

    `min_age`/`name_requirement` (design doc §18)
    are the same nullable-means-no-gate shape as
    `netbbs.boards.boards.create_board`'s own fields — see that
    function's docstring. `min_read_level`/`min_write_level` (nullable,
    §16) and `community_id` (§16) follow that same
    docstring's Community-inheritance reasoning.

    No permission check on *creating* an area here — same reasoning as
    board/channel creation: an admin-level action with no SysOp/moderator
    concept defined yet in Phase 1.
    """
    if name_requirement not in (None, "verified", "verified_and_displayed"):
        raise FileAreaError(f"invalid name_requirement: {name_requirement!r}")
    check_age_requirement(age_requirement, FileAreaError)
    _check_max_file_age(max_file_age_days)
    created_at = utc_now_iso()
    area_id = compute_content_id(
        {
            "type": "file_area",
            "name": name,
            "creator": creator.fingerprint or creator.username,
            "created_at": created_at,
        }
    )

    try:
        db.connection.execute(
            """
            INSERT INTO file_areas
                (area_id, name, description, min_read_level, min_write_level,
                 category_id, pinned, created_at, moderated, max_file_age_days,
                 min_age, name_requirement, community_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                area_id,
                name,
                description,
                min_read_level,
                min_write_level,
                category_id,
                int(pinned),
                created_at,
                int(moderated),
                max_file_age_days,
                min_age,
                name_requirement,
                community_id,
            ),
        )
        if community_id is not None:
            # Issue #1310: filed by whoever created it, so a Link Community's
            # membership list never moves it.
            db.connection.execute(
                "UPDATE file_areas SET community_placed_locally = 1 WHERE area_id = ?", (area_id,)
            )
        if age_requirement is not None:
            db.connection.execute(
                "UPDATE file_areas SET age_requirement = ? WHERE area_id = ?", (age_requirement, area_id)
            )
        db.connection.commit()
    except sqlite3.IntegrityError as exc:
        if _name_held_by_hidden(db, name):
            raise FileAreaError(f"the name {name!r} is held by a Link resource excluded from this node (Link status -> Excluded): restore or purge it there first") from exc
        raise FileAreaError(f"could not create file area {name!r} — name already in use?") from exc

    new_area = _read_back_by_name(db, name)
    record_action(
        db, actor=creator, action="create_file_area", object_type="file_area", object_id=new_area.id,
        detail=f"created file area {name!r}",
    )
    return new_area


def _name_held_by_hidden(db: Database, name: str) -> bool:
    """Issue #683: whether a hidden (excluded) carried file area holds `name`."""
    return db.connection.execute(
        "SELECT 1 FROM file_areas WHERE name = ? AND link_hidden_at IS NOT NULL", (name,)
    ).fetchone() is not None


def _read_back_by_name(db: Database, name: str):
    """A row this module has just written, read back by name. Not filtered on
    `link_hidden_at` (issue #683): a row just created or renamed is never
    hidden, and this keeps the write paths free of the newer column."""
    row = db.connection.execute("SELECT * FROM file_areas WHERE name = ?", (name,)).fetchone()
    if row is None:
        raise FileAreaError(f"no such file area: {name!r}")
    return _row_to_file_area(row)


def get_file_area_by_name(db: Database, name: str) -> FileArea:
    # Issue #683: a hidden (excluded) carried file area is invisible here, in
    # `get_file_area_by_area_id` (transfer grants) and in `list_file_areas`.
    row = db.connection.execute(
        "SELECT * FROM file_areas WHERE name = ? AND link_hidden_at IS NULL", (name,)
    ).fetchone()
    if row is None:
        raise FileAreaError(f"no such file area: {name!r}")
    return _row_to_file_area(row)


def get_file_area_by_area_id(db: Database, area_id: str) -> FileArea | None:
    """Look one area up by its content-addressed `area_id`, or `None` if
    it is gone.

    Neither by name nor by row id (issue #475, Codex review): an HTTP
    transfer grant names an area it was issued for and is redeemed
    later, in another task. A name is exactly what a SysOp may have
    changed in between, and `files_areas.id` is a plain SQLite rowid
    that a later area can reuse once the highest-numbered one is
    deleted -- which would resolve a live grant against a different
    area than the one it was issued for. `area_id` is content-addressed
    and never repeats. `None` rather than raising, because "the area
    went away while a caller had a link open" is an ordinary outcome
    for that caller, not an error in the lookup."""
    row = db.connection.execute(
        "SELECT * FROM file_areas WHERE area_id = ? AND link_hidden_at IS NULL", (area_id,)
    ).fetchone()
    return _row_to_file_area(row) if row is not None else None


def current_file_area(db: Database, area: FileArea) -> FileArea | None:
    """`area` as it is stored now, hidden or not, or `None` once it is gone
    (issue #1625): the file-area counterpart of `boards.current_board`."""
    row = db.connection.execute("SELECT * FROM file_areas WHERE area_id = ?", (area.area_id,)).fetchone()
    return None if row is None else _row_to_file_area(row)


def list_file_areas(db: Database, *, order_by: str = "sysop") -> list[FileArea]:
    """
    List all file areas. Pinned areas always sort first, then the rest in
    the chosen `order_by` — identical semantics to
    `netbbs.boards.boards.list_boards`:

      - "sysop" (default, issue #839): the SysOp's order, `position`,
        which `move_file_area` changes. A new area goes last.
      - "activity": most recent *approved, non-expired*
        upload first (an area with no such files falls back to its own
        creation time) -- pending/expired entries don't count, same
        reasoning as list_boards (GitHub issue #36).
      - "alphabetical": by name, case-insensitive.
      - "recent": newest area first, by the area's own creation time.
      - "volume": count of approved, non-expired files, highest first
        -- not a raw row count (GitHub issue #36).

    "Non-expired" means *effectively* non-expired, not just not yet
    swept into `status = 'expired'` (GitHub issue #36, reopened) —
    mirrors `list_boards`'s own fix exactly, for the identical reason:
    expiry sweeping (`netbbs.files.entries._sweep_expired_files`) is
    lazy, triggered only by something actually browsing that specific
    area, so a file already past `area.max_file_age_days` can otherwise
    sit stored as `'approved'` — and keep counting toward both
    rankings — indefinitely until that happens. Computed inline as a
    read-only predicate rather than by sweeping from here (see
    `list_boards` for the fuller reasoning); excludes the grace period
    for the same reason (governs hard-deletion of already-expired rows,
    not whether a row is still live content); `exempt_from_expiry`
    files are excluded from the check entirely, same as the sweep. One
    `now` value is reused across every placeholder in a single call.

    Deliberately does *not* filter by any requesting user's level here —
    same reasoning as `list_boards`: "list every area for an admin view"
    and "list areas a given user can actually read" are both legitimate,
    different needs built on this same function; filtering (via
    `netbbs.permissions.meets_level` against each area's
    `min_read_level`) is left to the caller.
    """
    if order_by not in _VALID_SORT_ORDERS:
        raise ValueError(f"order_by must be one of {_VALID_SORT_ORDERS}, got {order_by!r}")

    if order_by == "sysop":
        rows = db.connection.execute(
            "SELECT * FROM file_areas ORDER BY pinned DESC, position ASC, id ASC"
        ).fetchall()
    elif order_by == "alphabetical":
        rows = db.connection.execute(
            "SELECT * FROM file_areas ORDER BY pinned DESC, name COLLATE NOCASE ASC"
        ).fetchall()
    elif order_by == "recent":
        rows = db.connection.execute(
            "SELECT * FROM file_areas ORDER BY pinned DESC, created_at DESC"
        ).fetchall()
    elif order_by == "volume":
        now = utc_now_iso()
        rows = db.connection.execute(
            """
            SELECT a.*, COUNT(f.id) AS file_count
            FROM file_areas a
            LEFT JOIN files f ON f.area_id = a.id
                AND f.status = 'approved'
                AND (
                      f.exempt_from_expiry = 1
                      OR a.max_file_age_days IS NULL
                      OR COALESCE(julianday(f.created_at) >= julianday(?) - a.max_file_age_days, 1)
                )
            GROUP BY a.id
            ORDER BY a.pinned DESC, file_count DESC, a.name COLLATE NOCASE ASC
            """,
            (now,),
        ).fetchall()
    else:  # "activity"
        now = utc_now_iso()
        rows = db.connection.execute(
            """
            SELECT a.*, COALESCE(MAX(f.created_at), a.created_at) AS last_activity
            FROM file_areas a
            LEFT JOIN files f ON f.area_id = a.id
                AND f.status = 'approved'
                AND (
                      f.exempt_from_expiry = 1
                      OR a.max_file_age_days IS NULL
                      OR COALESCE(julianday(f.created_at) >= julianday(?) - a.max_file_age_days, 1)
                )
            GROUP BY a.id
            ORDER BY a.pinned DESC, last_activity DESC
            """,
            (now,),
        ).fetchall()

    return [_row_to_file_area(row) for row in rows if row["link_hidden_at"] is None]


def update_file_area(
    db: Database,
    area: FileArea,
    *,
    name: str,
    description: str | None,
    min_read_level: int | None,
    min_write_level: int | None,
    category_id: int | None,
    pinned: bool,
    moderated: bool,
    max_file_age_days: int | None,
    min_age: int | None,
    name_requirement: str | None,
    community_id: int | None,
    age_requirement=UNCHANGED,
    changed_by: User,
) -> FileArea:
    """Replace `area`'s editable settings with the given full state --
    mirrors `netbbs.boards.boards.update_board` exactly, see that
    function's docstring for the full reasoning. `min_age`/
    `name_requirement` follow design doc §18.
    `min_read_level`/`min_write_level`/`community_id` follow design doc
    §16."""
    if name_requirement not in (None, "verified", "verified_and_displayed"):
        raise FileAreaError(f"invalid name_requirement: {name_requirement!r}")
    if age_requirement is not UNCHANGED:
        check_age_requirement(age_requirement, FileAreaError)
    _check_max_file_age(max_file_age_days)
    try:
        updated_rows = db.connection.execute(
            """
            UPDATE file_areas
            SET name = ?, description = ?, min_read_level = ?, min_write_level = ?,
                category_id = ?, pinned = ?, moderated = ?, max_file_age_days = ?,
                min_age = ?, name_requirement = ?,
                -- Issue #1308: a SysOp who changes the Community has placed it;
                -- a Link Community's membership list never moves it again.
                community_placed_locally = CASE WHEN community_id IS ? THEN community_placed_locally ELSE 1 END,
                community_id = ?
            -- By `area_id` too: a number may since belong to a newer area.
            WHERE id = ? AND area_id = ?
            """,
            (
                name, description, min_read_level, min_write_level,
                category_id, int(pinned), int(moderated), max_file_age_days,
                min_age, name_requirement, community_id, community_id, area.id, area.area_id,
            ),
        ).rowcount
        if not updated_rows:
            db.connection.rollback()
            raise FileAreaError(f"file area {area.name!r} no longer exists")
        if age_requirement is not UNCHANGED:
            store_age_requirement(db, "file_areas", area.id, age_requirement)
        db.connection.commit()
    except sqlite3.IntegrityError as exc:
        if _name_held_by_hidden(db, name):
            raise FileAreaError(f"the name {name!r} is held by a Link resource excluded from this node (Link status -> Excluded): restore or purge it there first") from exc
        raise FileAreaError(f"could not update file area {area.name!r} — name already in use?") from exc

    updated = _read_back_by_name(db, name)
    record_action(
        db, actor=changed_by, action="update_file_area", object_type="file_area", object_id=area.id,
        detail=f"updated file area {area.name!r}",
    )
    return updated


def file_area_siblings(db: Database, area: FileArea) -> list[FileArea]:
    """The areas `area` is ordered among -- same category, same Community,
    same pinned flag -- as `netbbs.boards.boards.board_siblings`."""
    return [
        a for a in list_file_areas(db, order_by="sysop")
        if a.category_id == area.category_id
        and a.community_id == area.community_id
        and a.pinned == area.pinned
    ]


def move_file_area(db: Database, area: FileArea, offset: int, *, moved_by: User) -> bool:
    """Move `area` one place among `file_area_siblings` (issue #839), as
    `netbbs.boards.boards.move_board` moves a board."""
    siblings = file_area_siblings(db, area)
    ids = [a.id for a in siblings]
    if area.id not in ids or not still_exists(db, "file_area", area):
        raise FileAreaError(f"file area {area.name!r} no longer exists")
    index = ids.index(area.id)
    target = index + offset
    if offset not in (-1, 1) or not 0 <= target < len(ids):
        return False
    here, there = siblings[index], siblings[target]
    db.connection.execute("UPDATE file_areas SET position = ? WHERE id = ?", (there.position, here.id))
    db.connection.execute("UPDATE file_areas SET position = ? WHERE id = ?", (here.position, there.id))
    db.connection.commit()
    record_action(
        db, actor=moved_by, action="move_file_area", object_type="file_area", object_id=area.id,
        detail=f"moved file area {area.name!r} to place {target + 1} of {len(ids)}",
    )
    return True


def delete_file_area(db: Database, area: FileArea, *, deleted_by: User) -> None:
    """Permanently remove `area`, along with its files, any moderator
    grants scoped to it, and any per-user read-cursor/follow rows for
    it (issue #56) -- mirrors `netbbs.boards.boards.delete_board`
    exactly, see that function's docstring for the full reasoning
    (including why this is handled at the application level rather
    than via a schema ON DELETE clause).

    Issue #696: a carried area also owns its remote catalogue --
    `remote_files`, and the fetch state that exists only to serve it,
    `link_file_transfers` and their chunks. They reference this area and,
    through `remote_files.fetched_file_id`, its `files` rows, so they go
    first, in foreign-key order; before this the delete failed on the
    constraint. The audit entry is written in the same transaction, so a
    delete that fails leaves no record claiming it happened. Staging files
    of partial transfers are removed only after the commit, as
    `netbbs.link.files.withdraw_remote_file` does. An area already gone
    raises `FileAreaError`, whether or not a newer one has its number.
    """
    db.connection.execute("BEGIN IMMEDIATE")
    try:
        if not still_exists(db, "file_area", area):
            raise FileAreaError(f"file area {area.name!r} no longer exists")
        record_action_without_commit(
            db, actor=deleted_by, action="delete_file_area", object_type="file_area", object_id=area.id,
            detail=f"deleted file area {area.name!r} (id {area.id})",
        )
        staging = delete_file_area_rows(db, area.id)
    except BaseException:
        db.connection.rollback()
        raise
    db.connection.commit()
    remove_staging_files(staging)


def delete_file_area_rows(db: Database, area_local_id: int) -> list[str]:
    """Delete a file area and everything that references it, inside the
    caller's open transaction, without committing; returns the staging files
    of its partial transfers, for `remove_staging_files` once the caller has
    committed. Shared by `delete_file_area` and the Link Purge of an excluded
    area (issue #683), so the foreign-key order lives in one place (#696).

    Run it under the write lock (`BEGIN IMMEDIATE`): the transfer rows are read
    here, so the paths returned are exactly those of the rows deleted -- no
    other connection can start or advance a transfer in between."""
    transfers = db.connection.execute(
        """SELECT t.transfer_id, t.temp_path FROM link_file_transfers AS t
             JOIN remote_files AS r ON r.file_id = t.remote_file_id
            WHERE r.area_id = ?""",
        (area_local_id,),
    ).fetchall()
    for row in transfers:
        db.connection.execute("DELETE FROM link_file_transfer_chunks WHERE transfer_id = ?", (row["transfer_id"],))
        db.connection.execute("DELETE FROM link_file_transfers WHERE transfer_id = ?", (row["transfer_id"],))
    db.connection.execute("DELETE FROM remote_files WHERE area_id = ?", (area_local_id,))
    db.connection.execute("DELETE FROM files WHERE area_id = ?", (area_local_id,))
    for scoped in ("moderator_grants", "user_read_cursors", "user_follows"):
        db.connection.execute(
            f"DELETE FROM {scoped} WHERE object_type = 'file_area' AND object_id = ?", (area_local_id,)
        )
    # No foreign key: left set, the next area created would take the number
    # and with it an FTN network's netmail files (issue #1626).
    db.connection.execute("UPDATE ftn_networks SET attach_area_id = NULL WHERE attach_area_id = ?", (area_local_id,))
    db.connection.execute("DELETE FROM file_areas WHERE id = ?", (area_local_id,))
    return [row["temp_path"] for row in transfers if row["temp_path"]]


def remove_staging_files(paths: list[str]) -> None:
    """Remove the staging files `delete_file_area_rows` returned, after the
    commit. A failure other than "already gone" is logged: the rows naming the
    file are committed away, so nothing would ever come back for it, the same
    reasoning as `withdraw_remote_file`."""
    for path in paths:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass  # never written, or already gone: nothing left to reclaim
        except OSError as exc:
            _logger.warning("could not remove staging file %s of a deleted file area: %s", path, exc)


def _row_to_file_area(row: sqlite3.Row) -> FileArea:
    return FileArea(
        id=row["id"],
        area_id=row["area_id"],
        name=row["name"],
        description=row["description"],
        min_read_level=row["min_read_level"],
        min_write_level=row["min_write_level"],
        category_id=row["category_id"],
        pinned=bool(row["pinned"]),
        created_at=row["created_at"],
        moderated=bool(row["moderated"]),
        max_file_age_days=row["max_file_age_days"],
        min_age=row["min_age"],
        name_requirement=row["name_requirement"],
        community_id=row["community_id"],
        # Absent on a schema older than issue #839's migration.
        position=row["position"] if "position" in row.keys() else 0,
        age_requirement=row_age_requirement(row),
    )
