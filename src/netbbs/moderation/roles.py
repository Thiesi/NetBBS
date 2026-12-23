"""
Moderator grants: the §13 read/write/edit/delete/approve (boards/file
areas) and edit/moderate/manage_members (channels) permission model,
layered on top of `netbbs.permissions.levels` rather than replacing
it. Level-gating answers "does this account meet a minimum level";
grants answer a narrower, additive question: "does this specific
account also hold this specific permission on this specific object —
or on every local object of this type, if locally-blanket."

See the design doc's sign-off for the reasoning behind the choices
this module encodes: a bitmask representation (matching §13's own
"settable individually or combined" phrasing), no partial-exception
blanket grants, and recording every grant/revoke in the shared
`netbbs.moderation.log` audit trail.

Four moderator scope tiers now exist: per-object, **Community-blanket**
(design doc §16 -- `object_id` is `None` *and* `community_id`
is set), local-blanket (`object_id` and `community_id` both `None`), and
Link-blanket ("global"). The last is unreachable until Phase 6's
Link-wide moderation exists and is deliberately not modeled by a third
`object_id` sentinel now — decide that shape once Phase 6 actually
needs it, rather than guessing today. Community-blanket is local-
blanket narrowed to one Community's membership, not a structurally new
kind of grant (design doc §16) -- same additive/no-partial-exception
shape as every other tier here, just with one more optional scope
column.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from enum import IntFlag, auto

from netbbs.auth.users import SYSOP_LEVEL, StaffPermission, User
from netbbs.moderation.log import record_action, record_action_without_commit
from netbbs.row_identity import row_exists
from netbbs.storage.database import Database
from netbbs.timeutil import utc_now_iso


class BoardPermission(IntFlag):
    """Board/file-area permission bits (design doc §13), settable
    individually or combined, per moderator, per board/area."""

    READ = auto()
    WRITE = auto()
    EDIT = auto()
    DELETE = auto()
    APPROVE = auto()


class ChannelPermission(IntFlag):
    """
    Chat channel permission bits — a deliberately different, smaller
    set than `BoardPermission`. Chat access itself has no read/write
    split (see `netbbs.chat.channels.Channel.min_level`), so there's
    no READ/WRITE bit here. MODERATE bundles kick/mute/ban into one
    bit rather than three separately-grantable ones: §13 describes
    them as a single bundled capability of being a chat moderator
    ("Chat moderators (non-SysOp) can kick/mute/ban within their
    scope"), not as independently combinable permissions the way
    board permissions are.
    """

    EDIT = auto()  # gates /topic changes
    MODERATE = auto()  # kick/mute/ban
    MANAGE_MEMBERS = auto()  # invite-only channel membership admin


_PERMISSION_ENUMS: dict[str, type[IntFlag]] = {
    "board": BoardPermission,
    "file_area": BoardPermission,
    "channel": ChannelPermission,
}

# Which table to resolve an object's own community_id from, for
# has_permission's/list_grants_for_object's Community-blanket fallback
# (design doc §16) -- the one place this module knows
# anything about boards/channels/file_areas specifically, rather than
# staying purely polymorphic over moderator_grants alone.
_COMMUNITY_LOOKUP_TABLES: dict[str, str] = {
    "board": "boards",
    "file_area": "file_areas",
    "channel": "channels",
}


class ModeratorGrantError(Exception):
    """Raised for an unknown `object_type`, or a permission bit that
    doesn't belong to that `object_type`'s enum (e.g. `ChannelPermission
    .MODERATE` passed for a `board`)."""


@dataclass(frozen=True)
class ModeratorGrant:
    id: int
    user_id: int
    object_type: str
    object_id: int | None  # None == blanket (local- or Community-), see module docstring
    permissions: int
    # None once that account was deleted (issue #1642), with its name in
    # `granted_by_label`.
    granted_by_user_id: int | None
    created_at: str
    # None == local-blanket (or a per-object grant); set == Community-
    # blanket, scoped to one Community's membership (design doc §16).
    # Only meaningful when object_id is also None -- a
    # per-object grant with a non-NULL community_id is never produced
    # by grant_permissions, since a specific object's own community_id
    # already answers that question without needing it duplicated here.
    community_id: int | None
    granted_by_label: str | None = None

    def has(self, permission: IntFlag) -> bool:
        return bool(self.permissions & int(permission))


#: The board and file-area bits that make a moderator. READ and WRITE are
#: access, not authority: they let an account past an area's level, as the
#: level itself does.
MODERATOR_BOARD_PERMISSIONS = BoardPermission.EDIT | BoardPermission.DELETE | BoardPermission.APPROVE


def _is_moderator_grant(object_type: str, permissions: int) -> bool:
    if object_type == "channel":
        return bool(permissions)
    return bool(permissions & int(MODERATOR_BOARD_PERMISSIONS))


def holds_moderator_powers(db: Database, user: User) -> bool:
    """Whether `user` holds a moderator grant anywhere: an edit, delete or
    approve bit on a board or file area, or any channel bit."""
    return db.connection.execute(
        "SELECT 1 FROM moderator_grants WHERE user_id = ? AND ("
        "(object_type IN ('board', 'file_area') AND (permissions & ?) != 0) "
        "OR (object_type = 'channel' AND permissions != 0)) LIMIT 1",
        (user.id, int(MODERATOR_BOARD_PERMISSIONS)),
    ).fetchone() is not None


def _refuse_guest_moderator(db: Database, target: User) -> None:
    """Issue #1075: the guest account is every anonymous caller, so a
    moderator grant on it would make each of them a moderator."""
    from netbbs.guest import guest_grant_refusal, is_guest_account

    if is_guest_account(db, target):
        raise ModeratorGrantError(guest_grant_refusal(target, "a moderator grant"))


_OBJECT_NOUNS = {"board": "message board", "file_area": "file area", "channel": "chat channel"}


def _require_community(db: Database, community_id: int | None, key: str | None) -> None:
    if community_id is not None and not row_exists(db, "community", community_id, key):
        raise ModeratorGrantError("that Community no longer exists")


def grant_permissions(
    db: Database,
    target: User,
    *,
    object_type: str,
    object_id: int | None,
    permissions: IntFlag,
    granted_by: User,
    community_id: int | None = None,
    object_key: str | None = None,
    community_key: str | None = None,
) -> ModeratorGrant:
    """
    Grant `permissions` to `target` on one object, on every local
    object of `object_type` (`object_id` is `None`, `community_id` is
    also `None` -- a local-blanket grant), or on every object of
    `object_type` currently or later belonging to one Community
    (`object_id` is `None`, `community_id` is set -- design doc §16's
    Community-blanket tier).

    Additive: repeating this call for the same (user, object_type,
    object_id, community_id) combines with whatever bits are already
    granted, rather than requiring the caller to already know and
    re-specify the existing set. Use `revoke_permissions` to remove
    specific bits. `community_id` is ignored (must be left `None`) when
    `object_id` is set -- a per-object grant's scope is already fully
    determined by the object itself.

    Raises `ModeratorGrantError` when the object or Community is gone:
    `moderator_grants.object_id` has no foreign key, so a grant stored
    after its board was deleted would fall to the next board with that
    number (issue #1626). `object_key` and `community_key`, the
    `netbbs.row_identity.permanent_id` of what the SysOp picked, also
    refuse one that already has a successor.
    """
    enum_type = _validate_permission_type(object_type, permissions)
    db.connection.execute("BEGIN IMMEDIATE")
    try:
        if _is_moderator_grant(object_type, int(permissions)):
            _refuse_guest_moderator(db, target)
        if object_id is not None and not row_exists(db, object_type, object_id, object_key):
            raise ModeratorGrantError(f"that {_OBJECT_NOUNS[object_type]} no longer exists")
        _require_community(db, community_id, community_key)
        row = _get_grant_row(db, target.id, object_type, object_id, community_id)
        if row is None:
            db.connection.execute(
                """
                INSERT INTO moderator_grants
                    (user_id, object_type, object_id, permissions, granted_by_user_id, created_at, community_id)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (target.id, object_type, object_id, int(permissions), granted_by.id, utc_now_iso(), community_id),
            )
        else:
            db.connection.execute(
                "UPDATE moderator_grants SET permissions = ?, granted_by_user_id = ?, granted_by_label = NULL "
                "WHERE id = ?",
                (row["permissions"] | int(permissions), granted_by.id, row["id"]),
            )
        record_action_without_commit(
            db,
            actor=granted_by,
            action="grant",
            object_type=object_type,
            object_id=object_id,
            target_user_id=target.id,
            detail=_describe(enum_type, int(permissions)),
        )
    except BaseException:
        db.connection.rollback()
        raise
    db.connection.commit()
    return _get_grant(db, target.id, object_type, object_id, community_id)


def grant_everywhere(
    db: Database,
    target: User,
    *,
    board_permissions: BoardPermission,
    channel_permissions: ChannelPermission,
    granted_by: User,
    community_id: int | None = None,
    community_key: str | None = None,
) -> list[ModeratorGrant]:
    """
    Moderation of every board, file area and channel as one action (design
    doc §5.2, issue #836 F131): the three blanket grants -- local, or
    Community-blanket with `community_id` -- written and audited in one
    transaction, so a SysOp never ends up with two of the three. Additive,
    like `grant_permissions`.
    """
    wanted = (
        ("board", board_permissions),
        ("file_area", board_permissions),
        ("channel", channel_permissions),
    )
    for object_type, permissions in wanted:
        _validate_permission_type(object_type, permissions)
    db.connection.execute("BEGIN IMMEDIATE")
    try:
        if any(_is_moderator_grant(object_type, int(permissions)) for object_type, permissions in wanted):
            _refuse_guest_moderator(db, target)
        _require_community(db, community_id, community_key)
        for object_type, permissions in wanted:
            row = _get_grant_row(db, target.id, object_type, None, community_id)
            if row is None:
                db.connection.execute(
                    """
                    INSERT INTO moderator_grants
                        (user_id, object_type, object_id, permissions, granted_by_user_id, created_at, community_id)
                    VALUES (?, ?, NULL, ?, ?, ?, ?)
                    """,
                    (target.id, object_type, int(permissions), granted_by.id, utc_now_iso(), community_id),
                )
            else:
                db.connection.execute(
                    "UPDATE moderator_grants SET permissions = ?, granted_by_user_id = ?, granted_by_label = NULL "
                    "WHERE id = ?",
                    (row["permissions"] | int(permissions), granted_by.id, row["id"]),
                )
            record_action_without_commit(
                db, actor=granted_by, action="grant", object_type=object_type, object_id=None,
                target_user_id=target.id, detail=_describe(_PERMISSION_ENUMS[object_type], int(permissions)),
            )
    except BaseException:
        db.connection.rollback()
        raise
    else:
        db.connection.commit()
    return [_get_grant(db, target.id, object_type, None, community_id) for object_type, _ in wanted]


def revoke_permissions(
    db: Database,
    target: User,
    *,
    object_type: str,
    object_id: int | None,
    permissions: IntFlag,
    revoked_by: User,
    community_id: int | None = None,
) -> ModeratorGrant | None:
    """
    Remove `permissions` from target's existing grant (matched the same
    way `grant_permissions` scopes one -- see that function's
    docstring). If nothing is left in the mask afterwards, the grant
    row is deleted entirely and None is returned. A no-op (still
    logged) if target had no grant to begin with — same "idempotent
    removal" shape as `netbbs.moderation.blocklist.unblock_user`.
    """
    from netbbs.moderation.log import record_action_without_commit

    enum_type = _validate_permission_type(object_type, permissions)
    db.connection.execute("BEGIN IMMEDIATE")
    try:
        row = _get_grant_row(db, target.id, object_type, object_id, community_id)
        if row is not None:
            new_mask = row["permissions"] & ~int(permissions)
            if new_mask == 0:
                db.connection.execute("DELETE FROM moderator_grants WHERE id = ?", (row["id"],))
            else:
                db.connection.execute(
                    "UPDATE moderator_grants SET permissions = ? WHERE id = ?",
                    (new_mask, row["id"]),
                )
        record_action_without_commit(
            db,
            actor=revoked_by,
            action="revoke",
            object_type=object_type,
            object_id=object_id,
            target_user_id=target.id,
            detail=_describe(enum_type, int(permissions)),
        )
    except BaseException:
        db.connection.rollback()
        raise
    db.connection.commit()
    return _get_grant(db, target.id, object_type, object_id, community_id)


def has_permission(
    db: Database,
    user: User,
    *,
    object_type: str,
    object_id: int,
    permission: IntFlag,
) -> bool:
    """
    Does `user` hold `permission` on this object — either via a grant
    on it specifically, a Community-blanket grant covering the
    Community this object currently belongs to (design doc §16), or a
    local-blanket grant covering every local object of
    `object_type`? (Deliberately no partial-exception blanket grants —
    see the design doc's sign-off.)

    SysOp-level always satisfies this, with zero grant rows required
    (design doc -- board/area management is a deliberate, cross-
    cutting decision -- confirmed to also apply to every existing
    consumer of this function, not just new board/area moderation:
    chat's `/mute`/`/ban`/`/kick`, Tab-completion visibility, etc.).
    Input validation still runs first regardless of caller identity, so
    a SysOp passing a nonsensical `object_type`/`permission`
    combination still gets caught rather than silently bypassed.
    The moderate-everything staff permission (design doc §5.6) satisfies
    it the same way, read from `user` as passed, like the level.
    `get_grant`/`list_grants_for_object` are deliberately *not* given
    the same treatment -- those answer "what grants actually exist",
    used for admin displays, and must stay literal.
    """
    _validate_permission_type(object_type, permission)
    if user.user_level >= SYSOP_LEVEL:
        return True
    if user.has_staff(StaffPermission.MODERATE_ALL):
        # Design doc §5.6: every moderator permission on every board, file
        # area and channel, local and carried -- as if a local-blanket
        # grant of every bit existed for each object type.
        return True
    community_id = _resolve_object_community_id(db, object_type, object_id)
    rows = db.connection.execute(
        "SELECT permissions FROM moderator_grants "
        "WHERE user_id = ? AND object_type = ? AND ("
        "  object_id = ?"
        "  OR (object_id IS NULL AND community_id IS NULL)"
        "  OR (object_id IS NULL AND community_id = ?)"
        ")",
        (user.id, object_type, object_id, community_id),
    ).fetchall()
    combined = 0
    for row in rows:
        combined |= row["permissions"]
    if combined & int(permission):
        return True
    # Issue #1359 (design doc §16, issue #1357): a carried linked board or
    # channel whose origin delegated this to the user, by Link.
    from netbbs.link.moderators import holds_link_permission

    return holds_link_permission(db, user, object_type=object_type, object_id=object_id, permission=permission)


def get_grant(
    db: Database, user: User, *, object_type: str, object_id: int | None, community_id: int | None = None
) -> ModeratorGrant | None:
    """The grant row exactly matching this (user, object_type,
    object_id, community_id) — does NOT fold in a separate blanket
    grant the way `has_permission` does."""
    return _get_grant(db, user.id, object_type, object_id, community_id)


def list_grants_for_user(db: Database, user: User) -> list[ModeratorGrant]:
    rows = db.connection.execute(
        "SELECT * FROM moderator_grants WHERE user_id = ? ORDER BY object_type, object_id",
        (user.id,),
    ).fetchall()
    return [_row_to_grant(row) for row in rows]


_KIND_WORDS: dict[str, tuple[str, str]] = {
    # object_type -> (one, every)
    "board": ("board", "boards"),
    "file_area": ("file area", "file areas"),
    "channel": ("channel", "channels"),
}


def describe_grant(db: Database, grant: ModeratorGrant) -> str:
    """One grant in words (design doc §5.6: the account detail's grant
    summary, which the Operators list repeats): `board "News": approve,
    delete`, `every file area: approve`, `channels in "Pens": moderate`.
    Permission names are lower-case; an object or Community that is gone
    reads as its id."""
    one, every = _KIND_WORDS[grant.object_type]
    bits = _describe(_PERMISSION_ENUMS[grant.object_type], grant.permissions).lower().replace("_", " ")
    bits = bits.replace(",", ", ")
    if grant.object_id is not None:
        table = _COMMUNITY_LOOKUP_TABLES[grant.object_type]
        row = db.connection.execute(f"SELECT name FROM {table} WHERE id = ?", (grant.object_id,)).fetchone()
        scope = f'{one} "{row["name"]}"' if row is not None else f"{one} #{grant.object_id}"
    elif grant.community_id is not None:
        row = db.connection.execute("SELECT name FROM communities WHERE id = ?", (grant.community_id,)).fetchone()
        name = f'"{row["name"]}"' if row is not None else f"#{grant.community_id}"
        scope = f"{every} in {name}"
    else:
        scope = f"every {one}"
    return f"{scope}: {bits}"


def list_grants_for_object(db: Database, *, object_type: str, object_id: int) -> list[ModeratorGrant]:
    """Every grant that applies to this object: per-object grants on
    it specifically, any Community-blanket grant over the Community it
    currently belongs to, plus any local-blanket grant over its
    object_type."""
    community_id = _resolve_object_community_id(db, object_type, object_id)
    rows = db.connection.execute(
        "SELECT * FROM moderator_grants WHERE object_type = ? AND ("
        "  object_id = ?"
        "  OR (object_id IS NULL AND community_id IS NULL)"
        "  OR (object_id IS NULL AND community_id = ?)"
        ")",
        (object_type, object_id, community_id),
    ).fetchall()
    return [_row_to_grant(row) for row in rows]


def list_grants_for_community(db: Database, community_id: int) -> list[ModeratorGrant]:
    """Every Community-blanket grant scoped to this Community, across
    every user and object_type -- used by
    `netbbs.communities.delete_community`'s callers to show the blast
    radius (design doc §16's confirmation prompt: "...and M
    moderator grant(s)...") before deleting."""
    rows = db.connection.execute(
        "SELECT * FROM moderator_grants WHERE community_id = ?", (community_id,)
    ).fetchall()
    return [_row_to_grant(row) for row in rows]


def _resolve_object_community_id(db: Database, object_type: str, object_id: int) -> int | None:
    """The Community `object_id` (a board/channel/file_area row)
    currently belongs to, or `None` if it belongs to none / no longer
    exists. The one place this module looks outside `moderator_grants`
    itself -- see `_COMMUNITY_LOOKUP_TABLES`'s comment."""
    table = _COMMUNITY_LOOKUP_TABLES[object_type]
    row = db.connection.execute(f"SELECT community_id FROM {table} WHERE id = ?", (object_id,)).fetchone()
    return row["community_id"] if row is not None else None


def _validate_permission_type(object_type: str, permissions: IntFlag) -> type[IntFlag]:
    try:
        enum_type = _PERMISSION_ENUMS[object_type]
    except KeyError:
        raise ModeratorGrantError(
            f"unknown object_type {object_type!r}; expected one of {sorted(_PERMISSION_ENUMS)}"
        ) from None
    if not isinstance(permissions, enum_type):
        raise ModeratorGrantError(
            f"{permissions!r} is not a {enum_type.__name__} member, "
            f"which object_type {object_type!r} requires"
        )
    return enum_type


def _describe(enum_type: type[IntFlag], mask: int) -> str:
    names = [flag.name for flag in enum_type if flag.value & mask and flag.name]
    return ",".join(names) if names else "none"


def _get_grant_row(
    db: Database, user_id: int, object_type: str, object_id: int | None, community_id: int | None = None
) -> sqlite3.Row | None:
    return db.connection.execute(
        "SELECT * FROM moderator_grants "
        "WHERE user_id = ? AND object_type = ? AND object_id IS ? AND community_id IS ?",
        (user_id, object_type, object_id, community_id),
    ).fetchone()


def _get_grant(
    db: Database, user_id: int, object_type: str, object_id: int | None, community_id: int | None = None
) -> ModeratorGrant | None:
    row = _get_grant_row(db, user_id, object_type, object_id, community_id)
    return _row_to_grant(row) if row is not None else None


def _row_to_grant(row: sqlite3.Row) -> ModeratorGrant:
    return ModeratorGrant(
        id=row["id"],
        user_id=row["user_id"],
        object_type=row["object_type"],
        object_id=row["object_id"],
        permissions=row["permissions"],
        granted_by_user_id=row["granted_by_user_id"],
        created_at=row["created_at"],
        community_id=row["community_id"],
        granted_by_label=row["granted_by_label"],
    )
