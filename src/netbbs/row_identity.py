"""
Whether a board, file area, channel or Community object still names the row it was
read from (issue #1626).

SQLite gives a deleted newest row's number to the next row, so a screen that
opened an item before it was deleted holds a number which may by now belong
to a different one. The permanent identifier, made from the item's own
content, is never given out twice. Code that acts on an object it was handed
asks `still_exists` first; posts and files are matched on `post_id` and
`file_id` directly.
"""

from __future__ import annotations

from netbbs.storage.database import Database

# object_type (as in `moderator_grants`) -> (table, permanent identifier)
_ROWS: dict[str, tuple[str, str]] = {
    "board": ("boards", "board_id"),
    "file_area": ("file_areas", "area_id"),
    "channel": ("channels", "channel_id"),
    # Local only, so without an identifier of its own; no two are made at
    # the same microsecond.
    "community": ("communities", "created_at"),
}


def permanent_id(object_type: str, resource) -> str:
    """What tells `resource` from a later one with its row number."""
    return getattr(resource, _ROWS[object_type][1])


def row_exists(db: Database, object_type: str, row_id: int, key: str | None = None) -> bool:
    """Whether row `row_id` exists and, with `key`, is the item with that
    permanent identifier."""
    table, column = _ROWS[object_type]
    row = db.connection.execute(f"SELECT {column} FROM {table} WHERE id = ?", (row_id,)).fetchone()
    return row is not None and (key is None or row[0] == key)


def still_exists(db: Database, object_type: str, resource) -> bool:
    """Whether `resource`, read earlier, is still the item at its number:
    neither deleted nor replaced by a newer one."""
    return row_exists(db, object_type, resource.id, permanent_id(object_type, resource))
