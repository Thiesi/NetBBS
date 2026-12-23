"""
Session entry: turns a raw connection into an authenticated interactive
session -- `handle_session`/`handle_ssh_session`/`run_authenticated_
session` (the Telnet/SSH/web transports' own shared entry points),
login and new-account registration, background account-revocation
watching, and every connection-lifecycle notice (maintenance lockout,
throttling, idle timeout) shown along the way. Once a session is
authenticated, control passes to `netbbs.net.main_menu._main_menu` and
never returns here except to tear the session back down.

This is what remains of what used to be one large module covering the
entire interactive experience -- login, the main menu, and every screen
reachable from it. Split apart for maintainability (each extraction is
its own commit in the project history) into `netbbs.net.board_flow`
(message-board browsing/posting), `netbbs.net.scan_and_find` (`[N]ew
scan`/`[/] Find`), `netbbs.net.directory_flow` (the user directory and
`[W]ho's online`), `netbbs.net.profile_flow` (profile/identity editing,
session history), and `netbbs.net.main_menu` (the menu loop itself and
the Communities path) --
this module now owns only session entry and authentication, the one
piece every other screen module is ultimately reached through.
"""

from __future__ import annotations

import asyncio
import logging
from enum import Enum, auto
from pathlib import Path
from typing import Any

from netbbs.auth.renames import ended_session_notice
from netbbs.auth.users import (
    MIN_REGISTRATION_PASSWORD_LENGTH,
    PASSWORD_TOO_SHORT,
    REGISTRATION_PASSWORD_TRIES,
    NEW_ACCOUNT_SENTINEL,
    SYSOP_LEVEL,
    AuthError,
    PendingApprovalError,
    User,
    authenticate_password_async,
    create_user_async,
    current_account,
    get_user_by_username,
    self_service_username_problem,
    touch_last_login,
)
from netbbs.auth.signup_answers import get_registration_question, save_signup_answer
from netbbs.chat import ChatHub, DirectChatInvites, MessageMailbox, PresenceRegistry
from netbbs.config import RegistrationMode, get_node_display_name, get_registration_mode
from netbbs.link.boards import LinkContext
from netbbs.moderation import is_blocked
from netbbs.mrc.bridge import MrcBridge
from netbbs.net.admin_ui import _TrailingOutput
from netbbs.net.char_input import InputHistory
from netbbs.net.confirm import prompt_yes_no
from netbbs.net.logoff_banner import load_logoff_banner
from netbbs.net.mail_arrivals import watch_for_mail
from netbbs.net.main_menu import _main_menu
from netbbs.net.maintenance import LOCKDOWN_MESSAGE, LOCKDOWN_NOTICE, MAINTENANCE_MESSAGE, MaintenanceMode
from netbbs.net.keys_notice import show_keys_notice_once
from netbbs.net.onboarding_flow import offer_onboarding
from netbbs.net.profile_flow import _show_logoff_summary_screen, _show_previous_callers_screen
from netbbs.net.new_account_banner_after import load_new_account_banner_after
from netbbs.net.new_account_banner_before import load_new_account_banner_before
from netbbs.net.node_theme import effective_accent_color, effective_header_color_256, effective_node_name_gradient
from netbbs.net.nodeconfig import ThrottleConfig
from netbbs.net.notices import announce, announce_styled
from netbbs.net.redraw_preference import start_new_account_redrawing_in_place
from netbbs.net.session import (
    Session,
    SessionClosedError,
    physical_terminal_width,
    write_preformatted_line,
    write_prompt,
)
from netbbs.net.signup_text import pending_approval_notice, username_problem_line
from netbbs.staff import approvers_away_line
from netbbs.net.session_activity import set_root_activity
from netbbs.net.session_registry import NOTICE_TIMEOUT_SECONDS, ActiveSessionRegistry
from netbbs.net.shutdown import NodeControls, SequenceScheduler, format_remaining_seconds
from netbbs.net.throttle import LoginThrottle

# What a terminal is assumed to be before it has said (issue #531,
# Codex review). Anything drawn ahead of the first `read_line` predates
# Telnet's NAWS response, so `Session.terminal_width` is still its
# default there however narrow the real screen is. 40 columns is the
# floor this project already builds doors against (the 40x12 door
# floor), and the only thing drawn this early is the pre-login notice:
# a few sentences, which lose nothing by being narrow.
_PRE_NEGOTIATION_WIDTH = 40
from netbbs.net.color_depth_preference import apply_color_depth, color_depth_override
from netbbs.welcome_letter import send_welcome_letter
from netbbs.net.unicode_style_preference import (
    apply_charset_preference,
    apply_quadrant_preference,
    charset_preference,
    charset_preference_ever_set,
    quadrant_preference,
    set_charset_preference,
    unicode_style_enabled,
)
from netbbs.guest import guest_is_eligible, guest_login_for, pre_login_notice
from netbbs.guest_call import guest_call
from netbbs.user_preferences import session_scoped_preferences
from netbbs.net.animation_preference import animations_enabled
from netbbs.net.art_pacing import WELCOME_ART, art_speed, art_time_limit, write_paced_art
from netbbs.net.welcome_banner import load_welcome_banner, pre_login_unicode_style
from netbbs.permissions import meets_level
from netbbs.net.banner_fields import banner_fields, count_callers_online
from netbbs.rendering.art_slots import fill_field_slots
from netbbs.rendering.charset import ellipsis_for
from netbbs.rendering import (
    ACCENT_COLOR,
    ALERT_COLOR,
    ERROR_COLOR,
    HEADER_COLOR,
    LABEL_COLOR,
    METADATA_COLOR,
    MUTED_COLOR,
    SUCCESS_COLOR,
    VALUE_COLOR,
    WARNING_COLOR,
    colored,
    reflow,
    sanitize_text,
    screen_title,
    status_badge,
    wrap_to_width,
)
from netbbs.session_history import record_session_end, record_session_start
from netbbs.level_names import get_level_names, level_label
from netbbs.promotion import promote_at_login
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane

_MAX_LOGIN_ATTEMPTS = 3

# How often the background account-revocation watcher re-checks a live
# session's account (GitHub issue #29, reopened a second time). A fixed
# module constant, not node-configurable -- an internal responsiveness/
# DB-query-overhead tradeoff, not a policy an operator needs control
# over the way e.g. invitation expiry is. Short enough to feel prompt
# for a real disable/delete, cheap enough that one extra SELECT per
# live session per interval is a non-issue at this project's declared
# scale (§14, dozens to low hundreds of concurrent sessions).
_logger = logging.getLogger(__name__)

_REVOCATION_CHECK_INTERVAL_SECONDS = 5.0

# Bounds the watcher's own "you're disconnected" notice (GitHub issue
# #29, reopened a third time) -- see _watch_for_account_revocation's
# docstring for why this can't be allowed to block indefinitely.
_REVOCATION_NOTICE_TIMEOUT_SECONDS = NOTICE_TIMEOUT_SECONDS


class LoginOutcome(Enum):
    """Terminal outcomes from the interactive login flow."""

    ATTEMPTS_EXHAUSTED = auto()
    BLOCKED = auto()
    THROTTLED = auto()
    IDLE_TIMEOUT = auto()
    PENDING_APPROVAL = auto()


async def _write_connection_notice(
    session: Session,
    db: Database | None,
    title: str,
    detail: str,
    *,
    tone: str = "warning",
) -> None:
    """Render a terminal connection state without changing its outcome.

    This fires pre-authentication, with no account/preference to look
    up yet, so its style follows the transport instead
    (`welcome_banner.pre_login_unicode_style`, issue #841): plain ASCII
    over Telnet, where CP437 terminals call from, Unicode elsewhere. `db` is
    read directly and synchronously here rather than via `lane.run`
    (issue #162's header-color sweep) -- every call site is a
    connection-lifecycle notice that fires before or around login, the
    same pre-auth timing `welcome_banner._default_welcome_banner`
    already reads `db` synchronously for.

    `db` is `Database | None`, not required, specifically for
    `handle_session`'s own maintenance-mode rejection: that check fires
    before anything else in the function and is deliberately tested
    (`test_shutdown.py`) to never dereference `db` at all, so a
    maintenance rejection still works cleanly even if the db connection
    itself is the thing in a bad state. `None` falls back to the bare
    `theme.HEADER_COLOR` constant instead of resolving an override.

    No `node_name_gradient=` either: `breadcrumb=()` means `screen_title`
    has no separate node-name segment to color here regardless (its own
    `len(segments) > 1` guard), so passing one through would be dead
    weight -- and doing so unconditionally would mean an unguarded
    `session.node_name_gradient` attribute access, unlike `width` just
    above, which already tolerates a minimal test double via `getattr`
    rather than assuming every field every real `Session` subclass
    carries. Some of this function's own real pre-login/minimal test
    callers (`test_shutdown.py`'s connection-notice fakes in particular)
    predate this field and aren't guaranteed to carry it."""
    width = getattr(session, "terminal_width", 80)
    header_color = effective_header_color_256(db) if db is not None else HEADER_COLOR
    await session.write_line(
        "\r\n"
        + screen_title(
            title,
            breadcrumb=(),
            width=width,
            unicode_style=pre_login_unicode_style(session),
            header_color=header_color,
        )
    )
    await session.write_line(status_badge(title.upper(), tone=tone, unicode_style=pre_login_unicode_style(session)))
    await session.write_line(
        colored(reflow(detail, width=width), fg_color=METADATA_COLOR)
    )


