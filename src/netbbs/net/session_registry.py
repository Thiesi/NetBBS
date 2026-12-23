"""
Node-wide registry of every currently connected session (design doc
§13.8) — the piece a deliberate,
coordinated node shutdown needs that nothing else in the codebase
provides: a way to reach *every* connection regardless of what screen
it's on, and a way to forcibly end all of them.

Deliberately separate from `netbbs.chat.presence.PresenceRegistry`:
presence only tracks *authenticated* accounts' live session counts
(needed for `/away`'s "clears on final logout" semantics); this tracks
every connected session, authenticated or not, since a shutdown needs
to reach someone still sitting at the login prompt too — see
`netbbs.net.login_flow.handle_session`, where `enter`/`leave` are
called at the very top, before login even begins.
"""

from __future__ import annotations

import asyncio
import datetime
import time
from collections import deque
from dataclasses import dataclass, field

from netbbs.auth.users import SYSOP_LEVEL
from netbbs.net.session import Session, SessionClosedError
from netbbs.timeutil import utc_now_iso

# How long a client that has stopped reading may hold up its own
# disconnection while it is told why (issue #29).
NOTICE_TIMEOUT_SECONDS = 1.0


@dataclass
class _Entry:
    """Internal, mutable — `username` starts `None` and is filled in
    later by `mark_authenticated` once login succeeds; a session sits
    at the login prompt (or never authenticates at all) for some of its
    lifetime, and this registry has always covered that too (see the
    module docstring). `is_sysop` (design doc §13.8) defaults `False`
    for exactly the same reason: an unauthenticated or ordinary-account
    session is correctly treated as "not a SysOp" by `broadcast_to_all`/
    `disconnect_all`'s `exclude_sysops` filter without needing its own
    special case.

    `session_id` (issue #113) has no default -- `enter()` is the only
    place one is ever minted, from `ActiveSessionRegistry`'s own
    monotonic counter, so there is no sensible value to fall back to."""

    task: asyncio.Task
    session_id: int
    username: str | None = None
    is_sysop: bool = False
    connected_at: str = field(default_factory=utc_now_iso)
    # Issue #762: the idle clock's starting point until the first keystroke.
    entered_monotonic: float = 0.0
    # Issue #659: the access this session's screens are currently running
    # with -- see `record_account`.
    user_level: int | None = None
    can_verify_identity: bool = False
    staff_permissions: int = 0
    recheck: asyncio.Event = field(default_factory=asyncio.Event)
    account_changed: asyncio.Event = field(default_factory=asyncio.Event)
    unwind_armed: bool = False
    unwind_pending: bool = False


@dataclass(frozen=True)
class SessionSummary:
    """A read-only snapshot of one registered session, for admin
    display — deliberately
    doesn't expose the raw `Task`, only what a "who's connected" view
    needs.

    `session_id` (issue #113): a compact, NetBBS-owned, node-lifetime
    identifier -- what the shared picker identifies a Who screen's row
    by (reopening the list on it), replacing `id(session)`
    (Python's own process-local object identity, memory-address-like on
    CPython and entirely accidental as a *stable* value -- it only
    happens to stay fixed for as long as nothing else reuses that
    address, not a guarantee this registry can rely on or that means
    anything to a caller). Assigned once, in `enter()`, and never reused
    within this registry's own process lifetime (see that method's own
    docstring) -- `session` itself is kept alongside it, unchanged, for
    every actual disconnect/notify operation, which still need the real
    object, not just its display number."""

    session: Session
    session_id: int
    username: str | None
    connected_at: str
    peer_address: str | None
    # Issue #762, for the SysOp monitor: seconds since the caller last
    # sent input (since connecting, before the first key), and where they
    # are -- see `netbbs.net.session_activity`.
    idle_seconds: float = 0.0
    activity: tuple[str, ...] = ()
    is_sysop: bool = False
    # Issue #763: time online, from the monotonic clock, so a host clock
    # step cannot freeze or inflate it the way subtracting two wall-clock
    # `connected_at` readings would.
    connected_seconds: float = 0.0


#: How many recent session events the SysOp monitor can show (issue #763).
#: Memory only, gone at restart: the durable record is the session history
#: and the moderation log.
RECENT_EVENT_LIMIT = 50


