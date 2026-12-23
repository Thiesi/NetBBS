"""
Callers who are inside a message board, a file area or a chat channel when
its entry rules change (issue #1625, design doc §5.1).

A place is entered once and may be visited for hours, so its rules are asked
again while the visit lasts, in two ways:

- **Pushed.** Whoever stores a change that may shut callers out calls
  `recheck_visits`. Every session inside that no longer meets the rules is put
  out at once, whichever of the place's screens it is on: they unwind as on a
  lost connection, which keeps unfinished text as a draft, and `visiting`
  catches them at the door. The shape of the level unwind
  (`session_registry.request_level_unwind`), one place further in.
- **Pulled.** The place's own screen asks after each key (`Visit.check`),
  for what no push reaches: a change made by the separate
  `python -m netbbs.admin`, or one that arrived over the Link.

Only losing the right to be there puts a caller out. One who may no longer
write stays as a reader: that is the place's own screen's business, and the
domain functions refuse the write by the settings stored now.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path

from netbbs.age_requirement import age_verification_refusal
from netbbs.auth.users import User, current_account
from netbbs.boards.boards import Board, current_board
from netbbs.communities import meets_read_gate, resource_age_gate
from netbbs.files.areas import FileArea, current_file_area
from netbbs.net.notices import announce
from netbbs.net.session import Session
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane

#: Why a caller may no longer be in the place visited, or `None`.
Refusal = Callable[[Database], str | None]


class PutOut(Exception):
    """The caller may no longer be here (`Visit.check`). `visiting` turns it
    into a notice and a return; nothing in between catches it."""

    def __init__(self, visit: Visit, reason: str) -> None:
        super().__init__(reason)
        self.visit = visit
        self.reason = reason


@dataclass(eq=False)
class Visit:
    """One session inside one place."""

    session: Session
    path: Path
    refusal: Refusal
    task: asyncio.Task | None
    #: How to put this caller out when that is not by unwinding the screens.
    put_out: Callable[[str], None] | None = None
    #: Set while a put-out is on its way to the session's task.
    pending: str | None = None

    def check(self, db: Database) -> None:
        """Raise `PutOut` if the caller may no longer be here. Also ends a
        visit whose screens swallowed the unwind."""
        reason = self.pending or self.refusal(db)
        if reason is not None:
            raise PutOut(self, reason)


#: Every visit in this process, a session's outer ones before its inner ones.
_visits: list[Visit] = []


def begin_visit(
    session: Session, path: Path, refusal: Refusal, *, put_out: Callable[[str], None] | None = None,
) -> Visit:
    """Note that `session` is inside a place whose rules `refusal` asks, on
    the node whose database is at `path`. With `put_out`, the place has a way
    out of its own (a channel, through the caller's `ChatHub` queue); without,
    use `visiting`, which catches the unwind."""
    visit = Visit(session, path, refusal, asyncio.current_task(), put_out)
    _visits.append(visit)
    return visit


def end_visit(visit: Visit) -> bool:
    """The caller has left. Returns whether the put-out, if one was pending,
    was the only cancellation of the task: a disconnect or a level unwind that
    arrived as well must go on."""
    _visits.remove(visit)
    if visit.pending is None or visit.put_out is not None:
        return True
    visit.pending = None
    return visit.task.uncancel() == 0


@contextlib.asynccontextmanager
async def visiting(session: Session, path: Path, refusal: Refusal) -> AsyncIterator[Visit]:
    """The span in which the caller is inside a place, on the task that runs
    its screens. A caller put out leaves the block here, with the reason
    announced for the list they land on; the code after it runs as after
    `[B]ack`."""
    visit = begin_visit(session, path, refusal)
    try:
        yield visit
    except asyncio.CancelledError:
        reason = visit.pending
        if not end_visit(visit) or reason is None:
            raise
    except PutOut as exc:
        end_visit(visit)
        if exc.visit is not visit:
            raise
        reason = exc.reason
    except BaseException:
        end_visit(visit)
        raise
    else:
        end_visit(visit)
        return
    # What was typed into the screen that went away is not for the list.
    discard_buffered_input = getattr(session, "discard_buffered_input", None)
    if discard_buffered_input is not None:
        await discard_buffered_input()
    announce(session, reason, tone="error")


async def recheck_visits(lane: DatabaseLane) -> None:
    """Put out every session that may no longer be where it is. Call it after
    a change that may shut callers out is stored: a place's or its Community's
    settings, a grant, a verification. Asks nothing while nobody is inside."""
    # A caller's own change ends their own visit at their next key (`check`).
    inside = [v for v in _visits if v.path == lane.path and v.task is not asyncio.current_task()]
    if not inside:
        return
    refused = await lane.run(lambda db: [(visit, visit.refusal(db)) for visit in inside])
    told: set[Session] = set()
    for visit, reason in refused:
        # The outermost place a session must leave takes it out of the rest.
        if reason is None or visit not in _visits or visit.session in told:
            continue
        told.add(visit.session)
        if visit.pending is None:
            _put_out(visit, reason)


def _put_out(visit: Visit, reason: str) -> None:
    under_way = next(
        (v for v in _visits if v.session is visit.session and v.pending is not None and v.put_out is None), None
    )
    visit.pending = reason
    if visit.put_out is not None:
        visit.put_out(reason)
    elif under_way is not None:
        # The task is being cancelled for another of its places. That one
        # cancellation now stops at this one: a second would count as a
        # disconnect.
        under_way.pending = None
    else:
        visit.task.cancel()


def board_refusal(db: Database, board: Board, user: User) -> str | None:
    """Why `user` may not be on `board` as it is stored now, or `None`."""
    return _read_refusal(db, current_board(db, board), user, f"The message board {board.name!r}")


def area_refusal(db: Database, area: FileArea, user: User) -> str | None:
    """Why `user` may not be in `area` as it is stored now, or `None`."""
    return _read_refusal(db, current_file_area(db, area), user, f"The file area {area.name!r}")


def _read_refusal(db: Database, resource: Board | FileArea | None, user: User, what: str) -> str | None:
    table = "file_areas" if isinstance(resource, FileArea) else "boards"
    if resource is None:
        return f"{what} no longer exists."
    if db.connection.execute(
        f"SELECT 1 FROM {table} WHERE id = ? AND link_hidden_at IS NOT NULL", (resource.id,)
    ).fetchone():
        return f"{what} was closed by the SysOp."
    # The level stored now: a session holds its own until the main menu.
    account = current_account(db, user) or user
    if not meets_read_gate(db, account, resource):
        return f"{what} is no longer open to your access level."
    age = resource_age_gate(db, account, resource)
    if age == "unverified":
        return age_verification_refusal(what)
    if age == "fail":
        return f"{what} has an age requirement you do not meet."
    return None