async def handle_session(
    session: Session,
    db: Database,
    hub: ChatHub,
    presence: PresenceRegistry,
    mailbox: MessageMailbox,
    throttle: LoginThrottle,
    throttle_config: ThrottleConfig,
    session_registry: ActiveSessionRegistry,
    maintenance: MaintenanceMode,
    *,
    shutdown_event: asyncio.Event | None = None,
    graceful_delay_seconds: float = 60.0,
    drain_scheduler: SequenceScheduler | None = None,
    shutdown_scheduler: SequenceScheduler | None = None,
    lane: DatabaseLane | None = None,
    link_context: LinkContext | None = None,
    direct_invites: DirectChatInvites | None = None,
    mrc_bridge: MrcBridge | None = None,
    # Design doc §6.8: the node's FTN mailer and listener, for the console.
    ftn_mailer: Any = None,
    ftn_listener: Any = None,
    # Issue #1481: the node's QWKnet mailer, for the console's poll now.
    qwknet_mailer: Any = None,
    backup_identity_dir: Path | None = None,
    # Issue #475: this node's `netbbs.net.file_transfer.
    # TransferGrants`, or `None` on a node with no web listener --
    # the file screens use it to hand a caller whose terminal has
    # no Zmodem a browser link instead.
    transfers: object | None = None,
    door_services: object | None = None,
    key_rotation: object | None = None,
) -> None:
    """
    Top-level per-connection entry point.

    `lane` (design doc, issue #57, Phase 3's database execution
    model): the foreground `DatabaseLane`, threaded straight through to
    `_main_menu`'s mail branch (`netbbs.net.mail_flow`, the first —
    proof-of-pattern — module actually migrated onto the lane model).
    Optional and defaulted to `None`, same reasoning as `node_controls`
    below: every existing test calling this function directly, none of
    which exercise mail, needs no changes; `netbbs.__main__.run()` is
    the only caller that passes a real one. `db` above remains the
    synchronous connection every *other* feature in this module still
    uses unmigrated — the two coexist deliberately during this
    transition, not a contradiction.

    `shutdown_event`/`graceful_delay_seconds`/`drain_scheduler`/
    `shutdown_scheduler` (design doc -- node management) are bundled
    with `session_registry`/`maintenance` into a `NodeControls`,
    threaded down through `_run_authenticated_session`/`_main_menu` to
    `netbbs.net.admin_flow.admin_menu` — what the in-session `[N]ode`
    admin command needs to trigger a shutdown/drain directly, the same
    sequence a real OS signal already triggers for shutdown (see
    `netbbs.net.shutdown`). All optional/defaulted so every existing
    caller of this function (many tests, none of which exercise node
    management) needs no changes; `netbbs.__main__.run()` is the only
    caller that passes its own real values. `shutdown_scheduler` is also
    read directly below, before `node_controls` even exists yet, to
    tell a rejected connection how much longer a *scheduled* graceful
    shutdown's countdown has left.

    `backup_identity_dir` is the effective configured identity path. It is
    carried in that same `NodeControls` bundle so the live SysOp Backup
    screen can never guess the default and omit a custom identity location.

    `throttle`/`throttle_config` implement issue #3's cross-connection
    login throttling: `throttle` is node-lifetime shared state (one
    instance for the whole node, constructed in `netbbs.__main__`
    alongside `hub` — see `netbbs.net.throttle.LoginThrottle`),
    `throttle_config` is the (also node-wide, but stateless) policy
    numbers driving it. Kept as two separate parameters rather than
    folding the config into the stateful object: `LoginThrottle` only
    needs the numbers once, at construction, to build its token
    buckets — `throttle_config` is consulted here directly for the
    per-connection attempt count, idle timeout, and login deadline,
    which aren't `LoginThrottle`'s concern at all.

    The concurrent-unauthenticated-session budget is acquired for the
    *entire* login phase (from here until `_login` returns one way or
    another) and released before the main menu ever runs — a session
    that's successfully authenticated no longer counts against this
    budget, precisely because the risk this budget guards against
    (an attacker holding open many never-completing connections) no
    longer applies to it.

    `presence` (design doc) is entered
    right before the main menu runs and left in a `finally` around it —
    this is the one place in the codebase that knows "this account now
    has one more/one fewer live connection", which `/away`'s "clears
    only when the account's final session disconnects" behavior
    depends on. Deliberately scoped to the authenticated portion only,
    same reasoning as the login-throttle budget above: an
    unauthenticated connection was never "present" as any account.

    `session_registry`/`maintenance` (design doc) are checked/
    entered before any of that, right at the top — a deliberate node
    shutdown needs to reach and reject connections regardless of
    whether they ever authenticate at all, unlike `presence`, which
    only ever needs to know about accounts.

    `link_context` (design doc), if given, is threaded
    straight through to both the ordinary board-browsing path (so
    composing a new post on a Linked board can queue its `board_post`
    event) and to `admin_menu` (the `[L]ink this board` command) — same
    optional/defaulted-to-`None` shape as `node_controls`: every
    existing caller of this function needs no changes, and `netbbs.
    __main__.run()` is the only caller that passes a real one, only
    when `config.link.enabled`.
    """
    if maintenance.is_active():
        detail = MAINTENANCE_MESSAGE
        if shutdown_scheduler is not None and shutdown_scheduler.is_scheduled():
            remaining = shutdown_scheduler.remaining_seconds()
            detail = f"{detail} (going down in {format_remaining_seconds(remaining)})"
        # `db=None`, not the real `db` -- this is the very first thing
        # this function does, deliberately never dereferencing `db` so
        # a maintenance rejection still works even if the db connection
        # itself is the thing in a bad state (test_shutdown.py exercises
        # this with a non-`Database` sentinel in `db`'s place).
        await _write_connection_notice(session, None, "Maintenance", detail)
        return

    node_controls = NodeControls(
        session_registry=session_registry,
        maintenance=maintenance,
        shutdown_event=shutdown_event if shutdown_event is not None else asyncio.Event(),
        graceful_delay_seconds=graceful_delay_seconds,
        drain_scheduler=drain_scheduler if drain_scheduler is not None else SequenceScheduler(),
        shutdown_scheduler=shutdown_scheduler if shutdown_scheduler is not None else SequenceScheduler(),
        mrc_bridge=mrc_bridge,
        ftn_mailer=ftn_mailer,
        ftn_listener=ftn_listener,
        qwknet_mailer=qwknet_mailer,
        chat_hub=hub,
        backup_identity_dir=backup_identity_dir,
        transfers=transfers,
        door_services=door_services,
        presence=presence,
        key_rotation=key_rotation,
    )

    session_registry.enter(session)
    try:
        await _run_authenticated_session(
            session, db, hub, presence, mailbox, throttle, throttle_config,
            node_controls=node_controls, lane=lane, link_context=link_context, direct_invites=direct_invites,
        )
    finally:
        session_registry.leave(session)
        # GitHub issue #27: an online-only /msg queued for this specific
        # session must not survive to be shown after a later, distinct
        # reconnect -- discard whatever's still pending for it now that
        # it's gone, regardless of whether the same account remains
        # online via another session.
        mailbox.discard(session)