@dataclass(frozen=True)
class SessionEvent:
    """One line of the SysOp monitor's event tail: a login, a logoff, or
    something a SysOp did to a session."""

    at: datetime.datetime
    text: str


class ActiveSessionRegistry:
    """One instance per running node (constructed once in
    `netbbs.__main__`, alongside `hub`/`presence`/`mailbox`, and
    threaded down through `handle_session`)."""

    def __init__(self) -> None:
        self._sessions: dict[Session, _Entry] = {}
        # Issue #113: a plain incrementing counter, node-lifetime only --
        # never persisted, never reset except by a process restart (which
        # also empties self._sessions itself, so there is no stale ID
        # left over to collide with). Deliberately never reused even
        # after a session leaves -- see enter()'s own docstring for why
        # reuse, not merely uniqueness among *currently* connected
        # sessions, is the property that actually matters here.
        self._next_session_id = 1
        # Issue #763: the monitor's uptime and its event tail.
        self.started_monotonic = time.monotonic()
        self._events: deque[SessionEvent] = deque(maxlen=RECENT_EVENT_LIMIT)

    def note_event(self, text: str) -> None:
        """Add a line to the monitor's event tail. Lead with what happened
        ("login (ssh): alice"): a narrow screen cuts the end of the line, and
        names may be long."""
        self._events.append(SessionEvent(at=datetime.datetime.now(datetime.timezone.utc), text=text))

    def recent_events(self) -> list[SessionEvent]:
        """The event tail, oldest first."""
        return list(self._events)

    def enter(self, session: Session) -> None:
        """Register `session` as connected. Records the *current*
        asyncio task (the one running this connection's handler) so
        `disconnect_all`/`disconnect_one` can cancel it directly later.

        Also mints this session's own `session_id` (issue #113) from
        this registry's monotonic counter -- unique for the lifetime of
        this process, and specifically never reused even once a session
        leaves and a later one connects. Reuse, not just uniqueness among
        currently-listed sessions, is the property a Who picker actually
        needs: `pick_item`'s own page is a snapshot, and a SysOp reading
        a page, having someone disconnect, then someone new connect and
        receive that same now-freed number, before pressing a key, could
        otherwise target the wrong live session entirely -- exactly the
        class of bug `id(session)` was already immune to only by
        accident (a freed object's address isn't reliably reused that
        quickly), which a plain `len(self._sessions)`-style counter would
        not be."""
        task = asyncio.current_task()
        assert task is not None, "enter() must be called from within the connection's own task"
        session_id = self._next_session_id
        self._next_session_id += 1
        self._sessions[session] = _Entry(task=task, session_id=session_id, entered_monotonic=time.monotonic())

    def leave(self, session: Session) -> None:
        entry = self._sessions.pop(session, None)
        if entry is not None and entry.username is not None:
            self.note_event(f"left: {entry.username}")

    def mark_authenticated(self, session: Session, username: str, *, is_sysop: bool = False) -> None:
        """Records which account `session` authenticated as, once login
        succeeds — called from `netbbs.net.login_flow.run_authenticated_
        session` right where `presence.enter(user.username)` already
        happens. A no-op if `session` isn't (or is no longer)
        registered, matching `leave`'s own tolerance of that.

        `is_sysop` (design doc §13.8) records whether this session's
        account is currently SysOp-level, for `broadcast_to_all`/
        `disconnect_all`'s `exclude_sysops` filter -- `[D]rain` targets
        ordinary users while leaving a SysOp free to keep managing the
        node during their own drain."""
        entry = self._sessions.get(session)
        if entry is not None:
            entry.username = username
            entry.is_sysop = is_sysop
            self.note_event(f"login ({getattr(session, 'transport_name', 'unknown')}): {username}")

    # -- live access changes (issue #659) ------------------------------------
    #
    # A session's screens run on the `User` read at login. When a SysOp
    # changes that account's level (or its verify-identity permission),
    # `netbbs.net.login_flow`'s account watcher compares the stored row
    # with the baseline recorded here. A gain sets `account_changed`, and
    # the main menu re-reads the account the next time it is shown. A
    # loss must not wait for that: a demoted SysOp could keep using the
    # console they are sitting in. The watcher then cancels the session's
    # task with `unwind_pending` set, and the main menu -- the only frame
    # that arms the unwind -- catches that one cancellation, uncancels
    # the task and redraws with the fresh account. Every screen in
    # between unwinds through the same `finally` cleanup a disconnect
    # already relies on.

    def record_account(
        self, session: Session, *, user_level: int, can_verify_identity: bool, staff_permissions: int = 0
    ) -> None:
        """Record the access `session`'s screens are now running with,
        and keep `is_sysop` (drain's `exclude_sysops`) in step with it."""
        entry = self._sessions.get(session)
        if entry is not None:
            entry.user_level = user_level
            entry.can_verify_identity = can_verify_identity
            entry.staff_permissions = staff_permissions
            entry.is_sysop = user_level >= SYSOP_LEVEL

    def account_baseline(self, session: Session) -> tuple[int, bool, int] | None:
        """`(user_level, can_verify_identity, staff_permissions)` as last
        recorded, or `None` for a session that is unregistered or has no
        account recorded."""
        entry = self._sessions.get(session)
        if entry is None or entry.user_level is None:
            return None
        return entry.user_level, entry.can_verify_identity, entry.staff_permissions

    def recheck_event(self, session: Session) -> asyncio.Event | None:
        """Set to wake `session`'s account watcher before its next poll."""
        entry = self._sessions.get(session)
        return entry.recheck if entry is not None else None

    def account_changed_event(self, session: Session) -> asyncio.Event | None:
        """Set by the account watcher when `session`'s access changed; the
        main menu races it against its key read and clears it when it
        re-reads the account."""
        entry = self._sessions.get(session)
        return entry.account_changed if entry is not None else None

    def request_account_recheck(self, username: str) -> None:
        """Wake the account watcher of every session signed in as
        `username`, so an in-process level change applies now rather than
        at the next poll. The poll still covers changes made by another
        process (`python -m netbbs.admin`)."""
        for entry in self._sessions.values():
            if entry.username == username:
                entry.recheck.set()

    def arm_level_unwind(self, session: Session, armed: bool) -> None:
        """Only the main menu arms the unwind, for exactly the span in
        which it catches it. Outside that span -- the post-login prompts,
        the logoff path -- a cancellation would end the session instead
        of returning it to the menu, so `request_level_unwind` refuses."""
        entry = self._sessions.get(session)
        if entry is not None:
            entry.unwind_armed = armed

    def request_level_unwind(self, session: Session) -> bool:
        """Cancel `session`'s task so it unwinds to the main menu. Does
        nothing when the main menu is not armed or an unwind is already
        pending -- a second cancel would count as a real one and
        disconnect the session."""
        entry = self._sessions.get(session)
        if entry is None or not entry.unwind_armed or entry.unwind_pending:
            return False
        entry.unwind_pending = True
        entry.task.cancel()
        return True

    def finish_level_unwind(self, session: Session) -> bool:
        """Retire a pending unwind from inside `session`'s own task.

        Returns `True` when the unwind was the only cancellation of the
        task, so the caller may carry on. Returns `False` when nothing was
        pending, or when a real cancellation (disconnect, shutdown, drain)
        arrived as well; that one must keep propagating.

        Also called on the main menu's ordinary path: if a screen
        swallowed the unwind's `CancelledError`, the request is still
        pending and the task still counts the cancellation, which would
        confuse any later `asyncio.timeout`.
        """
        entry = self._sessions.get(session)
        if entry is None or not entry.unwind_pending:
            return False
        entry.unwind_pending = False
        return entry.task.uncancel() == 0

    def list_entries(self) -> list[SessionSummary]:
        """A snapshot of every currently connected session, for the
        `[N]ode` admin menu's `[W]ho` screen and the SysOp monitor.
        In-memory only: the monitor calls this on every refresh tick."""
        now = time.monotonic()
        summaries = []
        for session, entry in self._sessions.items():
            last_input = getattr(session, "last_input_at", None)
            since = entry.entered_monotonic if last_input is None else max(last_input, entry.entered_monotonic)
            summaries.append(SessionSummary(
                session=session,
                session_id=entry.session_id,
                username=entry.username,
                connected_at=entry.connected_at,
                peer_address=session.peer_address,
                idle_seconds=max(0.0, now - since),
                activity=tuple(getattr(session, "activity", ())),
                is_sysop=entry.is_sysop,
                connected_seconds=max(0.0, now - entry.entered_monotonic),
            ))
        return summaries

    def __len__(self) -> int:
        return len(self._sessions)

    async def broadcast_to_all(self, text: str, *, exclude_sysops: bool = False) -> None:
        """
        Deliver `text` to every currently connected session, regardless
        of what it's blocked reading — the same "write concurrently
        while a read is in progress" pattern `netbbs.net.chat_flow`'s
        two-task chat loop already relies on (see that module's
        docstring on why concurrent `write()` calls are safe: a
        transport buffers a whole message before ever awaiting
        `drain()`, so one write can't be interleaved mid-message by
        another).

        Uses `session.pinned_notice_hook` when a screen has installed
        one, falling back to a plain `write_line` otherwise (every
        screen except `netbbs.net.chat_flow`'s chat loop, which is the
        only one that currently sets it) — see `Session.
        pinned_notice_hook`'s own docstring for why a screen with
        reserved/pinned rows needs this instead of a raw write. This
        module stays deliberately unaware of *what* the hook does or
        that it's chat-specific; it only knows "call this instead, if
        given."

        Iterates a *snapshot* of the session list, not the live dict —
        same reasoning as `netbbs.chat.hub.ChatHub.broadcast`'s own
        snapshot: a session disconnecting mid-broadcast (via `leave()`,
        called concurrently from its own connection task) must not
        raise `RuntimeError: dictionary changed size during iteration`.
        A session that's already gone by the time its write is
        attempted just silently doesn't receive this message, rather
        than aborting the broadcast for everyone still connected.

        `exclude_sysops` (design doc §13.8, `[D]rain`) skips any
        session whose account was SysOp-level as of its own
        `mark_authenticated` call -- a SysOp draining ordinary users off
        the node isn't warning themselves (or another SysOp) to leave.
        """
        for session, entry in list(self._sessions.items()):
            if exclude_sysops and entry.is_sysop:
                continue
            try:
                if session.pinned_notice_hook is not None:
                    await session.pinned_notice_hook(text)
                else:
                    await session.write_line(text)
            except SessionClosedError:
                pass

    async def disconnect_all(self, *, exclude_sysops: bool = False) -> None:
        """
        Forcibly end every currently connected session: cancel each
        one's task (interrupting whatever it's blocked on — a menu
        prompt, a chat read, anything) and wait for all of them to
        actually finish unwinding through their own existing
        `finally: await session.close()` cleanup, rather than firing
        cancellation and moving on without confirming it took effect.

        Must never be `await`ed directly from within one of the very
        sessions being disconnected (design doc -- node management):
        that session's own task would then be cancelling itself while
        being one of the tasks this method's own `gather()` is waiting
        on — the same species of hazard also guarded against in
        `netbbs.net.chat_flow._chat_loop`. Callers
        triggering this from inside a live session (the `[N]ode` admin
        menu's shutdown/drain commands) fire it as an independent
        background task instead — see `netbbs.net.shutdown.
        run_shutdown_sequence`/`run_drain_sequence`'s own docstrings.

        `exclude_sysops` (design doc §13.8, `[D]rain`) -- see
        `broadcast_to_all`'s identical parameter for why.
        """
        tasks = [
            entry.task for entry in self._sessions.values() if not (exclude_sysops and entry.is_sysop)
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def sessions_for_username(self, username: str) -> list[Session]:
        """
        Every currently registered session authenticated as `username`
        (GitHub issue #29) -- an account can hold more than one live
        session at once, and a SysOp disabling/deleting it needs to
        reach all of them, not just whichever one happens to be found
        first. Case-sensitive exact match against whatever
        `mark_authenticated` recorded, matching how canonical usernames
        are compared everywhere else in this codebase.
        """
        return [
            session
            for session, entry in self._sessions.items()
            if entry.username == username
        ]

    async def disconnect_username(
        self, username: str, *, exclude_session: Session | None = None, notice: str | None = None
    ) -> int:
        """
        Forcibly end every currently registered session authenticated
        as `username` (GitHub issue #29) -- the immediate, in-process
        half of revoking a disabled/deleted account's access, the same
        way `disconnect_one` ends a single targeted session.

        `exclude_session`, if given, is skipped entirely rather than
        disconnected -- for the same self-referential-cancellation
        hazard `disconnect_all`'s docstring describes: a session
        disconnecting itself via this path would be awaiting its own
        task's cancellation. Pass the *acting* SysOp's own session here
        when they might be targeting their own account, so their
        current session keeps running (the cross-process revalidation
        boundary in `netbbs.net.main_menu._main_menu` is what actually
        ends it, at the next safe checkpoint, rather than this method
        pretending it safely can).

        `notice` is shown to each first (issue #1641). A client that has
        stopped reading gets `NOTICE_TIMEOUT_SECONDS`, all of them at once,
        and is then disconnected without it.

        Returns how many sessions were actually disconnected.
        """
        targets = [
            session for session in self.sessions_for_username(username) if session != exclude_session
        ]
        if notice is not None:
            await asyncio.gather(
                *(asyncio.wait_for(self.notify_one(session, notice), NOTICE_TIMEOUT_SECONDS) for session in targets),
                return_exceptions=True,
            )
        for session in targets:
            await self.disconnect_one(session)
        return len(targets)

    async def notify_one(self, session: Session, text: str, *, ring: str | None = None) -> bool:
        """
        Deliver `text` to just `session` -- the same hook-or-`write_line`
        dispatch `broadcast_to_all` already uses per recipient (design
        doc -- node management), for a single targeted notice rather
        than every connected session. The `[N]ode` `[W]ho` screen's own
        optional custom message, shown to a session right before a
        SysOp disconnects it, is what this exists for: written here,
        directly to the target, before `disconnect_one` ends its
        connection, not broadcast to everyone else too.

        Returns `False` without raising if `session` isn't (or is no
        longer) registered, or if delivery itself fails
        (`SessionClosedError` — the target disconnected on its own in
        the meantime) — matching `disconnect_one`'s own tolerance for a
        session that's already gone by the time this runs.
        """
        entry = self._sessions.get(session)
        if entry is None:
            return False
        try:
            if session.pinned_notice_hook is not None:
                await session.pinned_notice_hook(text)
                # Issue #1302: a notice with a ring flag (`ring`, its
                # sender) rings only where chat has installed a bell --
                # the chat screens and direct chat.
                bell_hook = getattr(session, "chat_bell_hook", None)
                if ring is not None and bell_hook is not None:
                    await bell_hook(ring)
            else:
                await session.write_line(text)
            return True
        except SessionClosedError:
            return False

    async def disconnect_one(self, session: Session) -> bool:
        """
        Forcibly end just `session`'s connection, the same way
        `disconnect_all` ends every one of them, from the `[N]ode`
        `[W]ho` screen. Returns `False`
        without doing anything if `session` isn't (or is no longer)
        registered, `True` otherwise.

        Safe to `await` directly, *unlike* `disconnect_all` above,
        provided `session` is never the caller's own currently-running
        session (the `[W]ho` screen enforces this at the UI level,
        refusing to target yourself) — cancelling and gathering a
        *different* task than the one currently running has none of
        that method's self-referential hazard.
        """
        entry = self._sessions.get(session)
        if entry is None:
            return False
        entry.task.cancel()
        await asyncio.gather(entry.task, return_exceptions=True)
        return True

    def cancel_one(self, session: Session) -> bool:
        """
        Like `disconnect_one`, but only *schedules* the cancellation —
        does not await the target task's unwind (GitHub issue #29's
        background per-session revocation watcher,
        `netbbs.net.login_flow._watch_for_account_revocation`).

        That watcher runs as its own task for the lifetime of the
        session it's watching, and that session's own cleanup cancels
        the watcher task in turn once it finishes (the same "cancel and
        await the background task" pattern editor autosave tasks
        already use, GitHub issue #43). If the watcher called
        `disconnect_one` — which awaits the *target* task's full
        unwind before returning — from inside that same watcher task,
        the target session's own cleanup would then try to cancel and
        await *this* watcher task while the watcher task is still
        blocked awaiting that very same target task: a mutual-wait
        deadlock, not the already-safe "different task" case
        `disconnect_one`'s own docstring describes. `cancel_one` sidesteps
        that entirely by never waiting on anything — it hands off the
        actual unwind to the cancellation machinery already proven
        correct elsewhere (`disconnect_all`/`disconnect_one`) without
        this caller needing to block on its completion at all.

        Returns `False` without doing anything if `session` isn't (or
        is no longer) registered, `True` otherwise.
        """
        entry = self._sessions.get(session)
        if entry is None:
            return False
        entry.task.cancel()
        return True
