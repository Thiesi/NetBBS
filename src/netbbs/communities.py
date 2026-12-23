"""
Communities (design doc §16): a topic-oriented
navigation/container layer above boards, chat channels, and file areas.
Local Communities only in this module -- Link Communities
become a property layered onto this same `communities` row once Phase
6's signed-event/DAG governance machinery exists, not a separate object
type or table.

A Community is a coordination/container object, not a unified content
type -- `netbbs.boards`, `netbbs.chat`, and
`netbbs.files` remain exactly what they are today, independent,
separately-packaged resource types with their own behavior. A board/
channel/file_area optionally belongs to at most one Community
(`community_id`, nullable FK) -- zero-or-one, never several
(see the design doc for why many-to-many and a mandatory-with-a-default-
"Uncategorized" shape were both rejected). "No Community" (`community_id
IS NULL`) is a real, common, distinct state, not a fallback synthetic
Community.

Two different inheritance mechanics, matching the two different kinds
of data §13 already has:
- **Scalar defaults** (`get_effective_*` below): a resource's own
  explicit value wins if set (including an explicit `0`), else its
  Community's default if it belongs to one, else the hardcoded system
  default. `min_read_level`/`min_write_level` (boards/file areas) and
  `min_age`/`name_requirement` (all three resource types) all follow
  this shape. `channels.min_level` deliberately does NOT -- see the
  migration note in `netbbs.storage.migrations` for why that
  field was left out of Community inheritance rather than inventing a
  `default_min_level` field the design doc never specified.
- **Moderator grant authority** (Community-blanket tier) lives in
  `netbbs.moderation.roles` instead -- see that module's docstring.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from netbbs.auth.users import User
from netbbs.moderation.log import record_action, record_action_without_commit
from netbbs.storage.database import Database
from netbbs.age_requirement import UNCHANGED, check_age_requirement, row_age_requirement, store_age_requirement
from netbbs.timeutil import utc_now_iso


class CommunityError(Exception):
    """Raised for Community creation/lookup/update failures."""


@dataclass(frozen=True)
class Community:
    id: int
    name: str
    description: str | None
    hidden: bool
    default_min_read_level: int | None
    default_min_write_level: int | None
    default_min_age: int | None
    default_name_requirement: str | None  # None | "verified" | "verified_and_displayed"
    created_at: str
    # The SysOp's order among Communities (issue #838); `list_communities`
    # follows it.
    position: int = 0
    # How a member resource's minimum age accepts an age, unless the
    # resource says (issue #1082): None keeps the self-entered birthdate
    # rule, "verified" wants an age attestation.
    default_age_requirement: str | None = None


def create_community(
    db: Database,
    name: str,
    *,
    description: str | None = None,
    hidden: bool = False,
    default_min_read_level: int | None = None,
    default_min_write_level: int | None = None,
    default_min_age: int | None = None,
    default_name_requirement: str | None = None,
    default_age_requirement: str | None = None,
    creator: User,
) -> Community:
    """
    Create a new local Community.

    Every default field is nullable and `None` by default -- an
    unassigned default imposes no floor of its own, the same "resource's
    own explicit value, else Community default, else system default"
    chain described in this module's docstring just resolves one level
    further down (to 0, or "no gate") when the Community itself doesn't
    set one either. `create`/`update` deliberately stay lean here
    (design doc: "Create stays lean, Edit carries the rest,
    same split boards already use") -- callers building an admin "create"
    screen are free to prompt for only `name`/`description` and leave
    every default field to its own default, following up with a
    separate `update_community` call for the rest.

    No permission check on *creating* a Community here -- same
    reasoning as `netbbs.boards.boards.create_board`: an admin-level
    action with no SysOp/moderator concept baked into the data layer
    itself.
    """
    if default_name_requirement not in (None, "verified", "verified_and_displayed"):
        raise CommunityError(f"invalid default_name_requirement: {default_name_requirement!r}")
    check_age_requirement(default_age_requirement, CommunityError, field="default_age_requirement")
    created_at = utc_now_iso()
    try:
        db.connection.execute(
            """
            INSERT INTO communities
                (name, description, hidden, default_min_read_level, default_min_write_level,
                 default_min_age, default_name_requirement, created_at, position)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, (SELECT COALESCE(MAX(position) + 1, 0) FROM communities))
            """,
            (
                name,
                description,
                int(hidden),
                default_min_read_level,
                default_min_write_level,
                default_min_age,
                default_name_requirement,
                created_at,
            ),
        )
        if default_age_requirement is not None:
            db.connection.execute(
                "UPDATE communities SET default_age_requirement = ? WHERE name = ?", (default_age_requirement, name)
            )
        db.connection.commit()
    except sqlite3.IntegrityError as exc:
        raise CommunityError(f"could not create Community {name!r} — name already in use?") from exc

    new_community = get_community_by_name(db, name)
    record_action(
        db, actor=creator, action="create_community", object_type="community", object_id=new_community.id,
        detail=f"created Community {name!r}",
    )
    return new_community


def get_community(db: Database, community_id: int | None) -> Community | None:
    """Non-raising lookup by ID -- returns `None` for `community_id is
    None` too, so callers can pass a resource's own (possibly-`None`)
    `community_id` straight through without an extra guard, matching
    how `get_effective_*` below use this internally."""
    if community_id is None:
        return None
    row = db.connection.execute("SELECT * FROM communities WHERE id = ?", (community_id,)).fetchone()
    return _row_to_community(row) if row is not None else None


def get_community_by_name(db: Database, name: str) -> Community:
    row = db.connection.execute("SELECT * FROM communities WHERE name = ?", (name,)).fetchone()
    if row is None:
        raise CommunityError(f"no such Community: {name!r}")
    return _row_to_community(row)


def list_communities(db: Database) -> list[Community]:
    """Every Community, in the SysOp's order (issue #838) -- a new one
    goes last, and `move_community` changes the order. No activity/volume
    sort the way `list_boards`/`list_file_areas` have, since a Community
    has no content or timestamped activity of its own to rank by."""
    rows = db.connection.execute(
        "SELECT * FROM communities ORDER BY position ASC, name COLLATE NOCASE ASC"
    ).fetchall()
    return [_row_to_community(row) for row in rows]


def move_community(db: Database, community: Community, offset: int, *, moved_by: User) -> bool:
    """Move `community` `offset` places in the list (-1 up, +1 down), and
    renumber them all (issue #838), the same way a category moves among its
    siblings. Returns whether it moved: the first cannot go up, nor the last
    down."""
    ids = [c.id for c in list_communities(db)]
    if community.id not in ids:
        raise CommunityError(f"no such Community: {community.name!r}")
    index = ids.index(community.id)
    target = index + offset
    if not 0 <= target < len(ids):
        return False
    ids.insert(target, ids.pop(index))
    for place, community_id in enumerate(ids):
        db.connection.execute("UPDATE communities SET position = ? WHERE id = ?", (place, community_id))
    db.connection.commit()
    record_action(
        db, actor=moved_by, action="move_community", object_type="community", object_id=community.id,
        detail=f"moved Community {community.name!r} to place {target + 1}",
    )
    return True


def update_community(
    db: Database,
    community: Community,
    *,
    name: str,
    description: str | None,
    hidden: bool,
    default_min_read_level: int | None,
    default_min_write_level: int | None,
    default_min_age: int | None,
    default_name_requirement: str | None,
    default_age_requirement=UNCHANGED,
    changed_by: User,
) -> Community:
    """Replace `community`'s editable settings with the given full
    state -- mirrors `netbbs.boards.boards.update_board`'s "every field
    required, not partial/PATCH-style" shape exactly."""
    if default_name_requirement not in (None, "verified", "verified_and_displayed"):
        raise CommunityError(f"invalid default_name_requirement: {default_name_requirement!r}")
    if default_age_requirement is not UNCHANGED:
        check_age_requirement(default_age_requirement, CommunityError, field="default_age_requirement")
    try:
        db.connection.execute(
            """
            UPDATE communities
            SET name = ?, description = ?, hidden = ?, default_min_read_level = ?,
                default_min_write_level = ?, default_min_age = ?, default_name_requirement = ?
            WHERE id = ?
            """,
            (
                name, description, int(hidden), default_min_read_level,
                default_min_write_level, default_min_age, default_name_requirement, community.id,
            ),
        )
        if default_age_requirement is not UNCHANGED:
            store_age_requirement(db, "communities", community.id, default_age_requirement)
        db.connection.commit()
    except sqlite3.IntegrityError as exc:
        raise CommunityError(f"could not update Community {community.name!r} — name already in use?") from exc

    updated = get_community_by_name(db, name)
    record_action(
        db, actor=changed_by, action="update_community", object_type="community", object_id=community.id,
        detail=f"updated Community {community.name!r}",
    )
    return updated


def delete_community(db: Database, community: Community, *, deleted_by: User) -> None:
    """
    Permanently remove `community`.

    Every referencing board/channel/file_area/door reverts to `community_id
    = NULL` (Uncategorized) -- the reverse of assignment, not a
    cascading delete of the resources themselves, matching the design
    doc's "migration is a non-event" framing: losing a Community
    should never destroy the boards/channels/areas that were in it. Any
    Community-blanket moderator grant scoped to this Community is
    revoked outright (`netbbs.moderation.roles`'s Community-blanket
    tier has no meaning once its Community is gone) rather than left
    dangling. Logged before deleting, matching `delete_board`/
    `delete_user`'s own "log first" precedent (design doc).

    Computing and confirming the blast radius (how many resources/
    grants this affects) before calling this function is the admin UI's
    job, same "detail screen owns the confirmation prompt" split
    already used for board/channel/area deletion.

    A user following this Community itself (issue #56 -- never its
    member boards/channels/areas, which keep their own follow rows
    regardless of Community deletion) has that follow row removed too;
    there's no read-cursor concept for a Community itself.

    Any per-user sort-preference override scoped to this Community
    (`netbbs.sort_preferences`) is removed the same way -- a
    category-scoped override survives, since the category and its
    boards/channels/areas all survive too (just losing this Community,
    same as above), unaffected by this function.
    """
    # The audit entry and what it records, or neither (issue #1627).
    db.connection.execute("BEGIN IMMEDIATE")
    try:
        record_action_without_commit(
            db, actor=deleted_by, action="delete_community", object_type="community", object_id=community.id,
            detail=f"deleted Community {community.name!r} (id {community.id})",
        )
        db.connection.execute("UPDATE boards SET community_id = NULL WHERE community_id = ?", (community.id,))
        db.connection.execute("UPDATE channels SET community_id = NULL WHERE community_id = ?", (community.id,))
        db.connection.execute("UPDATE file_areas SET community_id = NULL WHERE community_id = ?", (community.id,))
        # Doors joined Communities later (#172) and were missed here: their
        # reference has no ON DELETE clause, so a Community holding a door
        # could not be deleted at all.
        db.connection.execute("UPDATE doors SET community_id = NULL WHERE community_id = ?", (community.id,))
        db.connection.execute("DELETE FROM moderator_grants WHERE community_id = ?", (community.id,))
        db.connection.execute(
            "DELETE FROM user_follows WHERE object_type = 'community' AND object_id = ?", (community.id,)
        )
        db.connection.execute("DELETE FROM user_sort_preferences WHERE community_id = ?", (community.id,))
        db.connection.execute("DELETE FROM communities WHERE id = ?", (community.id,))
    except BaseException:
        db.connection.rollback()
        raise
    db.connection.commit()


# -- scalar-default resolution (design doc §16) ------------------------------


def get_effective_min_read_level(db: Database, resource) -> int:
    """`resource`'s own `min_read_level` if explicitly set (including
    `0`), else its Community's `default_min_read_level` if it belongs
    to one and that Community sets one, else the hardcoded system
    default of `0`. Works for any resource exposing `min_read_level`/
    `community_id` -- boards and file areas today."""
    if resource.min_read_level is not None:
        return resource.min_read_level
    community = get_community(db, resource.community_id)
    if community is not None and community.default_min_read_level is not None:
        return community.default_min_read_level
    return 0


def get_effective_min_write_level(db: Database, resource) -> int:
    """Symmetric counterpart to `get_effective_min_read_level` for
    `min_write_level`/`default_min_write_level`."""
    if resource.min_write_level is not None:
        return resource.min_write_level
    community = get_community(db, resource.community_id)
    if community is not None and community.default_min_write_level is not None:
        return community.default_min_write_level
    return 0


# -- a read or write grant passes the level gate (design doc §5.2, issue #836) --

_GRANT_OBJECT_TYPES = {"Board": "board", "FileArea": "file_area"}


def passes_level_gate(db: Database, user: User, minimum_level: int, resource, permission) -> bool:
    """
    Whether `user` gets past `resource`'s `minimum_level`: by level, or by
    holding `permission` (`BoardPermission.READ` or `.WRITE`) on it
    (design doc §5.2). A board or file area's read or write grant lets its
    holder past that one resource's level, never another's -- how a SysOp
    opens a level-255 announcements board to a helper. The age and
    verified-name gates are separate checks and still apply.

    `resource` is a board or a file area. The grant is only looked up when
    the level falls short, so the common case costs no query.
    """
    if user.user_level >= minimum_level:
        return True
    # Deferred: netbbs.moderation's package imports reach back here.
    from netbbs.moderation.roles import has_permission

    return has_permission(
        db, user, object_type=_GRANT_OBJECT_TYPES[type(resource).__name__], object_id=resource.id,
        permission=permission,
    )


def _require_level_gate(db: Database, user: User, minimum_level: int, resource, permission) -> None:
    from netbbs.permissions import InsufficientLevelError

    if not passes_level_gate(db, user, minimum_level, resource, permission):
        raise InsufficientLevelError(minimum_level, user.user_level)


def require_read_gate(db: Database, user: User, resource) -> None:
    """`meets_read_gate`, raising `InsufficientLevelError` as
    `require_level` does when it fails.

    Takes the resource, not a level: the stored `min_read_level` is
    `None` on a board or area that inherits its Community's default, and
    a caller handing that straight to a comparison crashed every post,
    upload and file listing on such a resource."""
    from netbbs.moderation.roles import BoardPermission

    _require_level_gate(db, user, get_effective_min_read_level(db, resource), resource, BoardPermission.READ)


def require_write_gate(db: Database, user: User, resource) -> None:
    """`meets_write_gate`, raising `InsufficientLevelError` as
    `require_level` does when it fails (see `require_read_gate`)."""
    from netbbs.moderation.roles import BoardPermission

    _require_level_gate(db, user, get_effective_min_write_level(db, resource), resource, BoardPermission.WRITE)


def meets_read_gate(db: Database, user: User, resource) -> bool:
    """`resource`'s effective read level, or a read grant on it."""
    from netbbs.moderation.roles import BoardPermission

    return passes_level_gate(db, user, get_effective_min_read_level(db, resource), resource, BoardPermission.READ)


def meets_write_gate(db: Database, user: User, resource) -> bool:
    """`resource`'s effective write level, or a write grant on it."""
    from netbbs.moderation.roles import BoardPermission

    return passes_level_gate(db, user, get_effective_min_write_level(db, resource), resource, BoardPermission.WRITE)


def get_effective_min_age(db: Database, resource) -> int | None:
    """`resource`'s own `min_age` if explicitly set, else its
    Community's `default_min_age` if it belongs to one (which may
    itself be `None`, meaning the Community imposes no age gate
    either), else `None` (no gate). Works for boards, channels, and file
    areas -- all three carry `min_age`/`community_id`."""
    if resource.min_age is not None:
        return resource.min_age
    community = get_community(db, resource.community_id)
    if community is not None:
        return community.default_min_age
    return None


def get_effective_name_requirement(db: Database, resource) -> str | None:
    """Symmetric counterpart to `get_effective_min_age` for
    `name_requirement`/`default_name_requirement`."""
    if resource.name_requirement is not None:
        return resource.name_requirement
    community = get_community(db, resource.community_id)
    if community is not None:
        return community.default_name_requirement
    return None


def get_effective_age_requirement(db: Database, resource) -> str | None:
    """How `resource`'s minimum age accepts an age (issue #1082): its own
    `age_requirement`, else its Community's `default_age_requirement`,
    else `None` -- the same cascade as `get_effective_name_requirement`."""
    own = getattr(resource, "age_requirement", None)
    if own is not None:
        return own
    community = get_community(db, resource.community_id)
    if community is not None:
        return community.default_age_requirement
    return None


def resource_age_gate(db: Database, user: User, resource) -> str:
    """`resource`'s age gate for `user`, through the Community cascade:
    `"pass"`, `"unverified"` (old enough by their own birthdate, but the
    gate wants a verified age) or `"fail"`. See
    `netbbs.attestation.age_gate`."""
    from netbbs.attestation import age_gate

    return age_gate(db, user, get_effective_min_age(db, resource), get_effective_age_requirement(db, resource))


def meets_resource_age(db: Database, user: User, resource) -> bool:
    """Whether `user` may enter `resource` as far as its age gate goes."""
    return resource_age_gate(db, user, resource) == "pass"


def resource_needs_verification(db: Database, user: User, resource) -> bool:
    """Whether `resource` will ask `user` for a verification they have not
    got: a verified name it requires, or a verified age it requires of a
    caller who is old enough by their own birthdate (issue #1082). What
    the lists' "needs verification" note says."""
    from netbbs.attestation import meets_name_requirement

    if not meets_name_requirement(db, user, get_effective_name_requirement(db, resource)):
        return True
    return resource_age_gate(db, user, resource) == "unverified"


def resource_age_visible(db: Database, user: User, resource) -> bool:
    """Whether `resource` is listed for `user` as far as its age gate goes.
    An age gate hides a resource from a caller it refuses outright, but
    one who is old enough by their own birthdate and only lacks a
    verified age still sees it, marked "needs verification" (issue #1082):
    that is something they can act on."""
    return resource_age_gate(db, user, resource) != "fail"


def _row_to_community(row: sqlite3.Row) -> Community:
    return Community(
        id=row["id"],
        name=row["name"],
        description=row["description"],
        hidden=bool(row["hidden"]),
        default_min_read_level=row["default_min_read_level"],
        default_min_write_level=row["default_min_write_level"],
        default_min_age=row["default_min_age"],
        default_name_requirement=row["default_name_requirement"],
        created_at=row["created_at"],
        position=row["position"],
        default_age_requirement=row_age_requirement(row, "default_age_requirement"),
    )