async def _run_authenticated_session(
    session: Session,
    db: Database,
    hub: ChatHub,
    presence: PresenceRegistry,
    mailbox: MessageMailbox,
    throttle: LoginThrottle,
    throttle_config: ThrottleConfig,
    *,
    node_controls: NodeControls | None = None,
    lane: DatabaseLane | None = None,
    link_context: LinkContext | None = None,
    direct_invites: DirectChatInvites | None = None,
) -> None:
    """The login-through-logoff body of a *Telnet/web* connection,
    wrapped by `handle_session`'s maintenance-mode check and session-
    registry bookkeeping (design doc) — split out so those two
    concerns stay a thin, easy-to-read wrapper rather than adding
    another level of nesting to the whole function.

    Interactive-login-specific (the concurrent-unauthenticated-session
    budget, the username/password prompt loop) -- SSH has already
    proven identity before its own entry point, `handle_ssh_session`,
    is ever called, so it skips straight to `run_authenticated_session`
    below instead of going through this function at all (GitHub issue
    #25).

    `node_controls`, if given, is threaded straight through to
    `_main_menu`/`admin_menu` (design doc);
    `None` is what a direct test call site (bypassing `handle_session`)
    gets by default, which correctly hides the `[N]ode` admin option
    rather than needing every such test updated."""
    if not throttle.try_enter_unauthenticated():
        await session.write_line(
            "This server has too many pending logins right now. Please try again shortly."
        )
        return

    try:
        await write_paced_art(
            session,
            # Field slots (issue #929): before sign-in, only what is true
            # for every caller -- the node, the time, callers online.
            fill_field_slots(
                load_welcome_banner(
                    db,
                    truecolor=session.supports_truecolor,
                    unicode_style=pre_login_unicode_style(session),
                    max_width=physical_terminal_width(session),
                ),
                banner_fields(db, callers_online=count_callers_online(
                    node_controls.session_registry if node_controls is not None else None
                )),
                ellipsis=ellipsis_for(session),
                width=getattr(session, "physical_width", session.terminal_width),
            ),
            # Paced art (issue #929): the welcome art plays once per
            # connection, at the speed the SysOp set for it.
            speed=art_speed(db, WELCOME_ART), once=WELCOME_ART,
            limit=art_time_limit(db, WELCOME_ART),
        )
        # Design doc -- node management, Thiesi's own request: shown to
        # *every* connecting client, SysOp-to-be or not -- account level
        # isn't known until credentials verify below, so this can't be
        # targeted any more narrowly than that. Purely informational: it
        # never blocks anyone by itself, unlike the post-authentication
        # `[M]aintenance mode` rejection a non-SysOp still gets further
        # down for actually trying to log in while this is on.
        if node_controls is not None and node_controls.maintenance.is_lockdown_active():
            await session.write_line(colored(f"\r\n{LOCKDOWN_NOTICE}", fg_color=ALERT_COLOR, bold=True))
        try:
            login_result = await asyncio.wait_for(
                _login(
                    session,
                    db,
                    throttle,
                    max_attempts=throttle_config.max_attempts_per_connection,
                    idle_timeout=throttle_config.unauthenticated_idle_timeout_seconds,
                ),
                timeout=throttle_config.login_deadline_seconds,
            )
        except asyncio.TimeoutError:
            await _write_connection_notice(session, db, "Session ended", "Login timed out. Goodbye.")
            return
    finally:
        throttle.leave_unauthenticated()

    if login_result is LoginOutcome.ATTEMPTS_EXHAUSTED:
        await _write_connection_notice(
            session,
            db,
            "Sign-in failed",
            "Too many failed attempts. Goodbye.",
            tone="error",
        )
        return
    if login_result is LoginOutcome.IDLE_TIMEOUT:
        await _write_connection_notice(session, db, "Session ended", "Timed out waiting for input. Goodbye.")
        return
    if login_result is LoginOutcome.THROTTLED:
        await _write_connection_notice(
            session,
            db,
            "Please wait",
            "Too many login attempts. Please try again later.",
            tone="error",
        )
        return
    if login_result is LoginOutcome.BLOCKED:
        return
    if login_result is LoginOutcome.PENDING_APPROVAL:
        return

    await run_authenticated_session(
        session, db, hub, presence, mailbox, login_result,
        node_controls=node_controls, lane=lane, link_context=link_context, direct_invites=direct_invites,
        throttle=throttle,
    )


async def _watch_for_account_revocation(
    session: Session, db: Database, user: User, session_registry: ActiveSessionRegistry
) -> None:
    """
    Runs for the lifetime of one authenticated session (started in
    `run_authenticated_session`, cancelled in its own `finally`
    alongside `presence.leave`): periodically re-checks
    `account_still_active()` and forcibly disconnects this session the
    moment it comes back `False`, regardless of which screen the
    session is currently blocked inside — including one genuinely idle,
    waiting on input that never comes (GitHub issue #29, reopened a
    second time).

    The in-loop `account_still_active()` checks already in `_main_menu`
    and `netbbs.net.chat_flow`'s send loop only ever fire on that
    loop's *next* keystroke/message — a session sitting inside board
    browsing, a file area, the profile screen, or (most significantly)
    the admin menu tree could otherwise keep operating indefinitely
    after a cross-process disable/delete, exactly as reported. This
    watcher is the comprehensive backstop for every one of those loops
    at once, present or future, without needing a copy of the same
    check bolted onto each — not a replacement for the in-loop checks,
    which still give an *actively* typing session zero-latency
    revalidation on its very next input rather than waiting for the
    next poll tick.

    Calls `session_registry.cancel_one`, not `disconnect_one` — see
    `cancel_one`'s own docstring for exactly why awaiting the fuller
    `disconnect_one` from inside this watcher task would deadlock
    against this same session's own cleanup trying to cancel *this*
    watcher task in turn.

    The "you're disconnected" notice is best-effort and *bounded*
    (GitHub issue #29, reopened a third time) — `session.write_line`
    is an unbounded transport operation; a real Telnet/SSH write
    ultimately awaits the socket/channel drain, and a peer that has
    simply stopped reading (TCP backpressure, not a closed connection —
    `SessionClosedError` only covers the latter) can stall it
    indefinitely. Cancellation is the actual security invariant here
    and must not depend on this presentation detail succeeding, so
    `cancel_one` runs from a `finally`, guaranteed to fire whether the
    write finishes, fails, or times out.

    Issue #659: the same poll carries a SysOp's level, verify-identity or
    staff-permission change (issue #836) into the live session -- see
    `_apply_access_change`. The registry's `recheck` event wakes it early
    when the change was made in this process, so an in-node demotion
    applies at once rather than at the next tick.
    """
    recheck = session_registry.recheck_event(session)
    while True:
        if recheck is None:
            await asyncio.sleep(_REVOCATION_CHECK_INTERVAL_SECONDS)
        else:
            try:
                await asyncio.wait_for(recheck.wait(), timeout=_REVOCATION_CHECK_INTERVAL_SECONDS)
            except asyncio.TimeoutError:
                pass
            recheck.clear()
        current = current_account(db, user)
        if current is not None:
            _apply_access_change(session, current, session_registry)
            continue
        try:
            await asyncio.wait_for(
                session.write_line(
                    # Issue #1306 (design doc §16 #1111 Decision 6): a rename
                    # ends the session on purpose, with the name to log in as.
                    colored("\r\n" + ended_session_notice(db, user), fg_color=MUTED_COLOR)
                ),
                timeout=_REVOCATION_NOTICE_TIMEOUT_SECONDS,
            )
        except (asyncio.TimeoutError, SessionClosedError):
            pass
        finally:
            session_registry.cancel_one(session)
        return


def _apply_access_change(session: Session, current: User, session_registry: ActiveSessionRegistry) -> None:
    """
    Carry a changed level, verify-identity permission or staff permission
    into `session` (issues #659, #836). A gain only signals the main menu, which re-reads the
    account when it is next shown. A loss also unwinds the session back
    to the main menu, because whatever screen it is on was entered with
    the old access -- the SysOp console above all.

    The baseline is updated even when the unwind is refused (the session
    is still in its post-login prompts, or already logging off): the main
    menu re-reads the account on entry, so nothing is lost, and a later
    tick must not unwind for a change that has already been applied.
    """
    baseline = session_registry.account_baseline(session)
    if baseline is None:
        return
    level, can_verify, staff = baseline
    if (current.user_level, current.can_verify_identity, current.staff_permissions) == (level, can_verify, staff):
        return
    lost = (
        current.user_level < level
        or (can_verify and not current.can_verify_identity)
        # Any staff permission taken away (design doc §5.6): the Staff
        # console was entered with it.
        or bool(staff & ~current.staff_permissions)
    )
    session_registry.record_account(
        session, user_level=current.user_level, can_verify_identity=current.can_verify_identity,
        staff_permissions=current.staff_permissions,
    )
    if lost:
        session_registry.request_level_unwind(session)
    changed = session_registry.account_changed_event(session)
    if changed is not None:
        changed.set()


_CHARSET_SAMPLE = "\u250c\u2500\u2500 caf\u00e9 \u2500\u2500\u2510"


async def _confirm_charset(session: Session, db: Database, user: User, *, apply_to: Session | None = None) -> None:
    """Ask once which sample line looks right, when the terminal did not
    say for certain which character set it reads (design doc §3.2, issue
    #929): it reported no known terminal type, or only `ansi`. The same
    frame goes out once as UTF-8 and once as CP437, byte for byte,
    whatever the session is using; "neither" means ASCII. The answer
    becomes the caller's preference and applies at once.

    A caller who has already chosen -- in Profile, here before, or by
    switching the old Unicode style off -- is not asked."""
    if getattr(session, "charset_certain", True) or charset_preference_ever_set(db, user):
        return
    await session.write_line("")
    await session.write_line("Which of these lines looks right on your screen?")
    await session.write_raw(b"  [1] " + _CHARSET_SAMPLE.encode("utf-8") + b"\r\n")
    await session.write_raw(b"  [2] " + _CHARSET_SAMPLE.encode("cp437") + b"\r\n")
    await session.write_line("  [3] Neither of them")
    await write_prompt(session, "Your choice [1/2/3]: ")
    choice = ""
    while choice not in ("1", "2", "3"):
        choice = await session.read_key(echo=False)
    # A caller who types the digit and then Enter must not have that Enter
    # dismiss the next screen (review on #943).
    discard_buffered_enter = getattr(session, "discard_buffered_enter", None)
    if discard_buffered_enter is not None:
        await discard_buffered_enter()
    await session.write_line(choice)
    preference = {"1": "unicode", "2": "cp437", "3": "ascii"}[choice]
    set_charset_preference(db, user, preference)
    apply_charset_preference(apply_to if apply_to is not None else session, preference)
    label = {"unicode": "Unicode", "cp437": "CP437", "ascii": "plain ASCII"}[preference]
    await session.write_line(
        colored(f"Using {label}. You can change this later in Your profile, under Character set.",
                fg_color=MUTED_COLOR)
    )


def _welcome_line(
    session: Session, db: Database, user: User, node_controls: NodeControls | None
) -> str:
    """The login line, "Welcome, <name> › level N › Ctrl-L redraws".

    Shown once, as the first notice above the first main menu's prompt
    (issue #949), in either redraw mode -- so it is written nowhere else.
    Built after the login questions, so the character-set answer (issue
    #929) already decides its separator."""
    # The Ctrl-L mention (issue #102) lives here, once per session,
    # rather than repeated on every single menu redraw the way list
    # screens' own Ctrl-L/Ctrl-R hint is (netbbs.net.picker) -- the main
    # menu's own options line is already dense enough without adding a
    # permanent trailer to it too. Separator matches the main menu's own
    # subtitle line just below it (style spec, round following the
    # pre-5.0.0 "beautify" audit) instead of the flat, always-ASCII "/"
    # this used to hardcode -- built by hand rather than via field_row
    # since the username segment keeps its own pre-existing `bold=True`,
    # which that shared helper doesn't (and doesn't need to, for its
    # other callers) support per-field.
    welcome_separator = (
        colored(" › ", fg_color=METADATA_COLOR) if unicode_style_enabled(db, user) else "  /  "
    )
    welcome = (
        colored(
            f"Welcome, {sanitize_text(user.username)}",
            fg_color=effective_accent_color(session, db),
            bold=True,
        )
        + welcome_separator
        + colored(f"level {user.user_level}", fg_color=VALUE_COLOR)
        + welcome_separator
        + colored("Ctrl-L redraws", fg_color=METADATA_COLOR)
    )
    if (
        node_controls is not None
        and node_controls.maintenance.is_lockdown_active()
        and meets_level(user, SYSOP_LEVEL)
    ):
        welcome += " (Maintenance mode is ON.)"
    return welcome


async def run_authenticated_session(
    session: Session,
    db: Database,
    hub: ChatHub,
    presence: PresenceRegistry,
    mailbox: MessageMailbox,
    user: User,
    *,
    node_controls: NodeControls | None = None,
    lane: DatabaseLane | None = None,
    link_context: LinkContext | None = None,
    direct_invites: DirectChatInvites | None = None,
    throttle: LoginThrottle | None = None,
) -> None:
    """`_run_signed_in`, with the preferences of a session that signed in
    without a credential kept to that session (issue #1073).

    Guest login (issue #531) puts every anonymous caller on one shared
    account. Such a caller may still pick a character set, colour depth or
    sort order -- a plain-ASCII terminal needs to -- but the choice lasts for
    this call and never becomes the next guest's
    (`netbbs.user_preferences.session_scoped_preferences`). Entered here, in
    the session's own task and before anything reads a preference, so the
    login questions, every screen and every task the session starts all see
    it; `_login` itself runs under `asyncio.wait_for`, in a task of its own,
    where a context variable set would not outlive it.

    The call's drafts and bundled-door saves are kept to it the same way
    (`netbbs.guest_call`, issue #1075), in a directory deleted when this
    returns."""
    options = dict(
        node_controls=node_controls, lane=lane, link_context=link_context,
        direct_invites=direct_invites, throttle=throttle,
    )
    if getattr(session, "authenticated_without_credential", False):
        with session_scoped_preferences(user), guest_call():
            await _run_signed_in(session, db, hub, presence, mailbox, user, **options)
    else:
        await _run_signed_in(session, db, hub, presence, mailbox, user, **options)


async def _run_signed_in(
    session: Session,
    db: Database,
    hub: ChatHub,
    presence: PresenceRegistry,
    mailbox: MessageMailbox,
    user: User,
    *,
    node_controls: NodeControls | None = None,
    lane: DatabaseLane | None = None,
    link_context: LinkContext | None = None,
    direct_invites: DirectChatInvites | None = None,
    throttle: LoginThrottle | None = None,
) -> None:
    """
    The authenticated-through-logoff body of a connection (GitHub issue
    #25's two-stage split): everything that happens once a `User` is
    already known-good, regardless of *how* that was established --
    Telnet/web's interactive `_login()` prompt (`_run_authenticated_
    session`, above), or SSH's own protocol-level password/public-key
    exchange (`handle_ssh_session`, below). Neither transport-specific
    entry point duplicates any of this; there is exactly one "what a
    session actually does" implementation.

    `node_controls`, if given, is threaded straight through to
    `_main_menu`/`admin_menu` (design doc);
    `None` is what a direct test call site (bypassing both entry
    points above) gets by default, which correctly hides the `[N]ode`
    admin option rather than needing every such test updated. The
    background account-revocation watcher (GitHub issue #29, reopened a
    second time) is gated on it the same way -- it needs
    `node_controls.session_registry` to actually reach this session
    from outside, and a caller bypassing `NodeControls` entirely gets
    no watcher, matching every other node-wide-registry-dependent
    feature's existing degrade-gracefully-in-tests behavior.

    `[M]aintenance mode` (design doc §13.8) is checked here, after
    credentials already verified -- unlike `handle_session`'s
    `maintenance.is_active()` gate (shutdown's unconditional, pre-login,
    no-bypass lockout), this one only blocks a *non-SysOp* account, so a
    SysOp can still log in to manage the node (including turning
    lockdown back off) while it's active. A caller bypassing
    `node_controls` entirely (direct test call sites) gets no lockdown
    check at all, matching this function's own established
    degrade-gracefully convention.
    """
    # Resolved once, right here, rather than looked up fresh by every
    # screen_title() call site below (netbbs.net.session.Session.
    # node_display_name's own docstring): the same value for every
    # caller on the node, so a session-lifetime cache is enough -- a
    # SysOp renaming the node takes effect for new connections, not
    # this one already in progress. `node_name_gradient` (issue #175)
    # shares this exact same lifecycle -- resolved alongside the name
    # it recolors, not looked up fresh per screen the way the node's
    # other branding colors are (see `netbbs.net.node_theme`'s own
    # node-name-gradient section docstring for why).
    session.node_display_name = get_node_display_name(db)
    session.node_name_gradient = effective_node_name_gradient(db)
    # The caller's character set preference replaces what was detected at
    # connect time, from the first screen after login on (issue #929).
    apply_charset_preference(session, charset_preference(db, user))
    # And whether its font has quarter blocks (issue #1560).
    apply_quadrant_preference(session, quadrant_preference(db, user))
    # And their colour depth replaces the detected one (issue #1348).
    apply_color_depth(session, color_depth_override(db, user))
    # Paced art plays only for a caller who keeps animations on (issue #929).
    session.animations_enabled = animations_enabled(db, user)
    # Issue #611: the self-service password change re-verifies the
    # current password from inside this session, and that check charges
    # the node's login throttle rather than opening a second, unbounded
    # place to guess (`netbbs.net.session.Session.login_throttle`).
    session.login_throttle = throttle

    if (
        node_controls is not None
        and node_controls.maintenance.is_lockdown_active()
        and not meets_level(user, SYSOP_LEVEL)
    ):
        await session.write_line(f"\r\n{LOCKDOWN_MESSAGE}")
        return

    # Issue #949: the Welcome line is not written here either. Like the
    # notices below (issue #923), it was wiped by the first main menu's
    # redraw-in-place clear; it is carried above that menu's prompt
    # instead, once the login questions are answered (`_welcome_line`).

    # Design doc §16 (issues #219 Decision 7 and #201 Decision 1): the
    # fallback anchor for the first-run screen (reliable-node
    # participation + managed subdomain), for a SysOp created by a path
    # that bypassed netbbs.admin's own interactive bootstrap prompt (e.g.
    # a scripted provisioning call straight into create_user), and for a
    # node upgraded in place whose SysOp has never been asked. Gated on
    # `lane is not None`, matching every other lane-dependent feature in
    # this function's own established degrade-gracefully-in-tests
    # convention -- `offer_onboarding` is itself a no-op once every
    # choice on it has been answered, so this costs nothing on every
    # subsequent login.
    # One InputHistory per connection (design doc),
    # not node-wide like hub/presence/mailbox -- constructed here rather
    # than passed in from netbbs.__main__, so each connected session
    # gets its own recall buffer. Only threaded down into chat's input
    # loop (the actual pain point this was built for); other screens'
    # read_line() calls simply don't pass one and get no recall.
    history = InputHistory()

    # Issue #164: node-wide presence -- broadcast a join/leave to every
    # currently-connected Link peer only on this account's *first*
    # concurrent session / *last* remaining one, checked against
    # PresenceRegistry's own is_online before/after enter()/leave() --
    # PresenceRegistry already supports multiple simultaneous sessions
    # per account (design doc), and a second session logging in (or a
    # non-final one logging out) must not tell peers the account's
    # online status changed when it hasn't. Best-effort by construction
    # (every send inside broadcast_node_presence_live already swallows a
    # dead peer's LinkTransportError), so this never blocks or fails a
    # login/logout either way.
    already_online = presence.is_online(user.username)
    presence.enter(user.username)
    if not already_online and link_context is not None and link_context.realtime_bridge is not None:
        await link_context.realtime_bridge.broadcast_node_presence_live(change="join", username=user.username)
    history_id = record_session_start(db, user)
    # Issue #992: the SysOp's promotion rules, with this login counted and
    # before the session takes its level, so the caller starts at the new
    # one. Told once, under the Welcome line.
    promoted = promote_at_login(db, user)
    if promoted is not None:
        user = promoted
        announce(session, f"You're now level {level_label(user.user_level, get_level_names(db))}.")
    completed_history_entry = None
    intentional_logoff = False
    watcher_task: asyncio.Task | None = None
    mail_watch_task: asyncio.Task | None = None
    # Issue #762: onboarding, the Unicode question and the previous-callers
    # screen come before the main menu, which is what empties the trail.
    set_root_activity(session, "Logging in")
    if node_controls is not None:
        node_controls.session_registry.mark_authenticated(
            session, user.username, is_sysop=meets_level(user, SYSOP_LEVEL)
        )
        node_controls.session_registry.record_account(
            session, user_level=user.user_level, can_verify_identity=user.can_verify_identity,
            staff_permissions=user.staff_permissions,
        )
        watcher_task = asyncio.create_task(
            _watch_for_account_revocation(session, db, user, node_controls.session_registry)
        )
        # Issue #823: mail that arrives while this caller is online is
        # announced, live in chat and at the next screen elsewhere.
        mail_watch_task = asyncio.create_task(watch_for_mail(session, db, user))
    try:
        # Issue #923: what these two write after their last question (a
        # first-run choice's "Node name set to ..." and "(Saved. ...)",
        # "Switched to plain ASCII style") is held and carried above the
        # first main menu's prompt, which would otherwise clear it unseen.
        # Anything they still ask is asked under the text that explains
        # it, as in the console. Carried ahead of the menu's own notices:
        # it answers the last thing the caller did.
        first_run = _TrailingOutput(session)
        if lane is not None and meets_level(user, SYSOP_LEVEL):
            await offer_onboarding(first_run, lane, user)

        # Deliberately after the watcher task above, not alongside the
        # other post-login notices earlier in this function: unlike
        # those (which only ever print, never read), this is genuinely
        # interactive and could block indefinitely on a session that
        # never answers -- placing it before the watcher existed would
        # leave a revoked account's session completely unprotected for
        # as long as it sat here (GitHub issue #29's whole point).
        # The answer is applied to the real session: `first_run` only
        # holds the outcome line for the first main menu (issue #923).
        await _confirm_charset(first_run, db, user, apply_to=session)
        # The Welcome line first, then what the questions said (issue
        # #949): ahead of anything already queued for the first menu.
        announce_styled(session, _welcome_line(session, db, user, node_controls), first=True)
        first_run.announce_rest(last_paragraph=False)
        await _show_previous_callers_screen(
            session, db, user, current_history_id=history_id
        )
        # Issue #1158: once, for an account that knew the old keys.
        await show_keys_notice_once(
            session, db, user,
            header_color=effective_header_color_256(db), unicode_style=unicode_style_enabled(db, user),
        )
        intentional_logoff = await _main_menu(
            session, db, hub, presence, mailbox, history, user,
            node_controls=node_controls, lane=lane, link_context=link_context, direct_invites=direct_invites,
            # Issue #592: the previous-callers roll is reachable from the
            # menu too, and excludes this session there for the same
            # reason the splash does -- the viewer's own connection is
            # not a previous caller.
            current_history_id=history_id,
        )
    finally:
        if mail_watch_task is not None:
            # First, before anything here can raise: nothing else stops it,
            # and it would poll for a session that is gone (review on #898).
            mail_watch_task.cancel()
        presence.leave(user.username)
        if (
            not presence.is_online(user.username)
            and link_context is not None
            and link_context.realtime_bridge is not None
        ):
            await link_context.realtime_bridge.broadcast_node_presence_live(change="leave", username=user.username)
        completed_history_entry = record_session_end(db, history_id)
        if watcher_task is not None:
            # Same cancel-then-await-swallowing-CancelledError shape
            # editor autosave tasks already use (GitHub issue #43) --
            # a no-op if the watcher itself is what triggered this
            # unwind (it's already finished by the time control reaches
            # here), and a clean, awaited cancellation otherwise (the
            # session ended some other way while the watcher was still
            # mid-sleep).
            watcher_task.cancel()
            try:
                await watcher_task
            except asyncio.CancelledError:
                pass
        if mail_watch_task is not None:
            # Retrieved last, so it adds no wait before the account watcher
            # is stopped. A failure of its own is logged rather than raised
            # from here, where it would mask how the session ended.
            try:
                await mail_watch_task
            except asyncio.CancelledError:
                pass
            except Exception:
                _logger.exception("New-mail watcher for %s failed", user.username)

    # GitHub issue #177: only reached when `_main_menu` returns normally,
    # not when it (or anything nested under it) raises -- which covers
    # the deliberate "Log off?" confirm this pre-existing "Signed out"/
    # "Goodbye!" notice was already written for. `_watch_for_account_
    # revocation`'s own disconnect (a task cancellation) bypasses this
    # point entirely, straight out of the function, as does any
    # `ActiveSessionRegistry.disconnect_all`-driven kick/drain -- neither
    # ever sees this banner. One pre-existing wrinkle worth knowing about
    # rather than silently inheriting: `_main_menu`'s own in-loop
    # `account_still_active()` recheck (a revoked account caught on its
    # *next* keystroke, before the watcher's periodic poll gets to it --
    # see that watcher's own docstring) also returns normally rather than
    # raising, so it already fell through to this same friendly "Signed
    # out"/"Goodbye!" message before this banner existed, and will now
    # show this banner too. Not a new gap this change introduces, and not
    # fixed here -- out of scope for adding a banner to an existing,
    # unrelated call site.
    logoff_banner = load_logoff_banner(db, max_width=physical_terminal_width(session))
    if logoff_banner:
        # Field slots (issue #929): the caller's name, the node, the time.
        logoff_banner = fill_field_slots(
            logoff_banner,
            banner_fields(db, user=user, callers_online=count_callers_online(
                node_controls.session_registry if node_controls is not None else None
            )),
            ellipsis=ellipsis_for(session),
            width=getattr(session, "physical_width", session.terminal_width),
        )
        await write_preformatted_line(session, logoff_banner)
    if intentional_logoff and completed_history_entry is not None:
        await _show_logoff_summary_screen(session, db, user, completed_history_entry)
    await _write_connection_notice(session, db, "Signed out", "Goodbye!", tone="success")


async def _authorize_ssh_authenticated_user(
    session: Session, db: Database, username: str
) -> User | LoginOutcome:
    """
    Re-resolves and authorizes `username` fresh, immediately before an
    SSH session actually begins (GitHub issue #25).

    SSH proves identity during its own protocol-level handshake
    (`netbbs.net.ssh._NetBBSSSHServer.validate_password`/
    `validate_public_key`) — genuinely earlier than the process/session
    this runs in ever starts, unlike Telnet/web's interactive
    `_login()`, where the credential check and everything after it
    happen essentially atomically in one function call. Re-fetching
    here closes that gap: a SysOp disabling or deleting the account in
    the meantime (however narrow a window in practice) would otherwise
    go unnoticed. `authenticate_password_async`/`authorize_public_key`
    already checked `disabled_at` at their own, earlier point in time;
    this repeats that check now, plus the blocklist check `_login`'s
    own docstring explains is a distinct authentication-vs-
    authorization concern Telnet/web's inline check (below) already
    makes for its own path.
    """
    try:
        user = get_user_by_username(db, username)
    except AuthError:
        await _write_connection_notice(
            session,
            db,
            "Access unavailable",
            "Your account is no longer available. Goodbye.",
            tone="error",
        )
        return LoginOutcome.BLOCKED
    if user.disabled_at is not None:
        await _write_connection_notice(
            session,
            db,
            "Access unavailable",
            "Your account is no longer available. Goodbye.",
            tone="error",
        )
        return LoginOutcome.BLOCKED
    if is_blocked(db, user):
        await _write_connection_notice(
            session,
            db,
            "Access revoked",
            "Your access to this system has been revoked.",
            tone="error",
        )
        return LoginOutcome.BLOCKED
    return user


async def handle_ssh_session(
    session: Session,
    db: Database,
    hub: ChatHub,
    presence: PresenceRegistry,
    mailbox: MessageMailbox,
    session_registry: ActiveSessionRegistry,
    maintenance: MaintenanceMode,
    *,
    shutdown_event: asyncio.Event | None = None,
    graceful_delay_seconds: float = 60.0,
    drain_scheduler: SequenceScheduler | None = None,
    shutdown_scheduler: SequenceScheduler | None = None,
    lane: DatabaseLane | None = None,
    link_context: LinkContext | None = None,
    direct_invites: DirectChatInvites | None = None,
    mrc_bridge: MrcBridge | None = None,
    # Design doc §6.8: the node's FTN mailer and listener, for the console.
    ftn_mailer: Any = None,
    ftn_listener: Any = None,
    # Issue #1481: the node's QWKnet mailer, for the console's poll now.
    qwknet_mailer: Any = None,
    backup_identity_dir: Path | None = None,
    # Issue #475: this node's `netbbs.net.file_transfer.
    # TransferGrants`, or `None` on a node with no web listener --
    # the file screens use it to hand a caller whose terminal has
    # no Zmodem a browser link instead.
    transfers: object | None = None,
    door_services: object | None = None,
    key_rotation: object | None = None,
    # Issue #611: the same node-wide `LoginThrottle` `handle_session`
    # takes, so a password re-check inside an SSH session charges the
    # same budgets. SSH's own password login already charges them from
    # `netbbs.net.ssh` (its `validate_password`); this is the post-login
    # half.
    throttle: LoginThrottle | None = None,
) -> None:
    """
    SSH-specific top-level entry point (GitHub issue #25) — the
    `session_handler` `netbbs.__main__.run` gives to
    `netbbs.net.ssh.SSHServer`, distinct from `handle_session` (which
    stays exactly what Telnet/web use). SSH has already proven identity
    via its own protocol-level handshake by the time this is ever
    called (see `netbbs.net.ssh.SSHSession.authenticated_username`),
    so this never calls `_login()` or prompts for a username/password a
    second time — the actual bug this closes: previously every
    transport funneled through the same `handle_session`, which had no
    idea an SSH connection had already authenticated and always asked
    again, defeating public-key-only accounts entirely (no password to
    give the second prompt) and needlessly re-prompting password
    accounts.

    Deliberately does *not* acquire `throttle`'s concurrent-
    unauthenticated-session budget the way `handle_session` does for
    Telnet/web: that budget exists to bound how many connections can
    sit *unauthenticated* at once, and by the time this function is
    called, SSH has already fully authenticated the connection through
    its own handshake (with its own `login_timeout` -- see
    `netbbs.net.ssh.SSHServer`'s docstring on why that's a separate,
    already-sufficient mechanism). Counting it against the same budget
    as a genuinely unauthenticated Telnet/web connection would be
    double-charging a connection that was never actually in the state
    that budget protects against.

    Otherwise mirrors `handle_session`'s maintenance-mode check and
    session-registry bookkeeping exactly — see that function's
    docstring for the reasoning, not repeated here.
    """
    if maintenance.is_active():
        detail = MAINTENANCE_MESSAGE
        if shutdown_scheduler is not None and shutdown_scheduler.is_scheduled():
            remaining = shutdown_scheduler.remaining_seconds()
            detail = f"{detail} (going down in {format_remaining_seconds(remaining)})"
        # `db=None`, not the real `db` -- this is the very first thing
        # this function does, deliberately never dereferencing `db` so
        # a maintenance rejection still works even if the db connection
        # itself is the thing in a bad state (test_shutdown.py exercises
        # this with a non-`Database` sentinel in `db`'s place).
        await _write_connection_notice(session, None, "Maintenance", detail)
        return

    node_controls = NodeControls(
        session_registry=session_registry,
        maintenance=maintenance,
        shutdown_event=shutdown_event if shutdown_event is not None else asyncio.Event(),
        graceful_delay_seconds=graceful_delay_seconds,
        drain_scheduler=drain_scheduler if drain_scheduler is not None else SequenceScheduler(),
        shutdown_scheduler=shutdown_scheduler if shutdown_scheduler is not None else SequenceScheduler(),
        mrc_bridge=mrc_bridge,
        ftn_mailer=ftn_mailer,
        ftn_listener=ftn_listener,
        qwknet_mailer=qwknet_mailer,
        chat_hub=hub,
        backup_identity_dir=backup_identity_dir,
        transfers=transfers,
        door_services=door_services,
        presence=presence,
        key_rotation=key_rotation,
    )

    session_registry.enter(session)
    try:
        username = getattr(session, "authenticated_username", None)
        if not username:
            # Unreachable in practice -- asyncssh never opens a
            # process/session without a prior successful
            # validate_password/validate_public_key -- but refusing
            # cleanly here is cheaper than trusting that invariant
            # blindly.
            await _write_connection_notice(
                session,
                db,
                "SSH sign-in failed",
                "SSH authentication did not complete. Goodbye.",
                tone="error",
            )
            return

        result = await _authorize_ssh_authenticated_user(session, db, username)
        if isinstance(result, LoginOutcome):
            return
        await run_authenticated_session(
            session, db, hub, presence, mailbox, result,
            node_controls=node_controls, lane=lane, link_context=link_context, direct_invites=direct_invites,
            throttle=throttle,
        )
    finally:
        session_registry.leave(session)
        mailbox.discard(session)


async def _login(
    session: Session,
    db: Database,
    throttle: LoginThrottle,
    *,
    max_attempts: int = _MAX_LOGIN_ATTEMPTS,
    idle_timeout: float,
) -> User | LoginOutcome:
    """
    Prompt for username/password up to `max_attempts` times.

    Returns the authenticated `User` on success, otherwise a named
    `LoginOutcome` so the caller can distinguish exhausted attempts from
    a successfully-authenticated account which is blocked.

    Password-only for now: keypair (challenge-response) login is fully
    implemented in the auth module already, but a plain Telnet client has
    no way to sign a challenge with a local private key — that path needs
    a NetBBS-aware client or a future API entry point, not this one.
    Flagging explicitly rather than silently only ever exercising half of
    what `netbbs.auth` supports.

    `max_attempts` is still per-connection only — reconnecting resets
    *this* counter, same as before issue #3. What's new is that it's no
    longer the only limit: `throttle.allow_attempt` below is
    cross-connection, node-lifetime state that reconnecting does not
    reset (see `netbbs.net.throttle.LoginThrottle`), which is what
    actually stops an attacker from working around the per-connection
    limit by reconnecting. A real persistent lockout/ban mechanism still
    belongs to §13's mute/ban system (Phase 2) — this is throttling, not
    that.

    Each prompt read is individually bounded by `idle_timeout`
    (`asyncio.wait_for` around one `read_line` call) — a client that
    stops sending mid-prompt doesn't hold a connection (and an
    unauthenticated-session budget slot, see `handle_session`) open
    forever. This is a *per-read* inactivity timeout, distinct from
    `handle_session`'s overall `login_deadline_seconds`, which bounds
    the whole login process even against a client that stays active but
    never actually finishes (see that function's docstring).

    The blocklist check happens *here*, after successful authentication,
    not inside `authenticate_password_async` itself — authentication ("are
    these credentials correct") and this kind of authorization ("is this
    correctly-authenticated account allowed to proceed") are different
    concerns, kept separate the same way `netbbs.permissions` is kept
    separate from `netbbs.auth`. It also can't happen any earlier: we
    need to know *who* successfully authenticated before we can check
    whether they're blocked.
    """
    registration_mode = get_registration_mode(db)

    # The SysOp's own pre-login notice (issue #531), above the
    # sign-in screen it belongs to: it is how a caller learns the
    # guest credentials exist at all. Sanitized and wrapped, unlike
    # the welcome banner drawn before it -- that is authored ANSI art
    # placed on the node's filesystem, this is typed in the BBS.
    notice = pre_login_notice(db)
    if notice:
        await session.write_line("")
        # Wrapped at a conservative width rather than the session's
        # (Codex review). This is drawn before the first `read_line`,
        # and on Telnet that read is what consumes the client's NAWS
        # response -- so `terminal_width` is still its 80-column default
        # here even for a caller on a 40-column screen, and wrapping to
        # 80 would hand a narrow terminal rows it has to soft-wrap
        # itself, breaking them wherever the column happens to fall
        # rather than at a space. Wrapping narrow costs an 80-column
        # caller nothing but a shorter line on a notice that is at most
        # a few sentences.
        for line in wrap_to_width(sanitize_text(notice), _PRE_NEGOTIATION_WIDTH):
            await session.write_line(colored(line, fg_color=ACCENT_COLOR))
    await session.write_line(
        "\r\n"
        + screen_title(
            "Sign in",
            breadcrumb=(),
            subtitle=(
                None
                if registration_mode == RegistrationMode.CLOSED
                else "New here? Type 'new' to create an account."
            ),
            width=session.terminal_width,
            # Pre-authentication -- no account/preference to look up yet,
            # so the transport decides (see `_write_connection_notice`).
            unicode_style=pre_login_unicode_style(session),
            header_color=effective_header_color_256(db),
        )
    )
    prompt = colored("Username: ", fg_color=LABEL_COLOR, bold=True)

    # Counted by hand rather than by `range` (issue #835): a signup that
    # created an account awaiting approval is not a failed attempt, and
    # the "N attempt(s) remaining" a caller saw on their first real login
    # used to count it as one.
    attempt = -1
    while attempt + 1 < max_attempts:
        attempt += 1
        try:
            await write_prompt(session, prompt)
            username = (await asyncio.wait_for(session.read_line(), timeout=idle_timeout)).strip()
        except asyncio.TimeoutError:
            return LoginOutcome.IDLE_TIMEOUT
        if not username:
            continue

        if username.lower() == NEW_ACCOUNT_SENTINEL:
            # `closed` mode hides the registration option from
            # the prompt above, but 'new' is a documented, memorable
            # convention -- someone who already knows it and types it
            # anyway gets a clear, honest rejection rather than the
            # sentinel silently falling through to an ordinary (and
            # therefore always-failing) username lookup.
            if registration_mode == RegistrationMode.CLOSED:
                await session.write_line(
                    colored(
                        "This system does not accept public registrations. Contact the SysOp for an account.",
                        fg_color=WARNING_COLOR,
                    )
                )
                continue
            new_user = await _register_new_account(
                session, db, throttle, idle_timeout=idle_timeout, registration_mode=registration_mode
            )
            if isinstance(new_user, User):
                return new_user
            if new_user is _SIGNUP_PENDING:
                attempt -= 1
            continue

        # Issue #531: an authentication shortcut, and nothing more.
        # The password prompt is skipped; everything after it is not.
        # `guest_login_for` re-checks, at the moment of use, that the
        # designated account still exists, is neither disabled nor
        # awaiting approval, is not a SysOp, and is the account whose
        # name was actually typed -- see `netbbs.guest` for why each of
        # those has to happen here rather than when the designation was
        # saved. Anything short of all of them falls through to the
        # ordinary password path.
        guest = guest_login_for(db, username)
        if guest is not None:
            # Through the same budget the password path uses (Codex
            # review). Guest login is the one way into this node that
            # needs no credential, so without this a single peer could
            # sit in a reconnect loop spinning sessions -- each holding
            # a socket and a session task, each committing a
            # `last_login_at` -- and neither `allow_attempt` (reached
            # only from the password path below) nor the concurrent-
            # unauthenticated slot (released the moment `_login`
            # returns) was in its way.
            #
            # The cost of reusing `allow_attempt` wholesale is that a
            # flood aimed at the guest name drains that name's own
            # bucket and briefly refuses other guests too. That is the
            # bound every account on the node already has, and it is a
            # far better failure than admitting the flood.
            if not throttle.allow_attempt(source=session.peer_address, username=username):
                return LoginOutcome.THROTTLED
            if is_blocked(db, guest):
                await session.write_line(
                    colored("Your access to this system has been revoked.", fg_color=ERROR_COLOR)
                )
                return LoginOutcome.BLOCKED
            await session.write_line("")
            # The same bookkeeping every other authentication path does
            # on its way out: a guest account that logs in daily should
            # not look like one that never has.
            #
            # And then re-checked, because `touch_last_login` re-fetches
            # (Codex review). The `write_line` above awaits transport
            # I/O; a SysOp promoting the guest in that window meant the
            # *refreshed* row -- level 255 by then -- was what came back
            # and what the session ran as. Validating the row actually
            # returned closes that, and closes any future window opened
            # by something else awaiting between here and the return.
            refreshed = touch_last_login(db, guest)
            if refreshed is None or not guest_is_eligible(db, refreshed):
                # `None` is the account having been deleted in that same
                # window -- a refusal, not a crash (Codex review: this
                # used to subscript the missing row and drop the
                # session).
                await session.write_line(
                    colored("Guest access is not available.", fg_color=ERROR_COLOR)
                )
                continue
            if is_blocked(db, refreshed):
                # Checked again, against the refreshed row, for the same
                # reason the eligibility check is (Codex review). A block
                # landing while the `write_line` above awaited transport
                # I/O would otherwise have been applied to a caller who
                # had already passed the pre-await check -- and the
                # session-revocation watcher would not have caught it
                # afterwards either, since `account_still_active` reads
                # account status and not the blocklist.
                await session.write_line(
                    colored("Your access to this system has been revoked.", fg_color=ERROR_COLOR)
                )
                return LoginOutcome.BLOCKED

            # This session proved no credential (Codex review). It is
            # still an ordinary account in every other respect -- that
            # is the whole design -- but "may manage this account's
            # credentials" is a question about *how the caller got in*,
            # not about the account, and an anonymous caller who can add
            # an SSH key has turned temporary public access into a
            # permanent one that outlives guest access being switched
            # off. Recorded on the session because that is what the
            # property describes; `netbbs.net.ssh_key_screen` refuses on
            # it.
            session.authenticated_without_credential = True
            return refreshed

        try:
            await session.write(colored("Password: ", fg_color=LABEL_COLOR, bold=True))
            password = await asyncio.wait_for(session.read_line(echo=False), timeout=idle_timeout)
        except asyncio.TimeoutError:
            return LoginOutcome.IDLE_TIMEOUT
        # No explicit blank-line write needed here anymore — read_line()
        # now writes its own trailing CRLF after Enter unconditionally
        # (part of character-mode input; see netbbs.net.telnet), whereas
        # the original line-mode implementation relied on the client's
        # own local echo to show that newline and needed this line to
        # compensate. Leaving it in would now print an extra blank line.

        if not throttle.allow_attempt(source=session.peer_address, username=username):
            # Rejected before the expensive Argon2 work runs at all — see
            # LoginThrottle.allow_attempt's docstring for why the check
            # happens before, not after, authenticate_password_async.
            return LoginOutcome.THROTTLED

        try:
            user = await authenticate_password_async(db, username, password)
        except PendingApprovalError as exc:
            # The password was right; the account just is not usable yet
            # (issue #835). Ends the connection like any other outcome a
            # retry cannot change.
            await _write_connection_notice(
                session, db, "Waiting for approval",
                pending_approval_notice(exc.username, approvers_away_line(db)),
            )
            return LoginOutcome.PENDING_APPROVAL
        except AuthError:
            remaining = max_attempts - attempt - 1
            if remaining > 0:
                await session.write_line(
                    colored(
                        f"Login failed. {remaining} attempt(s) remaining.",
                        fg_color=ERROR_COLOR,
                    )
                )
            else:
                await session.write_line(colored("Login failed.", fg_color=ERROR_COLOR))
            continue

        if is_blocked(db, user):
            # A distinct message from the generic "Login failed" above is
            # deliberate, not an information leak: this user has already
            # proven who they are via successful authentication, unlike
            # an anonymous prober still guessing passwords, so there's no
            # username-enumeration concern in telling them specifically
            # why they can't proceed.
            await session.write_line(
                colored("Your access to this system has been revoked.", fg_color=ERROR_COLOR)
            )
            return LoginOutcome.BLOCKED

        return user

    return LoginOutcome.ATTEMPTS_EXHAUSTED


# A caller reaches signup only by deliberately typing the three-character
# `new` sentinel -- see `_register_new_account`'s own docstring -- so a
# fixable validation mistake gets this many tries in place before falling
# back to the ordinary login prompt.
_REGISTRATION_MAX_ATTEMPTS = 3
_BACK_TO_LOGIN = "Returning you to the login prompt -- type 'new' again to retry signing up."


class _SignupPending:
    """`_register_new_account`'s result when it created an account that
    must wait for approval -- a success, which `_login` must not count as
    a failed attempt (issue #835), yet no `User` to log in as."""


_SIGNUP_PENDING = _SignupPending()


async def _offer_signup_retry(session: Session, attempt: int, max_attempts: int) -> bool:
    """After a fixable signup validation failure, either announce another
    attempt is starting (returns `True`, caller should loop) or, once
    `max_attempts` is reached, send the caller back to the ordinary login
    prompt with the same explicit "how to get back here" wording issue
    #156 established (returns `False`, caller should stop)."""
    if attempt < max_attempts:
        await session.write_line(colored("Let's try again.", fg_color=MUTED_COLOR))
        return True
    await session.write_line(colored(_BACK_TO_LOGIN, fg_color=MUTED_COLOR))
    return False


async def _choose_password(session: Session, *, idle_timeout: float) -> str | None:
    """Ask for a new password until one is long enough and typed twice
    alike (issue #1640). A slip costs only the password: it is reported
    before anything else is asked, and the user name stays. `None`, with the
    way back said, after `REGISTRATION_PASSWORD_TRIES`."""
    for tries_left in reversed(range(REGISTRATION_PASSWORD_TRIES)):
        await write_prompt(
            session,
            colored(
                f"Password (min {MIN_REGISTRATION_PASSWORD_LENGTH} characters): ", fg_color=LABEL_COLOR, bold=True
            ),
        )
        password = await asyncio.wait_for(session.read_line(echo=False), timeout=idle_timeout)
        if len(password) < MIN_REGISTRATION_PASSWORD_LENGTH:
            problem = PASSWORD_TOO_SHORT
        else:
            await write_prompt(session, colored("Confirm password: ", fg_color=LABEL_COLOR, bold=True))
            if await asyncio.wait_for(session.read_line(echo=False), timeout=idle_timeout) == password:
                return password
            problem = "Passwords did not match."
        again = " Choose a password again." if tries_left else ""
        await session.write_line(colored(problem + again, fg_color=ERROR_COLOR))
    await session.write_line(colored(_BACK_TO_LOGIN, fg_color=MUTED_COLOR))
    return None


async def _register_new_account(
    session: Session,
    db: Database,
    throttle: LoginThrottle,
    *,
    idle_timeout: float,
    registration_mode: RegistrationMode,
) -> User | _SignupPending | None:
    """
    Self-service account registration (design doc), entered by
    typing the reserved username `new` (`netbbs.auth.users.
    NEW_ACCOUNT_SENTINEL`) at `_login`'s ordinary username prompt -- the
    same sentinel SSH's keyboard-interactive registration
    (`netbbs.net.ssh._NetBBSSSHServer`) triggers, so every transport
    shares one discoverable "how do I sign up" answer. `_login` never
    calls this at all when `registration_mode` is `CLOSED` --
    this function only ever runs for `OPEN`/`APPROVAL_REQUIRED`.

    Returns the freshly created `User` only when the account can log in
    immediately (`registration_mode` is `OPEN`); `_SIGNUP_PENDING` when
    it was created but awaits approval (issue #835: not a failure, so
    `_login` does not charge it an attempt); `None` for every other
    outcome -- cancelled, a validation failure, or throttled. `_login`
    treats `None` as "go back to the username prompt", consuming one of
    the connection's `max_attempts` the same way a failed login would.
    That's a deliberate simplification rather than plumbing a separate
    registration-attempt budget through `_login`'s return type -- a
    failed/cancelled registration attempt is throttled the same way a
    failed login attempt already is (both per-connection here, and
    cross-connection via `throttle` below).

    Password-only, like `_login` itself -- a plain Telnet/web client has
    the same "no way to sign a keypair challenge" limitation `_login`'s
    own docstring already explains, so self-registration never offers a
    keypair option here (an account can still gain one later via the
    admin screen, if a SysOp adds it by hand).

    Retries in place, up to `_REGISTRATION_MAX_ATTEMPTS` times, on any of
    a *fixable* validation failure of the username (a password slip asks
    only for the password again, see `_choose_password`) --
    dogfood follow-up to issue #156, which only fixed the message wording
    for a failure that used to always drop straight back to the login
    prompt. Typing the `new` sentinel at the login prompt is a
    deliberate, three-keystroke choice, not something a caller falls
    into by accident -- a username someone else already has doesn't
    change that intent, so asking again in place is the right
    response, not ejecting them back to Username: on the first typo. A
    blank username (an explicit cancel) or an idle timeout (the caller
    left) still exit immediately regardless of which attempt this is --
    neither is a "fixable mistake" to retry.

    Shows `new_account_banner_before`'s own optional SysOp banner exactly
    once, right here -- before the very first attempt, not repeated on
    every retry (GitHub issue #177's own scoping decision): a fixable
    typo shouldn't replay decorative art on every loop iteration. Shows
    `new_account_banner_after`'s own banner once account creation
    actually succeeds, covering *both* successful outcomes (immediate
    login and pending-approval) -- see that call site below.
    """
    before_banner = load_new_account_banner_before(db, max_width=physical_terminal_width(session))
    if before_banner:
        await write_preformatted_line(session, before_banner)
    for attempt in range(1, _REGISTRATION_MAX_ATTEMPTS + 1):
        await session.write_line(
            "\r\n"
            + screen_title(
                "Create account",
                breadcrumb=(),
                subtitle=(
                    "Choose your credentials. A blank username cancels. "
                    f"(Attempt {attempt} of {_REGISTRATION_MAX_ATTEMPTS})"
                ),
                width=session.terminal_width,
                unicode_style=pre_login_unicode_style(session),  # pre-authentication -- see _write_connection_notice
                header_color=effective_header_color_256(db),
            )
        )
        try:
            await write_prompt(
                session, colored("Desired username: ", fg_color=LABEL_COLOR, bold=True)
            )
            username = (await asyncio.wait_for(session.read_line(), timeout=idle_timeout)).strip()
            if not username:
                return None

            # Same node-wide budget _login's own password attempts
            # consume (issue #3) -- keyed by the *desired* username
            # rather than an authenticating one. Spent here, before the
            # name is checked, rather than just before the Argon2 hash
            # as it used to be (issue #835): checking the name now says
            # whether it is taken, and that answer must cost what
            # creating the account used to. Not one of the fixable
            # checks: retrying *immediately* against a throttle that
            # just rejected this source/username wouldn't help, so this
            # drops straight back to login rather than consuming another
            # of this signup's own three attempts.
            if not throttle.allow_attempt(source=session.peer_address, username=username):
                await session.write_line(
                    colored("Too many registration attempts. Please try again later.", fg_color=ERROR_COLOR)
                )
                return None
            # Issue #835: refused before the password prompts, not after
            # them -- a name with an umlaut, a taken name and a
            # 300-character paste all used to cost the caller two
            # password entries first.
            problem = self_service_username_problem(db, username)
            if problem is not None:
                await session.write_line(colored(username_problem_line(problem), fg_color=ERROR_COLOR))
                if not await _offer_signup_retry(session, attempt, _REGISTRATION_MAX_ATTEMPTS):
                    return None
                continue

            password = await _choose_password(session, idle_timeout=idle_timeout)
        except asyncio.TimeoutError:
            return None
        if password is None:
            return None

        # Asked again: the name may have been registered, or a SysOp
        # renamed to look like it, while this caller typed passwords.
        # The reserved and look-alike rules live only here, not in
        # account creation, which a SysOp also uses.
        problem = self_service_username_problem(db, username)
        if problem is not None:
            await session.write_line(colored(username_problem_line(problem), fg_color=ERROR_COLOR))
            if not await _offer_signup_retry(session, attempt, _REGISTRATION_MAX_ATTEMPTS):
                return None
            continue

        require_approval = registration_mode == RegistrationMode.APPROVAL_REQUIRED
        # Issue #835 (F072): the SysOp's optional question, so whoever
        # approves has something to judge by besides a username. Asked
        # only when someone will read the answer before the account is
        # usable, and optional: Enter skips it.
        signup_question = get_registration_question(db) if require_approval else None
        signup_answer = ""
        if signup_question is not None:
            await session.write_line(
                colored(
                    reflow(f"The SysOp asks: {sanitize_text(signup_question)}", width=session.terminal_width),
                    fg_color=ACCENT_COLOR,
                )
            )
            try:
                await write_prompt(
                    session, colored("Your answer (optional, Enter to skip): ", fg_color=LABEL_COLOR, bold=True)
                )
                signup_answer = await asyncio.wait_for(session.read_line(), timeout=idle_timeout)
            except asyncio.TimeoutError:
                return None
        try:
            new_user = await create_user_async(db, username, password=password, pending_approval=require_approval)
        except AuthError as exc:
            await session.write_line(colored(f"Could not create account: {exc}", fg_color=ERROR_COLOR))
            if not await _offer_signup_retry(session, attempt, _REGISTRATION_MAX_ATTEMPTS):
                return None
            continue
        if signup_question is not None:
            save_signup_answer(db, new_user.id, question=signup_question, answer=signup_answer)

        # Dogfood report: three testers on modern (ANSI-capable) clients
        # never discovered in-place redraw existed, so never turned it
        # on. New accounts now start with it already on -- rather than
        # flipping `redraw_in_place_enabled`'s own resolve default,
        # which would silently change behavior for every existing
        # account with an unset preference too, not just new ones.
        start_new_account_redrawing_in_place(db, new_user)
        # Issue #1352: an account that can sign in now finds the SysOp's
        # welcome letter waiting; a pending one gets it on approval.
        if not require_approval:
            send_welcome_letter(db, new_user)

        # GitHub issue #177: covers both successful outcomes below (an
        # account created and immediately usable, or created but pending
        # SysOp approval) -- both are "signup completed successfully"
        # from the caller's own perspective, just with different next
        # steps, which the existing distinct messages right after this
        # still convey. Never shown for a validation failure/cancel --
        # those `continue`/`return None` above this point, never reaching
        # here.
        after_banner = load_new_account_banner_after(db, max_width=physical_terminal_width(session))
        if after_banner:
            await write_preformatted_line(session, after_banner)

        if require_approval:
            # Issue #835: in words a newcomer follows, with when to come
            # back, and without the redraw hint, which is noise to
            # someone who cannot log in yet.
            await session.write_line(
                colored(f"Account {new_user.username!r} created.", fg_color=SUCCESS_COLOR, bold=True)
            )
            await session.write_line(
                colored(
                    reflow(
                        pending_approval_notice(new_user.username, approvers_away_line(db)),
                        width=session.terminal_width,
                    ),
                    fg_color=WARNING_COLOR,
                )
            )
            return _SIGNUP_PENDING

        await session.write_line(
            colored(f"Account {new_user.username!r} created.", fg_color=SUCCESS_COLOR, bold=True)
        )
        await session.write_line(
            colored(
                "In-place redraw is on by default -- turn it off anytime in Your profile if you'd rather scroll.",
                fg_color=MUTED_COLOR,
            )
        )
        return new_user
    return None  # unreachable: the loop's last iteration always returns via _offer_signup_retry
