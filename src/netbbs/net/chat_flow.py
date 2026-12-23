"""
Chat channel browsing and the real-time chat loop.

Kept in its own module rather than growing login_flow.py indefinitely —
matches the project's modular-package approach (design doc §3).

Migrated onto the two-lane database execution model (design doc,
issue #57), following `netbbs.net.
mail_flow`/`netbbs.net.file_flow`'s established recipe: every function
reachable from `browse_channels` takes `lane: DatabaseLane` instead of
`db: Database`. Unlike those two, chat has no functions left
deliberately unmigrated — confirmed with Thiesi: the pinned
status line (`_render_chat_status_line`, repainted after nearly every
message) and the tab-completer (`_build_completer`, rebuilt fresh on
every `read_line()` call) are both hot, read-only, cosmetic paths that
still move fully onto the lane, same as everything else, rather than
staying on a lingering `db` the way `file_flow.visible_areas` did —
real added per-message overhead, accepted as consistent with the
"defer benchmarking to #59's harness" stance rather than guessed at
now.

Every module-level helper function that takes `db: Database` as its own
first parameter (`_visible_channels_for`, `_authorize_channel_entry`,
`_live_send_refusal`, `_chat_author_label`,
`_resolve_message_author`, `_message_author_label`,
`_render_channel_message`, `_render_scrollback_message`,
`_own_channel_privileges`, `_render_chat_status_line`,
`_requires_moderate`, `_requires_manage_members`, `_can_invite`,
`_lookup_user_quietly`, `_channel_names_for_user`,
`_find_live_participants`, `_check_mute`, `_check_ban`) stays exactly
that shape, unchanged — these are leaf/callee functions dispatched
*through* the lane (`lane.run(func, ...)`), never callers of it
themselves, the same "callee, not caller" distinction
`netbbs.net.file_flow._uploader_display_name`'s own docstring already
established. `_channel_names_for_user`/`_find_live_participants` were
reordered to be `db`-first (`hub` used to come first) specifically so
`lane.run`'s db-injection convention applies to them without a wrapper
closure — both are private, single-call-site functions, safe to
reorder.

Three call-site shapes needed real restructuring, not just a
db-to-lane rename, because they mix a synchronous DB read with
something that can't run inside a lane job (async session I/O, or a
synchronous callback contract this module doesn't control):

- `_build_completer` (a `pick_item`-callback-shaped problem, one level
  removed from `netbbs.net.picker`'s own callbacks): its `completer(text)` closure is itself a plain
  synchronous callable (`netbbs.net.char_input.Completer`'s own
  contract), invoked possibly several times per `read_line()` call as
  the user presses Tab — same fix as the picker case, eager pre-fetch
  of everything it might need (visible commands, the user list, current
  membership) in one lane call *before* the closure is built, not a
  live DB read inside it.
- `_resolve_target`/`_write_vcard_detail`: previously took `db` and
  mixed one synchronous lookup/read with `await session.write_line(...)`
  in the same function body — split so the DB read goes through
  `lane.run` and the write stays a plain `await` in the caller's own
  coroutine, never inside a lane job (a lane job can't itself `await`
  anything).
- `_handle_names`/`_handle_who`/`_handle_help`: each had a per-item
  loop making one live DB call per roster entry/command name — bundled
  into one small inner function dispatched through a single `lane.run`
  call, the same "one round trip, not N" shape
  `netbbs.net.file_flow._show_area`'s own bundled `_load` helper
  established.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import re
import sqlite3
from collections import deque
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Awaitable, Callable, Sequence

from netbbs.rendering.menu import continue_prompt
from netbbs.activity import follow, is_following, record_channel_seen, unfollow
from netbbs.attestation import (
    age_gate,
    get_display_name,
    meets_name_requirement,
    verified_name_unit,
)
from netbbs.auth.renames import ended_session_notice, get_recipient_by_name
from netbbs.auth.users import (
    DOOR_LABEL_SUFFIX,
    SYSOP_LEVEL,
    AuthError,
    User,
    account_still_active,
    current_account,
    get_user_by_id,
    get_user_by_username,
    list_users,
)
from netbbs.chat.bots import (
    BOT_POLICIES, BotNotice, BotPolicyError, BotPrivateAnswer, bot_label_origin, bot_origin, bot_origin_allowed,
    channel_bot_policy, set_channel_bot_policy,
    bot_message_visible, mute_remote_bot, remote_bot_visible,
)
from netbbs.chat import (
    Channel,
    account_suffix,
    ChannelError,
    ChannelMessage,
    ChatHub,
    ChatModerationError,
    ChatModerationRankError,
    DirectChatInvite,
    DirectChatInvites,
    DurationError,
    MembershipError,
    MessageMailbox,
    NickError,
    ParticipantId,
    PresenceRegistry,
    ChannelClosed,
    QueueOverflowNotice,
    TopicError,
    accept_invitation,
    add_member,
    ban_user,
    chat_stream_label,
    create_invitation,
    may_invite,
    display_label,
    format_with_preference,
    get_channel_by_name,
    get_nick,
    get_scrollback,
    has_pending_invitation,
    is_banned,
    is_member,
    may_enter_without_invitation,
    is_muted,
    kick_user,
    list_channels,
    list_members,
    mute_user,
    parse_duration,
    record_message,
    remove_member,
    revoke_invitation,
    set_nick,
    set_timestamps_enabled,
    set_topic,
    timestamps_enabled,
    unban_user,
    unmute_user,
)
from netbbs.chat.blocks import LABELS_COMMANDS
from netbbs.chat.categories import Category, get_category_by_id, list_subcategories, list_top_level_categories
from netbbs.chat.bell import (
    BEL,
    BELL_LEVEL_LABELS,
    BELL_LEVELS,
    DEFAULT_BELL_LEVEL,
    bell_level,
    mentions_any,
    rings_for_mentions,
    rings_for_private,
    session_bell_limiter,
    set_bell_level,
)
from netbbs.age_requirement import age_verification_refusal, name_verification_refusal
from netbbs.communities import (
    get_community,
    get_effective_name_requirement,
    meets_resource_age,
    resource_age_gate,
    resource_age_visible,
    resource_needs_verification,
)
from netbbs.directory import VCard, get_vcard
from netbbs.link.boards import LinkContext
from netbbs.link.channels import get_channel_by_channel_id, linked_channel_ids, queue_channel_message_if_linked
from netbbs.link.node_profiles import (
    identity_for_peer,
    is_node_fingerprint,
    latest_identity_observation,
    link_address_label,
    link_address_parts,
    short_node_name,
)
from netbbs.chat.channels import OPEN_ROOM_NAME_PREFIX
from netbbs.rendering.pipe_codes import cga_to_xterm
from netbbs.mrc.protocol import MAX_ARGUMENT, display_roster_entry, handle_parts, mrc_sender
from netbbs.mrc.bridge import MrcBridge, MrcNotice, MrcStatus
from netbbs.mrc.settings import (
    MrcChannelMapping,
    MrcSettingsError,
    OpenRoomSettings,
    get_mrc_mapping,
    is_open_room_name,
    list_open_rooms,
    open_room_channel_ids,
)
from netbbs.net.mrc_color_preference import mrc_colors_enabled
from netbbs.net.mrc_name_preference import mrc_name_style
from netbbs.rendering.pipe_codes import render_pipe_codes, strip_pipe_codes
from netbbs.timeutil import utc_now_iso
from netbbs.messaging_preferences import invitation_refusal, live_message_refusal
from netbbs.moderation import ChannelPermission, has_permission
from netbbs.net.char_input import Completer, InputHistory, LineViewport, LiveInputBuffer, reject_unhandled_key
from netbbs.net.char_input import move_cursor as relative_move_cursor
from netbbs.net.chat_reply import (
    MIN_LAST_COLUMN, Cell, Styled, block_width, footer_rule, paragraph, table_rows, title_rule,
)
from netbbs.rendering.width import display_width, truncate_to_width
from netbbs.net.chat_channel_picker_banner import load_chat_channel_picker_banner, load_chat_channel_picker_slot_art
from netbbs.net.art_pacing import art_speed, art_time_limit
from netbbs.net.list_art import CHAT_CHANNEL_PICKER, list_slot_fields
from netbbs.net.color_depth_preference import effective_truecolor
from netbbs.net.node_theme import effective_accent_color_256, effective_header_color_256
from netbbs.net.live_access import begin_visit, end_visit
from netbbs.net.notices import announce
from netbbs.net.location import crumbs, entered, located
from netbbs.net.picker import pick_item
from netbbs.net.redraw_preference import redraw_in_place_enabled
from netbbs.net.breadcrumb_preference import breadcrumb_collapsed_enabled
from netbbs.net.unicode_style_preference import unicode_style_enabled
from netbbs.net.session import Session, SessionClosedError, physical_terminal_width, write_prompt
from netbbs.net.shared_account import shared_account_refusal, signed_in_without_credential
from netbbs.net.session_activity import records_activity
from netbbs.net.session_registry import ActiveSessionRegistry
from netbbs.net.sort_ui import SORT_MODE_LABELS, prompt_sort_change
from netbbs.permissions import meets_level
from netbbs.rendering import (
    ACCENT_COLOR,
    ALERT_COLOR,
    CHAT_BODY_COLOR,
    CHANNEL_TYPE_COLOR,
    GATE_COLOR,
    HEADER_COLOR,
    LABEL_COLOR,
    MENU_KEY_COLOR,
    METADATA_COLOR,
    MUTED_COLOR,
    RULE_COLOR,
    MRC_SITE_COLOR,
    NICK_COLOR,
    NODE_COLOR,
    PRIVILEGE_COLOR,
    SELF_COLOR,
    SegmentColor,
    STATUS_BAR_BACKGROUND,
    SUCCESS_COLOR,
    TOPIC_COLOR,
    VALUE_COLOR,
    WARNING_COLOR,
    badge,
    clear_line,
    clear_screen,
    colored,
    list_rule,
    menu_key,
    move_cursor,
    reflow,
    reset_scroll_region,
    restore_cursor,
    sanitize_text,
    save_cursor,
    screen_title,
    set_scroll_region,
    status_badge,
    strip_ansi,
    truncate,
    visible_width,
    wrap_to_width,
)
from netbbs.rendering.reflow import wrap_terminal_text
from netbbs.rendering.charset import ellipsis_for
from netbbs.gate_summary import gates_line, resource_gates
from netbbs.sort_preferences import get_effective_sort_mode, set_sort_preference
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane
from netbbs.timeutil import format_for_display, resolve_display_preferences, utc_now_iso

if TYPE_CHECKING:
    # Deferred to type-checking only (GitHub issue #245): this module is
    # imported unconditionally on every node, including one with no
    # `aiohttp` installed (an optional extra, `pip install netbbs[web]`)
    # -- `netbbs.link.realtime_channels` (and, through it, `netbbs.link.
    # transport`) must never be imported at this module's own top level.
    # `LiveChannelBridge` is used only as a dataclass field annotation
    # below (`ChatCommandContext.realtime_bridge`), never at runtime --
    # safe as a deferred/string annotation because `from __future__
    # import annotations` above (PEP 563) means it's never evaluated.
    # The one place this module actually needs the real class at
    # runtime already imports it lazily, right where it's used -- see
    # that call site's own comment for why.
    from netbbs.link.realtime_channels import LiveChannelBridge


@records_activity("Chat")
@located("Chat")
async def browse_channels(
    session: Session,
    lane: DatabaseLane,
    hub: ChatHub,
    presence: PresenceRegistry,
    mailbox: MessageMailbox,
    history: InputHistory,
    user: User,
    *,
    session_registry: ActiveSessionRegistry | None = None,
    community_id: int | None = None,
    community_scoped: bool = False,
    initial_channel: Channel | None = None,
    link_context: LinkContext | None = None,
    direct_invites: DirectChatInvites | None = None,
    mrc_bridge: MrcBridge | None = None,
) -> None:
    """
    Entry point: browse from the top level, then run the chat loop for
    whatever's picked.

    `initial_channel` (issue #56's `[N]ew scan`), if given, skips the
    first picker entirely and enters `_chat_loop` with that channel
    directly -- the same shape `/join`'s `_SwitchTo` already re-enters
    this loop with, just supplied by the caller instead of a chat
    command. Every later `/leave`/picker re-entry in this call still
    goes through the ordinary picker, unaffected.

    `session_registry` (GitHub issue #27), if given, is what
    `_deliver_private_message` uses to enumerate *every* live session
    belonging to a `/msg` recipient rather than just one -- passed
    straight through to `_chat_loop`. `None` (the default) degrades to
    the old single-target-ish behavior for any caller that bypasses
    `netbbs.net.login_flow.handle_session`'s real node-wide registry
    entirely (mainly tests not exercising this specific feature); every
    real connection always has one.

    `direct_invites` (design doc §6.3), passed straight through to
    `_chat_loop`/`ChatCommandContext`, is what `/dm` uses to send a
    mutual invite to a live, fullscreen 1:1 direct chat -- same
    optional-with-`None`-default shape as `session_registry` above, for
    the identical reason (a caller that bypasses real node-wide wiring
    just gets `/dm` reporting itself unavailable rather than a crash).

    A small outer loop, not a single call (design doc §8): `/leave`
    returns here to pick again,
    `/join` jumps straight back into `_chat_loop` with an already-
    validated channel without going through the picker at all, and
    `/quit` (or a kick/dropped connection) exits out to the caller (the
    main menu). Always re-enters the picker at the *top* level on
    `/leave`, never wherever a category-nested pick left off — the same
    "back always lands somewhere consistent" reasoning `/quit` already
    followed, not a new decision.

    `history` (design doc) is the one connection's
    `InputHistory`, constructed once in `netbbs.net.login_flow.
    handle_session` — passed straight through to every `_chat_loop`
    call here so command recall persists across a `/join` channel
    switch rather than resetting.

    Every `channel` this loop is about to enter `_chat_loop` with is
    re-checked through `_authorize_channel_entry` first (GitHub issue
    #28, reopened a third time) -- covers all three ways `channel` can
    change here (the initial pick, a picker repick via `_ToPicker`, and
    a `/join`-driven `_SwitchTo`) with one check at the top of the loop,
    rather than needing it duplicated at each. Redundant, not wrong,
    for the `_SwitchTo` case specifically: `_handle_join` already ran
    the identical check (and already consumed any invitation) before
    ever returning that action, so this just re-confirms "yes, still a
    member" for free.

    `community_id`/`community_scoped` (design doc §16)
    narrow every picker re-entry in this loop -- not just the
    initial pick -- to the same Community/Uncategorized/unfiltered
    scope the caller entered with; see
    `netbbs.net.board_flow._browse_boards_in_category`'s docstring for
    the full reasoning, identical here.

    `link_context` (design doc, issue #91), if given, is passed straight
    through to `_chat_loop`, which queues a `channel_message` Link event
    for a self-authored message sent in a Linked channel -- `None`
    (Link disabled on this node, or a direct test/CLI call site) simply
    means a message sent here never propagates over Link, the same
    degrade-gracefully shape `netbbs.net.board_flow._show_board`'s own
    `link_context` parameter already has for board posts.
    """
    # Issue #304: what this session has already been told about MRC
    # (the hub's welcome), across every channel it visits.
    mrc_session_state: dict = {}
    channel = initial_channel or await _pick_channel(
        session, lane, hub, user, category_id=None,
        community_id=community_id, community_scoped=community_scoped, mrc_bridge=mrc_bridge,
    )
    while channel is not None:
        allowed, denial_message = await lane.run(_authorize_channel_entry, channel, user)
        if allowed:
            allowed, denial_message = _mrc_identity_check(mrc_bridge, channel, user)
        if not allowed:
            announce(session, denial_message, tone="muted")
            channel = await _pick_channel(
                session, lane, hub, user, category_id=None,
                community_id=community_id, community_scoped=community_scoped, mrc_bridge=mrc_bridge,
            )
            continue

        action = await _chat_loop(
            session, lane, hub, presence, mailbox, history, channel, user,
            session_registry=session_registry, link_context=link_context, direct_invites=direct_invites,
            mrc_bridge=mrc_bridge, mrc_session_state=mrc_session_state,
        )
        if isinstance(action, _SwitchTo):
            channel = action.channel
            continue
        if isinstance(action, _ToPicker):
            channel = await _pick_channel(
                session, lane, hub, user, category_id=None,
                community_id=community_id, community_scoped=community_scoped, mrc_bridge=mrc_bridge,
            )
            continue
        if isinstance(action, _EnterDirectChat):
            # Issue #118: `_chat_loop` has fully unwound before this
            # call -- its receive/clock tasks are gathered, channel
            # presence is removed, pinned UI is reset, and its notice
            # hook is cleared. Direct chat therefore becomes the sole
            # owner of this session's reads, writes, and terminal rows.
            # On return, keep `channel` unchanged: the loop's normal
            # authorization check runs again and re-enters it cleanly.
            assert direct_invites is not None and session_registry is not None
            if action.address is not None:
                await run_remote_direct_chat_invite_flow(
                    session, lane, hub, presence, user, action.address, link_context=link_context,
                )
                continue
            await run_direct_chat_invite_flow(
                session,
                lane,
                hub,
                presence,
                direct_invites,
                session_registry,
                user,
                action.target,
            )
            continue
        return  # _Quit


def _visible_channels_for(db: Database, user: User, *, order_by: str = "alphabetical") -> list[Channel]:
    """
    Every channel `user` is allowed to *see* — the shared filter behind
    the picker, `/list`, and `/whois`'s channel-membership display
    (design doc). Consolidates what
    were three separate, slightly-duplicated `meets_level`-only list
    comprehensions into one place, adding the hidden-channel
    condition: level still gates access exactly as before, and a
    `hidden` channel is additionally excluded unless the user is
    already a member, holds a pending invitation, or holds *any*
    moderator grant on it (checked via `has_permission` with every
    `ChannelPermission` bit combined — "does the user hold any of
    these," not one specific bit).

    A `members_only`-but-not-`hidden` channel still appears here —
    "hidden + open is obscurity, not access control": only `hidden`
    controls listing visibility itself; `members_only`
    alone just means you can see it exists but can't actually enter it
    without access, enforced separately by `_authorize_channel_entry`
    (GitHub issue #28, reopened a third time -- both `/join` and
    picking it directly from this list go through that one check now).

    `order_by` (design doc, dogfood feature request) is `list_channels`'
    own -- only "alphabetical"/"recent", both real SQL orderings this
    function can just pass straight through. The picker's `activity`/
    `volume` modes need `netbbs.chat.hub.ChatHub` state this function
    has no access to, so `_pick_channel` re-sorts its own result for
    those instead of asking here.
    """
    visible = []
    for channel in list_channels(db, order_by=order_by):
        if not meets_level(user, channel.min_level) or not resource_age_visible(db, user, channel):
            continue
        if channel.hidden and not (
            is_member(db, channel, user)
            or has_pending_invitation(db, channel, user)
            or has_permission(
                db, user, object_type="channel", object_id=channel.id,
                permission=ChannelPermission.EDIT | ChannelPermission.MODERATE | ChannelPermission.MANAGE_MEMBERS,
            )
        ):
            continue
        visible.append(channel)
    return visible


def visible_channels(
    db: Database, user: User, *, community_id: int | None = None, community_scoped: bool = False
) -> list[Channel]:
    """Every channel `user` can see under the given Community filter --
    what a Community's page offers and counts (design doc §16, issue
    #838). Deliberately still `db`-based -- a menu-gating check called
    from `netbbs.net.main_menu`'s unmigrated drawing code, same category
    as `netbbs.net.file_flow.visible_areas`."""
    channels = _visible_channels_for(db, user)
    if community_scoped:
        channels = [c for c in channels if c.community_id == community_id]
    return channels


def list_visible_channels_for(db: Database, user: User) -> list[Channel]:
    """Every channel `user` can currently see, unscoped by Community --
    public (unlike `_visible_channels_for`) so issue #56's `[N]ew scan`
    screen (`netbbs.net.login_flow`) can reuse this module's own
    hidden/members_only/permission visibility logic instead of
    duplicating it, the same reasoning `visible_channels` already
    applies for a Community's page."""
    return _visible_channels_for(db, user)


def list_readable_channels_for(db: Database, user: User) -> list[Channel]:
    """The channels `user` can see whose lines they may also read outside
    the channel (issue #1623): those `_authorize_channel_entry` and the ban
    check would let them into now. A members-only channel is listed to
    everyone at its level, and its lines are for its members and whoever may
    manage them (issue #1629). A pending
    invitation doesn't count: it is accepted by entering, not by a search."""
    return [
        channel for channel in _visible_channels_for(db, user)
        if resource_age_gate(db, user, channel) == "pass"
        and meets_name_requirement(db, user, get_effective_name_requirement(db, channel))
        and may_enter_without_invitation(db, channel, user)
        and _check_ban(db, channel, user) is None
    ]


# Display labels for the picker's [O]rder nav trailer -- "Volume" reads
# as "Participants" for channels throughout this module (design doc,
# dogfood feature request); see prompt_sort_change's own volume_label
# docstring for why.
_CHANNEL_SORT_MODE_LABELS = {**SORT_MODE_LABELS, "volume": "Participants"}


async def _pick_channel(
    session: Session,
    lane: DatabaseLane,
    hub: ChatHub,
    user: User,
    *,
    category_id: int | None,
    community_id: int | None = None,
    community_scoped: bool = False,
    mrc_bridge: MrcBridge | None = None,
) -> Channel | None:
    """
    Browse channels within a category (or the top level) and return
    whichever one the user picks, or `None` if they back out — mirrors
    `netbbs.net.board_flow._browse_boards_in_category` exactly — same
    reasoning, same two-level cap, same category/item ID-namespace
    disambiguation trick (negated category IDs), and the same
    `community_id`/`community_scoped` Community-filter threading (design
    doc §16), and the same titles and breadcrumbs. See that function's docstring
    for the full rationale; not repeated here to avoid the two copies
    drifting out of sync in what they claim rather than just in what
    they say.

    The channel/category list-building is one bundled
    `lane.run` call, not several -- `_channel_description` (the picker's
    own `description_of` callback) needs no DB access at all (`hub.
    participant_count` plus the channel's own already-fetched
    `description` field), so, like `netbbs.net.file_flow`'s own category
    picker, nothing about the picker callback itself needed
    eager-pre-fetch restructuring -- only the list construction moved.

    Sort mode (design doc, dogfood feature request): `list_channels`
    itself only ever offers "alphabetical"/"recent" (real, Link-synced
    columns every node agrees on) -- "activity"/"volume" additionally
    need `netbbs.chat.hub.ChatHub` state (in-memory, per-node, reset on
    restart), which this function re-sorts its own already-fetched,
    already-filtered result by, since a Linked channel's hub-observed
    activity genuinely can (and, pre-fix, silently did) differ between
    nodes -- see `netbbs.sort_preferences`'s own module docstring for
    why that's an accepted, opt-in property of those two modes rather
    than something to "fix" further. `get_effective_sort_mode` resolves
    against this call's own `category_id`/Community scope, exactly the
    scope the `[O]rder` command's own save-scope prompt offers.
    """

    effective_community_id = community_id if community_scoped else None

    def _load(db: Database, order_by: str) -> tuple[list[Channel], list[Category], str | None, str | None]:
        base_order = order_by if order_by in ("alphabetical", "recent") else "alphabetical"
        all_channels = _visible_channels_for(db, user, order_by=base_order)
        # Issue #300: rooms callers opened on MRC live in the picker's
        # own "Multi Relay Chat" section, not among the local channels.
        open_room_ids = open_room_channel_ids(db)
        all_channels = [c for c in all_channels if c.id not in open_room_ids]
        if community_scoped:
            all_channels = [c for c in all_channels if c.community_id == community_id]
        channels_here = [c for c in all_channels if c.category_id == category_id]

        categories_here = (
            list_top_level_categories(db) if category_id is None else list_subcategories(db, category_id)
        )
        if community_scoped:
            used_category_ids = {c.category_id for c in all_channels if c.category_id is not None}
            if category_id is None:
                categories_here = [
                    c for c in categories_here
                    if c.id in used_category_ids
                    or any(sub.id in used_category_ids for sub in list_subcategories(db, c.id))
                ]
            else:
                categories_here = [c for c in categories_here if c.id in used_category_ids]

        category_name = get_category_by_id(db, category_id).name if category_id is not None else None
        community = get_community(db, effective_community_id)
        # Which of these will ask for a verified name this caller has
        # not got (issue #541). Resolved here, in the lane pass that is
        # already reading them, so the picker's own `description_of`
        # callback stays free of database access -- the same shape #528
        # used for the SysOp-side gate columns.
        #
        # A name requirement deliberately does *not* hide a channel, the
        # way an age gate does: it is a participation gate rather than a
        # content restriction, so the channel stays listed and entry is
        # refused with a specific message
        # (tests/test_chat_flow_picker_authorization.py records that
        # decision). What was missing is any sign of it *before* the
        # refusal -- so a caller picked a channel, was turned away, and
        # had nothing to go on. Naming the gate in the list turns that
        # into something they can act on: go and get attested.
        needs_name = {
            channel.id for channel in channels_here
            if resource_needs_verification(db, user, channel)
        }
        return (
            channels_here, categories_here, category_name,
            community.name if community is not None else None, needs_name,
        )

    async def _load_sorted(
        order_by: str,
    ) -> tuple[list[Channel], list[Category], str | None, str | None, set[int]]:
        channels_here, categories_here, category_name, community_name, needs_name = await lane.run(
            _load, order_by
        )
        if order_by == "activity":
            # Same shape the pre-fix default sort used (dogfood item 8) --
            # now reached only when a user explicitly opted into it.
            channels_here = sorted(channels_here, key=lambda c: hub.last_activity(c.name) or "", reverse=True)
            channels_here = sorted(channels_here, key=lambda c: not c.pinned)
        elif order_by == "volume":
            # "Volume" means live participant count for channels, not a
            # stored-content count (see prompt_sort_change's own
            # volume_label docstring) -- no persisted chat history to
            # count instead.
            channels_here = sorted(channels_here, key=lambda c: (not c.pinned, -hub.participant_count(c.name)))
        return channels_here, categories_here, category_name, community_name, needs_name

    current_mode = await lane.run(
        get_effective_sort_mode, user, "channel", community_id=effective_community_id, category_id=category_id
    )
    channels_here, categories_here, category_name, community_name, needs_name = await _load_sorted(
        current_mode
    )
    mode_box = {"mode": current_mode}

    async def _persist_sort_choice(mode: str, scope_kwargs: dict) -> None:
        await lane.run(set_sort_preference, user, "channel", mode, **scope_kwargs)

    async def _run_sort_prompt() -> str | None:
        return await prompt_sort_change(
            session, persist=_persist_sort_choice,
            community_id=effective_community_id, community_name=community_name,
            category_id=category_id, category_name=category_name,
            volume_label="Participants",
        )

    def _sort_label() -> str:
        return _CHANNEL_SORT_MODE_LABELS[mode_box["mode"]]

    unicode_style = await lane.run(unicode_style_enabled, user)
    collapsed = await lane.run(breadcrumb_collapsed_enabled, user)
    redraw_in_place = await lane.run(redraw_in_place_enabled, user)
    # GitHub issue #176: resolved once, reused for both pick_item calls
    # below (flat and mixed-with-categories) -- shows at every level of
    # channel browsing this recursive function reaches (top level, a
    # category, a Community's scope), matching
    # `board_flow._browse_boards_in_category`'s own identical wiring.
    # Never the inside of a live channel -- see chat_channel_picker_
    # banner's own module docstring for why that's a categorically
    # different rendering model, not just one level deeper.
    channel_masthead = await lane.run(load_chat_channel_picker_banner, max_width=physical_terminal_width(session))
    # The SysOp's art as the list itself (issue #929), or None.
    channel_slot_art = await lane.run(load_chat_channel_picker_slot_art)
    # The list's art plays at its speed on the first visit (issue #929).
    channel_art_speed = await lane.run(art_speed, CHAT_CHANNEL_PICKER)
    channel_art_limit = await lane.run(art_time_limit, CHAT_CHANNEL_PICKER)
    channel_slot_fields = (
        await lane.run(lambda db: list_slot_fields(session, db, user)) if channel_slot_art is not None else None
    )

    def _slot_column_of(item) -> str:
        # The one value a row in the SysOp's art has room for: the gate
        # note when the caller can't join yet (design doc §3.6), else who
        # is in it.
        if not isinstance(item, Channel):
            return ""
        if item.id in needs_name:
            return NAME_GATE_NOTE
        return f"{hub.participant_count(item.name)} online"
    if category_name is not None:
        title = sanitize_text(category_name)
    else:
        title = "Chat channels" if community_scoped else "Available chat channels"
    # Issue #300: at the top level, with MRC on and open rooms allowed,
    # the network is one more place to browse -- an entry that opens its
    # own picker, the way a category does.
    mrc_section = (
        _MrcRoomsEntry()
        if category_id is None and not community_scoped and mrc_bridge is not None and mrc_bridge.open_rooms_enabled
        else None
    )

    linked_channels = await lane.run(linked_channel_ids)

    def _linked(item: object, linked_channels: set[int] = linked_channels) -> bool:
        # Issue #1104: a Linked channel's name takes the Linked colour.
        return isinstance(item, Channel) and item.id in linked_channels

    if not categories_here and mrc_section is None:
        async def on_sort_flat() -> list[Channel] | None:
            new_mode = await _run_sort_prompt()
            if new_mode is None:
                return None
            mode_box["mode"] = new_mode
            new_channels, _, _, _, refreshed = await _load_sorted(new_mode)
            needs_name.clear()
            needs_name.update(refreshed)
            return new_channels

        flat_accent = await lane.run(effective_accent_color_256)
        return await pick_item(
            session,
            channels_here,
            name_of=lambda c: c.name,
            stable_id_of=lambda c: c.id,
            description_of=lambda c: _channel_description(hub, c, needs_name),
            name_segments_of=lambda c: channel_name_segments(
                c, needs_name, name_color=flat_accent,
            ),
            title=title,
            own=True,
            empty_message="No chat channels are available to you yet.",
            on_sort=on_sort_flat,
            sort_label=_sort_label,
            redraw_in_place=redraw_in_place,
            unicode_style=unicode_style,
            collapsed=collapsed,
            accent_color=flat_accent,
            masthead=channel_masthead,
            slot_art=channel_slot_art,
            slot_column_of=_slot_column_of,
            slot_fields=channel_slot_fields,
            art_speed=channel_art_speed,
            art_limit=channel_art_limit,
            art_once=CHAT_CHANNEL_PICKER,
            linked_of=_linked,
        )

    leading: list[_MrcRoomsEntry] = [mrc_section] if mrc_section is not None else []
    mixed: list[Category | Channel | _MrcRoomsEntry] = [*leading, *categories_here, *channels_here]

    def render_name(item: Category | Channel | _MrcRoomsEntry) -> str:
        if isinstance(item, _MrcRoomsEntry):
            return "[Multi Relay Chat]"
        return f"[{item.name}]" if isinstance(item, Category) else item.name

    def render_description(item: Category | Channel | _MrcRoomsEntry) -> str | None:
        if isinstance(item, _MrcRoomsEntry):
            assert mrc_bridge is not None
            return _mrc_section_description(mrc_bridge.status())
        if isinstance(item, Category):
            return item.description or "(category)"
        return _channel_description(hub, item, needs_name)

    def _name_segments(
        item: Category | Channel | _MrcRoomsEntry,
    ) -> list[tuple[str, SegmentColor]]:
        # This list holds categories and the MRC section as well as
        # channels, and only a channel can carry a name gate -- the
        # others render exactly the name `render_name` gives them.
        if isinstance(item, Channel):
            return channel_name_segments(item, needs_name, name_color=accent_color)
        return [(render_name(item), accent_color)]

    def stable_id(item: Category | Channel | _MrcRoomsEntry) -> int:
        if isinstance(item, _MrcRoomsEntry):
            return _MRC_SECTION_STABLE_ID
        return item.id if isinstance(item, Channel) else -item.id

    async def on_sort_mixed() -> list[Category | Channel | _MrcRoomsEntry] | None:
        new_mode = await _run_sort_prompt()
        if new_mode is None:
            return None
        mode_box["mode"] = new_mode
        new_channels, _, _, _, refreshed = await _load_sorted(new_mode)
        needs_name.clear()
        needs_name.update(refreshed)
        return [*leading, *categories_here, *new_channels]

    accent_color = await lane.run(effective_accent_color_256)
    while True:
        selected = await pick_item(
            session,
            mixed,
            name_of=render_name,
            stable_id_of=stable_id,
            on_sort=on_sort_mixed,
            sort_label=_sort_label,
            description_of=render_description,
            name_segments_of=_name_segments,
            title=title,
            own=True,
            empty_message="No chat channels are available to you yet.",
            redraw_in_place=redraw_in_place,
            unicode_style=unicode_style,
            collapsed=collapsed,
            accent_color=accent_color,
            masthead=channel_masthead,
            slot_art=channel_slot_art,
            slot_column_of=_slot_column_of,
            slot_fields=channel_slot_fields,
            art_speed=channel_art_speed,
            art_limit=channel_art_limit,
            art_once=CHAT_CHANNEL_PICKER,
            linked_of=_linked,
        )
        if selected is None:
            return None
        if not isinstance(selected, _MrcRoomsEntry):
            break
        assert mrc_bridge is not None
        picked = await _pick_mrc_room(session, lane, hub, user, mrc_bridge, masthead=channel_masthead)
        if picked is not None:
            return picked
        # Backed out of the MRC section: show this level again with fresh
        # occupancy -- a loop, not a recursive call, so a caller wandering
        # in and out of the section never deepens the stack -- and with the
        # section itself re-decided from the bridge's current settings.
        leading = [mrc_section] if mrc_bridge.open_rooms_enabled else []
        new_channels, _, _, _, refreshed = await _load_sorted(mode_box["mode"])
        needs_name.clear()
        needs_name.update(refreshed)
        mixed = [*leading, *categories_here, *new_channels]

    if isinstance(selected, Category):
        with entered(session, sanitize_text(selected.name)):
            return await _pick_channel(
                session, lane, hub, user, category_id=selected.id,
                community_id=community_id, community_scoped=community_scoped,
                mrc_bridge=mrc_bridge,
            )
    return selected


# --- MRC open rooms (issue #300) -------------------------------------------


@dataclass(frozen=True)
class _MrcRoomsEntry:
    """The top-level picker's "[Multi Relay Chat]" entry -- opens the
    MRC section (`_pick_mrc_room`) the way a `Category` opens its own
    level. Carries nothing: the bridge is the state."""


# Stable picker id for the section entry: channels use their positive
# ids and categories their negated ids, so 0 is the one value neither
# can take. It is shown as "(#0)" beside the entry, like any other.
_MRC_SECTION_STABLE_ID = 0


@dataclass(frozen=True)
class _ObservedRoomEntry:
    """A room the bridge has heard of that nobody here has open."""

    room: str
    index: int


@dataclass(frozen=True)
class _JoinByNameEntry:
    """The section's one action: open a room by typing its name."""


_JOIN_BY_NAME_STABLE_ID = -1


def _reading_age(seconds: float) -> str:
    """How old a room's listed count is, once it is no longer current:
    "(5 min ago)", "(3 h ago)", "(2 d ago)". A reading kept across a
    restart can be days old, and "stale" alone does not say which."""
    minutes = int(seconds // 60)
    if minutes < 1:
        return "(stale)"
    if minutes < 60:
        return f"({minutes} min ago)"
    if minutes < 48 * 60:
        return f"({minutes // 60} h ago)"
    return f"({minutes // (24 * 60)} d ago)"


def _mrc_section_description(status: MrcStatus) -> str:
    if not status.connected:
        return f"rooms on the MRC network -- hub link {status.state.value}"
    bits = []
    if status.open_rooms:
        bits.append(f"{status.open_rooms} open here")
    if status.network_summary:
        bits.append(status.network_summary)
        if status.network_activity_label:
            bits.append(status.network_activity_label)
    return "rooms on the MRC network" + (" -- " + ", ".join(bits) if bits else "")


def _mrc_identity_check(
    mrc_bridge: MrcBridge | None, channel: Channel, user: User, *, leaving: Channel | None = None,
) -> tuple[bool, str | None]:
    """Decision 6 (issue #300): one MRC identity per account, in one
    room. A second session of the same account entering a *different*
    bridged channel is refused, naming the room the identity already
    holds; the same channel (a second window on the same room) is fine.
    Purely in-memory, so it stays synchronous beside `_authorize_channel_
    entry`'s own lane call."""
    if mrc_bridge is None or not mrc_bridge.is_bridged(channel):
        return True, None
    elsewhere = mrc_bridge.identity_room_elsewhere(channel, user.username, leaving=leaving)
    if elsewhere is None:
        return True, None
    return False, (
        f"Your MRC identity is already in #{sanitize_text(elsewhere)} from another session; "
        "MRC allows one room per user. Leave it there first."
    )


def _may_enter_quietly(db: Database, channel: Channel, user: User) -> bool:
    """`_authorize_channel_entry`'s visibility half without its side
    effect: level, age and name gates, and membership *as it stands*
    (a pending invitation is not accepted here). Used to list rooms in
    the MRC section; the real check runs when a room is entered."""
    if not meets_level(user, channel.min_level) or not meets_resource_age(db, user, channel):
        return False
    if not meets_name_requirement(db, user, get_effective_name_requirement(db, channel)):
        return False
    return may_enter_without_invitation(db, channel, user) or has_pending_invitation(db, channel, user)


def _open_room_gate_denial(db: Database, user: User, open_settings: OpenRoomSettings | None) -> str | None:
    """Why `user` may not open a *new* room under the node-wide open-room
    gates, or `None`. Checked before a row is materialized, so an account
    the gates would turn away at the door cannot fill the cap with rooms
    it can never enter (review of issue #300)."""
    if open_settings is None:
        return "Opening MRC rooms is switched off on this node."
    if not meets_level(user, open_settings.min_level):
        return "You are not authorized to open MRC rooms on this node."
    age = age_gate(db, user, open_settings.min_age, open_settings.age_requirement)
    if age == "unverified":
        return age_verification_refusal("Opening MRC rooms here")
    if age != "pass":
        return "You are not authorized to open MRC rooms on this node."
    if not meets_name_requirement(db, user, open_settings.name_requirement):
        return name_verification_refusal("Opening MRC rooms here")
    return None


async def _open_or_find_room(
    session: Session,
    lane: DatabaseLane,
    mrc_bridge: MrcBridge,
    user: User,
    room: str,
    *,
    leaving: Channel | None = None,
    on_denial: Callable[[str], None] | None = None,
) -> MrcChannelMapping | None:
    """Resolve MRC `room` to a channel for `user`, opening it if no
    channel carries it yet. An existing channel -- the SysOp's mapped
    channel or an open room -- is returned as is (its own gates apply
    on entry); only a *new* row is subject to the node-wide open-room
    gates, the blocklist and the one-identity rule, all checked before
    anything is written so a refused caller never spends the cap.
    Refusals go to the picker's persistent feedback callback when given,
    otherwise to chat output; `None` means nothing to enter."""
    async def _refuse(reason: str) -> None:
        if on_denial is not None:
            on_denial(reason)
        else:
            await session.write_line(colored(sanitize_text(reason), fg_color=MUTED_COLOR))

    existing = mrc_bridge.mapping_for_room(room)
    if existing is not None:
        if existing.is_open_room and mrc_bridge.room_blocked(existing.room):
            await _refuse(f"The SysOp has blocked MRC room #{existing.room} on this node.")
            return None
        return existing
    if mrc_bridge.room_blocked(room):
        await _refuse(f"The SysOp has blocked MRC room #{room} on this node.")
        return None
    held = mrc_bridge.identity_room_held(user.username, leaving=leaving)
    if held is not None:
        await _refuse(
            f"Your MRC identity is already in #{held} from another session; "
            "MRC allows one room per user. Leave it there first."
        )
        return None
    denial = await lane.run(_open_room_gate_denial, user, mrc_bridge.open_room_settings)
    if denial is not None:
        await _refuse(denial)
        return None
    try:
        return await mrc_bridge.open_room(room, user.username)
    except MrcSettingsError as exc:
        await _refuse(str(exc))
        return None


async def _pick_mrc_room(
    session: Session,
    lane: DatabaseLane,
    hub: ChatHub,
    user: User,
    mrc_bridge: MrcBridge,
    *,
    masthead: str = "",
) -> Channel | None:
    """The "Multi Relay Chat" section (issue #300): rooms open on this
    node (with local and hub occupancy), rooms the bridge has heard of,
    and one action -- open a room by name. Picking an observed room or
    typing a name opens it through the bridge, which materializes the
    `mrc:<room>` channel (or finds the SysOp's channel for that room)
    and announces the caller on entry. Refusals -- switched off, on the
    SysOp's blocklist, at the cap -- are shown and the section stays
    open. Returns the channel to enter, or `None` on `[B]ack`."""
    unicode_style = await lane.run(unicode_style_enabled, user)
    collapsed = await lane.run(breadcrumb_collapsed_enabled, user)
    redraw_in_place = await lane.run(redraw_in_place_enabled, user)
    accent = await lane.run(effective_accent_color_256)

    async def _items() -> list[MrcChannelMapping | _ObservedRoomEntry | _JoinByNameEntry]:
        def _load(db: Database) -> list[MrcChannelMapping]:
            # Listing must not accept invitations or write anything:
            # `_may_enter_quietly`, never `_authorize_channel_entry`.
            return [
                mapping for mapping in list_open_rooms(db)
                if _may_enter_quietly(db, mapping.channel, user) and not mrc_bridge.room_blocked(mapping.room)
            ]

        visible_open = await lane.run(_load)
        known = {mapping.room.lower() for mapping in await lane.run(list_open_rooms)}
        discovered = mrc_bridge.observed_rooms()
        if "lobby" not in known and not any(room.lower() == "lobby" for room in discovered):
            discovered = ["lobby", *discovered]
        observed = [
            _ObservedRoomEntry(room, index)
            for index, room in enumerate(discovered)
            if room.lower() not in known and not mrc_bridge.room_blocked(room)
        ]
        return [_JoinByNameEntry(), *visible_open, *observed]

    def _name(item: MrcChannelMapping | _ObservedRoomEntry | _JoinByNameEntry) -> str:
        if isinstance(item, _JoinByNameEntry):
            return "[Open a room by name]"
        if isinstance(item, _ObservedRoomEntry):
            return item.room
        return item.room

    def _description(item: MrcChannelMapping | _ObservedRoomEntry | _JoinByNameEntry) -> str | None:
        if isinstance(item, _JoinByNameEntry):
            return "type the MRC room to open; a room that does not exist yet is created by entering it"
        if isinstance(item, _ObservedRoomEntry):
            details = mrc_bridge.directory_details(item.room)
            if details is not None:
                users, topic, fresh, age = details
                return f"{users} on MRC{'' if fresh else ' ' + _reading_age(age)} | {topic}"
            if item.room.lower() == "lobby":
                return "start here; entering loads the network room directory"
            return "seen on the network -- nobody here is in it"
        here = hub.participant_count(item.channel.name)
        there, fresh = mrc_bridge.room_presence(item.channel)
        remote = f"{there if there is not None else '?'} on MRC"
        if there is not None and not fresh:
            remote += " (stale)"
        bits = [f"{here} here", remote]
        # ROOMTOPIC updates the retained channel, including clearing its
        # topic; a previous LIST snapshot must not override that state.
        if item.channel.topic:
            bits.append(item.channel.topic)
        if item.paused:
            bits.append("paused by the SysOp")
        return ", ".join(bits)

    def _stable_id(item: MrcChannelMapping | _ObservedRoomEntry | _JoinByNameEntry) -> int:
        if isinstance(item, _JoinByNameEntry):
            return _JOIN_BY_NAME_STABLE_ID
        if isinstance(item, _ObservedRoomEntry):
            return _JOIN_BY_NAME_STABLE_ID - 1 - item.index
        return item.channel.id

    feedback = ""

    def _show_denial(reason: str) -> None:
        nonlocal feedback
        feedback = colored(sanitize_text(reason), fg_color=MUTED_COLOR)

    async def _header() -> str:
        # The picker clears before drawing its masthead and budgets its
        # wrapped rows. Keep feedback there across paging/refresh/Ctrl-L.
        return "\r\n".join(part for part in (masthead, _drift_note(), feedback) if part)

    def _drift_note() -> str:
        # Issue #1283: a kept listing that no longer matches the network's
        # room count says so, so it stops reading as complete.
        drift = mrc_bridge.directory_drift()
        if drift is None:
            return ""
        _kept, network, age = drift
        when = _reading_age(age).strip("()")
        when = "a moment ago" if when == "stale" else when
        return colored(
            f"Room list as of {when}; the network now has {network} room{'s' if network != 1 else ''}.",
            fg_color=MUTED_COLOR,
        )

    while True:
        status = mrc_bridge.status()
        subtitle_state = "" if status.connected else f" (hub link {status.state.value})"
        selected = await pick_item(
            session,
            await _items(),
            name_of=_name,
            stable_id_of=_stable_id,
            description_of=_description,
            title=f"Multi Relay Chat{subtitle_state}",
            empty_message="No MRC rooms are open here yet.",
            refresh=_items,
            redraw_in_place=redraw_in_place,
            unicode_style=unicode_style,
            collapsed=collapsed,
            accent_color=accent,
            masthead=_header,
        )
        if selected is None:
            return None
        if isinstance(selected, MrcChannelMapping):
            if not mrc_bridge.open_rooms_enabled:
                _show_denial("Opening MRC rooms is switched off on this node.")
                continue
            if mrc_bridge.room_blocked(selected.room):
                _show_denial(f"The SysOp has blocked MRC room #{selected.room} on this node.")
                continue
            # The list on screen may be older than the sweeper's last pass.
            current = await lane.run(get_mrc_mapping, selected.channel)
            if current is None:
                _show_denial(f"MRC room #{selected.room} was retired while you were looking; pick again.")
                continue
            return current.channel
        if isinstance(selected, _ObservedRoomEntry):
            room = selected.room
        else:
            await write_prompt(session, "MRC room to open (blank = back): ")
            room = (await session.read_line()).strip()
            if not room:
                continue
        mapping = await _open_or_find_room(session, lane, mrc_bridge, user, room, on_denial=_show_denial)
        if mapping is None:
            continue
        allowed, denial = await lane.run(_authorize_channel_entry, mapping.channel, user)
        if not allowed:
            _show_denial(denial or "You are not authorized to enter this channel.")
            continue
        if not status.connected:
            await session.write_line(
                colored("The MRC link is offline right now; you will be announced there when it reconnects.", fg_color=MUTED_COLOR)
            )
        return mapping.channel


async def _resolve_join_target(ctx: ChatCommandContext, name: str) -> Channel | None:
    """`/join` resolution with open rooms (issue #300). `mrc:<room>`
    always means the MRC room and opens it if allowed. Inside an MRC
    room a bare name means, in order: that MRC room if it is already
    open here, a local channel of that name, else open it as an MRC
    room. Outside MRC rooms a bare name is a local channel, as before.
    Every refusal is spoken; `None` means nothing to switch to."""
    bridge = ctx.mrc_bridge
    explicit = is_open_room_name(name)
    room = name[len(OPEN_ROOM_NAME_PREFIX):].strip() if explicit else name
    async def _open(room_name: str) -> Channel | None:
        assert bridge is not None
        mapping = await _open_or_find_room(ctx.session, ctx.lane, bridge, ctx.user, room_name, leaving=ctx.channel)
        return mapping.channel if mapping is not None else None

    if explicit:
        if bridge is None or not bridge.open_rooms_enabled:
            await ctx.session.write_line(
                colored("Opening MRC rooms is switched off on this node.", fg_color=MUTED_COLOR)
            )
            return None
        return await _open(room)
    in_mrc_room = bridge is not None and bridge.mapping_for(ctx.channel) is not None
    if in_mrc_room:
        assert bridge is not None
        # MRC room names are case-insensitive: the bridge's own lookup,
        # not a case-sensitive channel-name match.
        existing = bridge.mapping_for_room(name)
        if existing is not None:
            if existing.is_open_room and bridge.room_blocked(existing.room):
                await ctx.session.write_line(
                    colored(f"The SysOp has blocked MRC room #{sanitize_text(existing.room)} on this node.", fg_color=MUTED_COLOR)
                )
                return None
            return existing.channel
    try:
        return await ctx.lane.run(get_channel_by_name, name)
    except ChannelError:
        pass
    if in_mrc_room and bridge is not None and bridge.open_rooms_enabled:
        return await _open(name)
    await ctx.session.write_line(
        colored(f"No such channel: {sanitize_text(name)!r}", fg_color=MUTED_COLOR)
    )
    return None


def _authorize_channel_entry(db: Database, channel: Channel, user: User) -> tuple[bool, str | None]:
    """
    The one authoritative check for whether `user` may actually enter
    `channel` right now, and the single place that performs it (GitHub
    issue #28, reopened a third time).

    Before this, membership/invitation enforcement existed *only*
    inside `_handle_join` (`/join`'s command handler) -- but `/join`
    was never the only way into `_chat_loop`. `browse_channels`' own
    picker returns any *visible* channel (`_visible_channels_for`
    deliberately still lists a non-hidden `members_only` channel, and a
    `hidden` one the user merely holds a pending invitation for) and
    handed it straight to `_chat_loop`, which only checks bans. Picking
    such a channel from the browse list -- not typing `/join` -- used
    to grant entry with no membership/invitation check at all, and a
    hidden channel's invitation was never actually consumed that way
    either, leaving it perpetually pending while the invitee kept
    re-entering through the picker.

    Returns `(True, None)` if entry is allowed (open channel, existing
    member, or a valid pending invitation -- atomically accepted here,
    creating real persistent membership via `accept_invitation`, exactly
    as `/join` already did, or a SysOp or manager of the channel's members,
    who enters without being on its list -- issue #1629), or `(False, message)` otherwise. `message`
    distinguishes "never had any claim on this channel" from "had a
    pending invitation, but it stopped being valid" (expired, revoked,
    or lost a race to a concurrent revoke -- see `accept_invitation`'s
    own docstring) purely for clearer feedback; both are the same
    "not authorized" outcome as far as entry itself is concerned.

    Deliberately synchronous -- every check here (`meets_level`,
    `is_member`, `has_pending_invitation`, `accept_invitation`) already
    is, and there's no `await` point for a race to open up between them
    within a single call. Dispatched as one `lane.run` call by every
    caller -- the whole point of staying synchronous here.

    `meets_age`/`meets_name_requirement` (design doc §18) are
    both checked here, not split across a separate read/write boundary
    the way `netbbs.boards.boards.Board`'s gates are -- chat has no
    meaningful read/write split (this module's own docstring, and
    `netbbs.chat.channels.Channel`'s single `min_level` already reflect
    that), so entry itself is the one point where both age content-
    restriction and name-verification participation-requirement apply.
    """
    age = resource_age_gate(db, user, channel)
    if not meets_level(user, channel.min_level) or age == "fail":
        return False, "You are not authorized to enter that channel."
    if age == "unverified":
        return False, age_verification_refusal("This channel")
    if not meets_name_requirement(db, user, get_effective_name_requirement(db, channel)):
        return False, name_verification_refusal("This channel")
    if not channel.members_only:
        return True, None
    if is_member(db, channel, user):
        return True, None

    had_invitation = has_pending_invitation(db, channel, user)
    try:
        accepted = accept_invitation(db, channel, user)
    except MembershipError:
        accepted = False
    if accepted or may_enter_without_invitation(db, channel, user):
        return True, None
    if had_invitation:
        return False, "That invitation is no longer valid."
    return False, "You are not authorized to enter that channel."


def _fresh_channel(db: Database, channel: Channel) -> Channel | None:
    """`channel` re-read by its `channel_id`, or `None` once it is gone --
    deleted, or a carried channel the SysOp has hidden (issue #683), which
    the lookup no longer returns. By identity, not name (issue #716): a
    rename (the standalone admin CLI allows one while callers are inside) is
    still this channel, and a new channel that took the name, or SQLite's
    freed row id, is not. The result keeps the session's own `name`: that
    is its `ChatHub` key, and live membership stays under it after a rename
    (§6.3), so the status line keeps counting the room the caller is in."""
    current = get_channel_by_channel_id(db, channel.channel_id)
    return None if current is None else replace(current, name=channel.name)


def _channel_closed_message(channel: Channel) -> str:
    """What a caller moved out of `channel` is told, above the channel
    list they land on (issue #716)."""
    return f"#{channel.name} was closed by the SysOp."


def _channel_still_open(db: Database, channel: Channel) -> bool:
    """Whether `channel` is still there for callers: not deleted and not a
    carried channel the SysOp hid (issue #716)."""
    return _fresh_channel(db, channel) is not None


def _record_presence_event(db: Database, channel: Channel, user: User, kind: str) -> ChannelMessage | None:
    """Record `user`'s join or leave in `channel`'s scrollback, or `None`
    once the channel is gone (issue #716). Checked and written in one lane
    job, so a delete cannot land in between: a deleted channel's row is
    gone (the insert would violate its foreign key), and a hidden one keeps
    its scrollback exactly as it was for Restore."""
    if not _channel_still_open(db, channel):
        return None
    try:
        return record_message(
            db, channel, kind=kind, author_label=user.username, author_fingerprint=user.fingerprint,
            author_user_id=user.id,
        )
    except sqlite3.IntegrityError:
        # Deleted from another connection (the standalone admin CLI) between
        # the check and the insert: the lane only serializes this process.
        db.connection.rollback()
        return None


def _live_send_refusal(db: Database, channel: Channel, user: User) -> str | None:
    """Why `user` may not be in `channel` as it is stored now, or `None`
    (GitHub issue #64 point 5, issue #1625): it is gone, or they no longer
    meet what `_authorize_channel_entry` asks on the way in -- its level, its
    age and verified-name requirements, its member list. Settings, grants,
    memberships and verifications all change while a session sits in
    `_chat_loop`, which holds one `channel` snapshot throughout.

    Asked when a SysOp stores such a change (`live_access.recheck_visits`)
    and before each line the caller enters, for a change no push reaches.
    Either way the caller is returned to the channel list and the reason is
    carried there -- written here it would be cleared with the chat screen."""
    current = _fresh_channel(db, channel)
    if current is None:
        return _channel_closed_message(channel)
    # The level stored now: a session holds its own until the main menu.
    account = current_account(db, user) or user
    unmet = f"You no longer meet the requirements of #{channel.name}"
    if not meets_level(account, current.min_level):
        return f"{unmet}: it is not open to your access level."
    age = resource_age_gate(db, account, current)
    if age != "pass":
        return f"{unmet}. " + age_verification_refusal("It") if age == "unverified" else f"{unmet}: it has an age limit."
    if not meets_name_requirement(db, account, get_effective_name_requirement(db, current)):
        return f"{unmet}. " + name_verification_refusal("It")
    # A pending invitation lets them back in, so it lets them stay.
    if not may_enter_without_invitation(db, current, account) and not has_pending_invitation(db, current, account):
        return f"{unmet}: it is for its members only."
    return None


#: What a caller is told about a channel whose name requirement they do
#: not meet. One string, because three screens say it: this module's own
#: picker, its sectioned variant, and `[N]ew scan`
#: (`netbbs.net.scan_and_find`, which imports it).
# Short, but not at the cost of the point (Codex review, twice). The
# 40-column floor this project builds to leaves little room once a
# selector, a reference and a channel name have had theirs, and a note
# that gets truncated tells a caller no more than no note at all -- but
# "needs a name" was wrong as well as short. Every caller *has* a name;
# what this gate wants is a *verified* one, and the difference is the
# whole action a caller has to take. The full sentence is one keystroke
# away, in the refusal itself: "This channel requires a verified real
# name to participate."
NAME_GATE_NOTE = "needs verification"
_NAME_GATE_NOTE = NAME_GATE_NOTE


def channel_name_gate_unmet(db: Database, user: User, channel: Channel) -> bool:
    """Whether entering `channel` will ask `user` for a verified name
    they have not got (issue #541).

    Public because `[N]ew scan` builds its own picker over the same
    channels and would otherwise reproduce the pick-then-get-refused
    behaviour this was filed about -- fixing it in one of two
    caller-facing channel pickers fixes it for whoever happens to use
    that one (Codex review).

    Reads the *effective* requirement, which is what entry enforces.
    """
    return resource_needs_verification(db, user, channel)


def channel_name_segments(
    channel: Channel, needs_name: set[int] | None = None, *, name_color: SegmentColor = None,
) -> list[tuple[str, SegmentColor]]:
    """The row's name, with the gate note attached to it (issue #541).

    Putting the note in the description was not enough, twice over
    (Codex review). `pick_item` composes a row as selector, reference,
    name, description -- and then truncates the whole thing -- so a note
    anywhere in the description sits behind an unbounded channel name
    and is the first thing a 40-column terminal loses. A gated channel
    then looks exactly like an ungated one, which is the entire bug.

    As a name segment it sits ahead of the description instead, so what
    a narrow row gives up is the prose, and the thing a caller has to
    act on survives.
    """
    # `name_color` is not decoration: `pick_item` colors a plain
    # `name_of` row with the node's accent, and a segment list is taken
    # verbatim -- so leaving it `None` quietly stripped the accent off
    # every channel name the moment this callback existed (Codex
    # review). The caller passes the same accent it hands the picker.
    segments: list[tuple[str, SegmentColor]] = []
    if needs_name is not None and channel.id in needs_name:
        # Ahead of the name, not after it. `colored_truncate` cuts from
        # the end, so anything behind an unbounded channel name can be
        # cut away entirely -- and a 42-character name on a 40-column
        # terminal takes the whole row by itself. In front, the note
        # cannot be lost however long the name is (Codex review).
        segments.append((f"({NAME_GATE_NOTE}) ", GATE_COLOR))
    segments.append((channel.name, name_color))
    return segments


def _channel_description(hub: ChatHub, channel: Channel, needs_name: set[int] | None = None) -> str:
    """The picker's per-channel line: description, who is in it, and
    whether it is going to ask for something this caller has not got.

    `needs_name` is the set of channel ids whose effective name
    requirement this caller does not meet, resolved once per list in the
    lane pass that read the channels (issue #541) -- so this stays a
    pure, database-free callback, which is what `pick_item` expects of
    it.

    The gate is *named*, not used to hide the channel. An age gate hides
    one; a name requirement is a participation gate rather than a
    content restriction, so the channel stays listed and entry is
    refused with its own message. What was missing was any sign of it
    before that refusal -- a caller picked a channel, was turned away,
    and had nothing to act on. "needs a verified name" is something they
    can act on.
    """
    # The note is *not* here. It rides with the name, in front of it,
    # where the row cannot cut it -- see `channel_name_segments`.
    #
    # And only there (Codex review): `pick_item` renders
    # `name_segments_of` and `description_of` both, always, with no
    # either/or fallback between them -- so a copy here was a second one
    # on screen, reading "(needs verification) verified-only - needs
    # verification -- ...", spending the width that should have gone to
    # the description it was crowding out.
    #
    # `needs_name` stays in the signature for the callers that have not
    # got a name-segment callback to hand, and for the tests that ask
    # this function what a row says.
    online = hub.participant_count(channel.name)
    base = channel.description or ""
    return f"{base} ({online} online)".strip()


def _chat_author_label(db: Database, channel: Channel, user: User, *, verified_name: str | None) -> str:
    """
    `chat_stream_label(db, user)` — the alias-or-username presentation
    form, design doc, deliberately untouched by this function —
    with `channel`'s colored verified-real-name unit appended when its
    *effective* `name_requirement` (`netbbs.communities.
    get_effective_name_requirement`, Community-inheritance-aware) is
    `verified_and_displayed`: the chat-specific composition of the
    anti-forgery display for the live message stream (GitHub issue #64).

    The unit shows `verified_name`, the name frozen on the line when it
    was written (`ChannelMessage.author_verified_name`, design doc §5.5),
    not the account's current attestation: a later verification never
    badges an old line, and a revocation never unbadges one. Whether to
    show it is still the channel's current requirement.

    Deliberately its own function here in the net layer, not folded
    into `chat_stream_label` itself or into `netbbs.attestation.
    format_name_for_resource`: `chat_stream_label`'s one job is the
    presentation alias, plain and channel-policy-ignorant —
    making it resource-aware would give the nick module a dependency on
    chat/Communities policy it has no other reason to carry.
    `format_name_for_resource` doesn't transfer directly either, since
    chat's primary name may be a nick, not `display_name` — this reuses
    that function's own extracted primitive, `verified_name_unit`,
    rather than either duplicating the coloring or trying
    to parse a fully-composed string back apart.

    Composition confirmed with Thiesi (issue #64): `nick|username
    (=Real Name=)` when a nick is set (the username beside the alias
    since issue #843), `display-name-or-username (=Real Name=)`
    otherwise — deliberately not a form that adds the display name as
    well; `/whois` still supplies it on demand.
    """
    ordinary = chat_stream_label(db, user)
    verified_unit = _frozen_verified_unit(db, channel, verified_name)
    if verified_unit is None:
        return ordinary
    if get_nick(db, user) is not None:
        return f"{ordinary} {verified_unit}"
    primary = sanitize_text(get_display_name(db, user) or user.username)
    return f"{primary} {verified_unit}"


def _frozen_verified_unit(db: Database, channel: Channel, verified_name: str | None) -> str | None:
    """The trusted `(=...=)` unit for a line's frozen `verified_name`, or
    `None` when it has none or `channel` no longer displays verified names."""
    if verified_name is None or get_effective_name_requirement(db, channel) != "verified_and_displayed":
        return None
    return verified_name_unit(verified_name)


def _resolve_message_author(db: Database, message: ChannelMessage) -> User | None:
    """The live account behind a stored chat line, or `None` once it can no
    longer be found.

    By `author_user_id` (issue #1306), so a line still resolves to its
    author after a rename and never to a later holder of the name: 0 is an
    older line whose author could not be told apart from a later holder,
    and resolves to nobody. A line with no id is one no account wrote -- a
    bot, a door -- or one built in memory, and resolves by its label as
    every line did before."""
    if message.author_user_id is not None:
        return get_user_by_id(db, message.author_user_id) if message.author_user_id else None
    try:
        return get_user_by_username(db, message.author_label)
    except AuthError:
        return None


def _durable_link_author(db: Database, message: ChannelMessage) -> tuple[str, str] | None:
    """Return a materialized Link message's authenticated author and home key."""
    if message.link_content_id is None or message.link_event_json is not None:
        return None
    try:
        row = db.connection.execute(
            "SELECT envelope_json FROM link_events WHERE content_id = ?",
            (message.link_content_id,),
        ).fetchone()
        payload = json.loads(row["envelope_json"])["envelope"]["payload"]
        remote_author = payload["author"]
        return remote_author["local_user_id"], remote_author["home_node_fingerprint"]
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None


def _message_author_label(
    db: Database, channel: Channel, message: ChannelMessage, link_speaker: tuple[str, str] | None
) -> str:
    """
    The author label to show for one `ChannelMessage` of kind
    `"message"`/`"action"`/`"join"`/`"leave"` — resolves the *current*
    live account behind `message.author_label` and renders it through
    `_chat_author_label` (current nick/alias, and the verified-name unit
    frozen on the line if `channel` currently calls for one) when
    possible, exactly the same whether this is a live event or scrollback
    replay (GitHub issue #64). The alias is live, matching the "replay
    shows current presentation" behavior `chat_stream_label`'s own
    docstring establishes; the attested name is the line's (design doc
    §5.5), since a badge says who was verified when they spoke.

    Falls back to the sanitized *stored* label, with no `VERIFIED_COLOR`
    styling at all, if the account can no longer be resolved — a stored
    string, even one that once came from a verified user, must never
    itself be treated as proof.

    `link_speaker` is `_link_speaker`'s answer for `message`, worked out
    once per line by the caller.
    """
    if link_speaker is not None:
        return sanitize_text(link_address_label(*link_speaker))
    author = _resolve_message_author(db, message)
    if author is None:
        return sanitize_text(message.author_label)
    return _chat_author_label(db, channel, author, verified_name=message.author_verified_name)


def _link_author(db: Database, message: ChannelMessage) -> tuple[str, str] | None:
    """A linked node's author behind `message`, as `(user, home node
    fingerprint)`, or `None` for a local or MRC line.

    A materialized line has its authenticated author on the stored event.
    A live line, or one from an origin's scrollback snapshot, carries the
    sending node's fingerprint and a label already rendered as `user@<node
    as named on arrival>`; only its user half is kept (the first `@`: the
    user half cannot hold one, `link_address_label`), and the node is named
    again from the fingerprint, so every chat line names a node the same
    way (issue #899)."""
    durable_author = _durable_link_author(db, message)
    if durable_author is not None:
        return durable_author
    if message.external_source is not None or not message.author_fingerprint:
        return None
    if not is_node_fingerprint(message.author_fingerprint):
        return None
    user, at, _node = message.author_label.partition("@")
    return (user, message.author_fingerprint) if at else None


def _link_speaker(db: Database, message: ChannelMessage) -> tuple[str, str] | None:
    """`(user, node name)` for a linked author (`_link_author`), the node
    named as a chat line names it (`short_node_name`); `None` otherwise."""
    link_author = _link_author(db, message)
    if link_author is None:
        return None
    user_id, fingerprint = link_author
    return user_id, short_node_name(db, fingerprint)


def _speaker_label(
    db: Database, channel: Channel, message: ChannelMessage, link_speaker: tuple[str, str] | None,
    *, color: int, self_message: bool,
) -> str:
    """The `<speaker>` in front of a `"message"` line, each part in its
    own color (issue #899): brackets muted, the name to address someone by
    in `color`, and what qualifies it quieter or apart -- the `@` muted and
    a linked node in `NODE_COLOR`, the username beside an alias muted.

    Every span is its own open-content-reset unit placed beside the next,
    never nested, for the reason `_colored_around` gives."""
    if link_speaker is not None:
        user_id, node_name = link_speaker
        user, node = link_address_parts(sanitize_text(user_id), sanitize_text(node_name))
        middle = (
            colored(user, fg_color=color, bold=self_message)
            + colored("@", fg_color=MUTED_COLOR)
            + colored(node, fg_color=NODE_COLOR)
        )
    else:
        author = _resolve_message_author(db, message)
        if author is None:
            middle = colored(sanitize_text(message.author_label), fg_color=color, bold=self_message)
        else:
            middle = _local_speaker_name(
                db, channel, author, verified_name=message.author_verified_name,
                color=color, self_message=self_message,
            )
    return colored("<", fg_color=MUTED_COLOR) + middle + colored(">", fg_color=MUTED_COLOR)


def _local_speaker_name(
    db: Database, channel: Channel, author: User, *, verified_name: str | None, color: int, self_message: bool
) -> str:
    """`_chat_author_label`'s composition, styled for `_speaker_label`.

    An alias leads in `NICK_COLOR` (`color` on the caller's own line), and
    the username after it is muted: it is there so no alias can stand
    alone (issue #843), not to compete with the name its owner chose. Given
    the same weight, readers could not tell which of the two was the alias
    (issue #899)."""
    nick = get_nick(db, author)
    verified_unit = _frozen_verified_unit(db, channel, verified_name)
    if nick is not None:
        name = colored(
            sanitize_text(nick), fg_color=color if self_message else NICK_COLOR, bold=self_message
        ) + colored(account_suffix(sanitize_text(author.username)), fg_color=MUTED_COLOR)
    else:
        primary = (get_display_name(db, author) or author.username) if verified_unit else author.username
        name = colored(sanitize_text(primary), fg_color=color, bold=self_message)
    return name if verified_unit is None else f"{name} {verified_unit}"


def _is_door_line(db: Database, message: ChannelMessage) -> bool:
    """Whether a door, not a person, said this (issue #520).

    Keyed on the `.door` suffix, which the username validator reserves, so
    it holds for a peer's door too: `x.door@Node` live, or a materialized
    line whose authenticated author is `x.door`. Locally the label must also
    resolve to no account, since an account that predates the reservation
    may still carry the suffix and is a person.
    """
    durable_author = _durable_link_author(db, message)
    if durable_author is not None:
        return durable_author[0].lower().endswith(DOOR_LABEL_SUFFIX)
    # The first `@`: a live label's user half cannot hold one
    # (`link_address_label`), but its node name can (issue #808).
    local_part, at, _node = message.author_label.partition("@")
    if at:
        return local_part.lower().endswith(DOOR_LABEL_SUFFIX)
    return (message.author_label.lower().endswith(DOOR_LABEL_SUFFIX)
            and _resolve_message_author(db, message) is None)


def _colored_around(prefix: str, middle: str, suffix: str, *, fg_color: int, bold: bool = False) -> str:
    """
    Compose `prefix + middle + suffix`, all in `fg_color` — the fix for
    a nesting bug (GitHub issue #64 point 4):
    `middle` (almost always `_message_author_label`'s output) may
    already carry its own embedded `NICK_COLOR`/`VERIFIED_COLOR` segment
    with its own trailing reset. Interpolating it into one larger string
    and passing the whole thing through a single outer `colored()` call
    would let that inner reset clear the outer color early, leaving
    `suffix` rendered in the terminal's default color instead of
    `fg_color`.

    When `middle` carries no embedded ANSI of its own — the common case,
    no nick and no verified-name unit — this returns exactly what a
    single `colored(f"{prefix}{middle}{suffix}", ...)` call would
    (checked directly, not just assumed as an optimization): several
    existing tests assert literal, uninterrupted substrings like
    `"* alice waves"`, true only when no escape codes are injected
    mid-string, and there is no reason to fragment output that doesn't
    need isolating in the first place. Only when `middle` does carry its
    own color+reset are the three pieces wrapped independently instead,
    each a fully self-contained open-content-reset unit immune to
    whatever came before or after it.
    """
    if "\x1b" not in middle:
        return colored(f"{prefix}{middle}{suffix}", fg_color=fg_color, bold=bold)
    return (
        colored(prefix, fg_color=fg_color, bold=bold)
        + colored(middle, fg_color=fg_color, bold=bold)
        + colored(suffix, fg_color=fg_color, bold=bold)
    )


def _mention_bell_sender(db: Database, channel: Channel, viewer: User, message: ChannelMessage) -> str | None:
    """Who a mention bell for `message` is charged to, or `None` when the
    line does not ring for `viewer` (issue #1302): a person's line or
    action that names the viewer -- username or current alias, a whole
    word, any case, `@` or not -- for a viewer whose bell takes mentions.
    The viewer's own lines, bots' and doors' lines never ring."""
    if message.kind not in ("message", "action") or not message.body:
        return None
    if message.author_kind == "bot" or bot_origin(db, message) is not None:
        return None
    if not bot_message_visible(db, channel, message) or _is_door_line(db, message):
        return None
    link_author = _link_author(db, message)
    if (
        link_author is None and message.external_source is None
        and message.author_label.casefold() == viewer.username.casefold()
    ):
        return None  # the viewer's own line, from another of their sessions
    body = strip_pipe_codes(message.body) if message.external_source == "mrc" else message.body
    if not mentions_any(sanitize_text(body), (viewer.username, get_nick(db, viewer))):
        return None
    if not rings_for_mentions(bell_level(db, viewer)):
        return None
    if link_author is not None:
        return f"link:{link_author[0]}@{link_author[1]}"
    return f"{message.external_source or 'local'}:{message.author_label}"


class _BlockLines(str):
    """A rendered bot block (issue #1373): its fallback line as the string
    itself, so a writer that only knows lines still shows something whole,
    and in `lines` the block -- its title rule first, then its rows."""

    lines: tuple[str, ...]

    def __new__(cls, fallback: str, lines: Sequence[str]) -> "_BlockLines":
        rendered = super().__new__(cls, fallback)
        rendered.lines = tuple(lines)
        return rendered


def _rendered_lines(rendered: str) -> tuple[str, ...]:
    """The screen lines of one rendered entry: a block's, or the line."""
    return rendered.lines if isinstance(rendered, _BlockLines) else (rendered,)


def _bot_block_title(
    db: Database, viewer: User, speaker: str, title: str, created_at: str, width: int, *,
    private: bool = False, page: str | None = None,
) -> str:
    """`── [BOT] Baud.bot · Commands ──── 20:14 ──` (issue #1373): the host's
    `[BOT]` label and the bot's own title, then the time when `viewer` keeps
    chat timestamps -- or on a later page which page it is. A private
    block's tail reads `to you`, the marker of a private line, at the right
    where a narrow terminal never cuts it."""
    unicode_style = unicode_style_enabled(db, viewer)
    dot = " · " if unicode_style else ", "
    stamp = page
    if page is None and timestamps_enabled(db, viewer):
        try:
            stamp = format_for_display(created_at, db, override_format="%H:%M")
        except ValueError:
            stamp = None
    if private:
        stamp = "to you" + (f"{dot}{stamp}" if stamp else "")
    # A narrow title gives way in the bot's own words first: the host's
    # `[BOT] Name.bot` says who the block is by (title_rule's own room).
    lead = f"[BOT] {speaker}"
    room = block_width(width) - 6 - (display_width(stamp) + 4 if stamp else 0)
    shown = lead + dot + title
    if display_width(shown) > room:
        left = room - display_width(lead + dot)
        shown = lead + dot + truncate_to_width(title, left) if left >= 4 else lead
    return title_rule(shown, width=block_width(width), unicode_style=unicode_style,
                      title_color=effective_header_color_256(db), right=stamp)


def _command_label(label: str, padded: str, accent: int) -> Styled:
    """A block label marked as command syntax (`"labels": "commands"`),
    styled as `/help` styles its own: each command of a `, `-separated list
    with its first word in the accent colour and bold, its parameters and
    punctuation by `_styled_help_syntax`, the separators muted. `label` is
    already sanitized; `padded` is it with the column's padding."""
    commands = label.split(", ")
    styled = colored(", ", fg_color=MUTED_COLOR).join(
        _styled_help_syntax(command, _help_syntax_parts(command)[0], first=True, accent_color=accent)
        for command in commands
    )
    return Styled(padded, styled + padded[len(label):])


def _bot_block_lines(
    db: Database, viewer: User, speaker: str, block, created_at: str, width: int, *,
    private: bool = False, caution: str | None = None,
) -> list[str]:
    """A bot's titled block drawn like `/who` (`netbbs.net.chat_reply`): the
    title, then a row per row, a label in the label colour and aligned and
    its text wrapping under itself. A block whose labels are command syntax
    (`"labels": "commands"`) draws them as `/help` draws its commands. The
    bot's text is sanitized here, before any styling, although the host
    already refused controls."""
    inner = block_width(width)
    accent = effective_accent_color_256(db) if block.labels == LABELS_COMMANDS else None
    lines = [_bot_block_title(db, viewer, speaker, sanitize_text(block.title), created_at, width, private=private)]
    if caution:
        lines.extend(paragraph(caution, width=inner, color=MUTED_COLOR))
    # Every label is padded to one width, so labelled rows line up across
    # the unlabelled ones between them, which read as prose from the edge.
    # The width is table_rows' own cap, so the text keeps its room.
    labels = [display_width(sanitize_text(label)) for label, _text in block.rows if label]
    label_width = min(max(labels, default=0), max(8, inner - 1 - MIN_LAST_COLUMN - 2))
    group: list[tuple[Cell, Cell]] = []
    for label, text in block.rows:
        if label:
            label = sanitize_text(label)
            padded = label + " " * max(0, label_width - display_width(label))
            cell = _command_label(label, padded, accent) if accent is not None else padded
            group.append(((cell, LABEL_COLOR), (sanitize_text(text), VALUE_COLOR)))
            continue
        lines.extend(table_rows(group, width=inner))
        group = []
        lines.extend(paragraph(sanitize_text(text), width=inner, color=VALUE_COLOR))
    lines.extend(table_rows(group, width=inner))
    return lines


def _block_speaker(db: Database, message: ChannelMessage) -> str:
    """The bot a channel block is by, as its chat line names it."""
    link_speaker = _link_speaker(db, message)
    if link_speaker is not None:
        return "@".join(link_address_parts(sanitize_text(link_speaker[0]), sanitize_text(link_speaker[1])))
    return sanitize_text(message.author_label)


def _channel_block_title(
    db: Database, channel: Channel, viewer: User, message: ChannelMessage, width: int, *, page: str | None = None,
) -> str:
    return _bot_block_title(db, viewer, _block_speaker(db, message), sanitize_text(message.block.title),
                            message.created_at, width, page=page)


def _announcement_text(message: ChannelMessage, link_speaker: tuple[str, str] | None) -> str:
    """`Announcement: <text>`, or `Announcement from <node>: <text>` for one
    carried from another node (issue #1380), sanitized."""
    from netbbs.chat.announcements import PREFIX

    body = message.body or ""
    text = body[len(PREFIX):] if body.startswith(PREFIX) else body
    if link_speaker is None:
        return sanitize_text(PREFIX + text)
    return sanitize_text(f"Announcement from {link_speaker[1]}: {text}")


def _render_channel_message(
    db: Database, channel: Channel, viewer: User, message: ChannelMessage, *, self_message: bool = False,
    width: int = 80,
) -> str:
    """
    Render one `"message"`/`"action"`/`"join"`/`"leave"` `ChannelMessage`
    for `viewer` — the single renderer shared by the live broadcast path
    (`send_loop`/`receive_loop`, `_handle_me`, channel join/leave) and
    scrollback replay (`_render_scrollback_message`), so the two paths
    can never disagree about whether a currently-verified real name is
    shown (GitHub issue #64). Previously each path rendered
    independently — a live-only fix would have left replay behind, and
    a rule fixed in one path but not the other could have either shown
    a visible inconsistency or reintroduced the historical-instability
    bug this was written to avoid.

    `self_message` selects `SELF_COLOR` over `ACCENT_COLOR` for a
    `"message"` kind's delimiter — the sender's own live-typing
    affordance (design doc -- per-user chat timestamp preference);
    meaningless for `"action"`/`"join"`/`"leave"` (never self-colored,
    matching existing behavior) and always `False` for scrollback replay
    — a past message read back isn't "what I just sent," possibly from a
    different session than whichever one originally sent it.

    See `_colored_around` for how each line safely incorporates
    `_message_author_label`'s output, which may or may not already
    carry its own embedded color.

    A bot's titled block (issue #1373) comes back as `_BlockLines`, drawn
    at `width`: the same filters, the same identity caution, one renderer
    for live and replay.
    """
    origin = bot_origin(db, message)
    if not bot_message_visible(db, channel, message):
        return ""
    link_speaker = _link_speaker(db, message)
    author_label = _message_author_label(db, channel, message, link_speaker)
    from_mrc = message.external_source == "mrc"
    if from_mrc:
        author_label = mrc_sender(author_label)
    mrc_nick_color = message.mrc_nick_color if from_mrc and mrc_colors_enabled(db, viewer) else None
    if message.kind == "join":
        line = _colored_around("*** ", author_label, " has joined the channel.", fg_color=MUTED_COLOR)
    elif message.kind == "leave":
        line = _colored_around("*** ", author_label, " has left the channel.", fg_color=MUTED_COLOR)
    elif message.kind == "action":
        bullet = "• " if unicode_style_enabled(db, viewer) else "* "
        if message.external_source == "mrc":
            # The body is its own reset-terminated span beside the muted
            # label: SGR reset restores no outer color, so the two are
            # composed independently rather than nested (issue #298).
            nick_style = cga_to_xterm(mrc_nick_color) if mrc_nick_color is not None else effective_accent_color_256(db)
            line = (
                colored(bullet, fg_color=MUTED_COLOR) + _mrc_styled_author(author_label, nick_style)
                + " " + _mrc_body(db, viewer, message.body)
            )
        else:
            line = _colored_around(
                bullet, author_label, f" {sanitize_text(message.body)}", fg_color=MUTED_COLOR
            )
    else:  # "message"
        color = SELF_COLOR if self_message else effective_accent_color_256(db)
        label = _speaker_label(db, channel, message, link_speaker, color=color, self_message=self_message)
        if from_mrc:
            nick_style = cga_to_xterm(mrc_nick_color) if mrc_nick_color is not None else color
            author, tag, body = _mrc_name_for_viewer(db, viewer, author_label, message.mrc_handle, message.body)
            label = (
                colored("<", fg_color=MUTED_COLOR)
                + _mrc_styled_author(author, nick_style)
                + (colored(f" ({tag})", fg_color=MUTED_COLOR) if tag else "")
                + colored(">", fg_color=MUTED_COLOR)
            )
            line = f"{label} {_mrc_body(db, viewer, body)}"
        elif message.announcement:
            # Issue #1380: a SysOp's scheduled announcement reads as the
            # system notice it is here, naming the node it came from; its
            # signed author is only how Link carries it.
            line = colored(_announcement_text(message, link_speaker), fg_color=MUTED_COLOR)
        elif _is_door_line(db, message):
            # Issue #520: a door's line reads as the game talking, not as a
            # caller -- muted throughout, and marked, so nobody answers it
            # expecting a reply or mistakes it for a person with an odd nick.
            marker = "» " if unicode_style_enabled(db, viewer) else ">> "
            line = _colored_around(f"{marker}<", author_label, f"> {sanitize_text(message.body)}",
                                   fg_color=MUTED_COLOR)
        else:
            # Dogfood feedback: "system messages are barely readable, and
            # actual messages are just slightly better". The bodies were
            # better because they had no color at all -- the terminal's
            # own default foreground, which is the one shade this palette
            # never got to choose. CHAT_BODY_COLOR is what direct chat
            # has always used for exactly this span; a channel message is
            # the same thing with a different envelope. Its own reset
            # terminates the span, so it composes beside the label
            # without nesting, the same way the MRC branch above does.
            line = f"{label} " + colored(sanitize_text(message.body), fg_color=CHAT_BODY_COLOR)
    if from_mrc:
        line = colored(_MRC_BADGE, fg_color=MUTED_COLOR) + line
    elif origin is not None:
        line = colored("[BOT] ", fg_color=MUTED_COLOR, bold=True) + line
    durable_author = _durable_link_author(db, message)
    author_fingerprint = (
        message.author_fingerprint
        or (durable_author[1] if durable_author is not None else None)
    )
    caution = None
    if author_fingerprint:
        identity_notice = latest_identity_observation(db, author_fingerprint)
        if identity_notice is not None and identity_notice.severity == "security":
            caution = "Caution: this familiar node name has a different cryptographic identity."
            warning = colored(caution + " ", fg_color=MUTED_COLOR, bold=True)
            line = warning + line
    rendered = format_with_preference(db, viewer, line, message.created_at)
    if message.block is not None and message.kind == "message" and origin is not None:
        return _BlockLines(rendered, _bot_block_lines(
            db, viewer, _block_speaker(db, message), message.block, message.created_at, width, caution=caution,
        ))
    return rendered


def _render_scrollback_message(
    db: Database, channel: Channel, user: User, message: ChannelMessage, *, width: int = 80,
) -> str:
    """
    Render a persisted `ChannelMessage` for replay on join, matching the
    live formatting `_chat_loop` itself uses for the same kind of event —
    a replay should look exactly like the original moment did, just
    delayed.

    `"message"`/`"action"`/`"join"`/`"leave"` kinds delegate entirely to
    `_render_channel_message` (GitHub issue #64) — the exact
    same renderer the live broadcast path uses, so the two can never
    drift apart on the gated-display rule. Moderation kinds
    (`_VERB_BY_KIND`) and `nick` itself deliberately don't go through
    it: moderation/auditing always shows canonical identity only (design
    doc), and a `nick` event's own body text already
    fully describes the change — neither is a candidate for verified-
    name display in the first place.

    `user` is the *replaying* session's own account — every kind gets
    prefixed with `message.created_at` per `user`'s own timestamp
    preference (design doc -- per-user chat timestamp preference),
    uniformly across every kind rather than selectively by original
    live-broadcast coverage: "replayed scrollback" is its own category
    in that scope, not a kind-by-kind carryover of which live
    events happen to be timestamped.
    """
    if message.kind in ("message", "action", "join", "leave"):
        return _render_channel_message(db, channel, user, message, self_message=False, width=width)
    if message.kind == "nick":
        line = colored(
            f"*** {sanitize_text(message.author_label)} {sanitize_text(message.body)}",
            fg_color=MUTED_COLOR,
        )
    elif message.kind == "daybreak":
        # No author at all (design doc) -- a standalone system
        # announcement, unlike every other kind here, none of which
        # reference message.author_label.
        line = colored(sanitize_text(message.body), fg_color=MUTED_COLOR)
    else:  # message.kind in _VERB_BY_KIND
        author_label = sanitize_text(message.author_label)
        detail = f" ({sanitize_text(message.body)})" if message.body else ""
        line = colored(
            f"*** {author_label} was {_VERB_BY_KIND[message.kind]}{detail}.", fg_color=MUTED_COLOR
        )
    return format_with_preference(db, user, line, message.created_at)


def _render_all_scrollback(
    db: Database, channel: Channel, user: User, messages: list[ChannelMessage], *, width: int = 80,
) -> list[str]:
    """Bundles rendering the whole scrollback replay into one `lane.run`
    call rather than one per message -- the same "one round
    trip, not N" reasoning as every other bundled loop in this module.

    One entry per event: a bot's block is one `_BlockLines` entry, written
    line by line (`_rendered_lines`) and drawn unpaged, so a replay of
    several blocks is never a pager inside the history (issue #1373)."""
    rendered = []
    for message in messages:
        line = _render_scrollback_message(db, channel, user, message, width=width)
        if not line:
            continue
        if isinstance(line, _BlockLines):
            # The block is whole even when its fallback body was cut.
            rendered.append(line)
            continue
        if message.body_truncated:
            line += colored(" [truncated in join snapshot]", fg_color=MUTED_COLOR)
        rendered.append(line)
    return rendered


async def _deliver_remote_scrollback_snapshot(
    deliver: Callable[[str], Awaitable[None]],
    lane: DatabaseLane,
    channel: Channel,
    user: User,
    bridge: "LiveChannelBridge",
    request_id: str,
    locally_rendered_content_ids: set[str],
    *,
    unicode_style: bool,
    truecolor: bool,
    terminal_width: int,
) -> None:
    """
    Issue #194: once `_subscribe_live`'s live subscription comes up, give
    the origin's `scrollback_snapshot` (sent by its own `_handle_
    subscribe`, right alongside the `presence_snapshot` that subscription
    already waits on) a short bounded window to actually arrive via this
    session's own background frame reader before giving up --
    `ensure_live_subscription` itself never waits for any reply frame
    (design doc §8.10.1: "message-passing, not request/response"), so
    there is an inherent, ordinary async race between "subscribe sent"
    and "reply frames land." A caller who doesn't get one in time still
    has the existing async catch-up path (design doc §16) -- this only
    ever shrinks that window, it never is the only path.

    Rendered through the same `_render_all_scrollback`/`_render_
    scrollback_message` path (issue #64) local join-time history already
    uses just above, for a matching look and feel -- but unlike that
    call, this never invokes `record_channel_seen` (none of these
    entries carry a real local row id to mark seen) and the received
    entries are never durably stored anywhere (design doc §16 Decision 2:
    "rendered once, never durably stored on the subscribing side" --
    `bridge.pop_channel_scrollback` already enforces the "once" half by
    popping rather than merely reading).
    """
    try:
        for _ in range(_REMOTE_SCROLLBACK_POLL_ATTEMPTS):
            messages = bridge.pop_channel_scrollback(channel.channel_id, request_id)
            if messages:
                break
            await asyncio.sleep(_REMOTE_SCROLLBACK_POLL_INTERVAL_SECONDS)
        else:
            return
    finally:
        bridge.finish_scrollback_request(request_id)
    messages = [
        message for message in messages
        if message.link_content_id is None or message.link_content_id not in locally_rendered_content_ids
    ]
    if not messages:
        return
    rendered = await lane.run(_render_all_scrollback, channel, user, messages, width=terminal_width)
    if not rendered:
        return
    await deliver(
        f"{badge('HISTORY')} "
        + colored("Recent activity from this channel's origin", fg_color=MUTED_COLOR)
    )
    for entry in rendered:
        for line in _rendered_lines(entry):
            await deliver(line)
    await deliver(
        colored(
            f"{len(rendered)} recent event{'s' if len(rendered) != 1 else ''} from the origin",
            fg_color=MUTED_COLOR,
        )
    )
    divider_color = 238 if truecolor else RULE_COLOR
    await deliver(list_rule(terminal_width, unicode_style=unicode_style, color=divider_color))


# -- command dispatch (design doc §13) ------------------------


@dataclass(frozen=True)
class ChatCommandContext:
    """Everything a slash-command handler might need, bundled into one
    consistent shape — replaces what used to be a different ad hoc
    positional-argument list per handler (`/mute` etc. each
    took their own subset of `session, db, hub, channel, user`;
    `/finger` omitted `hub` entirely). `lane`, not `db` --
    see this module's own docstring."""

    session: Session
    lane: DatabaseLane
    hub: ChatHub
    presence: PresenceRegistry
    mailbox: MessageMailbox
    channel: Channel
    user: User
    participant_id: ParticipantId
    pinned_ui_enabled: bool
    session_registry: ActiveSessionRegistry | None = None
    direct_invites: DirectChatInvites | None = None
    realtime_bridge: LiveChannelBridge | None = None
    # Issue #168: everything `/msg user@node` needs (direct-message layer,
    # peer table, live sessions) -- `None` off-Link, same as the above.
    link_context: LinkContext | None = None
    # Issue #275: the node's MRC bridge -- `None` when this session has
    # no running node behind it (standalone tests, admin CLI); the
    # bridge itself answers "is *this* channel bridged".
    mrc_bridge: MrcBridge | None = None
    # Issue #304/#305: what this session has already been told about MRC
    # (the welcome, the "not private" note) -- owned by `browse_channels`.
    mrc_session_state: dict | None = None
    # The hub's answer to this caller's last `/mrc` question, grouped
    # under one title as it arrives (`_HubReplyBlock`).
    hub_reply: "_HubReplyBlock | None" = None


#: How long after the question the hub's first line may come and still be
#: its answer; a later line is shown alone with its own `[MRC]` badge.
HUB_REPLY_WINDOW_SECONDS = 10.0
#: How long the hub must stay quiet before its answer counts as complete.
#: A reply streams in one burst, and carries no end marker of its own.
HUB_REPLY_QUIET_SECONDS = 1.0


class _HubReplyBlock:
    """The hub's answer to this screen's last `/mrc` question. Its lines
    carry no request id and no end marker, so the lines that follow a
    question are collected until the hub goes quiet, then drawn as one
    titled block -- paged when taller than the chat area (`held`, which a
    long command reply uses too). A non-empty line typed by the caller
    drops the pages still held, never an answer still arriving or waiting
    its turn behind them; a line arriving once the answer is drawn stands
    alone with its badge."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self.label = ""
        self._asked = 0.0
        self._last = 0.0
        self.started_at = ""
        self.rows: list[str] = []
        # Answers complete but not drawn yet: a second question asked
        # before the first answer went quiet.
        self.ready: list[tuple[str, str, list[str]]] = []
        # The pages still to show of whatever was drawn last: a hub
        # answer or a long command reply.
        self.held: _HeldPages | None = None
        # Answers that completed while an earlier one was still being
        # paged: each waits, whole, for the pages before it (review of
        # #1257 -- one shared pager slot let the second overwrite the
        # first's unread pages).
        self.waiting: list[tuple[str, str, list[str]]] = []
        # The pager's own lines around the page drawn last -- a later
        # page's `3/11` title, the footer -- while they are still in the
        # chat's kept lines (`retire_frame`).
        self.frame: list[str] = []

    def retire_frame(self, session: Session) -> None:
        """Take the last page's frame out of the kept lines, once the next
        page, the end of the answer or a typed line has made it stale.
        Scrolled back to, or drawn again after a resize, the answer then
        reads as one block under its first title: `PgDn more` under a page
        long turned read as a second pager inside the first, and a `10/11`
        title cut the list in pieces."""
        frame, self.frame = self.frame, []
        _drop_kept_lines(session, frame)

    def settle(self, session: Session) -> None:
        """After a page is drawn: when it was the answer's last, its title
        is already stale, and so is its frame unless another answer waits
        -- then the footer saying so stays until that answer is shown
        (Claude review of #1351: a typed line in between left the title
        behind for good)."""
        if self.held is not None:
            return
        if not self.waiting:
            self.retire_frame(session)
        elif len(self.frame) > 1:
            _drop_kept_lines(session, self.frame[:-1])
            self.frame = self.frame[-1:]

    def expect(self, label: str) -> None:
        if self.rows:
            self.ready.append((self.label, self.started_at, self.rows))
        self.label, self._asked, self.rows, self.started_at = label, self._clock(), [], ""

    def accepts(self) -> bool:
        """Whether a reply line now belongs to the question asked."""
        if not self.label:
            return False
        if not self.rows and self._clock() - self._asked > HUB_REPLY_WINDOW_SECONDS:
            self.label = ""
            return False
        return True

    def add(self, row: str, created_at: str) -> None:
        self.rows.append(row)
        self.started_at = self.started_at or created_at
        self._last = self._clock()

    def quiet_in(self) -> float | None:
        """Seconds until the collected answer is complete, or `None`."""
        if self.ready:
            return 0.0
        if not self.rows:
            return None
        return max(0.0, self._last + HUB_REPLY_QUIET_SECONDS - self._clock())

    def take(self) -> tuple[str, str, list[str]]:
        """The oldest complete answer; collecting ends with the current one."""
        if self.ready:
            return self.ready.pop(0)
        taken = (self.label, self.started_at, self.rows)
        self.label, self.rows = "", []
        return taken


def _kept_index(session: Session, line: str) -> int | None:
    """Where the chat's kept lines hold `line` itself -- that very string,
    not an equal one -- newest first, or `None`."""
    transcript = getattr(session, "line_transcript", None) or ()
    for index in range(len(transcript) - 1, -1, -1):
        if transcript[index] is line:
            return index
    return None


def _drop_kept_lines(session: Session, lines: Sequence[str]) -> None:
    """Take a pager's own lines out of the chat's kept lines (scrolled back
    to and drawn again after a resize), so what was paged reads as one
    block there."""
    for line in lines:
        index = _kept_index(session, line)
        if index is not None:
            del session.line_transcript[index]


def _replace_kept_line(session: Session, line: str, replacement: str) -> None:
    index = _kept_index(session, line)
    if index is not None:
        session.line_transcript[index] = replacement


@dataclass
class _HeldPages:
    """The rest of an answer taller than the chat area -- the hub's or a
    chat command's -- drawn a page at a time: PgDn, or Enter on an empty
    line, for the next; Esc drops it; PgUp scrolls back through what was
    shown. `title(page, pages, width)` and `footer(page, pages, width,
    next_answer)` render the page's frame."""

    rows: list[str]
    title: Callable[[int, int, int], Awaitable[str]]
    footer: Callable[[int, int, int, str | None], Awaitable[str]]
    page: int = 0
    pages: int = 0
    # The page drawn last's own frame: its title when it is not the first
    # page, and its footer.
    frame_lines: list[str] = field(default_factory=list)


async def _next_held_page(session: Session, held: _HeldPages, *, waiting: str | None) -> list[str]:
    """The next page of `held` as screen lines, its title first and -- when
    more follows, or another answer waits behind it -- its footer last."""
    width = session.terminal_width
    capacity = _hub_reply_capacity(session)
    page, held.rows = _take_hub_reply_page(held.rows, capacity, width)
    held.page += 1
    # A resize since the first page changes how many are left.
    held.pages = held.page + _hub_reply_page_count(held.rows, capacity, width)
    title = await held.title(held.page, held.pages, width)
    lines = [title, *page]
    held.frame_lines = [title] if held.page > 1 else []
    if held.rows or waiting is not None:
        footer = await held.footer(held.page, held.pages, width, None if held.rows else waiting)
        lines.append(footer)
        held.frame_lines.append(footer)
    return lines


def _hub_reply_capacity(session: Session) -> int:
    """Rows of hub reply one page holds: the chat area less the title, the
    footer, and the row the last line feed scrolls into."""
    height = max(1, getattr(session, "terminal_height", 24))
    scroll = height - (_PINNED_ROWS if height >= _PINNED_UI_MIN_HEIGHT else 0)
    return max(3, scroll - 3)


def _take_hub_reply_page(rows: Sequence[str], capacity: int, width: int) -> tuple[list[str], list[str]]:
    """As many rows as fit `capacity` screen rows at `width` (a hub line
    can be 140 columns and wrap), at least one."""
    used = 0
    taken = 0
    for row in rows:
        height = max(1, -(-visible_width(row) // max(1, width)))
        if taken and used + height > capacity:
            break
        used += height
        taken += 1
    return list(rows[:taken]), list(rows[taken:])


def _hub_reply_page_count(rows: Sequence[str], capacity: int, width: int) -> int:
    count = 0
    while rows:
        _page, rows = _take_hub_reply_page(rows, capacity, width)
        count += 1
    return count


@dataclass(frozen=True)
class _Quit:
    """Exit chat entirely, back to the main menu — `/quit`'s meaning,
    and also what a kick/ban or a dropped connection resolves to."""


@dataclass(frozen=True)
class _ToPicker:
    """Exit the current channel, back to channel selection — `/leave`'s
    meaning (previously an alias for `/quit`)."""


@dataclass(frozen=True)
class _SwitchTo:
    """Jump directly to an already-validated channel — `/join
    <channel>`'s meaning. Carries the resolved `Channel`, not just a
    name: resolution/authorization already happened in the handler, so
    the outer loop (`browse_channels`) doesn't need to repeat it."""

    channel: Channel


@dataclass(frozen=True)
class RemotePrivateTarget:
    """Issue #270: a `/private user@node-name-or-dns` counterpart on a
    linked node -- every plain line goes out as a live direct message."""

    username: str
    node_fingerprint: str
    node_label: str

    @property
    def address(self) -> str:
        return f"{self.username}@{self.node_fingerprint}"

    @property
    def label(self) -> str:
        return link_address_label(self.username, self.node_label)


@dataclass(frozen=True)
class PrivateBotTarget:
    """Issue #1372: a `/private Baud.bot` counterpart -- every plain line is
    a private request to that bot, in the caller's current channel. `label`
    is the bot's label as the caller is shown it; `node` and
    `node_fingerprint` name a bot on a linked BBS (`Baud.bot@Node`)."""

    label: str
    node: str | None = None
    node_fingerprint: str | None = None

    @property
    def display(self) -> str:
        return f"{self.label}@{self.node}" if self.node else self.label


@dataclass(frozen=True)
class _EnterPrivate:
    """Enter private-conversation mode targeting `target` — `/private
    <user>`'s meaning. Unlike `_ToPicker`/`_SwitchTo`, this
    never propagates past `send_loop` — it's consumed entirely there,
    updating its own local `private_target` variable, since entering
    private mode doesn't change anything about *which channel* the loop
    is running in. `target` is a local `User`, or a `RemotePrivateTarget`
    for a user on a linked node (issue #270)."""

    target: User | RemotePrivateTarget | PrivateBotTarget


@dataclass(frozen=True)
class _ExitPrivate:
    """Leave private-conversation mode, back to ordinary channel input —
    `/close`'s meaning. Same "consumed entirely inside `send_loop`"
    scope as `_EnterPrivate`."""


@dataclass(frozen=True)
class _EnterDirectChat:
    """Leave the current channel screen before inviting ``target``.

    Unlike `_EnterPrivate`, this action must propagate to
    `browse_channels`: direct chat is an exclusive fullscreen screen,
    so it cannot run inside `_chat_loop`'s send task while the channel
    receive/clock tasks and pinned UI remain live (issue #118).

    `address` (issue #1368): a caller of another node, `name@TheirBBS`,
    in place of `target`.
    """

    target: User | None
    address: str | None = None


@dataclass(frozen=True)
class _ShowHelp:
    """Render a prepared help result from ``send_loop`` outside its lock."""

    entries: tuple[tuple[str, str], ...]
    accent_color: int
    header_color: int
    message: str | None = None
    footer: str | None = None


#: Shown under the full `/help` list (issue #764). The SysOp can watch any
#: live session from the Monitor without the caller being told at the
#: time -- a maintainer decision (tracker #761) that is only fair if it is
#: said somewhere a caller actually looks. Short enough for 40 columns.
SNOOP_DISCLOSURE = "The SysOp can watch any live session."


# What a command handler returns after running: `None` means "continue
# the chat loop as normal." A `ChatAction` means "something about the
# loop itself needs to change" — propagated all the way up through
# `_dispatch_command`/`send_loop`/`_chat_loop` to `browse_channels`
# (`_Quit`/`_ToPicker`/`_SwitchTo`), or consumed directly inside
# `send_loop` without going any further (`_EnterPrivate`/`_ExitPrivate`
# — see their own docstrings). Originally just `bool`
# (only `/quit` ever returned `True`) — widened, not replaced, each
# time a new command needed to distinguish another outcome from plain
# "keep going": the same "explicit return contract, not exceptions"
# reasoning already established, just with more to say than a
# single bit could carry.
ChatAction = _Quit | _ToPicker | _SwitchTo | _EnterPrivate | _ExitPrivate | _EnterDirectChat | _ShowHelp
CommandHandler = Callable[[ChatCommandContext, str], Awaitable[ChatAction | None]]


async def _handle_quit(ctx: ChatCommandContext, args: str) -> ChatAction:
    return _Quit()


async def _handle_leave(ctx: ChatCommandContext, args: str) -> ChatAction:
    return _ToPicker()


async def _handle_join(ctx: ChatCommandContext, args: str) -> ChatAction | None:
    """
    `/join <channel>` -- see `_handle_leave`/`ChatAction` for the outer
    loop's side of channel switching.

    Also doubles as invitation *acceptance* (design doc): there is no
    separate `/accept` command — successfully
    joining a `members_only` channel via a pending invitation marks it
    accepted, reusing this existing "look up, check authorization,
    switch" flow instead of inventing parallel command surface for the
    same action.

    Authorization itself is `_authorize_channel_entry` (GitHub issue
    #28, reopened a third time) -- the same check `browse_channels` now
    runs before *any* path into `_chat_loop`, not duplicated here. The
    "already in this channel" check runs first, ahead of it, purely so
    that case gets its own clearer message rather than being folded
    into a generic authorization failure.
    """
    channel_name = args.strip()
    if not channel_name:
        await _show_usage(ctx.session, "join")
        return None

    channel = await _resolve_join_target(ctx, channel_name)
    if channel is None:
        return None

    if channel.id == ctx.channel.id:
        await ctx.session.write_line(
            colored(f"You are already in #{sanitize_text(channel.name)}.", fg_color=MUTED_COLOR)
        )
        return None

    allowed, denial_message = await ctx.lane.run(_authorize_channel_entry, channel, ctx.user)
    if allowed:
        # This session leaves `ctx.channel` on the switch, so its own
        # announcement there does not hold the identity against it.
        allowed, denial_message = _mrc_identity_check(ctx.mrc_bridge, channel, ctx.user, leaving=ctx.channel)
    if not allowed:
        await ctx.session.write_line(colored(denial_message, fg_color=MUTED_COLOR))
        return None

    return _SwitchTo(channel)


async def _handle_rooms(ctx: ChatCommandContext, args: str) -> None:
    """`/rooms` (issue #300): the hub's room list, as `/mrc rooms`."""
    await _handle_mrc(ctx, "rooms")


async def _handle_bots(ctx: ChatCommandContext, args: str) -> None:
    """Inspect or change this node's bot policy for the current channel."""
    policy = args.strip().lower()
    if policy:
        try:
            await ctx.lane.run(set_channel_bot_policy, ctx.channel, policy, changed_by=ctx.user)
        except BotPolicyError as exc:
            await ctx.session.write_line(str(exc))
            return
    current = await ctx.lane.run(channel_bot_policy, ctx.channel)
    rows: list[tuple[Cell, Cell]] = [
        (("Allowed", LABEL_COLOR), (f"{BOT_POLICIES[current]} on this node", VALUE_COLOR)),
        (("Find", LABEL_COLOR), ("/names lists the bots here", VALUE_COLOR)),
        (("Ask", LABEL_COLOR), ("Baud.bot: help locally, or Baud.bot@Node: help across Link", VALUE_COLOR)),
        (("!help", LABEL_COLOR), ("asks only this node's default bot", VALUE_COLOR)),
        (("Replies", LABEL_COLOR), ("public in this channel", VALUE_COLOR)),
    ]
    if await ctx.lane.run(_requires_moderate, ctx.channel, ctx.user):
        rows.append((("Set", LABEL_COLOR),
                     ("/bots all, /bots local or /bots none. This does not start or authorize a bot.", VALUE_COLOR)))
        rows.append((("Mute", LABEL_COLOR),
                     ("/mute Baud.bot or /mute Baud.bot@node-fingerprint; /unmute reverses it.", VALUE_COLOR)))
    await _write_block(ctx, await _reply_theme(ctx), f"Bots in #{sanitize_text(ctx.channel.name)}", rows=rows)


async def _handle_topic(ctx: ChatCommandContext, args: str) -> None:
    """
    `/topic <text>` sets the channel topic, gated by
    `ChannelPermission.EDIT` (see `netbbs.chat.channels.set_topic`). A
    bare `/topic` clears it -- same reasoning as `/nick`'s own bare
    invocation (and requiring the same `EDIT` permission `set_topic`
    already gates clearing on, same as setting): the status line
    already shows whatever topic is currently set, so a query-only bare
    invocation would just be redundant, and the only useful thing left
    for it to do is act. Deliberately not persisted into scrollback
    (design doc only asks for moderation-log history,
    unlike `/nick`'s explicit scrollback requirement) — a live
    in-channel notice plus the audit log entry `set_topic` already
    writes is enough.
    """
    mapping = ctx.mrc_bridge.mapping_for(ctx.channel) if ctx.mrc_bridge is not None else None
    if mapping is not None and mapping.is_open_room:
        # Issue #304: an open room's topic belongs to the hub. A bare
        # /topic shows it (clearing would be a local fiction); text is
        # sent as NEWTOPIC and the hub decides -- its reply reaches the
        # caller through the ordinary per-caller path.
        if not args:
            fresh = await ctx.lane.run(_fresh_channel, ctx.channel)
            current = (fresh or ctx.channel).topic
            if current:
                await ctx.session.write_line(f"Topic of #{sanitize_text(mapping.room)}: {sanitize_text(current)}")
            else:
                await ctx.session.write_line(colored(f"#{sanitize_text(mapping.room)} has no topic set.", fg_color=MUTED_COLOR))
            return
        failure = ctx.mrc_bridge.send_topic(ctx.channel, ctx.user.username, args)
        if failure is not None:
            await ctx.session.write_line(colored(f"(not sent to MRC: {sanitize_text(failure)})", fg_color=MUTED_COLOR))
            return
        await ctx.session.write_line(
            colored("(topic change sent to the MRC hub; it decides, and its answer follows)", fg_color=MUTED_COLOR)
        )
        return
    if ctx.link_context is not None:
        # Issue #1359 (design doc §16, issue #1357, Decision 4): a linked
        # channel's topic is its origin's. On a carried one, only a delegated
        # Link moderator may set it, for everyone; a local one would
        # contradict the shared one.
        from netbbs.link.channel_moderation import carried_channel_origin, topic_reach
        from netbbs.link.node_profiles import identity_for_fingerprint

        own = ctx.link_context.node_identity.fingerprint
        origin = await ctx.lane.run(carried_channel_origin, ctx.channel, own)
        if origin is not None and await ctx.lane.run(
            topic_reach, ctx.channel, own_fingerprint=own, actor=ctx.user,
        ) is None:
            label = (await ctx.lane.run(identity_for_fingerprint, origin)).label
            await ctx.session.write_line(colored(
                f"This channel's topic is set on {sanitize_text(label)}, which it comes from.",
                fg_color=MUTED_COLOR,
            ))
            return
    from netbbs.link.channels import is_channel_linked
    from netbbs.link.events import MAX_CHANNEL_TOPIC_BYTES

    if args and len(args.encode("utf-8")) > MAX_CHANNEL_TOPIC_BYTES and ctx.link_context is not None and (
        await ctx.lane.run(is_channel_linked, ctx.channel)
    ):
        await ctx.session.write_line(colored(
            f"A linked channel's topic is at most {MAX_CHANNEL_TOPIC_BYTES} bytes.", fg_color=MUTED_COLOR,
        ))
        return
    try:
        await ctx.lane.run(set_topic, ctx.channel, args or None, set_by=ctx.user)
    except TopicError:
        await ctx.session.write_line(
            colored("You do not have permission to change the topic.", fg_color=MUTED_COLOR)
        )
        return
    if ctx.link_context is not None:
        from netbbs.link.channel_moderation import sign_channel_topic

        raw = await ctx.lane.run(
            sign_channel_topic, ctx.channel, node_identity=ctx.link_context.node_identity, actor=ctx.user,
            topic=args or None,
        )
        if raw is not None:
            from netbbs.link.events import event_content_id

            ctx.link_context.link_node.known_event_ids.add(event_content_id(raw["envelope"]))
            ctx.link_context.link_node.events[event_content_id(raw["envelope"])] = raw

    if args:
        notice = colored(
            f"*** Topic changed by {sanitize_text(ctx.user.username)}: {sanitize_text(args)}",
            fg_color=MUTED_COLOR,
        )
    else:
        notice = colored(f"*** Topic cleared by {sanitize_text(ctx.user.username)}", fg_color=MUTED_COLOR)
    await ctx.session.write_line(notice)
    await ctx.hub.broadcast(ctx.channel.name, notice, exclude={ctx.participant_id})


def _find_live_participants(db: Database, hub: ChatHub, username: str) -> list[tuple[str, ParticipantId]]:
    """
    Every live session belonging to `username`, across every channel —
    `(channel_name, participant_id)` for each one found, not just the
    first (GitHub issue #27: a recipient with several simultaneous
    chat sessions used to have only the first one located actually
    receive a `/msg`). `ChatHub` has no reverse "which channel is this
    user in" index, the same O(channels) shape `_kick_live_sessions`
    already has for the same reason. Reordered `db`-first
    (was `hub`-first) so `DatabaseLane.run`'s db-injection convention
    applies without a wrapper closure -- private, single call site.
    """
    found = []
    for channel in list_channels(db):
        for pid in hub.participants_for_username(channel.name, username):
            found.append((channel.name, pid))
    return found


async def _deliver_private_message(ctx: ChatCommandContext, target: User, body: str) -> None:
    """
    Delivers a private message to *every* one of `target`'s currently
    active sessions independently (GitHub issue #27's session-
    addressed redesign, replacing the previous account-wide-mailbox
    behavior): instantly via `ChatHub` for whichever are currently live
    in some channel (the same delivery mechanism moderation notices
    already use, just a differently-formatted string — no new
    `receive_loop` branch needed), and queued in the mailbox — keyed by
    that specific `Session` object, not the account — for the rest,
    each to be shown at its own next natural prompt (design doc).

    `ctx.session_registry` (`netbbs.net.session_registry.
    ActiveSessionRegistry`) is what makes "every session," not just
    one, possible at all — without it (only reachable by a caller that
    bypasses the real node-wide registry entirely, see
    `browse_channels`'s docstring), this can only still reach sessions
    currently live in chat; there is no way to address a non-chat
    session's mailbox slot without actually knowing which `Session`
    objects exist for the account.

    Never written to scrollback or the moderation log — these
    "online-only" private messages are intentionally as ephemeral as
    live chat itself.
    """
    sender_label = sanitize_text(await ctx.lane.run(display_label, ctx.user))
    notice = colored(
        f"*** Private message from {sender_label}: {sanitize_text(body)}",
        fg_color=MUTED_COLOR,
        bold=True,
    )
    created_at = utc_now_iso()

    live = await ctx.lane.run(_find_live_participants, ctx.hub, target.username)
    live_session_keys = {pid.session_key for _channel_name, pid in live}
    for channel_name, pid in live:
        await ctx.hub.send_to(
            channel_name, pid, _TimestampedNotice(notice, created_at, ring=f"local:{ctx.user.username}"),
        )

    if ctx.session_registry is not None:
        for target_session in ctx.session_registry.sessions_for_username(target.username):
            if id(target_session) in live_session_keys:
                continue  # already delivered live, above -- not also queued
            ctx.mailbox.deliver(target_session, notice, created_at)

    await ctx.session.write_line(
        colored(f"(sent to {sanitize_text(target.username)})", fg_color=MUTED_COLOR)
    )


#: `/msg bob@"Cats @ Night" text`: the quoted-node address form
#: `link_address_label` shows for a node name containing `@` (issue #807),
#: typed back as it is read.
_QUOTED_NODE_TARGET = re.compile(r'([^\s"@]+@"[^"]+")\s+(\S.*)', re.DOTALL)


async def _handle_msg(ctx: ChatCommandContext, args: str) -> None:
    """
    `/msg <user> <text>` (design doc): a one-off,
    online-only private message. Scoped as a chat-context command only,
    matching every other chat command — no parallel main-menu entry point.
    """
    args = args.lstrip()
    quoted_node = _QUOTED_NODE_TARGET.fullmatch(args)
    if quoted_node is not None:
        parts = [quoted_node.group(1), quoted_node.group(2).strip()]
    elif args.startswith('"'):
        closing_quote = args.find('"', 1)
        parts = (
            [args[1:closing_quote], args[closing_quote + 1:].strip()]
            if closing_quote > 1 and args[closing_quote + 1:].strip() else []
        )
    else:
        parts = args.split(maxsplit=1)
    if len(parts) < 2:
        await _show_usage(ctx.session, "msg")
        return
    target_name, body = parts

    bot_target = await _private_bot_target(ctx, target_name)
    if isinstance(bot_target, str):
        await ctx.session.write_line(colored(sanitize_text(bot_target), fg_color=MUTED_COLOR))
        return
    if bot_target is not None:
        await _ask_bot_privately(ctx, bot_target, body)
        return

    if "@" in target_name:
        # Issue #168: `user@node-name-or-dns` reaches a user on a linked
        # node live, over a direct or relayed real-time session. Lazy
        # import: link_direct imports this module for delivery helpers.
        from netbbs.net.link_direct import send_live_direct_message

        await send_live_direct_message(
            ctx.session, ctx.lane, ctx.user, target_name, body, link_context=ctx.link_context,
        )
        return

    target = await _resolve_target(ctx.session, ctx.lane, target_name, former_names=True)
    if target is None:
        return

    # Issue #925: `/msg` respects the recipient's direct-message opt-out
    # and block list, as `/dm` and Who's online do.
    if await _refuse_live_message(ctx.session, ctx.lane, target, ctx.user):
        return
    if not ctx.presence.is_online(target.username):
        await ctx.session.write_line(
            colored(f"{sanitize_text(target.username)} is not currently online.", fg_color=MUTED_COLOR)
        )
        return

    await _deliver_private_message(ctx, target, body)


async def _refuse_live_message(
    session: Session, lane: DatabaseLane, target: User, sender: User,
    report: Callable[[str], Awaitable[None]] | None = None,
) -> bool:
    """Tell `session` why `target` takes no live message from `sender`
    (`netbbs.messaging_preferences.live_message_refusal`: the opt-out or
    a block, issue #925) and return `True`; `False` when it may be sent."""
    refusal = await lane.run(lambda db: live_message_refusal(db, target, sender=sender))
    if refusal is None:
        return False
    await (report or session.write_line)(colored(sanitize_text(refusal), fg_color=MUTED_COLOR))
    return True


async def _handle_private(ctx: ChatCommandContext, args: str) -> ChatAction | None:
    """
    `/private <user>` (design doc): enters a temporary
    private-conversation mode layered on `/msg` — ordinary (non-slash)
    input is sent privately to `target` until `/close`. The old `/query`
    IRC-compatibility alias for this handler was removed —
    it was the only command with two names and added no value beyond
    what `/private` already provides.
    """
    target_name = args.strip()
    if not target_name:
        await _show_usage(ctx.session, "private")
        return None

    bot_target = await _private_bot_target(ctx, target_name, entering=True)
    if isinstance(bot_target, str):
        await ctx.session.write_line(colored(sanitize_text(bot_target), fg_color=MUTED_COLOR))
        return None
    if bot_target is not None:
        close_hint = menu_key("/close", "")
        await ctx.session.write_line(
            colored(
                f"Entering private conversation with {sanitize_text(bot_target.display)}. Only you see "
                f"what you ask and what it answers. Type {close_hint} to return.",
                fg_color=MUTED_COLOR,
            )
        )
        return _EnterPrivate(bot_target)

    if "@" in target_name:
        # Issue #270: private mode with a user on a linked node.
        from netbbs.net.link_direct import check_live_reachability, parse_remote_address

        parsed = parse_remote_address(target_name)
        if parsed is None or ctx.link_context is None or ctx.link_context.direct_chat is None:
            await ctx.session.write_line(
                colored("Address someone on a linked BBS as name@TheirBBS (this node must be on NetBBS Link).", fg_color=MUTED_COLOR)
            )
            return None
        remote_user, _node_prefix = parsed
        # Like the local path's online check: the conversation is only
        # announced once a live session exists and the user is online
        # there -- never discovered on the first composed line.
        resolved = await check_live_reachability(ctx.session, target_name, link_context=ctx.link_context)
        if resolved is None:
            return None
        peer = ctx.link_context.link_node.peers.get(resolved)
        node_label = identity_for_peer(peer).label if peer is not None else resolved
        remote = RemotePrivateTarget(username=remote_user, node_fingerprint=resolved, node_label=node_label)
        close_hint = menu_key("/close", "")
        await ctx.session.write_line(
            colored(
                f"Entering private conversation with {sanitize_text(remote.label)} (live, over NetBBS Link). "
                f"Type {close_hint} to return.",
                fg_color=MUTED_COLOR,
            )
        )
        return _EnterPrivate(remote)

    target = await _resolve_target(ctx.session, ctx.lane, target_name)
    if target is None:
        return None

    if await _refuse_live_message(ctx.session, ctx.lane, target, ctx.user):
        return None
    if not ctx.presence.is_online(target.username):
        await ctx.session.write_line(
            colored(f"{sanitize_text(target.username)} is not currently online.", fg_color=MUTED_COLOR)
        )
        return None

    close_hint = menu_key("/close", "")
    await ctx.session.write_line(
        colored(
            f"Entering private conversation with {sanitize_text(target.username)}. "
            f"Type {close_hint} to return.",
            fg_color=MUTED_COLOR,
        )
    )
    return _EnterPrivate(target)


async def _handle_close(ctx: ChatCommandContext, args: str) -> ChatAction:
    return _ExitPrivate()


_BOT_TARGET = re.compile(r"([A-Za-z][A-Za-z0-9_-]{0,23}\.bot)(?:@(.+))?", re.IGNORECASE)


async def _private_bot_target(
    ctx: ChatCommandContext, name: str, *, entering: bool = False,
) -> PrivateBotTarget | str | None:
    """Issue #1372: `name` as a bot to ask privately -- `Baud.bot` on this
    node or `Baud.bot@Node` on a linked one -- or a refusal to show, or
    `None` when `name` is not a bot (a person, for `/msg` and `/private`).

    A local name is a bot only when this node has that bot: an account from
    before `.bot` names were reserved keeps getting its messages. `entering`
    (`/private`) checks now that the bot can be asked here, as `/private
    <user>` checks that the user is online; each request is checked again."""
    match = _BOT_TARGET.fullmatch(name)
    if match is None:
        return None
    label, node = match.groups()
    runtime = ctx.hub.bot_runtime
    if node is None:
        from netbbs.bots.registry import BotError, allowed_channel, bot_for_label

        bot = await ctx.lane.run(bot_for_label, label)
        if bot is None:
            return None
        if runtime is None:
            return "Chat bots are not running on this node."
        if entering:
            try:
                await ctx.lane.run(allowed_channel, bot.id, ctx.channel.name)
            except BotError as exc:
                return str(exc)
        return PrivateBotTarget(bot.label)
    if runtime is None or runtime.link is None or ctx.link_context is None:
        return "Remote bot addressing needs a running NetBBS Link connection."
    from netbbs.net.link_direct import resolve_node_fingerprint

    fingerprint = resolve_node_fingerprint(ctx.link_context, node)
    if isinstance(fingerprint, list):
        return ("That node name is ambiguous; use its DNS name or fingerprint." if fingerprint else
                "No known node matches that name.")
    if entering:
        from netbbs.link.events import CHAT_BOT_PRIVATE_CAPABILITY

        if not runtime.link.capable(fingerprint):
            return "That node does not advertise live bot support."
        if not runtime.link.capable(fingerprint, CHAT_BOT_PRIVATE_CAPABILITY):
            return "That node's bots cannot answer privately yet; address the bot in the channel instead."
    return PrivateBotTarget(label, node=node, node_fingerprint=fingerprint)


async def _ask_bot_privately(ctx: ChatCommandContext, target: PrivateBotTarget, text: str) -> None:
    """The one seam for a privately asked bot request (issue #1372).

    It hands the request to the bot runtime and nothing else: it never
    reaches `record_message`, the Link queue, the live Link push, the
    channel broadcast, the bots that read the channel (`observe`) or the
    MRC relay, all of which belong to the public send path in `send_loop`.
    The caller sees what they asked as an aside; the answer, or the reason
    there is none, comes back to this session alone."""
    runtime = ctx.hub.bot_runtime
    await ctx.session.write_line(
        colored(f"(privately to {sanitize_text(target.display)}: {sanitize_text(text)})", fg_color=MUTED_COLOR)
    )
    if runtime is None:
        problem = "Chat bots are not running on this node."
    elif target.node_fingerprint is None:
        problem = await runtime.ask_privately(ctx.channel, ctx.user, target.label, text, ctx.participant_id)
    elif runtime.link is None:
        problem = "Remote bot addressing needs a running NetBBS Link connection."
    else:
        problem = runtime.link.request(ctx.channel, ctx.user, ctx.participant_id, target.node_fingerprint,
                                       target.label, text, private=True)
    if problem:
        await ctx.session.write_line(colored(sanitize_text(problem), fg_color=MUTED_COLOR))


async def _handle_dm(ctx: ChatCommandContext, args: str) -> ChatAction | None:
    """
    `/dm <user>` (design doc §6.3): sends a mutual invite to a live,
    fullscreen 1:1 direct chat -- distinct from `/msg`/`/private`, both
    one-sided (see `run_direct_chat_invite_flow`'s own docstring for the
    full contrast: neither pulls the target into any shared view or asks
    them to explicitly agree to anything).

    Issue #118: returns an action instead of running the invite flow
    inline. `browse_channels` receives it only after `_chat_loop` has
    cancelled/gathered its receive and clock tasks, removed channel
    presence, cleared the pinned hook, and reset the scroll region.

    `ctx.direct_invites`/`ctx.session_registry` are both optional on
    `ChatCommandContext` (not every caller of `_chat_loop` threads a real
    node-wide registry through -- see that dataclass's own docstring);
    a caller that bypasses them entirely (mainly tests) gets a plain
    "not available" message rather than a crash.
    """
    if ctx.direct_invites is None or ctx.session_registry is None:
        await ctx.session.write_line(colored("Direct chat is not available from here.", fg_color=MUTED_COLOR))
        return None

    target_name = args.split(maxsplit=1)[0] if args.split() else ""
    if not target_name:
        await _show_usage(ctx.session, "dm")
        return None
    if "@" in target_name:
        # Issue #1368: a caller of another node. Reachability is checked
        # after the channel has unwound, by the invitation flow itself.
        if ctx.link_context is None or ctx.link_context.direct_chats is None:
            await ctx.session.write_line(colored(
                "Direct chats with callers of other BBSes aren't available here.", fg_color=MUTED_COLOR,
            ))
            return None
        return _EnterDirectChat(None, address=target_name)

    target = await _resolve_target(ctx.session, ctx.lane, target_name)
    if target is None:
        return None

    # Avoid tearing down and immediately re-entering the channel for a
    # request that is already known to be impossible. The outer flow
    # repeats both checks after unwind because either state may change
    # in the meantime.
    if await _refuse_live_message(ctx.session, ctx.lane, target, ctx.user):
        return None
    if not ctx.presence.is_online(target.username):
        await ctx.session.write_line(
            colored(f"{sanitize_text(target.username)} is not currently online.", fg_color=MUTED_COLOR)
        )
        return None

    return _EnterDirectChat(target)


def _help_syntax_parts(syntax: str) -> tuple[str, str]:
    """Split a help-table syntax into the command and its arguments."""
    command, separator, parameters = syntax.partition(" ")
    return command, f"{separator}{parameters}" if separator else ""


def _help_column_width(entries: Sequence[tuple[str, str]], width: int) -> int:
    """Choose a useful command column without starving the description."""
    widest = max((visible_width(syntax) for syntax, _description in entries), default=7)
    description_floor = 12
    available = max(1, width - 2 - description_floor)
    preferred = max(14, width // 2 - 2)
    return max(1, min(widest, 32, preferred, available))


def _styled_command_parameters(parameters: str) -> str:
    """Separate syntax punctuation from parameter names, including wrapped fragments."""
    return "".join(
        colored(part, fg_color=MUTED_COLOR if part in "<>[]|" else LABEL_COLOR)
        for part in re.split(r"([<>\[\]|])", parameters)
        if part
    )


def _styled_help_syntax(
    fragment: str, command: str, *, first: bool, accent_color: int = ACCENT_COLOR,
) -> str:
    if first and fragment.startswith(command):
        parameters = fragment[len(command):]
        return colored(command, fg_color=accent_color, bold=True) + _styled_command_parameters(parameters)
    return _styled_command_parameters(fragment)


def _wrap_help_syntax(syntax: str, width: int) -> list[str]:
    """Wrap command syntax at spaces and alternative separators before words."""
    tokens: list[tuple[str, bool]] = []
    for word_index, word in enumerate(syntax.split()):
        start = 0
        first_segment = True
        for index, char in enumerate(word):
            if char != "|":
                continue
            tokens.append((word[start:index + 1], word_index > 0 and first_segment))
            start = index + 1
            first_segment = False
        if start < len(word):
            tokens.append((word[start:], word_index > 0 and first_segment))

    lines: list[str] = []
    current = ""
    for token, separated in tokens:
        separator = " " if separated and current else ""
        candidate = f"{current}{separator}{token}"
        if visible_width(candidate) <= width:
            current = candidate
            continue
        if current:
            lines.append(current)
        if visible_width(token) <= width:
            current = token
            continue
        pieces = wrap_to_width(token, width)
        lines.extend(pieces[:-1])
        current = pieces[-1]
    if current:
        lines.append(current)
    return lines


def _render_help_entry(
    syntax: str, description: str, *, width: int, syntax_width: int,
    accent_color: int = ACCENT_COLOR, highlight_command: bool = True,
) -> list[str]:
    """Render one command as aligned, independently colored table rows."""
    command, _parameters = _help_syntax_parts(syntax)
    syntax_lines = _wrap_help_syntax(syntax, syntax_width)
    description_width = max(1, width - syntax_width - 2)
    description_lines = wrap_to_width(description, description_width)
    row_count = max(len(syntax_lines), len(description_lines), 1)
    rows: list[str] = []
    for index in range(row_count):
        syntax_line = syntax_lines[index] if index < len(syntax_lines) else ""
        description_line = description_lines[index] if index < len(description_lines) else ""
        left = (
            _styled_help_syntax(
                syntax_line, command,
                first=highlight_command and index == 0,
                accent_color=accent_color,
            )
            if syntax_line else ""
        )
        padding = " " * (syntax_width - visible_width(syntax_line))
        right = colored(description_line, fg_color=VALUE_COLOR) if description_line else ""
        rows.append(f"{left}{padding}  {right}".rstrip())
    return rows


@dataclass(frozen=True)
class _HelpEntryState:
    syntax: str
    description: str
    highlight_command: bool = True


def _take_help_page(
    states: Sequence[_HelpEntryState], *, width: int, syntax_width: int,
    capacity: int, accent_color: int,
) -> tuple[list[str], list[_HelpEntryState]]:
    """Render one page and retain reflowable source text for the next one."""
    page: list[str] = []
    remaining = list(states)
    while remaining:
        state = remaining[0]
        syntax_lines = _wrap_help_syntax(state.syntax, syntax_width)
        description_width = max(1, width - syntax_width - 2)
        description_lines = wrap_to_width(state.description, description_width)
        block = _render_help_entry(
            state.syntax,
            state.description,
            width=width,
            syntax_width=syntax_width,
            accent_color=accent_color,
            highlight_command=state.highlight_command,
        )
        room = capacity - len(page)
        if page and len(block) > room:
            break
        if len(block) <= room:
            page.extend(block)
            remaining.pop(0)
            continue

        # Even a one-row viewport must make progress. Keep the undisplayed
        # source fragments so a resize before the next page can reflow them.
        page.extend(block[:room])
        remaining_syntax = " ".join(syntax_lines[room:])
        remaining_description = " ".join(description_lines[room:])
        remaining[0] = _HelpEntryState(
            remaining_syntax,
            remaining_description,
            highlight_command=False,
        )
        if not remaining_syntax and not remaining_description:
            remaining.pop(0)
        break
    return page, remaining


def _help_page_count(
    states: Sequence[_HelpEntryState], *, width: int, syntax_width: int,
    capacity: int, accent_color: int,
) -> int:
    count = 0
    remaining = list(states)
    while remaining:
        _page, next_remaining = _take_help_page(
            remaining,
            width=width,
            syntax_width=syntax_width,
            capacity=capacity,
            accent_color=accent_color,
        )
        count += 1
        remaining = next_remaining
    return count


_HelpPageWriter = Callable[[Sequence[str], int, int, bool], Awaitable[bool]]


async def _show_help_pages(
    session: Session,
    entries: Sequence[tuple[str, str]],
    *,
    pinned_ui_enabled: bool | Callable[[int], bool],
    accent_color: int = ACCENT_COLOR,
    header_color: int = HEADER_COLOR,
    page_writer: _HelpPageWriter | None = None,
    message: str | None = None,
    footer: str | None = None,
) -> None:
    async def write_direct(
        lines: Sequence[str], _width: int, _height: int, _pinned: bool,
    ) -> bool:
        for line in lines:
            await session.write_line(line)
        return True

    write_page = page_writer or write_direct
    # Issue #1044: one command column for the whole help. Sized from what
    # was left to show, each page lined its descriptions up at a different
    # column once the widest command had scrolled past. Still sized per
    # page for the terminal's current width, so a resize reflows.
    all_entries = list(entries)
    remaining = [_HelpEntryState(syntax, description) for syntax, description in all_entries]
    page_number = 1
    previous_prompt: list[str] = []
    while remaining or message is not None:
        width = max(1, getattr(session, "terminal_width", 80))
        height = max(1, getattr(session, "terminal_height", 24))
        pinned = pinned_ui_enabled(height) if callable(pinned_ui_enabled) else pinned_ui_enabled

        if message is not None:
            if await write_page((message,), width, height, pinned):
                return
            continue

        syntax_width = _help_column_width(all_entries, width)
        # Three heading rows and an optional continuation prompt are written
        # into the scroll region. Keep one further row unused because the
        # final write_line CRLF advances the cursor and can scroll the title.
        scroll_height = max(1, height - (_PINNED_ROWS if pinned else 0))
        content_height = max(1, scroll_height - 5)
        page, next_remaining = _take_help_page(
            remaining,
            width=width,
            syntax_width=syntax_width,
            capacity=content_height,
            accent_color=accent_color,
        )
        projected_count = page_number - 1 + _help_page_count(
            remaining,
            width=width,
            syntax_width=syntax_width,
            capacity=content_height,
            accent_color=accent_color,
        )
        suffix = f" (page {page_number} of {projected_count})" if projected_count > 1 else ""
        lines = [
            colored(f"Chat commands{suffix}", fg_color=header_color, bold=True),
            colored("COMMAND".ljust(syntax_width), fg_color=header_color, bold=True)
            + "  "
            + colored("DESCRIPTION", fg_color=header_color, bold=True),
            colored("-" * width, fg_color=RULE_COLOR),
            *page,
        ]
        if next_remaining:
            lines.append(
                colored(f"More [{page_number}/{projected_count}] -- ", fg_color=MUTED_COLOR) + continue_prompt()
            )
        elif footer:
            # The last page's spare row, the one "More" takes on the others.
            lines.append(colored(footer, fg_color=MUTED_COLOR))
        if not await write_page(lines, width, height, pinned):
            continue
        # Kept for scrolling back and redrawing, the help reads as one list
        # under one heading: a later page's heading and the prompt before
        # it go, and the first heading loses its page count.
        if page_number == 1 and suffix:
            _replace_kept_line(session, lines[0], colored("Chat commands", fg_color=header_color, bold=True))
        elif page_number > 1:
            _drop_kept_lines(session, [*lines[:3], *previous_prompt])
        previous_prompt = lines[-1:] if next_remaining else []
        remaining = next_remaining
        if remaining:
            await session.read_any_key(echo=False)
            page_number += 1


async def _handle_help(ctx: ChatCommandContext, args: str) -> ChatAction:
    """
    `/help` (no args, design doc): lists every command visible
    to the caller — reuses the exact same `_COMMAND_VISIBILITY`
    predicate Tab completion already applies, so
    the list matches what `/` + Tab would offer, with syntax and a
    one-line description attached to each command — the actual
    value-add over Tab completion this was built to provide (the
    old version just printed the same bare name list Tab completion
    already surfaces).

    `/help <command>` shows one command's full detail regardless of the
    caller's own visibility for it — consistent with the established
    framing that visibility gating is a suggestion filter,
    not an authorization check: asking about a command by name is a
    deliberate, explicit request, not a passive listing a non-moderator
    shouldn't be nudged toward.
    """
    target = args.strip().lstrip("/").lower()

    def _theme(db: Database) -> tuple[int, int]:
        return effective_accent_color_256(db), effective_header_color_256(db)

    if target:
        accent_color, header_color = await ctx.lane.run(_theme)
        info = _COMMAND_INFO.get(target)
        if info is None:
            return _ShowHelp(
                (), accent_color, header_color,
                message=colored(f"Unknown command: /{sanitize_text(target)}", fg_color=MUTED_COLOR),
            )
        return _ShowHelp((info,), accent_color, header_color)

    def _visible_help(db: Database) -> tuple[tuple[tuple[str, str], ...], int, int]:
        visible_names = sorted(
            name
            for name in _COMMANDS
            if name in _COMMAND_INFO
            and (_COMMAND_VISIBILITY.get(name) is None or _COMMAND_VISIBILITY[name](db, ctx.channel, ctx.user))
        )
        return (
            tuple(_COMMAND_INFO[name] for name in visible_names),
            effective_accent_color_256(db),
            effective_header_color_256(db),
        )

    entries, accent_color, header_color = await ctx.lane.run(_visible_help)
    return _ShowHelp(entries, accent_color, header_color, footer=SNOOP_DISCLOSURE)


async def _dispatch_command(ctx: ChatCommandContext, line: str) -> ChatAction | None:
    """
    `line` is known to start with `/` (checked by the caller). Any
    such line is now always treated as a command attempt — looked up
    in `_COMMANDS`, and if not found, "Unknown command" is shown and
    nothing is broadcast. Previously, an unrecognized `/x`
    line fell all the way through to being sent as an ordinary chat
    message, since the old ad hoc `if` chain only checked for the
    specific commands it knew about — a typo'd command silently became
    public chat text. Standard behavior for slash-command chat systems
    (IRC/Discord/Slack all reserve leading `/` the same way).
    """
    command_word, _, rest = line[1:].partition(" ")
    handler = _COMMANDS.get(command_word.lower())
    if handler is None:
        await ctx.session.write_line(
            colored(f"Unknown command: /{command_word}", fg_color=MUTED_COLOR)
        )
        return None
    return await handler(ctx, rest)


# -- mute/ban/kick (design doc §13) -----------------------

_VERB_BY_KIND = {
    "mute": "muted",
    "unmute": "unmuted",
    "ban": "banned",
    "unban": "unbanned",
    "kick": "kicked",
}


@dataclass(frozen=True)
class _KickNotice:
    """
    Delivered through `ChatHub.send_to` to force a specific live
    session out of `_chat_loop` (see that function's `receive_loop`) —
    a distinct object, not a plain string, so it can never be confused
    with real chat text passing through the same queue.
    """

    reason: str  # "kicked" or "banned" -- which notice the target sees


@dataclass(frozen=True)
class _TimestampedNotice:
    """
    Delivered through `ChatHub.broadcast`/`send_to` for any event whose
    display should honor each *recipient's* own timestamp preference
    (design doc): `text` is the already-rendered line, `created_at`
    the raw moment it happened. `receive_loop` is the one place that
    turns this into a final string, via `format_with_preference`,
    using the receiving session's own user -- the same reason a plain
    rendered string can't be broadcast directly here the way it is for
    events outside this scope (e.g. `/topic`/`/nick` notices): a shared
    string can't reflect a
    per-recipient decision.

    `ring` is the explicit bell flag (issue #1302): the sender a private
    message is from, for the receiving session's bell limiter, or `None`
    for a notice that never rings. `daybreak` broadcasts this same class
    to everyone, so the class alone must never decide a bell.
    """

    text: str
    created_at: str
    ring: str | None = None


def _humanize_duration(duration: datetime.timedelta) -> str:
    total_seconds = int(duration.total_seconds())
    for unit_seconds, suffix in ((604800, "w"), (86400, "d"), (3600, "h"), (60, "m")):
        if total_seconds >= unit_seconds and total_seconds % unit_seconds == 0:
            return f"{total_seconds // unit_seconds}{suffix}"
    return f"{total_seconds}s"


def _split_duration_and_reason(rest: str) -> tuple[datetime.timedelta | None, str | None]:
    """
    For `/mute`/`/ban`: the first token of `rest` is tried as a
    duration; if it parses, it's consumed and the remainder is the
    reason. If it fails to parse, the duration defaults to indefinite
    and the *entire* `rest` is the reason instead.

    A deliberate, flagged-as-reconsiderable heuristic (design doc)
    — matches the common `!mute @user 10m
    spamming`-style convention several existing chat moderation tools
    use, not something settled permanently.
    """
    if not rest:
        return None, None
    tokens = rest.split(maxsplit=1)
    try:
        duration = parse_duration(tokens[0])
    except DurationError:
        return None, rest
    reason = tokens[1] if len(tokens) > 1 else None
    return duration, reason


def _moderation_detail(actor_label: str, duration: datetime.timedelta | None, reason: str | None) -> str:
    bits = [f"by {actor_label}"]
    if duration is not None:
        bits.append(f"for {_humanize_duration(duration)}")
    if reason:
        bits.append(f"reason: {reason}")
    return ", ".join(bits)


async def _announce_moderation(
    lane: DatabaseLane, hub: ChatHub, channel: Channel, *, kind: str, target_label: str, detail: str
) -> None:
    """Records a scrollback event and broadcasts a system notice —
    matches the existing join/leave precedent in `_chat_loop` exactly
    (design doc §13: "all actions logged and echoed in-channel for
    transparency"). Not excluding anyone from the broadcast, unlike
    join/leave: there's no separate direct message a moderation
    action's *target* gets the way a joining/leaving user gets "Joined
    #channel" — they see the same notice as everyone else."""
    await lane.run(record_message, channel, kind=kind, author_label=target_label, body=detail)
    notice = colored(
        f"*** {sanitize_text(target_label)} was {_VERB_BY_KIND[kind]} ({sanitize_text(detail)}).",
        fg_color=MUTED_COLOR,
    )
    await hub.broadcast(channel.name, notice)


async def _show_usage(session: Session, command: str) -> None:
    """Writes the standard `"Usage: /command <args>"` message for
    `command`, generated from `_COMMAND_INFO` (design doc) —
    the single source of truth for command syntax, also used by
    `_handle_help`, instead of each handler carrying its own
    independently-maintained copy of the same text."""
    syntax, _ = _COMMAND_INFO[command]
    command_text, parameters = _help_syntax_parts(syntax)
    await session.write_line(
        colored(f"Usage: {command_text}", fg_color=MUTED_COLOR)
        + _styled_command_parameters(parameters)
    )


async def _resolve_target(
    session: Session, lane: DatabaseLane, username: str, *, former_names: bool = False,
) -> User | None:
    """Look up a mute/ban/kick command's target username, writing a
    friendly message and returning `None` if there's no such account —
    `AuthError`'s own message is deliberately generic for login-failure
    enumeration-avoidance (see its docstring), not meant for this
    different, non-login context. `lane`, not `db` -- split
    from a single function body mixing a synchronous lookup with async
    session I/O into a `lane.run` call (the lookup) wrapped by ordinary
    `await`s (the write) in this same coroutine, since a lane job can't
    itself await anything.

    `former_names` (issue #1306): a name renamed away from also reaches the
    renamed account, as it does for `/msg`. Moderation commands act on the
    name an account has now."""
    try:
        return await lane.run(get_recipient_by_name if former_names else get_user_by_username, username)
    except AuthError:
        await session.write_line(colored(f"No such user: {sanitize_text(username)!r}", fg_color=MUTED_COLOR))
        return None


async def _kick_live_sessions(hub: ChatHub, channel: Channel, target: User, *, reason: str) -> None:
    """Force out every currently-connected session belonging to
    `target` in `channel` — used by `/kick`, `/ban` (a ban that doesn't
    remove an already-present target would be meaningless), and
    `/revokeaccess` on a `members_only` channel (GitHub issue #28). A
    target with no live session in this channel is not an error;
    there's simply nothing to do.

    `priority=True` (GitHub issue #31, reopened): `_KickNotice` is a
    mandatory state transition, not ordinary chat traffic — a target
    with a full, stalled queue must still receive it, evicting whatever
    ordinary message would otherwise have occupied that freed slot,
    rather than the removal itself silently being the thing that gets
    dropped on overflow.
    """
    for participant_id in hub.participants_for_username(channel.name, target.username):
        await hub.send_to(channel.name, participant_id, _KickNotice(reason=reason), priority=True)


async def put_out_former_member(lane: DatabaseLane, hub: ChatHub, channel: Channel, target: User) -> None:
    """Force out `target`'s sessions in `channel` once they are off its
    member list and may no longer be there (`/revokeaccess`, and the
    channel's member list in the SysOp console)."""
    if not await lane.run(may_enter_without_invitation, channel, target):
        await _kick_live_sessions(hub, channel, target, reason="removed")


async def _door_named(ctx: ChatCommandContext, name: str):
    """`(door, label)` when a moderation command names a door, else `None`.

    Only a name in the reserved `.door` grammar is looked up, so a
    command naming a person costs nothing extra.
    """
    if not name.lower().endswith(DOOR_LABEL_SUFFIX):
        return None
    from netbbs.doors.outbound import door_for_label

    return await ctx.lane.run(door_for_label, name)


async def _moderate_door(ctx: ChatCommandContext, named, *, kind: str,
                         duration: datetime.timedelta | None = None, reason: str | None = None) -> None:
    """`/mute` or `/unmute` of a door (issue #520): stops or restarts its
    lines in this channel, and only this one. A door is not an account, so
    it is suspended on its own allowlist entry here rather than given a
    `channel_restrictions` row; the channel sees the same notice either way."""
    from netbbs.doors.outbound import lift_channel_suspension, suspend_channel

    door, label = named
    try:
        if kind == "mute":
            changed = await ctx.lane.run(suspend_channel, door, ctx.channel, duration=duration,
                                         reason=reason, suspended_by=ctx.user)
        else:
            changed = await ctx.lane.run(lift_channel_suspension, door, ctx.channel, lifted_by=ctx.user)
    except ChatModerationError:
        await ctx.session.write_line(
            colored(f"You do not have permission to {kind} in this channel.", fg_color=MUTED_COLOR)
        )
        return
    if not changed:
        await ctx.session.write_line(
            colored(f"{sanitize_text(label)} does not speak in this channel.", fg_color=MUTED_COLOR)
        )
        return
    detail = _moderation_detail(ctx.user.username, duration, reason)
    await _announce_moderation(ctx.lane, ctx.hub, ctx.channel, kind=kind, target_label=label, detail=detail)


async def _link_restriction(
    ctx: ChatCommandContext, *, home_node_fingerprint: str, local_user_id: str, kind: str, impose: bool,
    duration: datetime.timedelta | None = None, reason: str | None = None,
) -> bool:
    """Issue #1359 (design doc §16, issue #1357, Decision 3): sign a mute or
    ban in a linked channel for everyone carrying it, when this node is the
    channel's origin or the caller is its delegated Link moderator, and hand
    it to the running node. Whether it went out."""
    if ctx.link_context is None:
        return False
    from netbbs.link.channel_moderation import RestrictionRefused, sign_channel_restriction
    from netbbs.link.events import EventError

    until = (
        (datetime.datetime.now(datetime.timezone.utc) + duration).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        if duration is not None else None
    )
    try:
        raw = await ctx.lane.run(
            sign_channel_restriction, ctx.channel, node_identity=ctx.link_context.node_identity, actor=ctx.user,
            home_node_fingerprint=home_node_fingerprint, local_user_id=local_user_id, kind=kind, impose=impose,
            until=until, reason=reason,
        )
    except RestrictionRefused as refused:
        await ctx.session.write_line(colored(
            f"The channel's origin has its own {kind} in force on them; yours did not change it."
            if refused.outcome == "stale" else
            "This channel holds as many mutes and bans as it can; lift some first.",
            fg_color=MUTED_COLOR,
        ))
        return False
    except EventError as exc:
        await ctx.session.write_line(colored(f"(not sent to other BBSes: {sanitize_text(str(exc))})",
                                             fg_color=MUTED_COLOR))
        return False
    if raw is None:
        return False
    from netbbs.link.events import event_content_id

    node = ctx.link_context.link_node
    node.known_event_ids.add(event_content_id(raw["envelope"]))
    node.events[event_content_id(raw["envelope"])] = raw
    return True


async def _moderate_remote_participant(
    ctx: ChatCommandContext, name: str, *, kind: str, impose: bool,
    duration: datetime.timedelta | None = None, reason: str | None = None,
) -> bool:
    """`/mute`, `/unmute`, `/ban`, `/unban` of `name@TheirBBS`, a participant
    from another node in a linked channel (issue #1359). Everywhere the
    channel is carried when this node is its origin or the caller its
    delegated Link moderator; otherwise on this node only (Decision 6).
    Returns whether `name` was such an address."""
    user, at, node = name.partition("@")
    if not at or user.lower().endswith(".bot"):
        return False
    from netbbs.link.channels import is_channel_linked

    if ctx.link_context is None or not await ctx.lane.run(is_channel_linked, ctx.channel):
        await ctx.session.write_line(colored(
            "Participants from other BBSes are only in linked channels.", fg_color=MUTED_COLOR,
        ))
        return True
    if not await ctx.lane.run(
        has_permission, ctx.user, object_type="channel", object_id=ctx.channel.id,
        permission=ChannelPermission.MODERATE,
    ):
        verb = kind if impose else "un" + kind
        await ctx.session.write_line(
            colored(f"You do not have permission to {verb} in this channel.", fg_color=MUTED_COLOR)
        )
        return True
    from netbbs.net.link_direct import resolve_node_fingerprint

    fingerprint = resolve_node_fingerprint(ctx.link_context, node)
    if isinstance(fingerprint, list):
        await ctx.session.write_line(colored(
            "Unknown or ambiguous BBS; use its DNS name or fingerprint.", fg_color=MUTED_COLOR,
        ))
        return True
    from netbbs.link.channel_moderation import restriction_reach, set_local_restriction
    from netbbs.link.events import MAX_LINK_MODERATOR_FIELD_LENGTH

    if not user or len(user) > MAX_LINK_MODERATOR_FIELD_LENGTH:
        await ctx.session.write_line(colored(f"No such user: {sanitize_text(name)!r}", fg_color=MUTED_COLOR))
        return True
    reaches = await ctx.lane.run(
        restriction_reach, ctx.channel, node_identity=ctx.link_context.node_identity, actor=ctx.user,
    ) is not None
    everywhere = await _link_restriction(
        ctx, home_node_fingerprint=fingerprint, local_user_id=user, kind=kind, impose=impose,
        duration=duration, reason=reason,
    )
    if reaches and not everywhere:
        return True  # Outranked or refused; already said why.
    if everywhere and not impose:
        # Review of #1363: a lift for everyone also lifts this node's own.
        await ctx.lane.run(
            set_local_restriction, channel_id=ctx.channel.channel_id, home_node_fingerprint=fingerprint,
            local_user_id=user, kind=kind, impose=False,
        )
    if not everywhere:
        until = (
            (datetime.datetime.now(datetime.timezone.utc) + duration).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            if duration is not None else None
        )
        await ctx.lane.run(
            set_local_restriction, channel_id=ctx.channel.channel_id, home_node_fingerprint=fingerprint,
            local_user_id=user, kind=kind, impose=impose, until=until, reason=reason,
        )
    done = {("mute", True): "muted", ("mute", False): "unmuted", ("ban", True): "banned",
            ("ban", False): "unbanned"}[(kind, impose)]
    where = "everywhere this channel is carried" if everywhere else "on this node only"
    from netbbs.moderation.log import record_action

    await ctx.lane.run(
        record_action, actor=ctx.user, action=kind if impose else "un" + kind, object_type="channel",
        object_id=ctx.channel.id, detail=f"{user}@{fingerprint}: {where}" + (f": {reason}" if reason else ""),
    )
    await ctx.session.write_line(colored(f"{sanitize_text(name)} is {done} {where}.", fg_color=MUTED_COLOR))
    return True


async def _handle_mute(ctx: ChatCommandContext, args: str) -> None:
    parts = args.split(maxsplit=1)
    if not parts:
        await _show_usage(ctx.session, "mute")
        return
    target_name, rest = parts[0], (parts[1] if len(parts) > 1 else "")
    duration, reason = _split_duration_and_reason(rest)

    if await _moderate_bot(ctx, target_name, mute=True, duration=duration, reason=reason):
        return

    if (door := await _door_named(ctx, target_name)) is not None:
        await _moderate_door(ctx, door, kind="mute", duration=duration, reason=reason)
        return

    if await _moderate_remote_participant(ctx, target_name, kind="mute", impose=True, duration=duration, reason=reason):
        return

    target = await _resolve_target(ctx.session, ctx.lane, target_name)
    if target is None:
        return

    try:
        await ctx.lane.run(mute_user, ctx.channel, target, duration=duration, reason=reason, muted_by=ctx.user)
    except ChatModerationRankError as exc:
        await ctx.session.write_line(colored(str(exc), fg_color=MUTED_COLOR))
        return
    except ChatModerationError:
        await ctx.session.write_line(
            colored("You do not have permission to mute in this channel.", fg_color=MUTED_COLOR)
        )
        return

    await _link_restriction(
        ctx, home_node_fingerprint=ctx.link_context.node_identity.fingerprint if ctx.link_context else "",
        local_user_id=target.username, kind="mute", impose=True, duration=duration, reason=reason,
    )
    detail = _moderation_detail(ctx.user.username, duration, reason)
    await _announce_moderation(ctx.lane, ctx.hub, ctx.channel, kind="mute", target_label=target.username, detail=detail)


async def _handle_unmute(ctx: ChatCommandContext, args: str) -> None:
    target_name = args.split(maxsplit=1)[0] if args.split() else ""
    if not target_name:
        await _show_usage(ctx.session, "unmute")
        return

    if await _moderate_bot(ctx, target_name, mute=False):
        return

    if (door := await _door_named(ctx, target_name)) is not None:
        await _moderate_door(ctx, door, kind="unmute")
        return

    if await _moderate_remote_participant(ctx, target_name, kind="mute", impose=False):
        return

    target = await _resolve_target(ctx.session, ctx.lane, target_name)
    if target is None:
        return

    try:
        await ctx.lane.run(unmute_user, ctx.channel, target, unmuted_by=ctx.user)
    except ChatModerationError:
        await ctx.session.write_line(
            colored("You do not have permission to unmute in this channel.", fg_color=MUTED_COLOR)
        )
        return

    await _link_restriction(
        ctx, home_node_fingerprint=ctx.link_context.node_identity.fingerprint if ctx.link_context else "",
        local_user_id=target.username, kind="mute", impose=False,
    )
    detail = _moderation_detail(ctx.user.username, None, None)
    await _announce_moderation(
        ctx.lane, ctx.hub, ctx.channel, kind="unmute", target_label=target.username, detail=detail
    )


async def _handle_ban(ctx: ChatCommandContext, args: str) -> None:
    parts = args.split(maxsplit=1)
    if not parts:
        await _show_usage(ctx.session, "ban")
        return
    target_name, rest = parts[0], (parts[1] if len(parts) > 1 else "")
    duration, reason = _split_duration_and_reason(rest)

    if await _moderate_remote_participant(ctx, target_name, kind="ban", impose=True, duration=duration, reason=reason):
        return

    target = await _resolve_target(ctx.session, ctx.lane, target_name)
    if target is None:
        return

    try:
        await ctx.lane.run(ban_user, ctx.channel, target, duration=duration, reason=reason, banned_by=ctx.user)
    except ChatModerationRankError as exc:
        await ctx.session.write_line(colored(str(exc), fg_color=MUTED_COLOR))
        return
    except ChatModerationError:
        await ctx.session.write_line(
            colored("You do not have permission to ban in this channel.", fg_color=MUTED_COLOR)
        )
        return

    await _link_restriction(
        ctx, home_node_fingerprint=ctx.link_context.node_identity.fingerprint if ctx.link_context else "",
        local_user_id=target.username, kind="ban", impose=True, duration=duration, reason=reason,
    )
    detail = _moderation_detail(ctx.user.username, duration, reason)
    await _announce_moderation(ctx.lane, ctx.hub, ctx.channel, kind="ban", target_label=target.username, detail=detail)
    await _kick_live_sessions(ctx.hub, ctx.channel, target, reason="banned")


async def _handle_unban(ctx: ChatCommandContext, args: str) -> None:
    target_name = args.split(maxsplit=1)[0] if args.split() else ""
    if not target_name:
        await _show_usage(ctx.session, "unban")
        return

    if await _moderate_remote_participant(ctx, target_name, kind="ban", impose=False):
        return

    target = await _resolve_target(ctx.session, ctx.lane, target_name)
    if target is None:
        return

    try:
        await ctx.lane.run(unban_user, ctx.channel, target, unbanned_by=ctx.user)
    except ChatModerationError:
        await ctx.session.write_line(
            colored("You do not have permission to unban in this channel.", fg_color=MUTED_COLOR)
        )
        return

    await _link_restriction(
        ctx, home_node_fingerprint=ctx.link_context.node_identity.fingerprint if ctx.link_context else "",
        local_user_id=target.username, kind="ban", impose=False,
    )
    detail = _moderation_detail(ctx.user.username, None, None)
    await _announce_moderation(
        ctx.lane, ctx.hub, ctx.channel, kind="unban", target_label=target.username, detail=detail
    )


async def _handle_kick(ctx: ChatCommandContext, args: str) -> None:
    parts = args.split(maxsplit=1)
    if not parts:
        await _show_usage(ctx.session, "kick")
        return
    target_name = parts[0]
    reason = parts[1] if len(parts) > 1 else None

    target = await _resolve_target(ctx.session, ctx.lane, target_name)
    if target is None:
        return

    # Dogfood follow-up: a kick persists no state at all (module
    # docstring, netbbs.chat.moderation) -- unlike mute/ban, there is
    # nothing to actually check against, so without this a `/kick` of
    # someone not currently in the channel still ran the permission
    # check, recorded an audit-log entry, and announced "X was kicked"
    # to everyone present, even though nothing was removed.
    #
    # Permission is checked here explicitly, *before* the presence
    # check just below, deliberately duplicating what `kick_user`
    # itself will also check internally: an unauthorized caller must
    # never learn whether someone is even in this channel (a channel
    # they may not otherwise be able to see the membership of) before
    # their own authorization has been confirmed. `kick_user`'s own
    # check stays too, as the real source of truth (defense in depth,
    # not just for this UI path).
    if not await ctx.lane.run(_requires_moderate, ctx.channel, ctx.user):
        await ctx.session.write_line(
            colored("You do not have permission to kick in this channel.", fg_color=MUTED_COLOR)
        )
        return

    # Checked against *this channel's* live participants specifically
    # (not `ctx.presence.is_online`, node-wide -- `/msg`'s own check
    # just above answers a different question), matching `_kick_live_
    # sessions`'s own lookup below exactly.
    if not ctx.hub.participants_for_username(ctx.channel.name, target.username):
        await ctx.session.write_line(
            colored(f"{sanitize_text(target.username)} is not currently in this channel.", fg_color=MUTED_COLOR)
        )
        return

    try:
        await ctx.lane.run(kick_user, ctx.channel, target, reason=reason, kicked_by=ctx.user)
    except ChatModerationRankError as exc:
        await ctx.session.write_line(colored(str(exc), fg_color=MUTED_COLOR))
        return
    except ChatModerationError:
        await ctx.session.write_line(
            colored("You do not have permission to kick in this channel.", fg_color=MUTED_COLOR)
        )
        return

    detail = _moderation_detail(ctx.user.username, None, reason)
    await _announce_moderation(ctx.lane, ctx.hub, ctx.channel, kind="kick", target_label=target.username, detail=detail)
    await _kick_live_sessions(ctx.hub, ctx.channel, target, reason="kicked")


async def _vcard_rows(ctx: ChatCommandContext, vcard: VCard) -> list[tuple[Cell, Cell]]:
    """Shared by `/finger` and `/whois` (design doc) — the
    identity/bio rows both commands show identically; `/whois` adds
    online/away/channel rows of its own. `lane`, not `db` -- the one DB
    read (`resolve_display_preferences`) happens via `lane.run`."""
    display_format, display_timezone = await ctx.lane.run(resolve_display_preferences)
    when = format_for_display(vcard.created_at, override_format=display_format, override_timezone=display_timezone)
    rows: list[tuple[Cell, Cell]] = [(("Member since", LABEL_COLOR), (when, VALUE_COLOR))]
    if vcard.bio is None:
        rows.append((("Bio", LABEL_COLOR), ("(no public bio)", MUTED_COLOR)))
        return rows
    # Dogfood follow-up: the bio keeps its own paragraph breaks, as the
    # Directory/Profile screens show it (`directory_flow._show_vcard`);
    # each paragraph wraps under the value column.
    paragraphs = [part for part in sanitize_text(vcard.bio, allow_newlines=True).split("\n") if part.strip()]
    for index, part in enumerate(paragraphs or ["(no public bio)"]):
        rows.append((("Bio" if index == 0 else "", LABEL_COLOR), (part, VALUE_COLOR)))
    return rows


async def _handle_finger(ctx: ChatCommandContext, args: str) -> None:
    """
    `/finger <user>` (design doc: the vCard/finger lookup is
    accessible from the directory, main menu, and chat -- this is the
    chat entry point). Shown only to the requester, not broadcast — a
    lookup, not a channel event.
    """
    target_name = args.split(maxsplit=1)[0] if args.split() else ""
    if not target_name:
        await _show_usage(ctx.session, "finger")
        return

    target = await _resolve_target(ctx.session, ctx.lane, target_name)
    if target is None:
        return

    vcard = await ctx.lane.run(get_vcard, target, requesting_user=ctx.user)
    rows = await _vcard_rows(ctx, vcard)
    await _write_block(ctx, await _reply_theme(ctx), sanitize_text(vcard.username), rows=rows)


async def _handle_me(ctx: ChatCommandContext, args: str) -> ChatAction | None:
    """
    `/me <action>` (design doc): a typed action
    event ("* alice waves"), stored and transported as a distinct
    event kind rather than encoded as specially formatted ordinary
    text. Rendered identically for the actor and everyone else —
    unlike a regular chat message, there's no "my own words" distinction
    worth making for a shared narrative-style action.
    """
    if not args:
        await _show_usage(ctx.session, "me")
        return

    # GitHub issue #64: asked again right before the send, as in
    # send_loop's plain-message branch.
    refusal = await ctx.lane.run(_live_send_refusal, ctx.channel, ctx.user)
    if refusal is not None:
        announce(ctx.session, refusal, tone="muted")
        return _ToPicker()

    # GitHub issue #30: /me is a slash command, so it used to reach the
    # dispatcher before send_loop's own is_muted() check (which only
    # guards the plain, non-slash message branch) -- a muted user could
    # still broadcast arbitrary visible text as an action event. Same
    # response text/expiry formatting as the ordinary-message check.
    until = await ctx.lane.run(_check_mute, ctx.channel, ctx.user)
    if until is not None:
        await ctx.session.write_line(
            colored(f"You are muted in this channel ({until}).", fg_color=MUTED_COLOR)
        )
        return

    recorded = await ctx.lane.run(
        record_message,
        ctx.channel,
        kind="action",
        author_label=ctx.user.username,
        author_fingerprint=ctx.user.fingerprint,
        body=args,
        author_user_id=ctx.user.id,
    )
    await ctx.session.write_line(await ctx.lane.run(_render_channel_message, ctx.channel, ctx.user, recorded))
    await ctx.hub.broadcast(ctx.channel.name, recorded, exclude={ctx.participant_id})
    if ctx.hub.bot_runtime is not None:
        await ctx.hub.bot_runtime.observe(ctx.channel, recorded, caller={"id": ctx.user.id, "name": ctx.user.username})
    if ctx.mrc_bridge is not None:
        await _relay_to_mrc(ctx.session, ctx.mrc_bridge, ctx.channel, recorded)


async def _handle_nick(ctx: ChatCommandContext, args: str) -> None:
    """
    `/nick <name>` sets a transparent display alias (design doc,
    points 7-10). A bare `/nick` clears it -- same reasoning as
    `/timestamps`'s own bare invocation: the status line already shows
    whatever alias is currently active, so a query-only bare invocation
    would just be redundant, and the only useful thing left for it to
    do is act. Deliberately no magic `"off"`/`"clear"`/etc. keyword --
    unlike `/timestamps` (whose `on`/`off` are the only two states that
    exist, so there's nothing real a literal alias named "on" could
    ever mean), a nick is free-form user-chosen text, and reserving any
    one spelling would be a real, if narrow, loss for zero gain now
    that bare `/nick` already covers clearing it. Nickname changes are
    their own typed scrollback event, recorded for the channel this
    command was run in — announced the same way join/leave/action
    events are.

    Refused to a session that signed in without a credential (issue
    #1073): the alias is the shared guest account's, shown to everyone and
    written to the channel's scrollback.
    """
    if signed_in_without_credential(ctx.session):
        await ctx.session.write_line(
            colored(shared_account_refusal("this account's chat alias"), fg_color=MUTED_COLOR)
        )
        return
    if not args:
        await ctx.lane.run(set_nick, ctx.user, "")
        await _announce_nick_change(ctx, new_nick=None)
        return

    try:
        await ctx.lane.run(set_nick, ctx.user, args)
    except NickError as exc:
        await ctx.session.write_line(colored(f"Could not set alias: {exc}", fg_color=MUTED_COLOR))
        return

    await _announce_nick_change(ctx, new_nick=args)


async def _announce_nick_change(ctx: ChatCommandContext, *, new_nick: str | None) -> None:
    username = sanitize_text(ctx.user.username)
    if new_nick is not None:
        body = f"is now known as {sanitize_text(new_nick)}{account_suffix(username)}"
    else:
        body = "is no longer using an alias"
    notice = colored(f"*** {username} {body}", fg_color=MUTED_COLOR)

    await ctx.session.write_line(notice)
    await ctx.lane.run(
        record_message, ctx.channel, kind="nick", author_label=ctx.user.username, body=body,
        author_user_id=ctx.user.id,
    )
    await ctx.hub.broadcast(ctx.channel.name, notice, exclude={ctx.participant_id})


async def _handle_clear(ctx: ChatCommandContext, args: str) -> None:
    """
    `/clear` (alias `/cls`, design doc dogfood request): scrubs this
    session's own visible chat area. Purely local/cosmetic -- no
    channel or server state changes, nothing broadcast to anyone else.

    Same `clear_screen() + set_scroll_region(...)` pair
    `_PinnedUIState.sync()` already uses for an in-range resize
    (`netbbs.rendering`): re-issuing `set_scroll_region` alone re-homes
    the cursor but leaves old content sitting in the scroll region, so
    a real `clear_screen()` has to run first. Doesn't repaint the
    status/input rows itself -- `send_loop`'s own post-dispatch
    `_repaint_status_line` call and its `finally` block's
    `_repaint_input_row` call (both run right after every command,
    `pinned_ui_enabled` or not) already redraw them fresh against the
    now-blank region, the same as they do for every other command.
    """
    height = ctx.session.terminal_height
    if ctx.pinned_ui_enabled:
        await ctx.session.write(clear_screen() + set_scroll_region(1, height - _PINNED_ROWS))
    else:
        await ctx.session.write(clear_screen())


async def _handle_away(ctx: ChatCommandContext, args: str) -> None:
    """
    `/away [message]` (design doc): sets a node-wide
    away status shared across every one of the account's active
    sessions; `/away` with no argument clears it. Not written to
    channel scrollback or broadcast — away status is "visible through
    local presence views and private-message feedback" per the design
    doc, neither of which exist yet, so for now this is a private
    confirmation to the user themselves only.
    """
    if not args:
        if ctx.presence.is_away(ctx.user.username):
            ctx.presence.clear_away(ctx.user.username)
            await ctx.session.write_line(colored("You are no longer marked away.", fg_color=MUTED_COLOR))
            if ctx.mrc_bridge is not None:
                await ctx.mrc_bridge.local_away(ctx.user.username, None)
        else:
            await ctx.session.write_line(colored("You are not currently marked away.", fg_color=MUTED_COLOR))
        return

    ctx.presence.set_away(ctx.user.username, args)
    await ctx.session.write_line(
        colored(f"You are now marked away: {sanitize_text(args)}", fg_color=MUTED_COLOR)
    )
    if ctx.mrc_bridge is not None:
        # Issue #304: the away state a caller already has here is the
        # one the network sees (AFK), for every room they are announced in.
        if await ctx.mrc_bridge.local_away(ctx.user.username, args):
            await ctx.session.write_line(
                colored("(MRC sees a shortened version of that message; its limit is 55 characters)", fg_color=MUTED_COLOR)
            )


async def _handle_timestamps(ctx: ChatCommandContext, args: str) -> None:
    """
    `/timestamps [on|off]`: sets the persistent per-user preference
    controlling whether chat lines show a display timestamp, defaulting
    to off. A bare `/timestamps` toggles the current state rather than
    just reporting it -- querying the state is not useful on its own
    since the user's screen already shows whether timestamps are
    present, so a bare invocation's intent is unambiguous the same way
    `/away` treats one.
    """
    choice = args.strip().lower()
    if not choice:
        new_state = not await ctx.lane.run(timestamps_enabled, ctx.user)
    elif choice == "on":
        new_state = True
    elif choice == "off":
        new_state = False
    else:
        await _show_usage(ctx.session, "timestamps")
        return

    await ctx.lane.run(set_timestamps_enabled, ctx.user, new_state)
    state = "on" if new_state else "off"
    await ctx.session.write_line(colored(f"Chat timestamps are now {state}.", fg_color=MUTED_COLOR))


async def _handle_bell(ctx: ChatCommandContext, args: str) -> None:
    """`/bell [off|private|mentions]` (issue #1302): the caller's chat bell
    level, the same setting as Profile > Communication. Unlike `/timestamps`
    a bare `/bell` only shows the level: there are three, and nothing on
    screen says which one is set."""
    choice = args.strip().lower()
    if not choice:
        level = await ctx.lane.run(bell_level, ctx.user)
        await ctx.session.write_line(colored(
            f"Chat bell: {level} ({BELL_LEVEL_LABELS[level]}). /bell off, /bell private or "
            "/bell mentions changes it.",
            fg_color=MUTED_COLOR,
        ))
        return
    if choice not in BELL_LEVELS:
        await _show_usage(ctx.session, "bell")
        return
    await ctx.lane.run(set_bell_level, ctx.user, choice)
    await ctx.session.write_line(
        colored(f"Chat bell is now {choice} ({BELL_LEVEL_LABELS[choice]}).", fg_color=MUTED_COLOR)
    )


# -- discovery (design doc) ------------------


def _lookup_user_quietly(db: Database, username: str) -> User | None:
    """Like `get_user_by_username`, but returns `None` on a miss
    instead of raising/writing a message — for internal roster
    iteration (`/names`/`/who`), where `username` came from a live
    `participant_id`, not user-typed input, so a miss would be a bug
    to shrug off silently, not something to report back to the user."""
    try:
        return get_user_by_username(db, username)
    except AuthError:
        return None


def _roster_usernames(hub: ChatHub, channel: Channel) -> list[str]:
    """Every canonical username currently present in `channel`,
    deduplicated (a user connected via two sessions appears once) and
    sorted case-insensitively."""
    usernames = {pid.username for pid in hub.participant_ids(channel.name)}
    return sorted(usernames, key=str.lower)


async def _remote_roster_entries(ctx: ChatCommandContext) -> list[tuple[str, str]]:
    """Issue #195: `ctx.channel`'s merged live roster on other nodes --
    on a subscriber, the origin's callers and (issue #1281) the other
    subscribers' it relays; on the origin, every subscriber's own.
    `(sanitized display_label, node label)` pairs, sorted
    case-insensitively the same way `_roster_usernames` sorts local
    participants. Empty when not Linked, not currently live, or Link is
    disabled on this node (`ctx.realtime_bridge is None`).

    These entries have no local `User` row -- a remote peer's own
    self-reported label, same trust level as any other Link-sourced
    display text, sanitized the same way `_message_author_label`
    already sanitizes an unresolvable remote author label. No away
    status either: `PresenceRegistry` only knows this node's own local
    accounts."""
    if ctx.realtime_bridge is None:
        return []
    snapshot = tuple(ctx.realtime_bridge.remote_channel_roster(ctx.channel.channel_id))

    def _visible(db: Database) -> list[tuple[str, str]]:
        from netbbs.link.node_profiles import identity_for_fingerprint, link_address_label
        result = []
        for fingerprint, username, label in snapshot:
            origin = bot_label_origin(db, username, remote=True)
            if not bot_origin_allowed(db, ctx.channel, origin):
                continue
            if origin and not remote_bot_visible(db, ctx.channel, username, fingerprint):
                continue
            shown = f"[BOT] {sanitize_text(username)}" if origin else sanitize_text(label)
            # A relayed node this one never met still has a technical
            # identity to show (its fingerprint), so two stay distinguishable.
            result.append((shown, identity_for_fingerprint(db, fingerprint).label))
        bot_link = getattr(ctx.realtime_bridge, "bot_link", None)
        if bot_link is not None:
            for label, home in bot_link.visible_roster(db, ctx.channel):
                node = identity_for_fingerprint(db, home).label
                entry = (f"[BOT] {sanitize_text(link_address_label(label, node))}", node)
                if entry not in result:
                    result.append(entry)
        return sorted(result, key=lambda pair: pair[0].lower())

    return await ctx.lane.run(_visible)


async def _address_bot(runtime, channel, user, message, participant_id, link_context):
    """Resolve qualified bot targets only at the accepted local human send seam."""
    import re
    if message.kind != "message" or message.external_source or message.author_kind != "user":
        return None
    match = re.fullmatch(r"([A-Za-z][A-Za-z0-9_-]{0,23}\.bot)@([^:]+):\s*(.*)",
                         message.body.strip(), re.IGNORECASE)
    if match is None:
        return await runtime.addressed(channel, user, message, participant_id)
    if runtime.link is None or link_context is None:
        return "Remote bot addressing needs a running NetBBS Link connection."
    from netbbs.net.link_direct import resolve_node_fingerprint
    label, node, text = match.groups()
    fingerprint = resolve_node_fingerprint(link_context, node)
    if isinstance(fingerprint, list):
        return ("That node name is ambiguous; use its DNS name or fingerprint." if fingerprint else
                "No known node matches that name.")
    return runtime.link.request(channel, user, participant_id, fingerprint, label, text)


def _mrc_roster_entries(ctx: ChatCommandContext) -> list[str]:
    """Issue #275: MRC users the hub last reported in `ctx.channel`'s
    room, when this channel is bridged -- the third roster source after
    local participants and a linked origin's live presence. Self-
    reported remote names, sanitized; no local `User` row, no away
    state, same as `_remote_roster_entries`."""
    if ctx.mrc_bridge is None or not ctx.mrc_bridge.is_bridged(ctx.channel):
        return []
    return [sanitize_text(display_roster_entry(name)) for name in ctx.mrc_bridge.remote_roster(ctx.channel)]


async def _announce_mrc_bridge(session: Session, mrc_bridge: MrcBridge, channel: Channel, user: User) -> None:
    mapping = mrc_bridge.mapping_for(channel)
    status = mrc_bridge.status()
    if mapping is None:
        return
    text = (
        f"This channel is bridged to MRC room #{sanitize_text(mapping.room)} on "
        f"{sanitize_text(status.host)} -- your handle {mrc_bridge.nick_for(user.username)!r} is visible "
        "to everyone on that network."
    )
    if not status.connected:
        text += " The MRC link is currently offline; your messages stay local until it reconnects."
    await session.write_line(colored(text, fg_color=MUTED_COLOR))


async def _relay_to_mrc(session: Session, mrc_bridge: MrcBridge, channel: Channel, recorded: ChannelMessage) -> None:
    """Hand a just-recorded local message/action to the bridge and tell
    the sender, quietly, when it did *not* reach MRC -- an offline hub
    or their own rate bucket -- or was cut short. Never a hard failure:
    the message is already recorded and delivered locally."""
    if not mrc_bridge.is_bridged(channel):
        return
    relayed, truncated = await mrc_bridge.local_message(channel, recorded)
    if not relayed:
        held = mrc_bridge.identity_room_elsewhere(channel, recorded.author_label)
        if not mrc_bridge.status().connected:
            reason = "the MRC link is offline"
        elif held is not None:
            reason = f"your MRC identity is in #{sanitize_text(held)} from another session"
        else:
            reason = "you're sending faster than MRC allows"
        await session.write_line(colored(f"(not relayed to MRC: {reason})", fg_color=MUTED_COLOR))
    elif truncated:
        await session.write_line(
            colored("(that line was too long for MRC -- only its first part reached the room)", fg_color=MUTED_COLOR)
        )


def _mrc_styled_author(author: str, foreground: int) -> str:
    """`nick@site` in parts, as a linked speaker is (issue #899): the nick
    in `foreground`, the `@` muted, the site in `MRC_SITE_COLOR`."""
    nick, separator, site = author.rpartition("@")
    if not separator:
        return colored(author, fg_color=foreground)
    return (
        colored(nick, fg_color=foreground) + colored("@", fg_color=MUTED_COLOR)
        + colored(site, fg_color=MRC_SITE_COLOR)
    )


def _mrc_name_for_viewer(
    db: Database, viewer: User, author: str, handle: str | None, body: str | None,
) -> tuple[str, str, str | None]:
    """`(nick@site, tag, body)` for an MRC line as `viewer` chose to see a
    decorated sender handle (issue #1156). `combined` puts the handle's
    styled name in place of the plain one, keeps the site from the packet
    and returns the rest of the handle as a tag; `both` puts the handle
    back in front of the text; `label`, a plain handle and a line stored
    before handles were kept change nothing. The tag is sanitized here;
    the name part holds only the sender's name and ASCII marks."""
    if not handle:
        return author, "", body
    style = mrc_name_style(db, viewer)
    if style == "both":
        return author, "", f"{handle} {body or ''}"
    if style == "combined":
        nick, separator, site = author.rpartition("@")
        parts = handle_parts(handle, nick) if separator else None
        if parts is not None:
            name, tag = parts
            return f"{sanitize_text(name)}@{site}", sanitize_text(tag), body
    return author, "", body


#: In front of every chat line from MRC, as on the network's own notices
#: (`_render_mrc_notice`), in place of the `(MRC)` after the name.
_MRC_BADGE = "[MRC] "


def _mrc_body(db: Database, viewer: User, body: str | None) -> str:
    """An MRC-sourced body for `viewer`'s screen (issue #298): sanitized
    first, then either its `|NN` color codes rendered or every code
    stripped, per the viewer's own preference. Always a self-contained
    span -- `render_pipe_codes` resets after itself -- so it can sit
    beside a colored label without either bleeding into the other."""
    text = sanitize_text(body or "")
    if mrc_colors_enabled(db, viewer):
        return render_pipe_codes(text)
    return strip_pipe_codes(text)


def _render_mrc_notice(db: Database, viewer: User, notice: MrcNotice) -> str:
    """One ephemeral MRC line (hub chatter, a network broadcast, or the
    hub's reply to something `viewer` asked) -- badge, then the text
    through `_mrc_body`, then the viewer's timestamp preference."""
    badge_text = {"broadcast": "[MRC broadcast]", "reply": "[MRC]", "private": "[MRC private]"}.get(notice.kind, "[MRC]")
    text = notice.text
    if notice.handle:
        author, tag, message = _mrc_name_for_viewer(db, viewer, notice.sender, notice.handle, notice.message)
        text = f"{author}{f' ({tag})' if tag else ''}: {message}"
    line = colored(badge_text, fg_color=MUTED_COLOR) + " " + _mrc_body(db, viewer, text)
    return format_with_preference(db, viewer, line, notice.created_at)


def _render_hub_reply_title(
    db: Database, viewer: User, label: str, created_at: str, width: int, *, page: str | None = None,
) -> str:
    """`── MRC hub · /mrc rooms ──── 21:24 ──`: the time the answer began,
    if `viewer` keeps chat timestamps, in place of each line's own; a
    later page says which page it is instead."""
    stamp = page
    if page is None and timestamps_enabled(db, viewer):
        try:
            stamp = format_for_display(created_at, db, override_format="%H:%M")
        except ValueError:
            stamp = None
    unicode_style = unicode_style_enabled(db, viewer)
    title = f"MRC hub{' · ' if unicode_style else ': '}{label}"
    return title_rule(title, width=block_width(width), unicode_style=unicode_style,
                      title_color=effective_header_color_256(db), right=stamp)


def _render_hub_reply_footer(
    db: Database, viewer: User, page: int, pages: int, width: int, *, next_label: str | None = None,
) -> str:
    """`── page 1 of 4 · PgDn more · PgUp back · Esc done ──` under a page
    with more after it; under an answer's last page, which answer waits
    behind it. Enter on an empty line works as PgDn, for a terminal that
    sends no PgDn."""
    unicode_style = unicode_style_enabled(db, viewer)
    dot = " · " if unicode_style else ", "
    if next_label is not None:
        text = f"PgDn: the answer to {next_label}"
        if pages > 1:
            text = f"page {page} of {pages}{dot}{text}"
    else:
        text = f"page {page} of {pages}{dot}PgDn more{dot}PgUp back{dot}Esc done"
    return footer_rule(text, width=block_width(width), unicode_style=unicode_style)


def _render_hub_reply_row(db: Database, viewer: User, notice: MrcNotice, question: str = "") -> str:
    """One line of the hub's answer inside its block: indented like
    every block row, the hub's own colors kept, no badge or time -- except
    a `Label: value` row of the answer to `/mrc info`, drawn like our own
    blocks' rows (`_info_row`)."""
    if question.lower().startswith("/mrc info"):
        row = _info_row(strip_pipe_codes(sanitize_text(notice.text)))
        if row is not None:
            return " " + row
    return " " + _mrc_body(db, viewer, notice.text)


#: A row of the hub's `/mrc info` answer: its frame (`*.:`), a label of a
#: few words, a colon, and the value -- `*.:  BBS name: Reliable Link`.
_INFO_ROW = re.compile(r"^(?P<lead>[^A-Za-z]*?)(?P<label>[A-Za-z][A-Za-z ]{0,15}):(?P<gap>\s+)(?P<value>\S.*)$")
#: `NETBBS / NetBSD.x86_64 / 7.22.0` or `NETBBS/NetBSD.x86_64/7.22.0`: a
#: value made of slash-separated parts, which a URL never is here.
_INFO_PARTS = re.compile(r"^[^\s/]+(?:\s*/\s*[^\s/]+)+$")
_INFO_PART_COLORS = (HEADER_COLOR, MRC_SITE_COLOR, ACCENT_COLOR)


def _info_row(text: str) -> str | None:
    """`text` (one plain row of the hub's `/mrc info` answer) drawn like a
    row of our own blocks: the frame muted, the label in the label colour,
    the value in the value colour, and a slash-separated value (the
    platform, the version) in one colour per part with the slashes muted.
    `None` for any row of another shape -- the hub's frame lines, or a
    layout it may change to -- which keeps the hub's own look. The hub's
    colours are set aside only for the rows this recognises."""
    match = _INFO_ROW.match(text)
    if match is None:
        return None
    lead, label, gap, value = match.group("lead", "label", "gap", "value")
    out = colored(lead, fg_color=MUTED_COLOR) + colored(label + ":", fg_color=LABEL_COLOR) + gap
    if "://" not in value and _INFO_PARTS.match(value):
        parts = re.split(r"(\s*/\s*)", value)
        for index, part in enumerate(parts):
            if index % 2:
                out += colored(part, fg_color=MUTED_COLOR)
            else:
                out += colored(part, fg_color=_INFO_PART_COLORS[(index // 2) % len(_INFO_PART_COLORS)])
        return out
    return out + colored(value, fg_color=VALUE_COLOR)


# `/mrc <subcommand>` (issue #298): what each one asks the hub, as the
# caller's own nick. The reply comes back as plain text addressed to
# that nick and is shown to them alone.
_MRC_HUB_COMMANDS: dict[str, tuple[str, str]] = {
    # subcommand -> (hub command, argument: "none" | "optional" | "required")
    "rooms": ("LIST", "none"),
    "who": ("CHATTERS", "none"),
    "chatters": ("CHATTERS", "none"),
    "bbses": ("CONNECTED", "optional"),
    "info": ("INFO", "required"),
    "motd": ("MOTD", "none"),
    "stats": ("STATS", "none"),
    "help": ("HELP", "optional"),
    "lastseen": ("LASTSEEN", "required"),
    "topics": ("TOPICS", "none"),
}


# Issue #378: the hub's `!helper` forms of the identity verbs, whose
# argument is a password. Refused as chat in a bridged channel.
_MRC_SECRET_HELPERS = frozenset({"!identify", "!register", "!update", "!roompass"})


def _mrc_helper_carries_a_secret(line: str) -> bool:
    """`line` as the outbound path would send it (pipe codes stripped,
    leading whitespace gone): a `|03!identify secret` is `!identify
    secret` on the wire."""
    return line.split(" ", 1)[0].lower() in _MRC_SECRET_HELPERS


# Issue #305: said once per session, on the first private line sent or
# received, whichever comes first.
_MRC_PRIVATE_NOTE = (
    "Private MRC messages are not private on that network: the hub and any client can read or spoof them."
)


async def _handle_mrc_private(ctx: ChatCommandContext, target: str | None, text: str) -> None:
    """`/mrc msg <nick> <text>` and `/mrc r <text>` (issue #305). The
    hub routes on the nick alone, which it keeps unique (issue #374);
    the site is only what the echo shows -- the recorded sender's for
    a reply, the last sighting's otherwise."""
    assert ctx.mrc_bridge is not None
    site: str | None = None
    if target is None:
        last = ctx.mrc_bridge.reply_target(ctx.user.username)
        if last is None:
            await ctx.session.write_line(colored("Nobody on MRC has messaged you privately yet.", fg_color=MUTED_COLOR))
            return
        target, site = last
    if not text.strip():
        await _show_usage(ctx.session, "mrc")
        return
    reason, truncated = await ctx.mrc_bridge.send_private(ctx.channel, ctx.user.username, target, text)
    if reason is not None:
        await ctx.session.write_line(colored(f"(not sent to MRC: {sanitize_text(reason)})", fg_color=MUTED_COLOR))
        return
    if ctx.mrc_session_state is not None and not ctx.mrc_session_state.get("private_noted"):
        ctx.mrc_session_state["private_noted"] = True
        await ctx.session.write_line(colored(_MRC_PRIVATE_NOTE, fg_color=MUTED_COLOR))
    if site is None:
        site = ctx.mrc_bridge.site_for_nick(target)
    shown = f"{sanitize_text(target)}@{sanitize_text(site)}" if site else sanitize_text(target)
    await ctx.session.write_line(
        colored("[MRC private] ", fg_color=MUTED_COLOR) + f"-> {shown}: {sanitize_text(text.strip())}"
    )
    if truncated:
        await ctx.session.write_line(
            colored("(that line was too long for MRC -- only its first part was sent)", fg_color=MUTED_COLOR)
        )


# `/mrc <subcommand>` forms whose argument is a secret (issue #304):
# asked for separately with echo off, never on the command line.
_MRC_SECRET_COMMANDS: dict[str, str] = {
    "register": "REGISTER",
    "identify": "IDENTIFY",
    "roompass": "ROOMPASS",
}


async def _handle_mrc(ctx: ChatCommandContext, args: str) -> None:
    """`/mrc` (issue #275): this channel's bridge at a glance -- room,
    hub, whether the link is up right now (the status line's `[MRC]`
    only says *bridged*), and the hub's own roster for the room.

    `/mrc <subcommand>` (issue #298) asks the hub something on the
    caller's behalf -- `rooms`, `who`, `bbses [search]`, `info <bbs>`,
    `motd`, `stats`, `help`, `lastseen <nick>`, `topics`; `send
    <command>` passes any other server command through verbatim, and
    `ctcp <nick> VERSION|TIME|PING|CLIENTINFO` asks another user's
    client. Every reply arrives as `[MRC]` lines for this caller only."""
    mapping = ctx.mrc_bridge.mapping_for(ctx.channel) if ctx.mrc_bridge is not None else None
    if ctx.mrc_bridge is None or mapping is None:
        await ctx.session.write_line(colored("This channel isn't bridged to MRC.", fg_color=MUTED_COLOR))
        return
    subcommand, _, rest = args.strip().partition(" ")
    subcommand = subcommand.lower()
    rest = rest.strip()
    if subcommand:
        if subcommand == "msg":
            target, _, text = rest.partition(" ")
            if not target:
                await _show_usage(ctx.session, "mrc")
                return
            await _handle_mrc_private(ctx, target, text)
            return
        if subcommand == "r":
            await _handle_mrc_private(ctx, None, rest)
            return
        if subcommand in _MRC_SECRET_COMMANDS or (subcommand == "update" and rest.lower().startswith("password")):
            if signed_in_without_credential(ctx.session):
                # Issue #1073: the first guest to register the shared guest
                # account's handle with the hub would own it for every guest.
                await ctx.session.write_line(colored(
                    shared_account_refusal("this account's MRC registration"), fg_color=MUTED_COLOR,
                ))
                return
            # Issue #304: the secret is asked for with echo off and sent
            # once as the caller's own nick; it is stored nowhere and never
            # enters the input history (no `history` on that read).
            hub_command = _MRC_SECRET_COMMANDS.get(subcommand, "UPDATE password")
            if rest and subcommand != "update":
                await ctx.session.write_line(
                    colored("Type the command alone; the password is asked for separately and never shown.", fg_color=MUTED_COLOR)
                )
                return
            await write_prompt(ctx.session, "Password (not shown; blank = cancel): ")
            secret = (await ctx.session.read_line(echo=False)).strip()
            await ctx.session.write_line("")
            if not secret:
                await ctx.session.write_line(colored("(cancelled)", fg_color=MUTED_COLOR))
                return
            failure = ctx.mrc_bridge.send_secret_command(ctx.channel, ctx.user.username, hub_command, secret)
            if failure is not None:
                await ctx.session.write_line(colored(f"(not sent to MRC: {sanitize_text(failure)})", fg_color=MUTED_COLOR))
            else:
                await ctx.session.write_line(colored("(sent to the hub; its answer follows)", fg_color=MUTED_COLOR))
            return
        if subcommand == "send":
            if signed_in_without_credential(ctx.session):
                # Review of #1074: a raw hub command is free text, so it can
                # carry REGISTER, IDENTIFY or any account command the hub
                # adds later; screening the text would always trail the hub.
                # A guest uses the named /mrc commands instead.
                await ctx.session.write_line(colored(
                    shared_account_refusal("raw MRC hub commands"), fg_color=MUTED_COLOR,
                ))
                return
            if not rest:
                await _show_usage(ctx.session, "mrc")
                return
            failure = ctx.mrc_bridge.send_hub_command(ctx.channel, ctx.user.username, rest)
        elif subcommand == "ctcp":
            target, _, command = rest.partition(" ")
            if not target or not command.strip():
                await _show_usage(ctx.session, "mrc")
                return
            failure = ctx.mrc_bridge.send_ctcp(ctx.channel, ctx.user.username, target, command.strip())
        elif subcommand in _MRC_HUB_COMMANDS:
            hub_command, argument = _MRC_HUB_COMMANDS[subcommand]
            if hub_command in ("LASTSEEN", "HELP") and len(rest) > MAX_ARGUMENT:
                await ctx.session.write_line(colored(
                    f"(not sent to MRC: names and help topics are at most {MAX_ARGUMENT} characters there)",
                    fg_color=MUTED_COLOR,
                ))
                return
            if (rest and argument == "none") or (not rest and argument == "required"):
                await _show_usage(ctx.session, "mrc")
                return
            failure = ctx.mrc_bridge.send_hub_command(
                ctx.channel, ctx.user.username, f"{hub_command} {rest}".strip(),
            )
        else:
            await ctx.session.write_line(
                colored(f"Unknown /mrc subcommand: {sanitize_text(subcommand)}", fg_color=MUTED_COLOR)
            )
            await _show_usage(ctx.session, "mrc")
            return
        if failure is not None:
            await ctx.session.write_line(colored(f"(not sent to MRC: {sanitize_text(failure)})", fg_color=MUTED_COLOR))
        elif ctx.hub_reply is not None and subcommand != "ctcp":
            # A CTCP answer comes from another user's client, whenever it
            # comes; it keeps its own badge.
            ctx.hub_reply.expect(f"/mrc {sanitize_text(args.strip())}")
        return
    status = ctx.mrc_bridge.status()
    transport = "TLS" if status.tls else "plain"
    if mapping.paused:
        link: Cell = ("paused by the SysOp -- nothing is relayed either way", MUTED_COLOR)
    elif not status.enabled:
        link = ("MRC is switched off node-wide", MUTED_COLOR)
    elif status.connected:
        link = ("CONNECTED", SUCCESS_COLOR)
    else:
        detail = f" -- {sanitize_text(status.last_error)}" if status.last_error else ""
        link = (f"{status.state.value.upper()}{detail}", ALERT_COLOR)
    optin = ctx.mrc_bridge.private_messages_enabled(ctx.user.username)
    optin_text = "on" if optin else ("off" if optin is False else "not read yet")
    roster = _mrc_roster_entries(ctx)
    if roster:
        users: Cell = (f"{len(roster)} on MRC: " + ", ".join(roster), VALUE_COLOR)
    elif status.connected and not mapping.paused:
        users = ("no other MRC users reported in this room yet", MUTED_COLOR)
    else:
        users = ("unknown while the link is down", MUTED_COLOR)
    rows: list[tuple[Cell, Cell]] = [
        (("Room", LABEL_COLOR), (f"#{sanitize_text(mapping.room)}", VALUE_COLOR)),
        (("Link", LABEL_COLOR), link),
        (("Hub", LABEL_COLOR), (f"{sanitize_text(status.host)}:{status.port} ({transport})", VALUE_COLOR)),
        (("Site", LABEL_COLOR), (sanitize_text(status.site_name), VALUE_COLOR)),
        (("Private", LABEL_COLOR), (f"{optin_text} (Profile > Communication)", VALUE_COLOR)),
        (("Users", LABEL_COLOR), users),
    ]
    await _write_block(
        ctx, await _reply_theme(ctx), "MRC bridge", rows=rows,
        prose=[("Counts are as the hub last reported them; MRC has no remote away status.", MUTED_COLOR)],
    )


async def _handle_follow(ctx: ChatCommandContext, args: str) -> None:
    """`/follow` (issue #675): follow `ctx.channel`, or stop. A followed
    chat channel is listed first in [N]ew scan, as a followed board or
    file area is; this is the channel's own toggle, beside the one [N]ew
    scan has."""
    channel = ctx.channel
    user = ctx.user

    def _toggle(db: Database) -> bool:
        if is_following(db, user, "channel", channel.id):
            unfollow(db, user, "channel", channel.id)
            return False
        follow(db, user, "channel", channel.id)
        return True

    now_following = await ctx.lane.run(_toggle)
    name = sanitize_text(channel.name)
    if now_following:
        await ctx.session.write_line(f"Following {name}: New scan lists it first. /follow again to stop.")
    else:
        await ctx.session.write_line(colored(f"No longer following {name}.", fg_color=MUTED_COLOR))


def _local_bot_labels(db: Database, hub: ChatHub, channel: Channel) -> list[str]:
    if hub.bot_runtime is None:
        return []
    from netbbs.bots.registry import active_labels
    return active_labels(db, channel, hub.bot_runtime.running_ids)


def _bot_notice_line(notice: BotNotice) -> str:
    """A bot system line, styled as a notice rather than as speech (#1241).

    One caller's notice is a muted aside in brackets, like "(not sent to
    MRC: ...)"; a channel-wide one is a muted `***` line carrying the badge
    bot lines carry, so a disclosure reads as being about a bot."""
    text = sanitize_text(str(notice))
    if notice.private:
        return colored(f"({text})", fg_color=MUTED_COLOR)
    return (colored("*** ", fg_color=MUTED_COLOR) + colored("[BOT] ", fg_color=MUTED_COLOR, bold=True)
            + colored(text, fg_color=MUTED_COLOR))


def _answer_speaker(db: Database, answer: BotPrivateAnswer) -> str:
    if answer.node_fingerprint is None:
        return sanitize_text(answer.label)
    return "@".join(link_address_parts(
        sanitize_text(answer.label), sanitize_text(short_node_name(db, answer.node_fingerprint))
    ))


def _private_block_title(db: Database, viewer: User, answer: BotPrivateAnswer, width: int, *,
                         page: str | None = None) -> str:
    return _bot_block_title(db, viewer, _answer_speaker(db, answer), sanitize_text(answer.block.title),
                            answer.created_at, width, private=True, page=page)


def _render_bot_private_answer(db: Database, viewer: User, answer: BotPrivateAnswer, *, width: int = 80) -> str:
    """A bot's private answer (issue #1372): a timestamped bot line, badge
    and speaker as a public bot line has them, then `(to you)` so it is not
    taken for public speech, then the body in the chat body colour. A
    private block (issue #1373) comes back as `_BlockLines`, its title's
    tail reading `to you`."""
    if answer.block is not None:
        return _BlockLines(sanitize_text(answer.text), _bot_block_lines(
            db, viewer, _answer_speaker(db, answer), answer.block, answer.created_at, width, private=True,
        ))
    accent = effective_accent_color_256(db)
    if answer.node_fingerprint is not None:
        name, node = link_address_parts(
            sanitize_text(answer.label), sanitize_text(short_node_name(db, answer.node_fingerprint))
        )
        speaker = (colored(name, fg_color=accent) + colored("@", fg_color=MUTED_COLOR)
                   + colored(node, fg_color=NODE_COLOR))
    else:
        speaker = colored(sanitize_text(answer.label), fg_color=accent)
    line = (
        colored("[BOT] ", fg_color=MUTED_COLOR, bold=True)
        + colored("<", fg_color=MUTED_COLOR) + speaker + colored(">", fg_color=MUTED_COLOR)
        + " " + colored("(to you)", fg_color=MUTED_COLOR)
        + " " + colored(sanitize_text(answer.text), fg_color=CHAT_BODY_COLOR)
    )
    return format_with_preference(db, viewer, line, answer.created_at)


def _bot_presence_readers(db: Database, channel: Channel) -> set[str]:
    from netbbs.bots.registry import list_bots
    return {bot.label for bot in list_bots(db) if channel.name in bot.event_channels}


def _bot_readers(db: Database, hub: ChatHub, channel: Channel) -> list[str]:
    from netbbs.bots.registry import channel_readers
    from netbbs.link.node_profiles import identity_for_fingerprint, link_address_label
    readers = channel_readers(db, channel)
    runtime = hub.bot_runtime
    if runtime is not None and runtime.link is not None:
        for label, fingerprint in runtime.link.visible_roster(db, channel, readers=True):
            readers.append(link_address_label(label, identity_for_fingerprint(db, fingerprint).label))
    return readers


async def _moderate_bot(ctx, name, *, mute, duration=None, reason=None) -> bool:
    label, at, node = name.partition("@")
    if at and label.lower().endswith(".bot"):
        if ctx.link_context is None:
            await ctx.session.write_line("Remote bot moderation needs Link identity information.")
            return True
        from netbbs.net.link_direct import resolve_node_fingerprint
        fingerprint = resolve_node_fingerprint(ctx.link_context, node)
        if isinstance(fingerprint, list):
            await ctx.session.write_line("Unknown or ambiguous node; use its DNS name or fingerprint.")
            return True
        try:
            await ctx.lane.run(mute_remote_bot, ctx.channel, label, fingerprint,
                               actor=ctx.user, mute=mute, duration=duration)
        except BotPolicyError as exc:
            await ctx.session.write_line(sanitize_text(str(exc)))
        else:
            await ctx.session.write_line(f"{sanitize_text(name)} is {'muted' if mute else 'unmuted'} on this node.")
        return True
    if not name.lower().endswith(".bot"):
        return False
    from netbbs.bots.registry import BotError, bot_for_label, mute_bot
    bot = await ctx.lane.run(bot_for_label, name)
    if bot is None:
        return False
    try:
        await ctx.lane.run(mute_bot, ctx.channel, bot, actor=ctx.user, mute=mute, duration=duration)
    except BotError as exc:
        await ctx.session.write_line(sanitize_text(str(exc)))
    else:
        await _announce_moderation(ctx.lane, ctx.hub, ctx.channel, kind="mute" if mute else "unmute",
                                   target_label=bot.label, detail=_moderation_detail(ctx.user.username, duration, reason))
    return True


@dataclass(frozen=True)
class _ReplyTheme:
    """How this caller's reply blocks are drawn: rule glyphs, the node's
    header color for titles and accent color for names."""

    unicode_style: bool
    header: int
    accent: int

    @property
    def dot(self) -> str:
        return " \u00b7 " if self.unicode_style else ", "


async def _reply_theme(ctx: ChatCommandContext) -> _ReplyTheme:
    def _read(db: Database) -> _ReplyTheme:
        return _ReplyTheme(unicode_style_enabled(db, ctx.user), effective_header_color_256(db),
                           effective_accent_color_256(db))

    return await ctx.lane.run(_read)


async def _write_block(
    ctx: ChatCommandContext, theme: _ReplyTheme, title: str, *,
    rows: Sequence[Sequence[Cell]] = (), prose: Sequence[tuple[str, int | None]] = (),
    count: int | None = None,
) -> None:
    """One command reply as a titled block (`netbbs.net.chat_reply`):
    the title rule, aligned `rows`, then `prose` paragraphs. Every text
    is sanitized plain text; styling happens in the renderer."""
    width = block_width(ctx.session.terminal_width)
    lines = [title_rule(
        title, width=width, unicode_style=theme.unicode_style, title_color=theme.header, count=count,
    )]
    lines.extend(table_rows(rows, width=width))
    for text, color in prose:
        lines.extend(paragraph(text, width=width, color=color))
    holder = ctx.hub_reply
    if (holder is None or ctx.session.terminal_height < _PINNED_UI_MIN_HEIGHT
            or len(lines) - 1 <= _hub_reply_capacity(ctx.session)):
        for line in lines:
            await ctx.session.write_line(line)
        return

    # Taller than the chat area: a page at a time, like the hub's answers.
    async def page_title(page: int, pages: int, width: int) -> str:
        return title_rule(
            title, width=block_width(width), unicode_style=theme.unicode_style, title_color=theme.header,
            count=count if page == 1 else None, right=None if page == 1 else f"{page}/{pages}",
        )

    async def page_footer(page: int, pages: int, width: int, waiting: str | None) -> str:
        return await ctx.lane.run(_render_hub_reply_footer, ctx.user, page, pages, width, next_label=waiting)

    held = _HeldPages(lines[1:], page_title, page_footer)
    page = await _next_held_page(ctx.session, held, waiting=None)
    if holder.held is not None or holder.waiting:
        # A hub answer took the pager while this was being drawn (review of
        # #1288): it keeps its pages, and this reply is shown whole.
        for line in lines:
            await ctx.session.write_line(line)
        return
    # Claimed before the first write, which can yield to the receive loop.
    holder.retire_frame(ctx.session)
    holder.held = held if held.rows else None
    holder.frame = held.frame_lines
    for line in page:
        await ctx.session.write_line(line)


def _linked_node_label(ctx: ChatCommandContext, fingerprint: str) -> str:
    """A linked origin's name for a roster or count, falling back to its
    fingerprint: an authenticated session with no persisted peer record
    still has a technical identity, as the directory and direct-message
    paths show it, so two such nodes stay distinguishable."""
    peer = ctx.link_context.link_node.peers.get(fingerprint) if ctx.link_context is not None else None
    return identity_for_peer(peer).label if peer is not None else fingerprint



async def _handle_names(ctx: ChatCommandContext, args: str) -> None:
    """`/names` (design doc): the compact roster of `ctx.channel` -- one
    comma-separated paragraph under the block's title."""
    usernames = _roster_usernames(ctx.hub, ctx.channel)
    remote_entries = await _remote_roster_entries(ctx)
    mrc_entries = _mrc_roster_entries(ctx)
    bot_labels = await ctx.lane.run(_local_bot_labels, ctx.hub, ctx.channel)
    if not usernames and not remote_entries and not mrc_entries and not bot_labels:
        await ctx.session.write_line(colored("No one is here.", fg_color=MUTED_COLOR))
        return

    def _labels(db: Database) -> list[str]:
        result = []
        for username in usernames:
            user = _lookup_user_quietly(db, username)
            if user is not None:
                result.append(sanitize_text(display_label(db, user)))
        return result

    labels = await ctx.lane.run(_labels)
    labels.extend(f"[BOT] {label}" for label in bot_labels)
    labels.extend(label for label, _fingerprint in remote_entries)
    # "(on MRC)", as /who says it: "bob (MRC)" would read as an alias
    # for a local account named MRC (issue #899).
    labels.extend(f"{name} (on MRC)" for name in mrc_entries)
    theme = await _reply_theme(ctx)
    await _write_block(ctx, theme, f"In #{sanitize_text(ctx.channel.name)}",
                       prose=[(", ".join(labels), None)], count=len(labels))


async def _handle_who(ctx: ChatCommandContext, args: str) -> None:
    """`/who` (design doc): the more detailed presence
    view of `ctx.channel` -- one row per person, with where they are or
    their away message beside them: local callers, this node's bots
    (and what each receives here), remote participants known through a
    live Link subscription (issue #195) with the linked node they're on,
    and the MRC room's users."""
    usernames = _roster_usernames(ctx.hub, ctx.channel)
    remote_entries = await _remote_roster_entries(ctx)
    mrc_entries = _mrc_roster_entries(ctx)
    bot_labels = await ctx.lane.run(_local_bot_labels, ctx.hub, ctx.channel)
    readers = await ctx.lane.run(_bot_readers, ctx.hub, ctx.channel)
    if not usernames and not remote_entries and not mrc_entries and not bot_labels and not readers:
        await ctx.session.write_line(colored("No one is here.", fg_color=MUTED_COLOR))
        return

    def _labels(db: Database) -> dict[str, str]:
        result = {}
        for username in usernames:
            user = _lookup_user_quietly(db, username)
            if user is not None:
                result[username] = sanitize_text(display_label(db, user))
        return result

    labels_by_username = await ctx.lane.run(_labels)
    presence = await ctx.lane.run(_bot_presence_readers, ctx.channel)
    theme = await _reply_theme(ctx)
    rows: list[tuple[Cell, Cell]] = []
    for username in usernames:
        label = labels_by_username.get(username)
        if label is None:
            continue
        name_color = SELF_COLOR if username == ctx.user.username else theme.accent
        where: list[tuple[str, int | None]] = [("here", SUCCESS_COLOR)]
        if ctx.presence.is_away(username):
            message = ctx.presence.get_away_message(username)
            where += [(theme.dot, MUTED_COLOR),
                      (f"away: {sanitize_text(message)}" if message else "away", WARNING_COLOR)]
        rows.append(((label, name_color), (where, None)))
    bot_badge = ("[BOT] ", MUTED_COLOR)
    for label in readers:
        rows.append((([bot_badge, (label, VALUE_COLOR)], None), ("reads this channel", MUTED_COLOR)))
    for label in bot_labels:
        if label not in readers:
            # Say what this bot actually receives here, not what it might.
            sees = "addressed messages; joins and leaves" if label in presence else "addressed messages only"
            rows.append((([bot_badge, (label, VALUE_COLOR)], None), (sees, MUTED_COLOR)))
    for label, node_name in remote_entries:
        where = ([("on ", MUTED_COLOR), (sanitize_text(node_name), NODE_COLOR)] if node_name
                 else [("on a linked node", MUTED_COLOR)])
        rows.append(((_address_segments(label, NODE_COLOR), VALUE_COLOR), (where, None)))
    for name in mrc_entries:
        rows.append(((_address_segments(name, MRC_SITE_COLOR), VALUE_COLOR), ("on MRC", MRC_SITE_COLOR)))
    await _write_block(ctx, theme, f"Who's in #{sanitize_text(ctx.channel.name)}", rows=rows, count=len(rows))


def _address_segments(label: str, site_color: int) -> list[tuple[str, int | None]]:
    """`nick@site` as chat lines draw it: the name in the cell's colour, the
    `@` muted, the site in its own (an MRC site's or a linked node's)."""
    name, at, site = label.rpartition("@") if "@" in label and not label.startswith("[BOT]") else ("", "", "")
    if not at or not name:
        return [(label, None)]
    return [(name, None), ("@", MUTED_COLOR), (site, site_color)]


def _list_presence_segments(ctx: ChatCommandContext, channel: Channel, dot: str) -> list[tuple[str, int | None]]:
    """`_list_presence` in colour: here in the value colour, MRC in the MRC
    site colour, linked BBSes in the node colour."""
    parts = _list_presence(ctx, channel, dot).split(dot)
    segments: list[tuple[str, int | None]] = []
    for index, part in enumerate(parts):
        if index:
            segments.append((dot, MUTED_COLOR))
        color = MRC_SITE_COLOR if "on MRC" in part else NODE_COLOR if " on " in part else VALUE_COLOR
        segments.append((part, color))
    return segments


def _list_presence(ctx: ChatCommandContext, channel: Channel, dot: str) -> str:
    """`/list`'s count for one channel: callers here, then everyone else
    this node can see in it -- the MRC room's users when it is bridged,
    and the callers on other nodes of a linked channel: on a subscriber
    while a local caller holds a live subscription (the roster is cleared
    with the last one), on the origin from every subscriber (issue #1281)."""
    bits = [f"{ctx.hub.participant_count(channel.name)} here"]
    bridge = ctx.mrc_bridge
    if bridge is not None and bridge.is_bridged(channel):
        # The room's own USERLIST roster exists only while a caller of
        # this node is in it; otherwise the hub's room listing (refreshed
        # while anyone here is on MRC) is the next best reading.
        there, fresh = bridge.room_presence(channel)
        note = "" if fresh else " (stale)"
        mapping = bridge.mapping_for(channel)
        details = bridge.directory_details(mapping.room) if there is None and mapping is not None else None
        if details is not None:
            there, _topic, fresh, age = details
            note = "" if fresh else " " + _reading_age(age)
        bits.append(f"{there} on MRC{note}" if there is not None else "? on MRC")
    live = ctx.realtime_bridge
    roster = live.remote_channel_roster(channel.channel_id) if live is not None else []
    if roster:
        nodes = {node for node, _user, _label in roster}
        if len(nodes) == 1:
            node = _linked_node_label(ctx, next(iter(nodes)))
            bits.append(f"{len(roster)} on {sanitize_text(node)}" if node else f"{len(roster)} on a linked node")
        else:
            bits.append(f"{len(roster)} on {len(nodes)} linked BBSes")
    return dot.join(bits)


async def _handle_list(ctx: ChatCommandContext, args: str) -> None:
    """`/list` (design doc): every channel `ctx.user`'s
    level allows, "exposes only channels visible to the requesting
    user." Flat and sorted pinned-first-then-alphabetical, matching
    `list_boards`/`_pick_channel`'s existing sort
    precedent — a quick text reference from inside chat, not the
    interactive category-nested picker the main menu's Chat option
    already provides. The count says who is in each channel from
    everywhere this node can see, not only its own callers."""
    visible = await ctx.lane.run(_visible_channels_for, ctx.user)
    if not visible:
        await ctx.session.write_line(colored("No channels are available to you.", fg_color=MUTED_COLOR))
        return
    visible.sort(key=lambda c: (not c.pinned, c.name.lower()))
    theme = await _reply_theme(ctx)
    rows = [
        ((f"#{sanitize_text(channel.name)}", theme.accent),
         (_list_presence_segments(ctx, channel, theme.dot), METADATA_COLOR),
         (sanitize_text(channel.description) if channel.description else "", MUTED_COLOR))
        for channel in visible
    ]
    await _write_block(ctx, theme, "Channels", rows=rows, count=len(rows))


def _channel_names_for_user(
    db: Database, hub: ChatHub, requesting_user: User, target_username: str
) -> list[str]:
    """
    Every channel `target_username` currently has a live session in,
    restricted to channels `requesting_user` can themselves see
    (`_visible_channels_for` — the same filter `/list` and the picker
    use). This *is* the "hidden-channel visibility" `/whois` must
    respect (design doc), now actually enforced against real
    hidden channels, not just consistently applied ahead of
    their existence the way it was originally left.

    `ChatHub` has no reverse "which channels is this user in" index —
    only per-channel participant lists — so this checks every visible
    channel's roster in turn. O(channels × participants); fine at this
    project's declared scale (§14). Reordered `db`-first
    (was `hub`-first) -- see `_find_live_participants`'s own docstring
    for why.
    """
    visible = _visible_channels_for(db, requesting_user)
    names = []
    for channel in visible:
        if hub.participants_for_username(channel.name, target_username):
            names.append(channel.name)
    return names


async def _handle_whois(ctx: ChatCommandContext, args: str) -> None:
    """
    `/whois <user>` (design doc): reuses `get_vcard`
    for the identity/bio block (`_write_vcard_detail`,
    shared with `/finger`), then adds presence info `/finger` doesn't
    have — online/offline, away status, and which currently-visible
    channels the target is in. Works for offline/never-online
    accounts too, same as `/finger` — a directory lookup, not an
    online-only one.
    """
    target_name = args.split(maxsplit=1)[0] if args.split() else ""
    if not target_name:
        await _show_usage(ctx.session, "whois")
        return

    target = await _resolve_target(ctx.session, ctx.lane, target_name)
    if target is None:
        return

    vcard = await ctx.lane.run(get_vcard, target, requesting_user=ctx.user)
    rows = await _vcard_rows(ctx, vcard)
    online = ctx.presence.is_online(target.username)
    status = [(("Status", LABEL_COLOR), ("online" if online else "offline", SUCCESS_COLOR if online else MUTED_COLOR))]
    if ctx.presence.is_away(target.username):
        message = ctx.presence.get_away_message(target.username)
        status.append((("Away", LABEL_COLOR), (sanitize_text(message) if message else "yes", VALUE_COLOR)))
    channel_names = await ctx.lane.run(_channel_names_for_user, ctx.hub, ctx.user, target.username)
    if channel_names:
        joined = ", ".join(f"#{sanitize_text(name)}" for name in channel_names)
        status.append((("Channels", LABEL_COLOR), (joined, VALUE_COLOR)))
    # Presence first, then the profile: "is bob here" is what /whois is
    # usually asked for.
    await _write_block(ctx, await _reply_theme(ctx), sanitize_text(vcard.username), rows=status + rows)


# -- invite-only channels & membership admin (design doc §8) -------------------------------------


async def _handle_invite(ctx: ChatCommandContext, args: str) -> None:
    """
    `/invite <user>` (design doc): allowed if the
    actor holds `ChannelPermission.MANAGE_MEMBERS`, **or** the channel
    has `allow_member_invites` set and the actor is already a member —
    `create_invitation` itself is the one place that authorization
    decision is made (`netbbs.chat.membership`), not duplicated here.

    The durable `channel_invitations` row `create_invitation` writes is
    the actual notification mechanism now (GitHub issue #42) —
    discoverable by the invitee at their own next login/main-menu visit
    (`netbbs.net.main_menu.pending_invitations_notice`/
    `_show_pending_invitations`) regardless of whether they're online
    right now. Live delivery through the mailbox/push mechanism
    (`_deliver_private_message`) remains a *convenience* on top of that
    for a currently-online invitee, gated on `ctx.presence.is_online`
    first -- the same check `_handle_msg` already makes before ever
    attempting delivery. Calling `_deliver_private_message`
    unconditionally, the way this used to, was the actual bug: that
    mailbox is session-addressed and ephemeral (see its own docstring)
    and silently reaches nobody for an offline invitee, yet it always
    printed "(sent to X)" regardless -- misleading the inviter into
    believing a notification went out when none did.

    Issue #948: someone who has blocked the inviter is not invited -- no
    row, no live notice -- and the inviter is told so in `/msg`'s words
    (`netbbs.messaging_preferences.invitation_refusal`). The
    direct-message opt-out does not stop an invitation.
    """
    target_name = args.strip()
    if not target_name:
        await _show_usage(ctx.session, "invite")
        return

    target = await _resolve_target(ctx.session, ctx.lane, target_name)
    if target is None:
        return

    def _invite(db: Database) -> str | None:
        # The right to invite is answered first: a caller who may not
        # invite anyone is told that, not whether this invitee blocks them.
        if may_invite(db, ctx.channel, ctx.user):
            refusal = invitation_refusal(db, target, inviter=ctx.user)
            if refusal is not None:
                return refusal
        create_invitation(db, ctx.channel, target, invited_by=ctx.user)
        return None

    try:
        refusal = await ctx.lane.run(_invite)
    except MembershipError:
        await ctx.session.write_line(
            colored("You do not have permission to invite users to this channel.", fg_color=MUTED_COLOR)
        )
        return
    if refusal is not None:
        await ctx.session.write_line(colored(sanitize_text(refusal), fg_color=MUTED_COLOR))
        return

    if ctx.presence.is_online(target.username):
        await _deliver_private_message(
            ctx, target, f"You've been invited to #{sanitize_text(ctx.channel.name)}. Use /join to accept."
        )
    await ctx.session.write_line(
        colored(f"Invited {sanitize_text(target.username)}.", fg_color=MUTED_COLOR)
    )


async def _handle_uninvite(ctx: ChatCommandContext, args: str) -> None:
    target_name = args.strip()
    if not target_name:
        await _show_usage(ctx.session, "uninvite")
        return

    target = await _resolve_target(ctx.session, ctx.lane, target_name)
    if target is None:
        return

    try:
        await ctx.lane.run(revoke_invitation, ctx.channel, target, revoked_by=ctx.user)
    except MembershipError:
        await ctx.session.write_line(
            colored("You do not have permission to do that, or there is no pending invitation.", fg_color=MUTED_COLOR)
        )
        return

    await ctx.session.write_line(
        colored(f"Invitation for {sanitize_text(target.username)} revoked.", fg_color=MUTED_COLOR)
    )


async def _handle_grantaccess(ctx: ChatCommandContext, args: str) -> None:
    """`/grantaccess <user>` (design doc): directly
    adds `target` to `channel_members`, bypassing the invite-then-accept
    flow entirely — a distinct capability from `/invite`, not an
    alternate way to trigger the same thing."""
    target_name = args.strip()
    if not target_name:
        await _show_usage(ctx.session, "grantaccess")
        return

    target = await _resolve_target(ctx.session, ctx.lane, target_name)
    if target is None:
        return

    try:
        await ctx.lane.run(add_member, ctx.channel, target, granted_by=ctx.user)
    except MembershipError:
        await ctx.session.write_line(
            colored("You do not have permission to manage members on this channel.", fg_color=MUTED_COLOR)
        )
        return

    await ctx.session.write_line(
        colored(f"Granted {sanitize_text(target.username)} access to this channel.", fg_color=MUTED_COLOR)
    )


async def _handle_revokeaccess(ctx: ChatCommandContext, args: str) -> None:
    """`/revokeaccess <user>` (design doc): removes a
    `channel_members` grant and, for a `members_only` channel, forces
    out any of the target's currently-live sessions in it (GitHub issue
    #28) -- for an access-*restricted* channel specifically, letting an
    already-connected target keep reading/sending indefinitely until
    they happen to leave or reconnect would make the revocation
    meaningless in the moment that actually matters. An open (not
    `members_only`) channel's own membership grant is a lesser, purely
    persistent-access concept -- revoking it there doesn't eject anyone
    still present, matching `/kick`'s existing role as the separate,
    general-purpose "remove someone right now" action for that case. Nor
    is a SysOp or manager put out, who may be there without being on the
    list (issue #1629)."""
    target_name = args.strip()
    if not target_name:
        await _show_usage(ctx.session, "revokeaccess")
        return

    target = await _resolve_target(ctx.session, ctx.lane, target_name)
    if target is None:
        return

    try:
        await ctx.lane.run(remove_member, ctx.channel, target, removed_by=ctx.user)
    except MembershipError:
        await ctx.session.write_line(
            colored("You do not have permission to manage members on this channel.", fg_color=MUTED_COLOR)
        )
        return

    await put_out_former_member(ctx.lane, ctx.hub, ctx.channel, target)

    await ctx.session.write_line(
        colored(f"Revoked {sanitize_text(target.username)}'s access to this channel.", fg_color=MUTED_COLOR)
    )


async def _handle_members(ctx: ChatCommandContext, args: str) -> None:
    """`/members` (design doc): lists current direct
    members. Viewable by anyone already in the channel (you can only
    run this from inside it) — not further gated, reviewing your own
    channel's roster is different from administering it."""
    members = await ctx.lane.run(list_members, ctx.channel)
    if not members:
        await ctx.session.write_line(colored("No members have been granted access yet.", fg_color=MUTED_COLOR))
        return
    names = ", ".join(sanitize_text(member.username) for member in members)
    await _write_block(ctx, await _reply_theme(ctx), f"Members of #{sanitize_text(ctx.channel.name)}",
                       prose=[(names, None)], count=len(members))


def _names_sentence(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _page_told_sentence(heard: dict[str, str]) -> str:
    """How each online recipient heard of a page, never more than happened
    (§5.6 Decision 5): told now in chat or the Monitor, on their next
    screen elsewhere, or once they leave a door (#823)."""
    from netbbs.net.page_delivery import IN_DOOR, NEXT_SCREEN, NOW

    parts = []
    for how, one, many in (
        (NOW, "is online and was told just now", "are online and were told just now"),
        (NEXT_SCREEN, "is online and sees it on their next screen", "are online and see it on their next screen"),
        (IN_DOOR, "is in a door and sees it on leaving", "are in doors and see it on leaving"),
    ):
        names = sorted(name for name, state in heard.items() if state == how)
        if names:
            parts.append(f"{_names_sentence(names)} {one if len(names) == 1 else many}")
    return "; ".join(parts)


async def _handle_sysop(ctx: ChatCommandContext, args: str) -> None:
    """`/sysop <reason>` (design doc §5.6 "Pages", decision 1377): page this
    node's SysOps and staff. The reason goes into the shared Pages queue and
    to whoever is online, and nowhere else: not to this channel, its
    scrollback, Link or MRC. The answer is a private titled block."""
    import uuid

    from netbbs.guest import is_guest_account
    from netbbs.net.page_delivery import Recipient, deliver_page, online
    from netbbs.net.session_activity import describe
    from netbbs.staff_pages import PageRefused, create_page, first_back, list_recipients

    reason = args.strip()
    if not reason:
        await _show_usage(ctx.session, "sysop")
        return
    theme = await _reply_theme(ctx)
    place = describe(tuple(getattr(ctx.session, "activity", ())), authenticated=True)

    def _recipients(db: Database) -> tuple[list[Recipient], bool]:
        people = [
            Recipient(user.username, "SysOp" if user.user_level >= SYSOP_LEVEL else "Staff",
                      unicode_style_enabled(db, user))
            for user in list_recipients(db)
        ]
        return people, is_guest_account(db, ctx.user)

    recipients, guest = await ctx.lane.run(_recipients)
    live = online(ctx.session_registry, recipients)
    token = None
    if guest:
        # The guest account is shared: a guest's limits hold per session.
        token = getattr(ctx.session, "page_token", None)
        if token is None:
            token = uuid.uuid4().hex
            ctx.session.page_token = token
    try:
        result = await ctx.lane.run(
            create_page, ctx.user, reason, place=place, channel=ctx.channel.name, guest_session=token,
            recipient_online=bool(live),
        )
    except PageRefused as exc:
        sentence = str(exc)
        sentence = sentence[0].upper() + sentence[1:]
        if not sentence.endswith("."):
            sentence += "."
        await _write_block(ctx, theme, "Page not sent", prose=[(sentence, None)])
        return
    heard = await deliver_page(
        ctx.session_registry, recipients, caller=result.page.caller_label, place=place, reason=result.page.reason,
    )
    rows: list[tuple[Cell, Cell]] = []
    if heard:
        rows.append((("Told", LABEL_COLOR), (_page_told_sentence(heard), SUCCESS_COLOR)))
    else:
        rows.append((("Waiting", LABEL_COLOR), ("Nobody is online; it waits in Pages", WARNING_COLOR)))

    def _away_line(db: Database) -> str | None:
        # Everyone is away (§5.6): name whoever is expected back first.
        away = first_back(db, list_recipients(db))
        if away is None:
            return None
        user, notice = away
        when = (f"back {notice.until.isoformat()}" if notice.until is not None
                else "away since " + format_for_display(notice.since, db, override_format="%Y-%m-%d"))
        return f"{sanitize_text(user.username)}, {when} -- {sanitize_text(notice.message)}"

    away_line = await ctx.lane.run(_away_line)
    if away_line is not None:
        rows.append((("Away", LABEL_COLOR), (away_line, WARNING_COLOR)))
    rows.append((("Reason", LABEL_COLOR), (sanitize_text(result.page.reason), None)))
    prose = [("Only staff see your reason; nothing was said here.", MUTED_COLOR)]
    if result.replaced:
        prose.append(("This replaces the reason of the page you already had open.", MUTED_COLOR))
    await _write_block(ctx, theme, "Paged the SysOp", rows=rows, prose=prose)


# Design doc: the single source of truth for every command's
# syntax and a one-line description -- `_show_usage` generates each
# handler's own "Usage: ..." error message from this same table
# (replacing what used to be ~16 independently-maintained copies of the
# same text), and `_handle_help` is built entirely from it. Deliberately
# excludes "?" (registered only in `_COMMANDS`, as a bare alias for
# "help") -- an alias needs no documentation entry of its own, and
# `_handle_help`'s bare listing skips any `_COMMANDS` name absent here.
_COMMAND_INFO: dict[str, tuple[str, str]] = {
    "bots": ("/bots [all|local|none]", "Show this node's channel bot policy; moderators can change it. Does not enable a bot."),
    "quit": ("/quit", "Leave chat and return to the main menu."),
    "leave": ("/leave", "Leave this chat channel and return to the chat channel picker."),
    "join": ("/join <channel>", "Switch to another chat channel; inside an MRC room, /join <room> opens that MRC room (mrc:<room> from anywhere)."),
    "rooms": ("/rooms", "List the rooms on the MRC network (the hub's reply is shown to you alone)."),
    "topic": ("/topic [text]", "Set the chat channel topic; a bare /topic clears it (requires edit permission)."),
    "msg": (
        "/msg <user> <text>",
        "Send a one-off private message; quote a user@node name containing spaces. "
        "/msg Baud.bot <text> asks a bot privately: only you see the question and its answer.",
    ),
    "private": (
        "/private <user>",
        "Enter a private conversation with an online user (name@TheirBBS for someone on a linked BBS), "
        "or with a bot (/private Baud.bot), until /close.",
    ),
    "close": ("/close", "Leave the current private conversation."),
    "dm": ("/dm <user>", "Invite an online user, or user@TheirBBS, to a live, fullscreen direct chat."),
    "help": ("/help [command]", "List available commands, or show detail for one."),
    "me": ("/me <action>", 'Send an action message (e.g. "* alice waves").'),
    "nick": ("/nick [name]", "Set a display alias, shown as alias (username); a bare /nick clears it."),
    "clear": ("/clear", "Clear your own screen (alias: /cls). Cosmetic only, nothing else changes."),
    "away": ("/away [message]", "Mark yourself away, or clear away status."),
    "timestamps": ("/timestamps [on|off]", "Toggle chat timestamps, or set them on/off explicitly."),
    "bell": (
        "/bell [off|private|mentions]",
        "Show when chat rings your terminal's bell, or set it: never, for private messages "
        "(the default), or also when someone names you.",
    ),
    "mute": ("/mute <user> [duration] [reason]", "Silence a user's messages in this chat channel."),
    "unmute": ("/unmute <user>", "Lift a mute."),
    "ban": ("/ban <user> [duration] [reason]", "Bar a user from this chat channel."),
    "unban": ("/unban <user>", "Lift a ban."),
    "kick": ("/kick <user> [reason]", "Force a user out of this chat channel right now."),
    "finger": ("/finger <user>", "Show a user's public profile."),
    "names": ("/names", "List everyone currently in this chat channel."),
    "follow": ("/follow", "Follow this chat channel, so New scan lists it first; again to stop."),
    "who": ("/who", "List everyone in this chat channel, with away status."),
    "list": ("/list", "List every chat channel you can see."),
    "whois": ("/whois <user>", "Show a user's profile plus online/away/chat channel status."),
    "invite": ("/invite <user>", "Invite a user to a members-only chat channel."),
    "uninvite": ("/uninvite <user>", "Revoke a pending invitation."),
    "grantaccess": ("/grantaccess <user>", "Directly grant a user access to this chat channel."),
    "revokeaccess": ("/revokeaccess <user>", "Revoke a user's access to this chat channel."),
    "members": ("/members", "List users with direct access to this chat channel."),
    "sysop": (
        "/sysop <reason>",
        "Page the SysOp and staff. Only they see your reason; nothing is said in the channel.",
    ),
    "mrc": (
        "/mrc [rooms|who|bbses [search]|info <bbs>|motd|stats|help [topic]|lastseen <nick>|topics|msg <nick> <text>|r <text>|register|identify|roompass|update password|send <command>|ctcp <nick> <VERSION|TIME|PING|CLIENTINFO>]",
        "Show this channel's MRC bridge, ask the MRC hub something (its reply is shown to you alone), or message an MRC user privately if you opted in.",
    ),
}

_COMMANDS: dict[str, CommandHandler] = {
    "bots": _handle_bots,
    "quit": _handle_quit,
    "mrc": _handle_mrc,
    "rooms": _handle_rooms,
    "leave": _handle_leave,
    "join": _handle_join,
    "topic": _handle_topic,
    "msg": _handle_msg,
    "private": _handle_private,
    "close": _handle_close,
    "dm": _handle_dm,
    "help": _handle_help,
    "?": _handle_help,  # terse alias (design doc) -- a genuinely
                         # distinct trigger for /help, not a second name
                         # for a command that already has one (see the
                         # removal of /query for the contrast)
    "me": _handle_me,
    "nick": _handle_nick,
    "clear": _handle_clear,
    "cls": _handle_clear,  # terse alias (design doc dogfood request) --
                            # same shape as "?" for /help just above: a
                            # genuinely distinct trigger, not a second
                            # documented name for the same command.
    "away": _handle_away,
    "timestamps": _handle_timestamps,
    "bell": _handle_bell,
    "mute": _handle_mute,
    "unmute": _handle_unmute,
    "ban": _handle_ban,
    "unban": _handle_unban,
    "kick": _handle_kick,
    "finger": _handle_finger,
    "names": _handle_names,
    "follow": _handle_follow,
    "who": _handle_who,
    "list": _handle_list,
    "whois": _handle_whois,
    "invite": _handle_invite,
    "uninvite": _handle_uninvite,
    "grantaccess": _handle_grantaccess,
    "revokeaccess": _handle_revokeaccess,
    "members": _handle_members,
    "sysop": _handle_sysop,
}


# -- Tab completion (design doc) --------------------------

# Per-command visibility predicate for completion *suggestions* only --
# deliberately a separate dict rather than widening _COMMANDS' own value
# type, so dispatch (_dispatch_command) and /help's listing need no
# changes at all. A command absent from this dict is always suggested.
# This is purely a suggestion filter, not an authorization check: the
# handlers themselves (mute_user/kick_user/etc., via ChatModerationError/
# MembershipError) remain the sole source of truth for what's actually
# allowed to run.
#
# `_requires_moderate` specifically (dogfood follow-up) is *also* now
# called directly by `_handle_kick`, as a real pre-check -- `kick_user`
# persists no state to check presence against (module docstring,
# netbbs.chat.moderation), so its own permission check alone can't be
# relied on to run *before* a presence check without either revealing
# channel membership to an unauthorized caller or (worse) running the
# presence check first, which used to leak that same information for
# free. `kick_user`'s own internal check still runs too and remains
# the actual source of truth; this one exists purely for ordering.
def _requires_moderate(db: Database, channel: Channel, user: User) -> bool:
    return has_permission(
        db, user, object_type="channel", object_id=channel.id, permission=ChannelPermission.MODERATE
    )


def _requires_manage_members(db: Database, channel: Channel, user: User) -> bool:
    return has_permission(
        db, user, object_type="channel", object_id=channel.id, permission=ChannelPermission.MANAGE_MEMBERS
    )


def _can_invite(db: Database, channel: Channel, user: User) -> bool:
    """`/invite`'s own visibility predicate is more permissive than the
    other three membership-admin commands, matching `create_invitation`'s
    real authorization exactly (design doc's opt-in) --
    unlike them, it's not gated on MANAGE_MEMBERS alone."""
    if _requires_manage_members(db, channel, user):
        return True
    return channel.allow_member_invites and is_member(db, channel, user)


def _channel_is_mrc_bridged(db: Database, channel: Channel, user: User) -> bool:
    """Issue #275: `/mrc` is only *suggested* in a channel that has an
    MRC room mapping at all (paused or not) -- read from the DB, since
    this predicate runs on the lane thread with no bridge in reach."""
    return get_mrc_mapping(db, channel) is not None


def _may_page(db: Database, channel: Channel, user: User) -> bool:
    """`/sysop` is not suggested to the people a page reaches (decision
    1377): paging yourself has no use, and the command refuses it."""
    from netbbs.staff_pages import is_page_recipient

    return not is_page_recipient(user)


_COMMAND_VISIBILITY: dict[str, Callable[[Database, Channel, User], bool]] = {
    "sysop": _may_page,
    "mrc": _channel_is_mrc_bridged,
    "rooms": _channel_is_mrc_bridged,
    "mute": _requires_moderate,
    "unmute": _requires_moderate,
    "ban": _requires_moderate,
    "unban": _requires_moderate,
    "kick": _requires_moderate,
    "invite": _can_invite,
    "uninvite": _requires_manage_members,
    "grantaccess": _requires_manage_members,
    "revokeaccess": _requires_manage_members,
}

# The commands whose first argument is a username -- distinguished by
# whether it must currently be *online* (/msg, /private -- a live
# conversation can't reach an offline account, matching those commands'
# own online_usernames() and the online refusal on send) versus any
# registered account at all (/whois, /finger -- both work for offline
# accounts too, so the *command* itself accepts any registered username
# typed in full). /invite is its own case just below -- eligible
# candidates are registered users who aren't already members.
#
# Tab-completion *suggestions* for /whois and /finger are narrower than
# what the command itself accepts, though: on a node with hundreds of
# registered users, offering every one of them from a single typed
# character is noise, not help. So completion only searches this
# channel's current roster (`_roster_usernames`, the same live source
# the status line's own online count uses) -- a user not currently in
# the channel still works if typed out in full, just without tab
# assistance for it.
#
# /msg and /private also ask a bot privately (issue #1372), so their
# completion offers, after the people, the bots that would answer this
# caller here. /whois, /finger and /invite name people only.
_ONLINE_USER_COMMAND_PREFIXES = ("/msg ", "/private ")
_ANY_USER_COMMAND_PREFIXES = ("/whois ", "/finger ")
_INVITE_COMMAND_PREFIX = "/invite "


def _private_bot_completions(db: Database, hub: ChatHub, channel: Channel) -> list[str]:
    """The bots `/msg` and `/private` can ask here (issue #1372), as Tab
    completion offers them: this node's running bots with an addressed
    grant in `channel` (`_local_bot_labels`, which `/names` and `/who`
    list), then the linked bots `channel`'s roster shows
    (`visible_roster`, which leaves out muted ones and ones the channel's
    `/bots` policy hides) whose node can answer privately, as
    `Baud.bot@Node` -- the node named as a private answer names it
    (`_answer_speaker`), quoted when it holds a space so `/msg` reads it
    back as one target. Each group is sorted case-insensitively."""
    local = sorted(_local_bot_labels(db, hub, channel), key=str.lower)
    runtime = hub.bot_runtime
    if runtime is None or runtime.link is None:
        return local
    from netbbs.link.events import CHAT_BOT_PRIVATE_CAPABILITY

    remote = set()
    for label, home in runtime.link.visible_roster(db, channel):
        if _BOT_TARGET.fullmatch(label) is None or not runtime.link.capable(home, CHAT_BOT_PRIVATE_CAPABILITY):
            continue
        name, node = link_address_parts(sanitize_text(label), sanitize_text(short_node_name(db, home)))
        if any(character.isspace() for character in node) and not node.startswith('"'):
            node = f'"{node}"'
        remote.add(f"{name}@{node}")
    return local + sorted(remote, key=str.lower)


async def _build_completer(
    lane: DatabaseLane, hub: ChatHub, presence: PresenceRegistry, channel: Channel, user: User,
    mrc_bridge: MrcBridge | None = None,
) -> Completer:
    """
    Builds one Tab-completion closure per `read_line()` call in
    `send_loop`, from the state available there -- cheap (a handful of
    string comparisons), and always reflects the actor's *current*
    permissions rather than a snapshot taken once at channel entry
    (moderator grants can change mid-session, unlike a static completer
    built once and reused).

    All matching is case-insensitive (design doc).

    `async` and `lane`-based, not `db`-based: the returned
    `completer(text)` closure is itself a plain *synchronous* callable
    (`netbbs.net.char_input.Completer`'s own contract) that `session.
    read_line` may call several times per invocation, once per Tab
    press -- it structurally cannot make a `lane.run` call itself, the
    same "callback can't await" problem `netbbs.net.picker.pick_item`'s
    `name_of`/`description_of` callbacks had. Fixed the
    same way: everything the completer might need -- which commands are
    currently visible, the full username list, current membership, and
    the bots `/msg` and `/private` can ask (`_private_bot_completions`) --
    is fetched once, eagerly, in one bundled `lane.run` call *before*
    the closure is built, and the closure itself only ever reads that
    already-fetched data. `roster_usernames` is the one exception --
    `_roster_usernames` reads `hub`'s live in-memory participant map,
    not `db`, so it's computed directly here rather than routed through
    `lane.run`, the same reasoning `_repaint_status_line` already
    applies to `presence.is_away`.
    """

    def _gather(db: Database) -> tuple[list[str], list[str], set[str], list[str]]:
        visible_commands = sorted(
            f"/{name}"
            for name in _COMMANDS
            if _COMMAND_VISIBILITY.get(name) is None or _COMMAND_VISIBILITY[name](db, channel, user)
        )
        all_users = list_users(db)
        all_usernames = [candidate.username for candidate in all_users]
        member_usernames = {candidate.username for candidate in all_users if is_member(db, channel, candidate)}
        return visible_commands, all_usernames, member_usernames, _private_bot_completions(db, hub, channel)

    visible_commands, all_usernames, member_usernames, bot_names = await lane.run(_gather)
    roster_usernames = _roster_usernames(hub, channel)

    def completer(text: str) -> list[str]:
        lower = text.lower()
        if mrc_bridge is not None and mrc_bridge.open_rooms_enabled and lower.startswith("/join mrc:"):
            fragment = lower[len("/join mrc:"):]
            return sorted("mrc:" + room for room in mrc_bridge.observed_rooms()
                          if room.lower().startswith(fragment) and not mrc_bridge.room_blocked(room))
        if mrc_bridge is not None and mrc_bridge.is_bridged(channel):
            if lower.startswith("/mrc ") and " " not in text[5:]:
                choices = {*_MRC_HUB_COMMANDS, *_MRC_SECRET_COMMANDS, "msg", "r", "ctcp", "update", "send"}
                return sorted(command for command in choices if command.startswith(lower[5:]))
            if lower.startswith("/mrc update "):
                return ["password"] if "password".startswith(lower[len("/mrc update "):]) else []
            if lower.startswith("/mrc ctcp ") and " " in text[len("/mrc ctcp "):]:
                _nick, _, fragment = text[len("/mrc ctcp "):].partition(" ")
                return [verb for verb in ("VERSION", "TIME", "PING", "CLIENTINFO") if verb.lower().startswith(fragment.lower())]
            for prefix in ("/mrc msg ", "/mrc ctcp ", "/mrc lastseen "):
                if lower.startswith(prefix) and " " not in text[len(prefix):]:
                    fragment = lower[len(prefix):]
                    names = {entry.partition("@")[0] for entry in mrc_bridge.remote_roster(channel)}
                    return sorted(name for name in names if name.lower().startswith(fragment))
            if lower.startswith("/join ") and " " not in text[6:]:
                return sorted(room for room in mrc_bridge.observed_rooms()
                              if room.lower().startswith(lower[6:]) and not mrc_bridge.room_blocked(room)
                              and (mrc_bridge.open_rooms_enabled or mrc_bridge.mapping_for_room(room) is not None))
        if text.startswith("/") and " " not in text:
            prefix = text[1:].lower()
            return sorted(name for name in visible_commands if name[1:].lower().startswith(prefix))

        for command_prefix in _ONLINE_USER_COMMAND_PREFIXES:
            rest = text[len(command_prefix) :]
            if text.lower().startswith(command_prefix) and " " not in rest:
                word = rest.lower()
                # People first, then the bots this caller can ask privately.
                people = sorted(name for name in presence.online_usernames() if name.lower().startswith(word))
                return people + [name for name in bot_names if name.lower().startswith(word)]

        for command_prefix in _ANY_USER_COMMAND_PREFIXES:
            rest = text[len(command_prefix) :]
            if text.lower().startswith(command_prefix) and " " not in rest:
                word = rest.lower()
                return sorted(name for name in roster_usernames if name.lower().startswith(word))

        rest = text[len(_INVITE_COMMAND_PREFIX) :]
        if text.lower().startswith(_INVITE_COMMAND_PREFIX) and " " not in rest:
            word = rest.lower()
            return sorted(
                name for name in all_usernames if name.lower().startswith(word) and name not in member_usernames
            )

        return []

    return completer


# -- chat status line + pinned input row (design doc) ---

# The scroll region reserves the terminal's last two rows -- the pinned
# status row, then the input row below it -- for the duration of the
# session (rows 1..height-2 scroll normally; neither reserved row ever
# does). Status above input -- originally the other way around, swapped
# so the status row's own underline sits on the
# boundary between scrollback and the pinned UI, where it actually
# reads as a divider. On the terminal's true last row (the old order)
# there was nothing below the rule to separate, so it was rendered but
# pointless.
# At least 3 rows are needed for that split to mean anything at
# all: >=1 row of actual scrolling content, plus the two reserved ones.
# Below this, both pinned rows are skipped entirely and chat behaves
# exactly as it did before either feature existed: plain, unconfined
# scrolling, no pinned input either. One combined gate, not two
# Pinned rows: shelf divider row (height - 2), status bar row (height - 1),
# and live input row (height). At least one scrolling content row is required,
# so the minimum height is 4.
_PINNED_ROWS = 3
_PINNED_UI_MIN_HEIGHT = 4

# Issue #183: styled input prompt with accent coloring and Unicode/ASCII fallback.
_INPUT_PROMPT = "> "

# Issue #194: how long _subscribe_live waits for a scrollback_snapshot
# frame to arrive via the live session's own background reader after
# subscribing, before giving up -- see _deliver_remote_scrollback_
# snapshot's own docstring for why this race exists at all. ~2 seconds
# total, generous for any real network round trip without leaving a
# caller staring at a live channel view that looks stalled.
_REMOTE_SCROLLBACK_POLL_INTERVAL_SECONDS = 0.1
_REMOTE_SCROLLBACK_POLL_ATTEMPTS = 20


#: Columns `_input_prompt` takes: its glyph and a space.
_INPUT_PROMPT_WIDTH = 2


def _input_viewport(session: Session) -> Callable[[], int]:
    """The width a chat line scrolls within (issue #926): the input row
    after the prompt, re-read on every render so a resize is followed.
    Without it a line wider than the terminal soft-wrapped on the pinned
    last row, which has no row below it, and overwrote itself."""
    return lambda: max(1, session.terminal_width - _INPUT_PROMPT_WIDTH)


def _input_prompt(accent_color: int = ACCENT_COLOR, unicode_style: bool = False) -> str:
    # U+203A, not U+276F (dogfood report: the prompt was a hollow
    # rectangle in PuTTY, and fine in Termux). Not PuTTY's own
    # limitation -- U+276F lives in Dingbats, which the bitmap and
    # legacy fonts a Windows terminal reaches for by default simply do
    # not cover, so the terminal draws the missing-glyph box. U+203A is
    # the same shape one weight lighter, sits in cp1252, and is in
    # every font that has ever shipped with Windows -- it is already
    # what every masthead breadcrumb in the product uses, on the same
    # terminals, without complaint.
    glyph = "› " if unicode_style else "> "
    return colored(glyph, fg_color=accent_color, bold=True)


def _has_remote_origin():
    """`netbbs.link.realtime_channels.has_remote_origin`, imported at call
    time. Same reasoning as `_subscribe_live`'s own lazy import: that
    module pulls in `aiohttp` through `netbbs.link.transport`, which this
    one must not require merely to be imported. Only ever called on a
    node whose `realtime_bridge` exists, which means the import already
    succeeded once at startup."""
    from netbbs.link.realtime_channels import has_remote_origin

    return has_remote_origin


def _shelf_divider(width: int, *, unicode_style: bool = False, truecolor: bool = False) -> str:
    rule_char = "─" if unicode_style else "-"
    color = 238 if truecolor else RULE_COLOR
    return colored(rule_char * width, fg_color=color)


def _own_channel_privileges(db: Database, channel: Channel, user: User) -> str | None:
    """A compact label for whatever moderator-level access `user` holds
    on `channel` -- `None` if none. A SysOp collapses to `"sysop"`
    rather than enumerating every individual bit (`has_permission`
    always passes a SysOp regardless of any actual grant row, so
    listing them out would be misleading busywork, not information);
    otherwise each `ChannelPermission` bit `user` actually holds
    (including via a local-blanket grant -- `has_permission`, not the
    literal-grant-only `get_grant`, is what correctly folds that in)
    gets its own short label."""
    if meets_level(user, SYSOP_LEVEL):
        return "sysop"
    labels = [
        label
        for permission, label in (
            (ChannelPermission.MODERATE, "mod"),
            (ChannelPermission.EDIT, "edit"),
            (ChannelPermission.MANAGE_MEMBERS, "members"),
        )
        if has_permission(db, user, object_type="channel", object_id=channel.id, permission=permission)
    ]
    return ",".join(labels) if labels else None


def _check_mute(db: Database, channel: Channel, user: User) -> str | None:
    """`None` if `user` isn't currently muted in `channel`, else the
    human-readable "indefinitely"/"until ..." text -- bundles the
    restriction check and its expiry formatting into one function so
    every call site (`_chat_loop`'s send-path checks, `_handle_me`) is
    a single `lane.run` round trip, not two."""
    restriction = is_muted(db, channel, user)
    if restriction is None and not meets_level(user, SYSOP_LEVEL):
        # Issue #1359: a Link ban reaches this node's caller while they are
        # in the channel; until they leave, it silences them like a mute.
        restriction = is_banned(db, channel, user)
    if restriction is None:
        return None
    return _restriction_until(db, restriction)


def _restriction_until(db: Database, restriction) -> str:
    """"indefinitely" or "until <time>" for a mute or ban -- whose end, for one
    imposed over Link, another node chose, so one this node cannot display
    reads "for now" instead of shutting the caller out (review of #1363)."""
    if restriction.expires_at is None:
        return "indefinitely"
    try:
        return f"until {format_for_display(restriction.expires_at, db)}"
    except ValueError:
        return "for now"


def _check_ban(db: Database, channel: Channel, user: User) -> str | None:
    """Same shape as `_check_mute`, for `_chat_loop`'s entry-time ban
    check.

    A SysOp always bypasses this (dogfood follow-up, matching `netbbs.
    moderation.roles.has_permission`'s own unconditional SysOp bypass
    for every *other* moderation check) -- without it, a self-ban or a
    ban placed by any channel moderator had no interactive recovery
    path whatsoever, not even for a SysOp: `/unban` can only be run
    from *inside* the channel by someone holding MODERATE, which is
    exactly what being banned prevents. This bypass is the emergency
    door; `_channel_restrictions_screen` (`netbbs.net.admin_flow`) is
    the ordinary one -- lets a SysOp actually see and lift the
    restriction rather than silently walking through it every time.
    """
    if meets_level(user, SYSOP_LEVEL):
        return None
    restriction = is_banned(db, channel, user)
    if restriction is None:
        return None
    return _restriction_until(db, restriction)


@dataclass
class _StatusSpan:
    """One colored run of text within a status-line field group -- e.g.
    the identity group splits into a bold `SELF_COLOR` name span (bold,
    not a "you:" label -- `SELF_COLOR` already reads as "this is you" on
    its own) -- the alias, followed by a muted " (username)" span, when
    one is set -- and a "[mod]" indicator span, concatenated with no gap
    between them so they read as one field while still each getting
    their own color.

    `core` is what the span reads as when its group is cut back to it
    alone (`_compose_status_line`), if not `text`: an alias leading the
    identity group falls back to the username, never to the alias
    standing alone (issue #843)."""

    text: str
    fg_color: int | None = None
    bold: bool = False
    core: str | None = None


# A "group" is one status-line field: a list of `_StatusSpan`s
# concatenated with no separator (see `_StatusSpan`'s own docstring for
# why a field can be more than one span). `_compose_status_line` joins
# *groups* with `_STATUS_SEPARATOR` and can drop a whole group from the
# right if the terminal is too narrow -- never splits one mid-span.
_StatusGroup = list[_StatusSpan]

_STATUS_SEPARATOR = " | "

# Characters of the channel *name* itself shown before truncating --
# not counting the "#" prefix, the "..." marker, or the "[type]" tag
# that follows. An overeager channel name was the actual root cause
# observed in practice behind identity/topic/clock getting squeezed off
# the status line entirely on an ordinary 80-column terminal (Thiesi's
# own "Test!! Hier wird getestet" channel), not just a cosmetic nicety.
_CHANNEL_NAME_DISPLAY_LIMIT = 24


def _channel_name_spans(name: str, *, accent: int) -> list[_StatusSpan]:
    """The channel-name portion of the status line's channel group,
    truncating a name over `_CHANNEL_NAME_DISPLAY_LIMIT` and marking the
    cut with a separately `MUTED_COLOR`-ed "..." -- the same "this is
    the display adding something, not part of the real content" color
    every other status-line decoration already uses (the mute/away
    parenthetical text, the online-count's own connective words), so it
    reads unambiguously as a shortening marker rather than three literal
    dots someone typed into the channel's actual name."""
    sanitized = sanitize_text(name)
    if len(sanitized) <= _CHANNEL_NAME_DISPLAY_LIMIT:
        return [_StatusSpan(f"#{sanitized}", fg_color=accent, bold=True)]
    return [
        _StatusSpan(f"#{sanitized[:_CHANNEL_NAME_DISPLAY_LIMIT]}", fg_color=accent, bold=True),
        _StatusSpan("...", fg_color=MUTED_COLOR),
    ]


def _render_chat_status_line(
    db: Database, hub: ChatHub, presence: PresenceRegistry, channel: Channel, user: User,
    mrc_presence: tuple[int | None, bool] | None = None,
) -> list[_StatusGroup]:
    """
    The status line's content, as an ordered list of colored field
    groups (composed/truncated/backgrounded by the caller). Each field
    gets its own distinct foreground color rather than sharing one --
    the channel name, its `[PUBLIC]`/`[INVITE]`/`[HIDDEN]` type, the topic,
    and this user's own moderator/SysOp badge are all visually distinct
    categories, not one undifferentiated run of text.

    Groups are ordered most- to least-important on purpose, not
    alphabetically or by "how it's stored": `_compose_status_line` (the
    caller) drops whole groups from the *right* on a too-narrow
    terminal, so whichever group is listed last here is what silently
    disappears first -- the clock, then this user's own identity/
    privileges/mute state, then the topic, while the channel name and
    live counts always survive. Away state is deliberately *not* one of
    these rendered indicator groups -- `_repaint_status_line` gives the
    whole composed row a solid background band by default and drops it
    specifically when the viewer is away (a deliberately quieter,
    background-less look for "I've stepped back"), so there is nothing
    here to drop or truncate for it. A channel bridged to an MRC room
    (issue #275) gets an `[MRC]` span beside its type, read from the DB
    mapping. The event loop supplies an immutable remote-count snapshot;
    this worker never reaches into the live bridge. Local away counts are
    explicitly local; the hub's roster does not report remote away flags. Still deliberately *not* included: any per-channel
    "linked vs. local" origin marker.

    The clock forces a bare `%H:%M` (`override_format`), not the
    node-configured display format `format_for_display` would otherwise
    use elsewhere (e.g. scrollback timestamps) -- that format normally
    includes the full date, sensible for a timestamp attached to one
    specific past event, but wasted width on a bar that's redrawn
    continuously and only ever shows *right now*. Still honors the
    node's configured timezone, which `override_format` alone doesn't
    affect (see that parameter's own resolution order).

    Dispatched as one bundled `lane.run` call by `_repaint_status_line`
    -- this whole function runs on the lane's worker
    thread, so every read here (`get_nick`, `_own_channel_privileges`,
    `is_muted`, `format_for_display`) stays a plain synchronous call.

    Re-fetches `channel` fresh via `_fresh_channel` (by `channel_id`) rather than
    trusting the frozen snapshot passed in -- the same reasoning
    `_live_send_refusal` applies: `_chat_loop` holds one `channel` snapshot for
    the session's whole lifetime, so without this, a topic changed via
    `/topic` mid-session would never appear here until the channel was
    re-joined, even though `/topic` with no arguments (which already
    re-fetches) shows it correctly right away.
    """
    channel = _fresh_channel(db, channel) or channel
    channel_type = "INVITE" if channel.members_only else ("HIDDEN" if channel.hidden else "PUBLIC")
    accent = effective_accent_color_256(db)
    header = effective_header_color_256(db)

    roster = _roster_usernames(hub, channel)
    online_count = hub.participant_count(channel.name)
    away_count = sum(1 for username in roster if presence.is_away(username))
    bot_count = len(_local_bot_labels(db, hub, channel))
    if hub.bot_runtime is not None and hub.bot_runtime.link is not None:
        bot_count += len(hub.bot_runtime.link.visible_roster(db, channel))

    groups: list[_StatusGroup] = [
        [
            *_channel_name_spans(channel.name, accent=accent),
            _StatusSpan(f"[{channel_type}]", fg_color=CHANNEL_TYPE_COLOR, bold=True),
        ],
        [
            _StatusSpan(str(online_count), fg_color=header, bold=True),
            _StatusSpan(" online (", fg_color=MUTED_COLOR),
            _StatusSpan(str(away_count), fg_color=header, bold=True),
            _StatusSpan(" away)", fg_color=MUTED_COLOR),
        ],
    ]

    if bot_count:
        groups[1].append(_StatusSpan(f" ({bot_count} bot{'s' if bot_count != 1 else ''})", fg_color=MUTED_COLOR))

    mrc_mapping = get_mrc_mapping(db, channel)
    if mrc_mapping is not None and mrc_mapping.active:
        groups[0].append(_StatusSpan("[MRC]", fg_color=CHANNEL_TYPE_COLOR, bold=True))
        if mrc_mapping.is_open_room:
            groups[0] = [*_channel_name_spans(mrc_mapping.room, accent=accent),
                         _StatusSpan("[MRC]", fg_color=CHANNEL_TYPE_COLOR, bold=True)]
        groups[1][1] = _StatusSpan(" here (", fg_color=MUTED_COLOR)
        count, fresh = mrc_presence if mrc_presence is not None else (None, False)
        remote = f"{count if count is not None else '?'} MRC" + (" (stale)" if count is not None and not fresh else "")
        groups.insert(2, [_StatusSpan(remote, fg_color=header if fresh else MUTED_COLOR, bold=fresh)])

    topic_text = channel.topic or channel.description
    if topic_text:
        groups.append([_StatusSpan(f'"{sanitize_text(topic_text)}"', fg_color=TOPIC_COLOR, bold=True)])

    nick = get_nick(db, user)
    # `alias (username)`, as the stream shows it: the parentheses hold the
    # account (issue #899), so `alice (Quill)` would read backwards.
    if nick:
        identity: _StatusGroup = [
            _StatusSpan(
                sanitize_text(nick), fg_color=SELF_COLOR, bold=True, core=sanitize_text(user.username)
            ),
            _StatusSpan(account_suffix(sanitize_text(user.username)), fg_color=MUTED_COLOR),
        ]
    else:
        identity = [_StatusSpan(sanitize_text(user.username), fg_color=SELF_COLOR, bold=True)]

    privileges = _own_channel_privileges(db, channel, user)
    if privileges is not None:
        identity.append(_StatusSpan(f"[{privileges}]", fg_color=PRIVILEGE_COLOR, bold=True))

    until = _check_mute(db, channel, user)
    if until is not None:
        label = "muted" if until == "indefinitely" else f"muted {until}"
        identity.append(_StatusSpan(f"[{label}]", fg_color=MUTED_COLOR))
    groups.append(identity)

    groups.append(
        [_StatusSpan(format_for_display(utc_now_iso(), db, override_format="%H:%M"), fg_color=MUTED_COLOR)]
    )
    return groups


def _compose_status_line(groups: list[_StatusGroup], width: int, *, active: bool = False) -> str:
    """
    Joins `groups` with a dim `_STATUS_SEPARATOR`, dropping whole groups
    from the right when the terminal is too narrow to fit them all --
    the same "least-important field disappears first" priority order
    `_render_chat_status_line`'s own field ordering establishes, now
    applied per-group instead of a raw character `truncate()`, which
    could land mid-field. A group that doesn't fit in full first falls
    back to just its own first span (a bare channel name, a bare
    username) before being dropped outright -- see the fallback branch
    below for why.

    `active` -- set by `_repaint_status_line` from the viewer's own away
    state, not a field this function decides on its own -- controls the
    row's whole look, not any one field's color (Thiesi's own explicit
    choice: literal per-field foreground colors, one flat background for
    the whole bar, not reverse video swapping fg/bg per span):

    - active (the default look, i.e. not away): every span keeps its own
      `fg_color` and additionally gets `STATUS_BAR_BACKGROUND` as a
      shared `bg_color`, including the separators and the trailing
      padding, so the whole row reads as one continuous colored band —
      no underline, since the background band itself already marks the
      row's boundary.
    - not active (away): no background at all -- literal per-field
      foreground color on the terminal's own default background,
      substituting a continuous underline (again spanning separators and
      padding) as the row's boundary marker instead, since there's no
      background band to serve that purpose. A deliberately quieter look
      standing in for an inline `[away]` tag, so there's nothing further
      to render or drop for it in the field groups themselves.
    """
    background = STATUS_BAR_BACKGROUND if active else None
    underline = not active

    kept: list[_StatusGroup] = []
    running = 0
    for group in groups:
        sep_len = len(_STATUS_SEPARATOR) if kept else 0
        text = "".join(span.text for span in group)
        if running + sep_len + len(text) <= width:
            running += sep_len + len(text)
            kept.append(group)
            continue

        # The full group doesn't fit. For a multi-span group, its first
        # span alone is still meaningful on its own -- a bare channel
        # name without its "[PUBLIC]" tag, a bare username without a nick
        # or mod badge -- unlike the group as a whole, which was built
        # to read as one unit. Try that core span before dropping the
        # group entirely: a user's own identity in particular must
        # never vanish from their own status bar just because a long
        # nickname or badge pushed the line over budget -- reported by
        # Thiesi as "setting a nickname made my name disappear entirely".
        if len(group) > 1:
            core = group[0] if group[0].core is None else replace(group[0], text=group[0].core, core=None)
            if running + sep_len + len(core.text) <= width:
                running += sep_len + len(core.text)
                kept.append([core])
                continue

        break

    if not kept:
        # Not even the first (most important) group fits -- fall back to
        # a raw character truncation of just that one.
        only = truncate("".join(span.text for span in groups[0]), width) if groups else ""
        return colored(only, bg_color=background, underline=underline)

    rendered: list[str] = []
    for index, group in enumerate(kept):
        if index > 0:
            rendered.append(
                colored(_STATUS_SEPARATOR, fg_color=MUTED_COLOR, bg_color=background, underline=underline)
            )
        for span in group:
            rendered.append(
                colored(span.text, fg_color=span.fg_color, bg_color=background, bold=span.bold, underline=underline)
            )
    pad = width - running
    if pad > 0:
        rendered.append(colored(" " * pad, bg_color=background, underline=underline))
    return "".join(rendered)


async def _repaint_status_line(
    session: Session, lane: DatabaseLane, hub: ChatHub, presence: PresenceRegistry, channel: Channel, user: User,
    *, unicode_style: bool = False, truecolor: bool = False, mrc_bridge: MrcBridge | None = None,
) -> None:
    """
    Redraws the pinned status row in place, leaving the user's own
    in-progress input line untouched (design doc). Also paints the
    shelf divider directly above it (GitHub issue #183).
    """
    height = session.terminal_height
    if height < _PINNED_UI_MIN_HEIGHT:
        return
    snapshot = mrc_bridge.room_presence(channel) if mrc_bridge is not None else None
    groups = await lane.run(_render_chat_status_line, hub, presence, channel, user, mrc_presence=snapshot)
    line = _compose_status_line(groups, session.terminal_width, active=not presence.is_away(user.username))
    shelf = _shelf_divider(session.terminal_width, unicode_style=unicode_style, truecolor=truecolor)
    await session.write(
        save_cursor()
        + set_scroll_region(1, height - _PINNED_ROWS)
        + move_cursor(height - 2, 1)
        + clear_line()
        + shelf
        + move_cursor(height - 1, 1)
        + clear_line()
        + line
        + restore_cursor()
    )


async def _repaint_input_row(
    session: Session, live_buffer: LiveInputBuffer, height: int,
    *, accent_color: int = ACCENT_COLOR, unicode_style: bool = False,
) -> None:
    """
    Redraws the pinned input row in place from `live_buffer`'s current
    text/cursor (design doc). Shows styled input prompt (GitHub issue #183).

    The text is drawn by the line editor's own window (issue #926): the
    same stretch of a long line around the cursor, with the same `<`/`>`
    markers, and the cursor left where the next keystroke acts. It used to
    draw the head of the line and, for one wider than the row, leave the
    cursor at the right edge, away from the edit position. A read that
    does not scroll gets a window of its own, so both are drawn one way.
    """
    if height < _PINNED_UI_MIN_HEIGHT:
        return
    scroll_bottom = height - _PINNED_ROWS
    input_row = height
    prompt_str = _input_prompt(accent_color=accent_color, unicode_style=unicode_style)
    avail = _input_viewport(session)()
    window = live_buffer.window if live_buffer.window is not None else LineViewport(avail)
    window.resize(avail)
    await session.write(
        set_scroll_region(1, scroll_bottom) + move_cursor(input_row, 1) + clear_line() + prompt_str
    )
    window.at_left_edge()
    await window.render(session.write, list(live_buffer.text), live_buffer.cursor)


async def _print_and_redraw_input(
    session: Session, text: str, live_buffer: LiveInputBuffer, height: int,
    *, accent_color: int = ACCENT_COLOR, unicode_style: bool = False,
) -> None:
    """
    Print `text` as a new line into the scrolling content region, then
    redraw the pinned input row immediately below it (design doc).
    """
    if height < _PINNED_UI_MIN_HEIGHT:
        return
    scroll_bottom = height - _PINNED_ROWS
    transcript = getattr(session, "line_transcript", None)
    if transcript is not None:
        transcript.append(text)
    wrapped = wrap_terminal_text(text, session.terminal_width)
    await session.write(
        set_scroll_region(1, scroll_bottom)
        + move_cursor(scroll_bottom, 1)
        + wrapped
        + "\r\n"
    )
    await _repaint_input_row(
        session, live_buffer, height, accent_color=accent_color, unicode_style=unicode_style
    )


async def _print_candidates_and_redraw_input(
    session: Session, live_buffer: LiveInputBuffer, height: int,
    candidates: Sequence[str], line_text: str, cursor: int,
    *, accent_color: int = ACCENT_COLOR, unicode_style: bool = False,
) -> None:
    """
    `apply_tab_completion`'s `list_candidates` hook (design doc)
    for chat's pinned input row.
    """
    live_buffer.update(list(line_text), cursor)
    await _print_and_redraw_input(
        session, "  ".join(candidates), live_buffer, height,
        accent_color=accent_color, unicode_style=unicode_style,
    )


async def _enter_content_region(session: Session, height: int) -> None:
    """
    Repositions the cursor into the scrolling content region's bottom row.
    """
    if height < _PINNED_UI_MIN_HEIGHT:
        return
    scroll_bottom = height - _PINNED_ROWS
    await session.write(set_scroll_region(1, scroll_bottom) + move_cursor(scroll_bottom, 1))


# How many lines a chat keeps to draw again after a resize: more than the
# tallest terminal shows, so a maximized window fills from history.
_TRANSCRIPT_LINES = 500

# Everything in a recorded line that is not text or colour: cursor moves,
# clears and the bell. Drawn again, they would move the cursor, wipe the
# screen (a heading drawn with redraw-in-place starts with a clear) or ring.
_REPLAY_CONTROLS = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-ln-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[78]|\x07"
)


def _transcript_rows(session: Session) -> list[str]:
    """Every kept line as screen rows at the terminal's current width, oldest
    first -- what the scrolled-back view pages through."""
    width = session.terminal_width
    rows: list[str] = []
    for text in getattr(session, "line_transcript", None) or ():
        rows.extend(wrap_terminal_text(_REPLAY_CONTROLS.sub("", text), width).split("\r\n"))
    return rows


@dataclass
class _ScrollView:
    """How far the chat area is scrolled back from the newest line (issue
    #1281 follow-up). At 0 the chat is live. Scrolled back, the area holds
    still -- a terminal's own scrollback jumps to the bottom with the next
    redraw, a second later at most -- and new lines are kept and counted
    instead of drawn, until PgDn reaches the newest again, Esc, or the
    caller sends a line."""

    offset: int = 0  # rows between the newest and the bottom of the view
    unseen: int = 0  # lines that arrived while scrolled back
    height: int = 0
    width: int = 0

    def area(self, height: int) -> int:
        """Rows of history the view shows: the chat area less its last row,
        which says where the view is."""
        return height - _PINNED_ROWS - 1

    def scroll(self, session: Session, height: int, *, up: bool) -> bool:
        """One page up or down; whether the view moved."""
        area = self.area(height)
        if area < 2:
            return False
        rows = len(_transcript_rows(session))
        step = area - 1  # one row of overlap, so the eye keeps its place
        limit = max(0, rows - area)
        new = min(limit, self.offset + step) if up else max(0, self.offset - step)
        moved = new != self.offset
        self.offset, self.height, self.width = new, height, session.terminal_width
        return moved

    def hold(self, session: Session, text: str) -> None:
        """A line arriving while scrolled back: kept, counted, and the view
        moved up by its rows so what is on screen stays put."""
        transcript = getattr(session, "line_transcript", None)
        if transcript is not None:
            transcript.append(text)
        self.offset += len(wrap_terminal_text(_REPLAY_CONTROLS.sub("", text), session.terminal_width).split("\r\n"))
        self.unseen += 1


def _scrolled_frame(session: Session, view: _ScrollView, height: int, *, unicode_style: bool) -> str:
    """The chat area drawn scrolled back: the kept rows `view.offset` above
    the newest, and on its last row where the view is and how to leave."""
    if height < _PINNED_UI_MIN_HEIGHT:
        return ""
    rows = _transcript_rows(session)
    area = view.area(height)
    end = max(0, len(rows) - view.offset)
    window = rows[max(0, end - area):end]
    out = set_scroll_region(1, height - _PINNED_ROWS)
    for index in range(area):
        row = index - (area - len(window))
        out += move_cursor(index + 1, 1) + clear_line() + (window[row] if row >= 0 else "")
    dot = " · " if unicode_style else ", "
    note = f"{view.offset} line{'s' if view.offset != 1 else ''} back"
    if view.unseen:
        note += f"{dot}{view.unseen} new"
    note += f"{dot}PgDn newer{dot}Esc live"
    out += move_cursor(area + 1, 1) + clear_line() + footer_rule(
        note, width=block_width(session.terminal_width), unicode_style=unicode_style,
    )
    return out


def _live_frame(session: Session, height: int) -> str:
    """The chat area redrawn at its newest lines, the way a resize does."""
    if height < _PINNED_UI_MIN_HEIGHT:
        return ""
    scroll_bottom = height - _PINNED_ROWS
    out = set_scroll_region(1, scroll_bottom)
    for row in range(1, scroll_bottom + 1):
        out += move_cursor(row, 1) + clear_line()
    return out + move_cursor(scroll_bottom, 1) + _replay_transcript(session, scroll_bottom - 1)


def _new_transcript() -> deque[str]:
    return deque(maxlen=_TRANSCRIPT_LINES)


def _replay_transcript(session: Session, rows: int) -> str:
    """The newest of the chat's recorded lines that fit in `rows`,
    wrapped at the terminal's current width, each ending in CRLF.

    Written where the next line would go, they scroll into place the same
    way the lines did when they first arrived. A resize clears the screen
    to rebuild the pinned rows; without this the conversation above them
    was lost, and a caller who maximized the window saw an empty chat."""
    transcript = getattr(session, "line_transcript", None)
    if not transcript or rows < 1:
        return ""
    width = session.terminal_width
    shown: list[str] = []
    for text in reversed(transcript):
        cleaned = _REPLAY_CONTROLS.sub("", text)
        shown[:0] = wrap_terminal_text(cleaned, width).split("\r\n")
        if len(shown) >= rows:
            break
    return "".join(row + "\r\n" for row in shown[-rows:])


@dataclass
class _PinnedUIState:
    """
    Whether the pinned status/input rows are currently active for one
    chat session (GitHub issue #46).

    `_chat_loop` used to decide this once, at channel entry, and trust
    that decision for the rest of the session -- but Telnet NAWS, SSH
    PTY resize, and the web transport's `resize` event can all update
    `session.terminal_height` at any point afterward, and the pinned-
    row helpers (`_repaint_input_row`/`_print_and_redraw_input`/
    `_enter_content_region`) construct a scroll region from whatever
    height they're handed with no validation of their own -- shrinking
    below `_PINNED_UI_MIN_HEIGHT` mid-session made `height - 2` reach
    zero or negative, and `netbbs.rendering.set_scroll_region` raises
    `ValueError` on an invalid region, terminating the session.

    `sync()` re-derives the current answer from `session.terminal_height`
    every time it's called and performs whichever one-time transition
    is needed the moment the threshold is crossed -- normal-to-too-short
    hands the whole screen back before any helper above would compute
    an impossible region; too-short-to-normal re-establishes the region
    and repaints both pinned rows from scratch, since nothing has kept
    them up to date while inactive. Every call site that used to read a
    fixed `pinned_ui_enabled` local now calls `sync()` instead, always
    under `_chat_loop`'s shared lock -- both because the transition's
    own writes must never interleave with a concurrent one, and because
    `receive_loop`/`send_loop` must always agree on which regime is
    currently active rather than each independently guessing from a
    possibly-stale read of `terminal_height`.

    A dogfood report (GitHub issue tracker, real SysOp reproduction)
    found the gap this only-on-threshold-crossing check originally left:
    resizing *within* the pinned-UI-active range (e.g. 24 rows to 40,
    both above `_PINNED_UI_MIN_HEIGHT`) never re-triggered the `if`
    block at all, since `now_active` stayed `True` throughout. The
    pinned status/input rows were still redrawn (every other call site's
    own periodic repaint re-issues `set_scroll_region` from whatever
    height it's handed), but always at the *new* row position -- nothing
    ever cleared the *old* one. On a grow, that stale row simply became
    ordinary content sitting in the middle of the now-taller scrollable
    area, covering real chat until enough new lines scrolled past it.
    `last_height` tracks the height `sync()` last actually saw, so a
    plain in-range resize gets the exact same clear-and-repaint treatment
    a threshold crossing already does, rather than a different, lesser
    one invented just for this case.
    """

    active: bool
    last_height: int | None = None
    accent_color: int = ACCENT_COLOR
    unicode_style: bool = False
    truecolor: bool = False
    mrc_bridge: MrcBridge | None = None

    async def sync(
        self,
        session: Session,
        lane: DatabaseLane,
        hub: ChatHub,
        presence: PresenceRegistry,
        channel: Channel,
        user: User,
        live_buffer: LiveInputBuffer,
    ) -> int | None:
        height = session.terminal_height
        now_active = height >= _PINNED_UI_MIN_HEIGHT
        resized_in_place = now_active and self.active and height != self.last_height
        if now_active != self.active or resized_in_place:
            if now_active:
                scroll_bottom = height - _PINNED_ROWS
                await session.write(
                    clear_screen() + set_scroll_region(1, scroll_bottom)
                    + move_cursor(scroll_bottom, 1) + _replay_transcript(session, scroll_bottom - 1)
                )
                await _repaint_status_line(
                    session, lane, hub, presence, channel, user,
                    unicode_style=self.unicode_style, truecolor=self.truecolor,
                    mrc_bridge=self.mrc_bridge,
                )
                await _repaint_input_row(
                    session, live_buffer, height,
                    accent_color=self.accent_color, unicode_style=self.unicode_style,
                )
            else:
                await session.write(
                    reset_scroll_region() + clear_screen() + move_cursor(height, 1)
                    + _replay_transcript(session, height - 1)
                )
            self.active = now_active
        self.last_height = height
        # Return the same validated height used for this state transition.
        # A transport resize may update ``session.terminal_height`` while the
        # repaint above is awaiting database-backed status data; callers must
        # not combine this decision with that newer, unchecked value.
        return height if self.active else None


def _seconds_until_next_minute(current: datetime.datetime) -> float:
    """Seconds remaining until `current`'s wall-clock minute rolls
    over -- `_clock_loop`'s own scheduling math, factored out as a pure
    function the same way `netbbs.net.daybreak._seconds_until_next_
    local_midnight` is, so the arithmetic is directly testable without
    driving the loop itself. No timezone conversion needed here (unlike
    daybreak's midnight math): every real IANA zone's UTC offset is a
    whole number of minutes, so the instant a minute rolls over is the
    same regardless of which zone the status line happens to be
    displaying it in -- only the displayed digits differ, not the
    timing."""
    return 60 - current.second - current.microsecond / 1_000_000


async def _clock_loop(
    session: Session,
    lane: DatabaseLane,
    hub: ChatHub,
    presence: PresenceRegistry,
    channel: Channel,
    user: User,
    lock: asyncio.Lock,
    *,
    unicode_style: bool = False,
    truecolor: bool = False,
    mrc_bridge: MrcBridge | None = None,
    now: Callable[[], datetime.datetime] = lambda: datetime.datetime.now(datetime.timezone.utc),
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """
    Repaints the clock on minute boundaries. An MRC room also refreshes
    its roster snapshot every five seconds without writing chat notices.
    """
    while True:
        interval = _seconds_until_next_minute(now())
        await sleep(min(interval, 5.0) if mrc_bridge is not None and mrc_bridge.is_bridged(channel) else interval)
        async with lock:
            await _repaint_status_line(
                session, lane, hub, presence, channel, user,
                unicode_style=unicode_style, truecolor=truecolor,
                mrc_bridge=mrc_bridge,
            )


@records_activity(lambda args: args["channel"].name)
async def _chat_loop(
    session: Session,
    lane: DatabaseLane,
    hub: ChatHub,
    presence: PresenceRegistry,
    mailbox: MessageMailbox,
    history: InputHistory,
    channel: Channel,
    user: User,
    *,
    session_registry: ActiveSessionRegistry | None = None,
    link_context: LinkContext | None = None,
    direct_invites: DirectChatInvites | None = None,
    mrc_bridge: MrcBridge | None = None,
    mrc_session_state: dict | None = None,
) -> ChatAction:
    """
    Real-time chat within `channel`, until the user types /quit, /leave,
    /join, or /dm — returns a `ChatAction` telling `browse_channels` what
    to do next (exit to the main menu, return to the channel picker,
    jump straight into another channel, or enter an exclusive direct
    chat after this channel has fully unwound) rather than just ending. A kick/
    ban or a dropped connection (`receive_task` finishing instead of
    `send_task`) always resolves to `_Quit()`; the channel closing under
    the caller (`ChatHub.close_channel`, issue #716) to `_ToPicker()`.

    The core architectural piece this needed, which nothing before it in
    the codebase did: a session has to be able to *receive* a broadcast
    message from another user's session while it's sitting idle waiting
    for its *own* next line of input. Solved by running two concurrent
    asyncio tasks — one reading lines from this user, one draining a
    per-participant queue of incoming broadcasts (see `netbbs.chat.hub.
    ChatHub`) — and stopping, with cleanup, as soon as either one
    finishes: the user typing /quit, or the connection dropping out from
    under either task. A third task, `clock_loop`, repaints the pinned
    status row once a minute so its clock keeps advancing even in an
    idle session — deliberately not part of that same stop-on-first-
    finish pair, since it never legitimately "finishes" on its own (see
    its own docstring).

    Both tasks can call `session.write()`/`write_line()` concurrently
    (`send_loop` writes the sender's own self-colored message directly;
    `receive_loop` writes whatever arrives from other participants) —
    this is safe: `TelnetSession.write()` buffers its bytes with a single
    synchronous `self._writer.write()` call before ever `await`ing
    `drain()`, so one logical message can never be interleaved
    mid-write by the other task. The only effect of the two tasks racing
    is which complete message lands on the wire first, which is exactly
    the ordering ambiguity any real-time chat already has (you might see
    someone else's message arrive while still composing your own).

    Character-mode input (server-driven echo, working Backspace, no more
    `^M` instead of a newline) landed in `netbbs.net.telnet` after real
    testing surfaced the problems client-side line editing was causing —
    an earlier version of this docstring described that as still
    deferred; it isn't anymore. Cursor-addressable editing (Left/Right/
    Home/End/Delete/Insert) and Up/Down command-history recall (`history`
    — design doc) landed later still, once retyping a
    long `/mute`/`/ban` reason from scratch each time turned out to be
    genuinely painful in practice. An incoming message can still land
    mid-typing and interleave visually with a user's own in-progress
    line, same as classic line-mode chat tools (Unix `talk`, `wall`)
    always had — that's a receive-vs-send-task race (see below), a
    different problem from line editing, and still out of scope.

    Scrollback (design doc) is replayed here, before the
    "Joined" line, using whatever was persisted *before* this join —
    this join's own event is recorded immediately after, so it's part of
    the next person's replay, not this one's.

    `link_context` (design doc, issue #91): after a self-authored message
    is recorded (`send_loop`'s own `record_message` call), queues a
    `channel_message` Link event for it via `netbbs.link.channels.
    queue_channel_message_if_linked` when `channel` is Linked — mirrors
    `netbbs.net.board_flow._compose_new_post`'s own `queue_board_post_
    if_linked` call exactly: fire-and-forget, no separate success/failure
    message shown to the user (the local send already got its own
    confirmation), the actual outbound push/its own failure handling
    living entirely in `netbbs.link.sync`'s existing background loop, not
    here. `None` (Link disabled, or a caller that bypasses `netbbs.net.
    login_flow.handle_session`'s real Link wiring) means a message sent
    here simply never propagates over Link, same as before this issue.

    Checked once, here, before doing anything else (design doc §13):
    an unexpired ban means the user never enters
    the loop at all. Mute has no equivalent join-time check — a muted
    user can still read, just not send (enforced in `send_loop`).

    A pinned status row, and a pinned input row just below it (design
    doc; see `_repaint_status_line`/
    `_repaint_input_row`), occupy the terminal's last two lines for the
    duration of the session, via a VT100 scroll region — everything
    above them, including the scrollback replay and "Joined" line
    below, scrolls normally within the shrunk region. Setting that
    region moves the real terminal cursor to its home position as an
    unavoidable side effect of the escape sequence itself, so entry
    clears the screen first — a deliberate, visible transition into
    chat, not previously true (chat used to just continue printing
    inline below whatever screen preceded it). Skipped entirely on a
    too-short terminal (`_PINNED_UI_MIN_HEIGHT`), which degrades to
    exactly the old, unconfined scrolling behavior with no pinned input
    row either.

    `live_buffer`/`lock` (design doc) are constructed
    unconditionally, even when the pinned UI itself is disabled for
    this session -- passed to every `read_line()` call regardless, so
    `receive_loop`'s own conditional logic doesn't need a second,
    parallel "were these even created" check. When the pinned UI is
    off, `lock` is simply never contended (`receive_loop` never
    acquires it either in that case), so this costs nothing.

    `lane`, not `db`: both `send_loop`/`receive_loop`
    dispatch concurrently through this same lane -- safe by
    construction, the identical property that already lets two
    different *sessions* share one lane (`DatabaseLane`'s own single
    worker thread plus bounded semaphore backpressure doesn't
    distinguish which coroutine submitted a job).
    """
    until = await lane.run(_check_ban, channel, user)
    if until is not None:
        announce(session, f"You are banned from this channel ({until}).", tone="muted")
        return _Quit()

    if mrc_bridge is not None:
        # Issue #300, decided here and nowhere else atomically: no await
        # between this check and `hub.join`, so two sessions of one
        # account cannot both pass for two rooms, and a room the SysOp
        # blocked after it was opened admits nobody. The picker and
        # `/join` run the same checks earlier for a friendlier refusal.
        mapping = mrc_bridge.mapping_for(channel)
        if mapping is None and is_open_room_name(channel.name):
            # Retired between being picked and being entered.
            announce(session, f"{channel.name} was retired just now; pick another room.", tone="muted")
            return _ToPicker()
        if mapping is not None and mapping.is_open_room and mrc_bridge.room_blocked(mapping.room):
            announce(session, f"The SysOp has blocked MRC room #{mapping.room} on this node.", tone="muted")
            return _ToPicker()
        allowed, denial_message = _mrc_identity_check(mrc_bridge, channel, user)
        if not allowed:
            announce(session, denial_message, tone="muted")
            return _ToPicker()
        if mapping is not None:
            mrc_bridge.note_entry(channel)

    participant_id = ParticipantId(username=user.username, session_key=id(session))
    if mrc_bridge is not None:
        # Issue #377: what the hub may be told about this caller (the
        # bridge and the SysOp's switches decide what leaves). Noted on
        # every entry, bridged or not, and *before* the ChatHub join makes
        # this session visible: a reconciliation running during the awaits
        # below would otherwise announce the caller with no facts, or a
        # previous session's.
        mrc_bridge.note_caller(
            user.username, address=getattr(session, "peer_address", None),
            width=int(getattr(session, "terminal_width", 80) or 80),
            height=int(getattr(session, "terminal_height", 24) or 24), level=int(user.user_level),
        )
    queue = hub.join(channel.name, participant_id)
    # Issue #1625: settings that shut this caller out reach them at once.
    visit = begin_visit(
        session, lane.path, lambda db: _live_send_refusal(db, channel, user),
        put_out=lambda reason: hub.put_out(channel.name, participant_id, reason),
    )
    # Issue #716: set when this channel was closed under the caller, which
    # sends them back to the channel list rather than out of chat. `leaves`:
    # the others are told they left, which a channel that is gone owes nobody.
    closed = {"closed": False, "leaves": True}
    # Whether Link peers were told this caller joined, so they are told of a
    # leave only then (a close before the join announcement owes them none).
    announced = {"live_join": False}
    # Design doc §8.10.2, issue #148: the live real-time subscribe
    # attempt (started below, once this channel's join is fully set up)
    # is a background task, not awaited inline -- same "ancillary task
    # alongside receive/send" shape `clock_task` already uses, since a
    # first-ever dial to a linked channel's origin can take real network
    # time and must never delay entering the channel itself. Declared
    # here, before the try, so the `finally` block always has a defined
    # name to check even if something raises before task creation.
    live_subscribe_task: asyncio.Task | None = None
    live_session_holder: dict[str, object] = {"session": None}
    # This try starts immediately after hub.join(), not
    # just around the receive/send-task wait below -- scrollback replay
    # and the initial join broadcast/status-line paint between here and
    # task creation cross real lane.run() round trips, so a
    # cancellation landing in that window needs the same finally-block
    # hub.leave() cleanup as one landing in the wait() below (that
    pinned_ui: _PinnedUIState | None = None
    try:
        live_buffer = LiveInputBuffer()
        lock = asyncio.Lock()
        unicode_style = await lane.run(unicode_style_enabled, user)
        truecolor = await lane.run(lambda db: effective_truecolor(session, db, user))
        accent_color = await lane.run(effective_accent_color_256)
        initial_height = session.terminal_height
        pinned_ui_enabled = initial_height >= _PINNED_UI_MIN_HEIGHT
        pinned_ui = _PinnedUIState(
            active=pinned_ui_enabled,
            last_height=initial_height,
            accent_color=accent_color,
            unicode_style=unicode_style,
            truecolor=truecolor,
            mrc_bridge=mrc_bridge,
        )
        session.line_transcript = _new_transcript()
        if pinned_ui_enabled:
            await session.write(clear_screen() + set_scroll_region(1, initial_height - _PINNED_ROWS))

        safe_channel_name = sanitize_text(channel.name)
        channel_label = colored(f"#{safe_channel_name}", fg_color=accent_color, bold=True)
        quit_hint = menu_key("/quit", " to leave")

        collapsed = await lane.run(breadcrumb_collapsed_enabled, user)
        heading = screen_title(
            f"#{safe_channel_name}",
            breadcrumb=crumbs(session),
            subtitle=sanitize_text(channel.topic or channel.description or "Live conversation"),
            width=session.terminal_width,
            clear=await lane.run(redraw_in_place_enabled, user),
            unicode_style=unicode_style, collapsed=collapsed,
            header_color=await lane.run(effective_header_color_256),
        node_name_gradient=session.node_name_gradient)
        await session.write_line(f"\r\n{heading}")
        # The gates this channel applies, named under its title (issue #1105).
        for reader in await lane.run(_bot_readers, hub, channel):
            await session.write_line(_bot_notice_line(BotNotice(f"{reader} reads this channel.")))
        gates_note = gates_line(
            await lane.run(resource_gates, channel), width=session.terminal_width, unicode_style=unicode_style,
            ellipsis=ellipsis_for(session, unicode_style=unicode_style),
        )
        if gates_note:
            await session.write_line(gates_note)

        scrollback = await lane.run(get_scrollback, channel)
        rendered_scrollback = await lane.run(
            _render_all_scrollback, channel, user, scrollback, width=session.terminal_width,
        )
        if rendered_scrollback:
            await session.write_line(f"\r\n{badge('HISTORY')} " + colored("Recent channel activity", fg_color=MUTED_COLOR))
            for entry in rendered_scrollback:
                for line in _rendered_lines(entry):
                    await session.write_line(line)
            # Even bounded persistence is a different
            # promise than pure ephemeral chat — worth surfacing explicitly
            # rather than leaving as an internal implementation detail.
            await session.write_line(
                colored(
                    f"{len(rendered_scrollback)} recent "
                    f"event{'s' if len(rendered_scrollback) != 1 else ''} retained",
                    fg_color=MUTED_COLOR,
                )
            )
            # Under the history as wide as its lines run, short of the
            # terminal's last column (`list_width`).
            divider_color = 238 if truecolor else RULE_COLOR
            await session.write_line(
                list_rule(session.terminal_width, unicode_style=unicode_style, color=divider_color)
            )
        if scrollback:
            # Issue #56: viewing this channel's scrollback advances
            # user's read cursor to whatever is now newest on screen --
            # scrollback is oldest-first (get_scrollback's own contract),
            # so the last element is the newest.
            await lane.run(record_channel_seen, user, channel, scrollback[-1])

        await session.write_line(f"\r\n{status_badge('LIVE', tone='success', unicode_style=unicode_style)} Joined {channel_label}. Type {quit_hint}.")
        refusal = await lane.run(_live_send_refusal, channel, user)
        recorded_join = None if refusal else await lane.run(_record_presence_event, channel, user, "join")
        if recorded_join is None:
            # Issues #716, #1625: closed, or closed to this caller, after they
            # were let in but before `hub.join` made them reachable.
            closed.update(closed=True, leaves=False)
            announce(session, refusal or _channel_closed_message(channel), tone="muted")
            discard_buffered_input = getattr(session, "discard_buffered_input", None)
            if discard_buffered_input is not None:
                # Typed during a slow entry, it would drive the picker.
                await discard_buffered_input()
            return _ToPicker()
        await hub.broadcast(channel.name, recorded_join, exclude={participant_id})
        if hub.bot_runtime is not None:
            await hub.bot_runtime.observe(channel, recorded_join, caller={"id": user.id, "name": user.username})
            hub.bot_runtime.joined(channel, user.id)  # Lines held for this caller (issue #1375).
        if link_context is not None and link_context.realtime_bridge is not None:
            await link_context.realtime_bridge.broadcast_local_presence_live(
                channel, change="join", username=user.username
            )
            announced["live_join"] = True
        # Issue #275: a bridged channel is the caller's opt-in to appear
        # on a public, unauthenticated network under their handle -- say
        # so once, in the join banner, before announcing them to the hub.
        if mrc_bridge is not None and mrc_bridge.is_bridged(channel):
            await _announce_mrc_bridge(session, mrc_bridge, channel, user)
            await mrc_bridge.local_join(channel, user.username)
            if mrc_bridge.open_rooms_enabled:
                # The first room of a session says, in one line, that there
                # are others and how to reach them -- from the listing this
                # entry asks for, or from the one already in hand.
                owed = mrc_session_state is not None and not mrc_session_state.get("rooms_hinted")
                asked = mrc_bridge.refresh_directory(channel, user.username, hint=owed)
                summary = None if asked or not owed else mrc_bridge.directory_hint(channel)
                if summary is not None:
                    await session.write_line(
                        await lane.run(_render_mrc_notice, user, MrcNotice(summary, utc_now_iso()))
                    )
                if owed and (asked or summary is not None):
                    # Spent only once the line is shown or owed by a listing
                    # on its way: an entry that could do neither (the
                    # request suppressed, nothing current in hand) leaves it
                    # for the session's next room.
                    assert mrc_session_state is not None
                    mrc_session_state["rooms_hinted"] = True
            if mrc_session_state is not None and not mrc_session_state.get("welcomed"):
                # Issue #304: the hub's welcome, once per session -- its
                # banner as remembered by the bridge, then MOTD asked for
                # as this caller, answered through the per-caller path.
                # Consumed only once the ask is actually queued: a first
                # room entered during a hub outage leaves the welcome for
                # the next room after the link returns.
                if mrc_bridge.send_hub_command(channel, user.username, "MOTD") is None:
                    mrc_session_state["welcomed"] = True
                    for line in mrc_bridge.banner_lines():
                        await session.write_line(await lane.run(_render_mrc_notice, user, MrcNotice(line, utc_now_iso())))
        if pinned_ui_enabled:
            await _repaint_status_line(
                session, lane, hub, presence, channel, user,
                unicode_style=unicode_style, truecolor=truecolor,
                mrc_bridge=mrc_bridge,
            )
            # Neither task is running yet (both are created below, after
            # this initial setup completes) -- no concurrent writer exists
            # at this exact point, so this first paint needs no lock.
            await _repaint_input_row(
                session, live_buffer, initial_height,
                accent_color=accent_color, unicode_style=unicode_style,
            )

        async def deliver(text: str, *, repaint_status: bool = False, ring: str | None = None) -> None:
            """
            Routes through the pinned-row-aware print-and-redraw path
            when the pinned UI is active. `ring` is the sender of a line
            that rings this caller's bell (issue #1302), already checked
            against their level.
            """
            await deliver_many((text,), repaint_status=repaint_status, ring=ring)

        async def deliver_many(
            texts: Sequence[str], *, repaint_status: bool = False, ring: str | None = None,
        ) -> None:
            """`deliver` for several lines that belong together (a page of
            the hub's answer): one lock acquisition, so nothing lands
            between them."""
            async with lock:
                height = await pinned_ui.sync(session, lane, hub, presence, channel, user, live_buffer)
                if height is None:
                    view.offset = 0
                    for text in texts:
                        await session.write_line(text)
                    if ring is not None:
                        await _ring_bell(session, ring)
                    return
                if view.offset and (height, session.terminal_width) != (view.height, view.width):
                    await view_live(height)  # a resize ends the scrolled view
                if view.offset:
                    # Scrolled back: the view holds still, so the caller can
                    # read or copy it. New lines are kept, and counted.
                    for text in texts:
                        view.hold(session, text)
                    await draw_scrolled(height)
                else:
                    for text in texts:
                        await _print_and_redraw_input(
                            session, text, live_buffer, height,
                            accent_color=pinned_ui.accent_color, unicode_style=pinned_ui.unicode_style,
                        )
                if repaint_status:
                    await _repaint_status_line(
                        session, lane, hub, presence, channel, user,
                        unicode_style=pinned_ui.unicode_style, truecolor=pinned_ui.truecolor,
                        mrc_bridge=mrc_bridge,
                    )
                if ring is not None and not view.offset:
                    # Never while the scrollback pager is open: the caller
                    # is reading, and the line waits there, counted.
                    await _ring_bell(session, ring)

        async def ring_private(sender: str) -> None:
            """A notice that came through `pinned_notice_hook` and rings at
            the private level (a `/dm` invitation, issue #1302)."""
            if not rings_for_private(await lane.run(bell_level, user)):
                return
            async with lock:
                if not view.offset:
                    await _ring_bell(session, sender)

        session.pinned_notice_hook = deliver
        session.chat_bell_hook = ring_private
        hub_reply = _HubReplyBlock(asyncio.get_running_loop().time)
        view = _ScrollView()

        async def draw_scrolled(height: int) -> None:
            """The scrolled-back view, from the lines kept: callers already
            hold `lock` (the line editor's keystroke, or `deliver_many`)."""
            await session.write(_scrolled_frame(session, view, height, unicode_style=pinned_ui.unicode_style))
            await _repaint_input_row(
                session, live_buffer, height, accent_color=pinned_ui.accent_color, unicode_style=pinned_ui.unicode_style,
            )

        async def view_live(height: int) -> None:
            """Back to the newest lines, with whatever arrived meanwhile."""
            view.offset = view.unseen = 0
            await session.write(_live_frame(session, height))
            await _repaint_input_row(
                session, live_buffer, height, accent_color=pinned_ui.accent_color, unicode_style=pinned_ui.unicode_style,
            )

        async def print_lines(lines: Sequence[str]) -> None:
            height = pinned_ui.last_height if pinned_ui.active else None
            for text in lines:
                if height is None:
                    await session.write_line(text)
                else:
                    await _print_and_redraw_input(
                        session, text, live_buffer, height,
                        accent_color=pinned_ui.accent_color, unicode_style=pinned_ui.unicode_style,
                    )

        async def navigate(key: str) -> None:
            """PgUp/PgDn/Esc from the line editor, inside its keystroke's
            critical section: PgUp and PgDn scroll through the chat's kept
            lines, and at the newest PgDn shows the next page of a held
            answer; Esc leaves the scrolled view, or drops the pages held."""
            scrolled = bool(view.offset)  # what the key was pressed on
            # The pinned rows' height as of now (review of #1288): a resize
            # since the last line drawn is only noticed by a sync. A height
            # change redraws the chat live; a width change alone does not.
            height = await pinned_ui.sync(session, lane, hub, presence, channel, user, live_buffer)
            if view.offset and (height is None or (height, session.terminal_width) != (view.height, view.width)):
                if height is not None and height == view.height:
                    await view_live(height)
                view.offset = view.unseen = 0
            if key == "ESCAPE":
                # One Escape does one thing: leave the scrolled view if it
                # was pressed there, else drop the pages held.
                if scrolled:
                    if view.offset and height is not None:
                        await view_live(height)
                    view.offset = view.unseen = 0
                elif hub_reply.held is not None:
                    hub_reply.held = None
                    hub_reply.retire_frame(session)
                    await print_lines([colored("(the rest of that answer is skipped)", fg_color=MUTED_COLOR)])
                return
            if key == "PAGE_UP" or view.offset:
                if height is None:
                    return
                moved = view.scroll(session, height, up=key == "PAGE_UP")
                if view.offset:
                    await draw_scrolled(height)
                elif moved:
                    await view_live(height)
                return
            if hub_reply.held is not None or hub_reply.waiting:
                answer = None if hub_reply.held is not None else hub_reply.waiting.pop(0)
                await print_lines(await hub_reply_page(answer))
                hub_reply.settle(session)

        async def hub_reply_page(answer: tuple[str, str, list[str]] | None = None) -> list[str]:
            """The next page as screen lines: the first of `answer`, a
            completed hub answer, or else the next of whatever is held (a hub
            answer's or a long command reply's)."""
            if answer is not None:
                label, started_at, rows = answer

                async def title(page: int, pages: int, width: int) -> str:
                    if page == 1:
                        return await lane.run(_render_hub_reply_title, user, label, started_at, width)
                    return await lane.run(_render_hub_reply_title, user, label, "", width, page=f"{page}/{pages}")

                async def footer(page: int, pages: int, width: int, waiting: str | None) -> str:
                    return await lane.run(_render_hub_reply_footer, user, page, pages, width, next_label=waiting)

                held = _HeldPages(list(rows), title, footer)
            else:
                held = hub_reply.held
                assert held is not None
            lines = await _next_held_page(
                session, held, waiting=hub_reply.waiting[0][0] if hub_reply.waiting else None,
            )
            hub_reply.retire_frame(session)
            hub_reply.held = held if held.rows else None
            hub_reply.frame = held.frame_lines
            return lines

        async def hub_reply_complete() -> None:
            """The hub has gone quiet on an answer: draw it, unless an
            earlier answer's pages are still being read -- then it waits
            for them, and the caller is told it is there."""
            answer = hub_reply.take()
            if hub_reply.held is not None or hub_reply.waiting:
                hub_reply.waiting.append(answer)
                await deliver(colored(
                    f"(the hub answered {answer[0]}; PgDn shows it after these pages)",
                    fg_color=MUTED_COLOR,
                ))
                return
            await deliver_many(await hub_reply_page(answer))

        async def deliver_block(
            lines: Sequence[str], later_title: Callable[[int, int, int], Awaitable[str]],
        ) -> None:
            """A bot's titled block (issue #1373), paged like a long command
            reply when taller than the chat area: `later_title(page, pages,
            width)` titles a later page. Shown whole when the pager is
            already holding another answer, as `_write_block` does."""
            if (session.terminal_height < _PINNED_UI_MIN_HEIGHT or len(lines) - 1 <= _hub_reply_capacity(session)
                    or hub_reply.held is not None or hub_reply.waiting):
                await deliver_many(lines)
                return

            async def title(page: int, pages: int, width: int) -> str:
                return lines[0] if page == 1 else await later_title(page, pages, width)

            async def footer(page: int, pages: int, width: int, waiting: str | None) -> str:
                return await lane.run(_render_hub_reply_footer, user, page, pages, width, next_label=waiting)

            held = _HeldPages(list(lines[1:]), title, footer)
            page = await _next_held_page(session, held, waiting=None)
            if hub_reply.held is not None or hub_reply.waiting:
                await deliver_many(lines)  # a command reply took the pager meanwhile
                return
            hub_reply.retire_frame(session)
            hub_reply.held = held if held.rows else None
            hub_reply.frame = held.frame_lines
            await deliver_many(page)

        async def receive_loop() -> None:
            while True:
                quiet = hub_reply.quiet_in()
                if quiet is None:
                    message = await queue.get()
                else:
                    try:
                        message = await asyncio.wait_for(queue.get(), timeout=quiet)
                    except asyncio.TimeoutError:
                        # The hub has gone quiet: its answer is complete.
                        await hub_reply_complete()
                        continue
                if isinstance(message, MrcNotice) and message.kind == "reply" and hub_reply.accepts():
                    hub_reply.add(
                        await lane.run(_render_hub_reply_row, user, message, hub_reply.label), message.created_at,
                    )
                    continue
                # Anything else is shown as it comes; the answer still being
                # collected follows as one block once the hub goes quiet.
                if isinstance(message, _KickNotice):
                    await deliver(
                        colored(f"\r\n*** You have been {message.reason} from this channel.", fg_color=MUTED_COLOR)
                    )
                    return
                if isinstance(message, ChannelClosed):
                    # Issue #716: the SysOp deleted, hid or retired this
                    # channel. Back to the channel list, which says why.
                    closed.update(closed=True, leaves=message.reason is not None)
                    # Or it is closed to this caller alone (issue #1625).
                    announce(session, message.reason or _channel_closed_message(channel), tone="muted")
                    return
                if isinstance(message, ChannelMessage):
                    # GitHub issue #64: join/leave/message/action
                    # broadcasts carry the structured, persisted event
                    # itself rather than a pre-rendered string, so this is
                    # the same renderer scrollback replay uses
                    # (_render_channel_message) -- the two paths can no
                    # longer independently drift on whether a currently-
                    # verified real name is shown. repaint_status=True
                    # unconditionally, same as the _TimestampedNotice branch
                    # below does for these same event kinds
                    # (design doc) -- join/leave affect the
                    # participant count every repaint shows regardless.
                    rendered = await lane.run(_render_channel_message, channel, user, message, self_message=False,
                                              width=session.terminal_width)
                    if not rendered:
                        continue
                    if isinstance(rendered, _BlockLines):
                        # Issue #1373: a bot's block; bot lines never ring.
                        await deliver_block(rendered.lines, lambda page, pages, width, message=message: lane.run(
                            _channel_block_title, channel, user, message, width, page=f"{page}/{pages}"))
                        continue
                    ring = await lane.run(_mention_bell_sender, channel, user, message)
                    await deliver(rendered, repaint_status=True, ring=ring)
                    continue
                if isinstance(message, _TimestampedNotice):
                    # The one remaining use of this wrapper now that
                    # join/leave/message/action are carried on ChannelMessage
                    # above: private (`/msg`/`/private`) message delivery via
                    # `send_to` (`_deliver_private_message`), which has no
                    # ChannelMessage to carry -- private conversations are
                    # deliberately not persisted (design doc). repaint_status=True here too since a private
                    # message can arrive while the status line is showing
                    # something now-stale (e.g. an away reminder).
                    rendered = await lane.run(format_with_preference, user, message.text, message.created_at)
                    ring = message.ring
                    if ring is not None and not rings_for_private(await lane.run(bell_level, user)):
                        ring = None
                    await deliver(rendered, repaint_status=True, ring=ring)
                    continue
                if isinstance(message, MrcNotice):
                    # Issue #298: hub chatter, broadcasts and command replies
                    # arrive with their color codes intact and are styled
                    # here, per viewer, after sanitization -- never as a
                    # shared pre-colored string.
                    rendered = await lane.run(_render_mrc_notice, user, message)
                    if message.kind == "private":
                        # Issue #305: the first private line in a session
                        # comes with what "private" means on that network.
                        if mrc_session_state is not None and not mrc_session_state.get("private_noted"):
                            mrc_session_state["private_noted"] = True
                            await deliver(colored(_MRC_PRIVATE_NOTE, fg_color=MUTED_COLOR))
                    # A private line rings, like every reference client,
                    # but by its own flag and the caller's level (issue
                    # #1302), not a BEL inside the line.
                    ring = message.ring
                    if ring is not None and not rings_for_private(await lane.run(bell_level, user)):
                        ring = None
                    # Multi-line command replies do not change occupancy;
                    # the clock loop refreshes cached MRC counts separately.
                    await deliver(rendered, repaint_status=message.kind != "reply", ring=ring)
                    continue
                if isinstance(message, QueueOverflowNotice):
                    # GitHub issue #31: this session's own queue overflowed
                    # (too far behind the channel's message rate) and one
                    # message was dropped to make room for this notice --
                    # an honest signal that something was missed, rather
                    # than silently losing it.
                    await deliver(
                        colored(
                            "\r\n*** You're falling behind -- a message was dropped.",
                            fg_color=MUTED_COLOR,
                        )
                    )
                    continue
                if isinstance(message, BotNotice):
                    await deliver(_bot_notice_line(message))
                    continue
                if isinstance(message, BotPrivateAnswer):
                    # Issue #1372: content for this session alone. Kept in
                    # its lines like /msg; no bell, as the hub's answer has
                    # none: it answers the caller's own question.
                    rendered = await lane.run(_render_bot_private_answer, user, message,
                                              width=session.terminal_width)
                    if isinstance(rendered, _BlockLines):
                        await deliver_block(rendered.lines, lambda page, pages, width, answer=message: lane.run(
                            _private_block_title, user, answer, width, page=f"{page}/{pages}"))
                    else:
                        await deliver(rendered)
                    continue
                await deliver(message)

        async def send_loop() -> ChatAction | None:
            # Per-session private-conversation state (design doc): set by
            # `/private` (`_EnterPrivate`), cleared by `/close`
            # (`_ExitPrivate`). A plain local, not anything shared/global --
            # only this session's own next lines of ordinary input are
            # affected. While set, slash-commands still dispatch exactly as
            # normal (confirmed with Thiesi, matching the existing "leading /
            # is always a command attempt" rule) -- only *non-slash* lines change
            # meaning, routed to the private conversation instead of posted
            # to the channel.
            private_target: User | RemotePrivateTarget | PrivateBotTarget | None = None

            def command_context(*, pinned: bool) -> ChatCommandContext:
                return ChatCommandContext(
                    session=session,
                    lane=lane,
                    hub=hub,
                    presence=presence,
                    mailbox=mailbox,
                    channel=channel,
                    user=user,
                    participant_id=participant_id,
                    pinned_ui_enabled=pinned,
                    session_registry=session_registry,
                    direct_invites=direct_invites,
                    realtime_bridge=link_context.realtime_bridge if link_context is not None else None,
                    link_context=link_context,
                    mrc_bridge=mrc_bridge,
                    mrc_session_state=mrc_session_state,
                    hub_reply=hub_reply,
                )

            async def write_help_page(
                lines: Sequence[str], expected_width: int, expected_height: int,
                expected_pinned: bool,
            ) -> bool:
                """Write one complete page atomically, retrying after a resize."""
                async with lock:
                    pinned_height = await pinned_ui.sync(
                        session, lane, hub, presence, channel, user, live_buffer
                    )
                    if (
                        session.terminal_width != expected_width
                        or session.terminal_height != expected_height
                        or (pinned_height is not None) != expected_pinned
                    ):
                        return False
                    if pinned_height is not None:
                        await _enter_content_region(session, pinned_height)
                    for help_line in lines:
                        await session.write_line(help_line)
                    return True

            async def list_candidates(candidates: Sequence[str], line_text: str, cursor: int) -> None:
                if view.offset:
                    if pinned_ui.active and pinned_ui.last_height is not None:
                        await view_live(pinned_ui.last_height)
                    view.offset = view.unseen = 0
                await _print_candidates_and_redraw_input(
                    session, live_buffer, session.terminal_height, candidates, line_text, cursor,
                    accent_color=pinned_ui.accent_color, unicode_style=pinned_ui.unicode_style,
                )

            while True:
                completer = await _build_completer(lane, hub, presence, channel, user, mrc_bridge=mrc_bridge)
                raw_line = await session.read_line(
                    history=history, completer=completer, live_buffer=live_buffer, lock=lock,
                    list_candidates=list_candidates if pinned_ui.active else None,
                    viewport=_input_viewport(session), navigate=navigate,
                )
                line = raw_line.strip()
                if view.offset:
                    # Whatever was typed answers what is live now.
                    async with lock:
                        if pinned_ui.active and pinned_ui.last_height is not None:
                            await view_live(pinned_ui.last_height)
                        view.offset = 0
                if line and hub_reply.held is not None:
                    hub_reply.held = None
                    hub_reply.retire_frame(session)

                # Help is modal because it reads page-turn keys. Prepare its
                # result through ordinary command dispatch, then render each
                # page outside the shared chat lock. The page writer above
                # reacquires the lock only for one atomic screenful, leaving
                # receive_loop free to deliver and act on a priority kick
                # while this task waits indefinitely for the next key.
                command_word = line[1:].partition(" ")[0].lower() if line.startswith("/") else ""
                if command_word in {"help", "?"}:
                    try:
                        async with lock:
                            pinned_height = await pinned_ui.sync(
                                session, lane, hub, presence, channel, user, live_buffer
                            )
                            if pinned_height is not None:
                                await _enter_content_region(session, pinned_height)
                            if not await lane.run(account_still_active, user):
                                await session.write_line(
                                    colored(
                                        "\r\n" + await lane.run(ended_session_notice, user),
                                        fg_color=MUTED_COLOR,
                                    )
                                )
                                return _Quit()

                        action = await _dispatch_command(
                            command_context(pinned=pinned_ui.active), line
                        )
                        if not isinstance(action, _ShowHelp):
                            raise RuntimeError("help handler returned an invalid chat action")
                        await _show_help_pages(
                            session,
                            action.entries,
                            pinned_ui_enabled=lambda height: height >= _PINNED_UI_MIN_HEIGHT,
                            accent_color=action.accent_color,
                            header_color=action.header_color,
                            page_writer=write_help_page,
                            message=action.message,
                            footer=action.footer,
                        )
                    finally:
                        async with lock:
                            pinned_height = await pinned_ui.sync(
                                session, lane, hub, presence, channel, user, live_buffer
                            )
                            if pinned_height is not None:
                                await _repaint_input_row(
                                    session, live_buffer, pinned_height,
                                    accent_color=pinned_ui.accent_color,
                                    unicode_style=pinned_ui.unicode_style,
                                )
                    continue

                # Everything from here to the next read_line() call is one
                # atomic critical section under `lock` (design doc)
                # -- entering the scroll region's content row up front, so
                # every existing write_line() call below (unchanged) prints
                # and auto-scrolls in the right place instead of landing on
                # the pinned input row it was just echoed on. `finally`
                # guarantees the input row gets redrawn (now-empty, ready
                # for the next line) before this iteration ends, regardless
                # of which of the several continue/return paths below fires
                # -- same reasoning as netbbs.net.char_input's own per-
                # keystroke `finally`, one level up: per *submitted line*
                # here, rather than per keystroke.
                #
                # `lock` is now taken unconditionally (GitHub issue #46),
                # not just when the pinned UI was active at channel entry --
                # `pinned_ui.sync()` needs it held to perform a threshold-
                # crossing transition atomically, and a resize can enable or
                # disable the pinned UI at any point during a long-running
                # session, not just decide it once up front.
                try:
                    async with lock:
                        pinned_height = await pinned_ui.sync(
                            session, lane, hub, presence, channel, user, live_buffer
                        )
                        if pinned_height is not None:
                            await _enter_content_region(session, pinned_height)

                        if not await lane.run(account_still_active, user):
                            # GitHub issue #29 (reopened): the same cross-process
                            # revalidation netbbs.net.main_menu._main_menu already
                            # does at its own boundary -- a session that stays in
                            # chat (or any other long-running submenu) never
                            # returns to that menu to pick up a disable/delete made
                            # through a separate `python -m netbbs.admin`
                            # invocation, so this loop needs the identical check at
                            # its own equivalent boundary: every attempted message
                            # or command, before any of it is actually processed.
                            await session.write_line(
                                colored(
                                    "\r\n" + await lane.run(ended_session_notice, user),
                                    fg_color=MUTED_COLOR,
                                )
                            )
                            return _Quit()

                        if not line:
                            if hub_reply.held is not None or hub_reply.waiting:
                                # The held pages first, then the next answer waiting.
                                answer = None if hub_reply.held is not None else hub_reply.waiting.pop(0)
                                for page_line in await hub_reply_page(answer):
                                    await session.write_line(page_line)
                                hub_reply.settle(session)
                            continue
                        if mrc_bridge is not None and _mrc_helper_carries_a_secret(strip_pipe_codes(line).lstrip()):
                            history.forget(raw_line)  # read_line recorded it before we saw it
                            # Issue #378: the hub is moving its identity
                            # verbs to `!helper` chat text; typed here, the
                            # password would be recorded as chat -- and
                            # relayed the moment this channel is bridged, so
                            # a paused mapping or a local channel is no safer.
                            await session.write_line(colored(
                                "(not sent: that line would carry your password into chat -- "
                                "use /mrc identify, /mrc register, /mrc update password or /mrc roompass, "
                                "which ask for it without echo)",
                                fg_color=MUTED_COLOR,
                            ))
                            continue
                        if command_word != "quit":
                            # Issues #716, #1625: closed, or closed to this
                            # caller, where no push reached the session (the
                            # standalone admin CLI). Commands write to the
                            # channel too (/nick, /topic, ...), and a deleted
                            # row fails their insert.
                            refusal = await lane.run(_live_send_refusal, channel, user)
                            if refusal is not None:
                                announce(session, refusal, tone="muted")
                                return _ToPicker()
                        if line.startswith("/"):
                            ctx = command_context(pinned=pinned_height is not None)
                            action = await _dispatch_command(ctx, line)
                            if isinstance(action, _EnterPrivate):
                                private_target = action.target
                                continue
                            if isinstance(action, _ExitPrivate):
                                if private_target is None:
                                    await session.write_line(
                                        colored("You are not in a private conversation.", fg_color=MUTED_COLOR)
                                    )
                                else:
                                    private_target = None
                                    await session.write_line(
                                        colored(
                                            f"Returned to #{sanitize_text(channel.name)}.", fg_color=MUTED_COLOR
                                        )
                                    )
                                continue
                            if action is not None:
                                return action
                            # A dispatched command may have changed status-line-
                            # relevant state of this user's own (/away, /nick) --
                            # repainting after every command, not just those two,
                            # is simpler than enumerating which ones matter and no
                            # more expensive (design doc).
                            if pinned_ui_enabled:
                                await _repaint_status_line(session, lane, hub, presence, channel, user, mrc_bridge=mrc_bridge)
                            continue

                        if private_target is not None:
                            ctx = ChatCommandContext(
                                session=session,
                                lane=lane,
                                hub=hub,
                                presence=presence,
                                mailbox=mailbox,
                                channel=channel,
                                user=user,
                                participant_id=participant_id,
                                pinned_ui_enabled=pinned_ui_enabled,
                                session_registry=session_registry,
                                direct_invites=direct_invites,
                                realtime_bridge=link_context.realtime_bridge if link_context is not None else None,
                                link_context=link_context,
                                mrc_bridge=mrc_bridge,
                                mrc_session_state=mrc_session_state,
                                hub_reply=hub_reply,
                            )
                            if isinstance(private_target, PrivateBotTarget):
                                # Issue #1372: each line is one private
                                # request; a refusal is said, and the
                                # conversation stays open until /close.
                                await _ask_bot_privately(ctx, private_target, line)
                                continue
                            if isinstance(private_target, RemotePrivateTarget):
                                # Issue #270: each line is one live direct
                                # message; a refusal (peer gone, unreachable)
                                # is printed by the send flow and ends the
                                # mode, the same way a local target going
                                # offline does.
                                from netbbs.net.link_direct import SendOutcome, send_live_direct_message

                                outcome = await send_live_direct_message(
                                    session, lane, user, private_target.address, line, link_context=link_context,
                                )
                                if outcome is SendOutcome.UNREACHABLE:
                                    # The counterpart is gone: leave the mode, and say
                                    # so, before the next line could go to the channel.
                                    private_target = None
                                    await session.write_line(
                                        colored(f"Returned to #{sanitize_text(channel.name)}.", fg_color=MUTED_COLOR)
                                    )
                                continue
                            if not presence.is_online(private_target.username):
                                await session.write_line(
                                    colored(
                                        f"{sanitize_text(private_target.username)} is no longer online.",
                                        fg_color=MUTED_COLOR,
                                    )
                                )
                                private_target = None
                                continue
                            # Issue #925: a block or opt-out made while the
                            # conversation is open ends it, like going offline.
                            if await _refuse_live_message(session, lane, private_target, user):
                                private_target = None
                                await session.write_line(
                                    colored(f"Returned to #{sanitize_text(channel.name)}.", fg_color=MUTED_COLOR)
                                )
                                continue
                            await _deliver_private_message(ctx, private_target, line)
                            continue

                        until = await lane.run(_check_mute, channel, user)
                        if until is not None:
                            await session.write_line(
                                colored(f"You are muted in this channel ({until}).", fg_color=MUTED_COLOR)
                            )
                            # The user may be learning they're muted right now, for
                            # the first time -- there's no live-push notice for a
                            # new mute the way kick/ban get one, so this rejection
                            # is the first opportunity to reflect it.
                            if pinned_ui_enabled:
                                await _repaint_status_line(session, lane, hub, presence, channel, user, mrc_bridge=mrc_bridge)
                            continue

                        # GitHub issue #64: re-checked here against
                        # the *current* channel/Community policy and the
                        # user's *current* attestation, not just at channel
                        # entry -- see _live_send_refusal.
                        refusal = await lane.run(_live_send_refusal, channel, user)
                        if refusal is not None:
                            announce(session, refusal, tone="muted")
                            return _ToPicker()

                        # The sender gets a direct write with self_message=True
                        # (SELF_COLOR, so their own messages visually stand out
                        # from the rest of the conversation) while everyone else
                        # receives the ACCENT_COLOR-formatted version via the
                        # broadcast (sender excluded, since they already got
                        # their own copy directly) -- _render_channel_message
                        # composes the two independently per recipient rather
                        # than reusing one shared string, since it's genuinely
                        # different text per recipient (GitHub issue #64 point
                        # 4: never nest a second color inside `_chat_author_
                        # label`'s already-colored/reset segments).
                        #
                        # The broadcast payload is the recorded ChannelMessage
                        # itself, not a pre-rendered string -- receive_loop
                        # renders it the same way scrollback replay does
                        # (_render_channel_message), so live and replay can't
                        # independently drift on the gated-display rule.
                        # record_message stores the raw `line`, not a sanitized
                        # copy -- sanitize on output, not on storage.
                        recorded_message = await lane.run(
                            record_message,
                            channel,
                            kind="message",
                            author_label=user.username,
                            author_fingerprint=user.fingerprint,
                            body=line,
                            author_user_id=user.id,
                        )
                        # Design doc, issue #91: queues this self-authored
                        # message for Link propagation when channel is
                        # Linked -- see this function's own docstring for
                        # why this is fire-and-forget, no separate user-
                        # facing confirmation, mirroring queue_board_post_
                        # if_linked's own call site exactly.
                        if link_context is not None:
                            await lane.run(
                                queue_channel_message_if_linked,
                                recorded_message, channel, node_identity=link_context.node_identity,
                            )
                            # Design doc §8.10.2, issue #148: pushed live
                            # to any currently-subscribed peer sessions
                            # too, alongside (not instead of) the queued
                            # asynchronous event above -- a no-op if
                            # nobody is currently live-subscribed to this
                            # channel.
                            if link_context.realtime_bridge is not None:
                                await link_context.realtime_bridge.broadcast_local_message_live(
                                    channel, recorded_message
                                )
                        rendered_self = await lane.run(
                            _render_channel_message, channel, user, recorded_message, self_message=True
                        )
                        await session.write_line(rendered_self)
                        await hub.broadcast(channel.name, recorded_message, exclude={participant_id})
                        if hub.bot_runtime is not None:
                            await hub.bot_runtime.observe(channel, recorded_message, caller={"id": user.id, "name": user.username})
                            bot_problem = await _address_bot(
                                hub.bot_runtime, channel, user, recorded_message, participant_id, link_context,
                            )
                            if bot_problem:
                                await session.write_line(colored(sanitize_text(bot_problem), fg_color=MUTED_COLOR))
                        # Issue #275: the MRC sibling of the live-Link push
                        # above -- a no-op unless this channel is bridged.
                        # After local delivery, as the `/me` path does: the
                        # relay's own "not relayed" notice is an ancillary
                        # write to the sender, and a sender whose socket
                        # drops during it must not take the already-
                        # recorded message away from every local reader.
                        if mrc_bridge is not None:
                            await _relay_to_mrc(session, mrc_bridge, channel, recorded_message)
                        # Design doc: sending a message does not
                        # clear away state -- a user may intentionally remain away
                        # while briefly responding. Reminded, not silently changed.
                        if presence.is_away(user.username):
                            await session.write_line(
                                colored("(You are still marked away.)", fg_color=MUTED_COLOR)
                            )
                        if pinned_ui_enabled:
                            await _repaint_status_line(
                                session, lane, hub, presence, channel, user,
                                unicode_style=pinned_ui.unicode_style, truecolor=pinned_ui.truecolor,
                                mrc_bridge=mrc_bridge,
                            )
                finally:
                    # Re-synced once more here, not just trusted from the
                    # top of this same iteration (GitHub issue #46) -- a
                    # resize could have crossed the threshold while this
                    # iteration's own body was busy (command dispatch, a
                    # broadcast, etc.), and this is the one place that
                    # decides whether the final per-iteration repaint below
                    # is even valid to attempt.
                    async with lock:
                        pinned_height = await pinned_ui.sync(
                            session, lane, hub, presence, channel, user, live_buffer
                        )
                        if pinned_height is not None:
                            await _repaint_input_row(
                                session, live_buffer, pinned_height,
                                accent_color=pinned_ui.accent_color, unicode_style=pinned_ui.unicode_style,
                            )

        # Design doc §8.10.2, issue #148: best-effort live subscribe to
        # this channel's origin node, if it's Linked and this node isn't
        # the origin itself. Created here, alongside receive_task/send_
        # task/clock_task (not right after joining, up above) --
        # `deliver` (defined just above, for the connecting/live/lost
        # notices this announces) doesn't exist yet at that earlier
        # point. `live_session_holder` -- not this task's own return
        # value -- is how the `finally` block below learns which
        # session (if any) to unsubscribe: once a session comes up,
        # this task keeps running for the channel view's entire
        # remaining lifetime (awaiting its `closed` event, to announce
        # a later drop honestly), so it is essentially never `done()`
        # with a plain return value by the time a caller leaves.
        live_subscribe_task: asyncio.Task | None = None
        live_session_holder: dict[str, object] = {"session": None}
        if (
            link_context is not None
            and link_context.realtime_registry is not None
            and link_context.realtime_bridge is not None
            # Dogfood feedback: entering a *local* channel announced
            # "(Connecting to this channel's real-time origin...)" and
            # then "(No real-time link to this channel's origin right
            # now -- new messages will still arrive after the next
            # sync.)" -- a warning about a link that was never supposed
            # to exist, on a channel with no origin but this node. The
            # notices were right for the case they were written for and
            # meaningless for every other one: `ensure_live_subscription`
            # returns `None` both for "the origin would not answer" and
            # for "there is no origin", and this flow could not tell the
            # two apart. Asked before anything is announced, so a local
            # channel says nothing rather than saying something
            # reassuring.
            and await lane.run(
                _has_remote_origin(), channel, link_context.node_identity.fingerprint
            )
        ):

            async def _subscribe_live() -> None:
                # Design doc §8.10.2: "the caller sees connecting" --
                # shown immediately, before the dial/subscribe attempt
                # (which can take real network time), not only once it
                # resolves one way or the other.
                await deliver(
                    colored("(Connecting to this channel's real-time origin...)", fg_color=MUTED_COLOR)
                )
                # Lazy: `netbbs.link.realtime_channels` requires
                # `aiohttp` (via `netbbs.link.transport`), which this
                # module must not require merely to import itself --
                # safe here specifically because `realtime_bridge` is
                # only ever non-`None` when that import already
                # succeeded once, at node startup (see `netbbs.
                # __main__`'s own matching lazy import).
                from netbbs.link.protocol import RealtimeProtocolVersionError
                from netbbs.link.realtime_channels import ensure_live_subscription

                try:
                    live_result = await ensure_live_subscription(
                        channel=channel, node_identity=link_context.node_identity,
                        link_node=link_context.link_node, lane=lane,
                        registry=link_context.realtime_registry, bridge=link_context.realtime_bridge,
                    )
                except RealtimeProtocolVersionError:
                    await deliver(
                        colored(
                            "(This channel's origin uses an incompatible real-time protocol version -- "
                            "upgrade one of the nodes; synchronized messages will still arrive.)",
                            fg_color=MUTED_COLOR,
                        )
                    )
                    return
                if live_result is None:
                    await deliver(
                        colored(
                            "(No real-time link to this channel's origin right now -- "
                            "new messages will still arrive after the next sync.)",
                            fg_color=MUTED_COLOR,
                        )
                    )
                    return
                live, scrollback_request_id = live_result
                live_session_holder["session"] = live
                # Issue #159: record this caller's own interest in
                # `channel` -- `finally`'s matching `release_local_
                # interest` call is unconditional on `live_session_
                # holder["session"]` being set (i.e. exactly this branch
                # having been reached), so registration must happen here
                # unconditionally too, kept in that same lockstep.
                link_context.realtime_bridge.register_local_interest(channel.channel_id, id(session))
                await deliver(
                    f"{status_badge('LIVE', tone='success', unicode_style=unicode_style)} "
                    + colored("Real-time link to this channel's origin is up.", fg_color=MUTED_COLOR)
                )
                await _deliver_remote_scrollback_snapshot(
                    deliver, lane, channel, user, link_context.realtime_bridge,
                    scrollback_request_id,
                    {message.link_content_id for message in scrollback if message.link_content_id is not None},
                    unicode_style=unicode_style, truecolor=truecolor, terminal_width=session.terminal_width,
                )
                await live.closed.wait()
                await deliver(
                    colored(
                        "(The real-time link to this channel's origin was lost -- "
                        "you may miss live messages until the next sync.)",
                        fg_color=MUTED_COLOR,
                    )
                )

            live_subscribe_task = asyncio.create_task(_subscribe_live())

        receive_task = asyncio.create_task(receive_loop())
        send_task = asyncio.create_task(send_loop())
        clock_task = asyncio.create_task(
            _clock_loop(
                session, lane, hub, presence, channel, user, lock,
                unicode_style=unicode_style, truecolor=truecolor,
                mrc_bridge=mrc_bridge,
            )
        )

        try:
            done, pending = await asyncio.wait(
                {receive_task, send_task}, return_when=asyncio.FIRST_COMPLETED
            )
        except asyncio.CancelledError:
            # This whole session task was itself cancelled from outside
            # (e.g. deliberate node shutdown, design doc's
            # ActiveSessionRegistry.disconnect_all()) -- asyncio.wait()
            # being cancelled does NOT cancel the tasks it was waiting
            # on, so without this, receive_task/send_task would be left
            # orphaned: still scheduled, with nothing left to await
            # their result. One of them then hits SessionClosedError
            # the moment the underlying socket actually closes, and
            # asyncio logs "Task exception was never retrieved" since
            # there's no one left to retrieve it (seen for real on
            # Thiesi's NetBSD box on Ctrl-C with a chat session open,
            # not just reasoned about). clock_task is included here too --
            # it's never part of the wait() set above (see its own
            # docstring for why), so it's just as orphaned by an external
            # cancellation as the other two would be without this.
            for task in (receive_task, send_task, clock_task):
                task.cancel()
            await asyncio.gather(receive_task, send_task, clock_task, return_exceptions=True)
            raise
        for task in pending:
            task.cancel()
        # Properly await cancelled tasks rather than fire-and-forget —
        # otherwise asyncio can warn "Task was destroyed but it is
        # pending" and the cancellation may not actually finish cleanly
        # before this function returns. clock_task is never in `pending`
        # (excluded from the wait() set above) so it needs its own
        # explicit cancel+gather here, on the normal (non-cancelled) exit
        # path, same reasoning as the CancelledError branch above.
        clock_task.cancel()
        await asyncio.gather(*pending, clock_task, return_exceptions=True)
        outcome: ChatAction | None = None
        for task in done:
            value = task.result()  # re-raise, e.g. SessionClosedError from a dropped connection
            if task is send_task:
                outcome = value
        if receive_task in done and closed["closed"] and outcome is None:
            # Issue #716: moved out of a closed channel -- to the channel
            # list, where the reason is carried; nothing to hold for. A
            # command that finished in the same tick (/quit, /join) wins.
            discard_buffered_input = getattr(session, "discard_buffered_input", None)
            if discard_buffered_input is not None:
                await discard_buffered_input()
            return _ToPicker()
        # receive_task finishing (a kick/ban) has no ChatAction of its
        # own -- it always means "exit entirely," same as /quit. A close
        # that raced a command never holds (issue #716).
        if receive_task in done and pinned_ui.active and not closed["closed"]:
            # `receive_task` completing normally (not cancelled, and the
            # exception re-raise above already ruled out a dropped
            # connection) only ever happens via `_KickNotice`'s own
            # `return` -- receive_loop has no other path out of its
            # `while True`. The kick/ban notice was just printed above,
            # but the `finally` block below is about to reset the scroll
            # region and clear the screen unconditionally (so the next
            # screen doesn't inherit chat's shrunk region) -- without a
            # pause here, that clear fires before the user has had any
            # real chance to read why they were just removed. A genuine
            # keypress, not a timed sleep, so this doesn't race a slow
            # reader or make a fast one wait on nothing. Unpins the
            # scroll region first (the `finally` block below will
            # harmlessly re-send the same reset) so this prompt lands on
            # its own fresh line below the notice, not appended straight
            # onto the pinned input row's now-empty "> ".
            try:
                # Dogfood follow-up: a kick/ban can land mid-keystroke --
                # `send_task` (which owned the in-progress line read) was
                # just cancelled above, not given a chance to finish
                # reading whatever the caller had already typed. Without
                # draining that first, it silently satisfies "press any
                # key" with its first leftover character, then leaks the
                # rest into whatever screen comes next one keystroke at a
                # time, invisibly navigating the caller through unrelated
                # menus. `getattr` guard matches every other optional-
                # Session-method call site -- not every lightweight test
                # double implements it.
                discard_buffered_input = getattr(session, "discard_buffered_input", None)
                if discard_buffered_input is not None:
                    await discard_buffered_input()
                await session.write(
                    reset_scroll_region() + "\r\n" + continue_prompt()
                )
                await session.read_any_key()
            except SessionClosedError:
                pass
        return outcome or _Quit()
    finally:
        # Cleared unconditionally, even if `deliver` was never actually
        # installed (an exception before that point above) -- a no-op in
        # that case, but leaving a stale hook on `session` past this
        # chat session's own lifetime would let a later out-of-band
        # notice call back into closures capturing this session's own
        # now-defunct `lock`/`live_buffer`/`channel`/`user`.
        end_visit(visit)
        session.pinned_notice_hook = None
        session.chat_bell_hook = None
        session.line_transcript = None
        # `pinned_ui.active` (GitHub issue #46), not the entry-time
        # `pinned_ui_enabled` local -- a resize during the session may
        # have changed which regime was actually active by the time
        # things unwound here, and `send_loop`'s own reassignment of
        # `pinned_ui_enabled` is local to that nested function, not
        # visible in this outer scope (`pinned_ui` is the one object
        # both closures actually share and keep in sync).
        if pinned_ui is not None and pinned_ui.active:
            # Best-effort: a session that's already gone (the common
            # reason this whole function is unwinding in the first
            # place) makes this write raise SessionClosedError, which
            # must not replace/mask whatever exception is already
            # propagating out of the try block above (design doc) --
            # there's nothing left to reset for a session that's
            # already disconnected anyway. Must happen before this
            # session moves on to any other screen (the main menu, the
            # channel picker) -- left active, every subsequent screen
            # would keep scrolling inside this same shrunk region.
            #
            # clear_screen() is bundled in here too (design doc
            # bugfix): neither the channel picker (`pick_item`,
            # reached via /leave) nor the main menu (`_draw_main_menu`,
            # reached via /quit) ever clear the screen themselves, so
            # without this the last screenful of chat stayed visible
            # until unrelated output happened to overwrite it. Entry
            # clears for the same reason (setting the scroll region
            # moves the cursor home as a side effect, see entry's own
            # comment) -- this is that same clear, mirrored on exit.
            try:
                await session.write(reset_scroll_region() + clear_screen())
            except SessionClosedError:
                pass
        # Design doc §8.10.2, issue #148: own this task through to
        # completion regardless of how the outer try exited (normal
        # /quit, /leave, a kick, or a dropped connection) -- same
        # cancel-then-gather shape `clock_task` already uses, just here
        # in the one finally block that already runs on every exit path
        # rather than duplicated into the inner CancelledError branch
        # too, since `live_subscribe_task` was never part of that inner
        # wait() set in the first place. Reads `live_session_holder`,
        # not this task's own return value -- `_subscribe_live` keeps
        # running (announcing a later drop) for as long as a session
        # stays up, so it is essentially never naturally `done()` with
        # a return value by the time a caller leaves; cancelling it
        # here only stops the *announcing*, never the session itself.
        if live_subscribe_task is not None:
            live_subscribe_task.cancel()
            await asyncio.gather(live_subscribe_task, return_exceptions=True)
        live_session = live_session_holder["session"]
        if live_session is not None:
            # Issue #159: the underlying live subscription is a node-
            # level resource, shared with any other local caller/view
            # also currently interested in `channel` -- only send
            # `unsubscribe` to the origin when `release_local_interest`
            # reports this was the *last* local holder, or a still-
            # interested party elsewhere on this node would silently lose
            # live delivery the moment this one caller leaves.
            last_holder = link_context.realtime_bridge.release_local_interest(channel.channel_id, id(session))
            if last_holder:
                # Lazy for the same reason as the matching import above --
                # only ever reached when `live_subscribe_task` was created,
                # which itself required this same import to already work.
                from netbbs.link.protocol import build_unsubscribe_frame
                from netbbs.link.transport import LinkTransportError

                try:
                    await live_session.send(build_unsubscribe_frame(channel.channel_id))
                except LinkTransportError:
                    pass
        hub.leave(channel.name, participant_id)
        # Issue #716: a closed channel records no leave -- a deleted one
        # has no row to hold it, a hidden one is kept as it was. Decided by
        # the close this session was told of, not re-read: a Restore (or a
        # reopened MRC room, whose id is derived from its name) landing
        # before this unwinds must not gain a leave either.
        recorded_leave = (
            await lane.run(_record_presence_event, channel, user, "leave") if closed["leaves"] else None
        )
        if recorded_leave is not None:
            await hub.broadcast(channel.name, recorded_leave, exclude={participant_id})
            if hub.bot_runtime is not None:
                await hub.bot_runtime.observe(channel, recorded_leave, caller={"id": user.id, "name": user.username})
        if announced["live_join"] and link_context is not None and link_context.realtime_bridge is not None:
            await link_context.realtime_bridge.broadcast_local_presence_live(
                channel, change="leave", username=user.username
            )
        if mrc_bridge is not None:
            # After hub.leave above on purpose: the bridge LOGOFFs the
            # hub only once this account has no session left in here.
            await mrc_bridge.local_leave(channel, user.username)


# -- direct chat: mutual invite/accept 1:1 fullscreen chat (design doc §6.3) --

# Namespaces a DirectChatInvite's own room_token as a ChatHub channel
# name -- ChatHub itself needs no changes for this (channel_name is
# already just a string key); the prefix only exists so a direct-chat
# room can never collide with a real, named channel someone created.
_DM_CHANNEL_PREFIX = "__dm__:"


@dataclass(frozen=True)
class _DirectChatClosedNotice:
    """Delivered through `ChatHub.broadcast` when one side of a direct
    chat leaves (`/close`, a dropped connection, or account revocation
    disconnecting them elsewhere) -- lets the *other* side's own
    `receive_loop` end the room for them too, the same `_KickNotice`-
    shaped "a distinct object routed through the same queue, recognized
    as ending the loop" idiom `_chat_loop` already uses. Broadcasting
    this is harmless even when nobody is left to receive it (the common
    case: the other side already left first, via their own identical
    broadcast) -- `ChatHub.broadcast` to an empty channel is a no-op."""


def _render_direct_chat_status_line(
    other_user: User, presence: PresenceRegistry, *, accent: int = ACCENT_COLOR
) -> list[_StatusGroup]:
    """The direct-chat pinned status row's content -- deliberately far
    smaller than `_render_chat_status_line`: no topic, no roster, no
    moderator privileges/mute state, none of which mean anything for
    exactly two already-consenting participants. Just who this DM is
    with, whether they're currently away, and the persistent leave
    command. The leave group comes first because `_compose_status_line`
    retains groups from left to right as width shrinks: `/close` is the
    safety/navigation affordance users must not have to remember. Its
    second span is expendable, so a narrow row keeps the compact
    `/close` form before eventually truncating only on terminals too
    narrow to display the command itself."""
    groups: list[_StatusGroup] = [
        [
            _StatusSpan("/close", fg_color=MENU_KEY_COLOR, bold=True),
            _StatusSpan(" leave", fg_color=MUTED_COLOR),
        ],
        [
            _StatusSpan("DM with ", fg_color=MUTED_COLOR),
            _StatusSpan(sanitize_text(other_user.username), fg_color=accent, bold=True),
        ],
    ]
    if presence.is_away(other_user.username):
        groups.append([_StatusSpan("(away)", fg_color=MUTED_COLOR)])
    return groups


async def _ring_bell(session: Session, sender: str) -> None:
    """Ring `session`'s bell for a line from `sender` that has already been
    written, if its limiter allows (issue #1302). A separate write, never
    part of the line, so it is in no transcript and no replay. Callers
    have checked the level and that the scrollback pager is shut."""
    if session_bell_limiter(session).allow(sender):
        await session.write(BEL)


def _direct_chat_mention(
    message: object, other_user: User, user: User, nick: str | None, level: str,
) -> str | None:
    """The sender a direct-chat line rings for, at the mentions level, when
    the other side's line names the caller (issue #1302). The line is
    already rendered as `label: body`; only the body is searched."""
    if not isinstance(message, str) or not rings_for_mentions(level):
        return None
    _label, _sep, body = strip_ansi(message).partition(": ")
    if not mentions_any(body, (user.username, nick)):
        return None
    return f"local:{other_user.username}"


def _render_direct_chat_message(label: str, body: str, *, self_message: bool, accent: int = ACCENT_COLOR) -> str:
    """Render a direct-chat line as independently sanitized/styled
    identity and body spans.

    Direct chat has no persisted message envelope or database-backed
    display-name lookup, so this intentionally remains a small renderer
    over the two strings the room already owns. Sanitizing each segment
    before styling it preserves the same trust boundary as channel chat:
    neither a username nor message text can inject terminal controls,
    and one span's SGR reset cannot erase the other's intended color.
    """
    label_color = SELF_COLOR if self_message else accent
    safe_label = sanitize_text(label)
    safe_body = sanitize_text(body)
    return (
        colored(f"{safe_label}:", fg_color=label_color, bold=self_message)
        + " "
        + colored(safe_body, fg_color=CHAT_BODY_COLOR)
    )


async def _repaint_direct_chat_status_line(
    session: Session, user: User, other_user: User, presence: PresenceRegistry,
    *, accent: int = ACCENT_COLOR, unicode_style: bool = False, truecolor: bool = False,
) -> None:
    """Direct-chat sibling of `_repaint_status_line` -- no `lane.run`
    round trip at all, since nothing here needs a database read (see
    `_render_direct_chat_status_line`'s own docstring). `accent` is
    resolved once by `run_direct_chat_loop`'s own caller and threaded
    down as a plain value the same way -- issue #162's node-wide accent
    override still applies without this frequently-repainted row ever
    needing its own database access. `user` is the viewer (controls the
    row's own active/away background look, same as
    `_repaint_status_line`'s identical parameter); `other_user` is who
    this room is with."""
    height = session.terminal_height
    if height < _PINNED_UI_MIN_HEIGHT:
        return
    groups = _render_direct_chat_status_line(other_user, presence, accent=accent)
    line = _compose_status_line(groups, session.terminal_width, active=not presence.is_away(user.username))
    shelf = _shelf_divider(session.terminal_width, unicode_style=unicode_style, truecolor=truecolor)
    await session.write(
        save_cursor()
        + set_scroll_region(1, height - _PINNED_ROWS)
        + move_cursor(height - 2, 1)
        + clear_line()
        + shelf
        + move_cursor(height - 1, 1)
        + clear_line()
        + line
        + restore_cursor()
    )


@dataclass
class _DirectChatPinnedUIState:
    """Direct-chat sibling of `_PinnedUIState` (GitHub issue #46)."""

    active: bool
    last_height: int | None = None
    accent_color: int = ACCENT_COLOR
    unicode_style: bool = False
    truecolor: bool = False

    async def sync(
        self, session: Session, user: User, other_user: User, presence: PresenceRegistry, live_buffer: LiveInputBuffer
    ) -> int | None:
        height = session.terminal_height
        now_active = height >= _PINNED_UI_MIN_HEIGHT
        resized_in_place = now_active and self.active and height != self.last_height
        if now_active != self.active or resized_in_place:
            if now_active:
                scroll_bottom = height - _PINNED_ROWS
                await session.write(
                    clear_screen() + set_scroll_region(1, scroll_bottom)
                    + move_cursor(scroll_bottom, 1) + _replay_transcript(session, scroll_bottom - 1)
                )
                await _repaint_direct_chat_status_line(
                    session, user, other_user, presence,
                    accent=self.accent_color,
                    unicode_style=self.unicode_style,
                    truecolor=self.truecolor,
                )
                await _repaint_input_row(
                    session, live_buffer, height,
                    accent_color=self.accent_color,
                    unicode_style=self.unicode_style,
                )
            else:
                await session.write(
                    reset_scroll_region() + clear_screen() + move_cursor(height, 1)
                    + _replay_transcript(session, height - 1)
                )
            self.active = now_active
        self.last_height = height
        return height if self.active else None


@records_activity("Direct chat")
async def run_direct_chat_loop(
    session: Session,
    hub: ChatHub,
    presence: PresenceRegistry,
    user: User,
    other_user: User,
    room_token: str,
    *,
    redraw_in_place: bool = False,
    unicode_style: bool = False,
    collapsed: bool = False,
    accent_color: int = ACCENT_COLOR,
    header_color: int | tuple[int, int, int] = HEADER_COLOR,
    truecolor: bool | None = None,
    bell: str = DEFAULT_BELL_LEVEL,
    nick: str | None = None,
    remote_room=None,
) -> None:
    """
    Real-time 1:1 direct chat, until either side types `/close`, the
    connection drops, or the other side leaves first.

    `remote_room` (issue #1368): with a caller of another node, this
    node's half of the room (`netbbs.link.realtime_dm.RemoteDirectRoom`)
    takes the hub room's place, and `other_user` is their `RemotePeer`.

    `bell` is the caller's chat bell level and `nick` their alias, read by
    whoever opened it (issue #1302): a `/dm` invitation from someone else
    rings at the private level, and the other side's line naming the
    caller at the mentions level.
    """
    effective_tc = getattr(session, "supports_truecolor", False) if truecolor is None else truecolor
    room = f"{_DM_CHANNEL_PREFIX}{room_token}"
    participant_id = ParticipantId(username=user.username, session_key=id(session))
    queue = hub.join(room, participant_id) if remote_room is None else None
    pinned_ui: _DirectChatPinnedUIState | None = None
    try:
        initial_height = session.terminal_height
        pinned_ui_enabled = initial_height >= _PINNED_UI_MIN_HEIGHT
        live_buffer = LiveInputBuffer()
        lock = asyncio.Lock()
        pinned_ui = _DirectChatPinnedUIState(
            active=pinned_ui_enabled,
            last_height=initial_height,
            accent_color=accent_color,
            unicode_style=unicode_style,
            truecolor=effective_tc,
        )
        session.line_transcript = _new_transcript()
        if pinned_ui_enabled:
            await session.write(clear_screen() + set_scroll_region(1, initial_height - _PINNED_ROWS))

        close_hint = menu_key("/close", " to leave")
        with entered(session, "Direct chat"):
            heading = screen_title(
                sanitize_text(other_user.username),
                breadcrumb=crumbs(session),
                subtitle="Private, ephemeral conversation",
                width=session.terminal_width,
                clear=redraw_in_place,
                unicode_style=unicode_style, collapsed=collapsed,
                header_color=header_color,
            node_name_gradient=session.node_name_gradient)
        await session.write_line(f"\r\n{heading}")
        await session.write_line(f"Type {close_hint}.")
        if pinned_ui_enabled:
            await _repaint_direct_chat_status_line(
                session, user, other_user, presence,
                accent=accent_color,
                unicode_style=unicode_style,
                truecolor=effective_tc,
            )
            # Neither task is running yet (both are created below) -- no
            # concurrent writer exists at this exact point, so this first
            # paint needs no lock, matching _chat_loop's own entry.
            await _repaint_input_row(
                session, live_buffer, initial_height,
                accent_color=accent_color,
                unicode_style=unicode_style,
            )

        async def deliver(text: str, *, ring: str | None = None) -> None:
            """Same shape as `_chat_loop`'s own `deliver` closure."""
            async with lock:
                height = await pinned_ui.sync(session, user, other_user, presence, live_buffer)
                if height is None:
                    await session.write_line(text)
                else:
                    await _print_and_redraw_input(
                        session, text, live_buffer, height,
                        accent_color=pinned_ui.accent_color,
                        unicode_style=pinned_ui.unicode_style,
                    )
                if ring is not None:
                    await _ring_bell(session, ring)

        async def ring_private(sender: str) -> None:
            if rings_for_private(bell):
                async with lock:
                    await _ring_bell(session, sender)

        session.pinned_notice_hook = deliver
        session.chat_bell_hook = ring_private

        async def receive_remote() -> None:
            from netbbs.link.realtime_dm import LINE, LOST

            while True:
                kind, value = await remote_room.events.get()
                if kind == LINE:
                    rendered = _render_direct_chat_message(
                        other_user.username, value, self_message=False, accent=accent_color,
                    )
                    await deliver(rendered, ring=_direct_chat_mention(rendered, other_user, user, nick, bell))
                    continue
                text = (
                    f"\r\n*** The connection to {sanitize_text(other_user.username)} was lost."
                    if kind == LOST else f"\r\n*** {sanitize_text(other_user.username)} has left the direct chat."
                )
                await deliver(colored(text, fg_color=MUTED_COLOR))
                return

        async def receive_loop() -> None:
            if remote_room is not None:
                await receive_remote()
                return
            while True:
                message = await queue.get()
                if isinstance(message, _DirectChatClosedNotice):
                    await deliver(
                        colored(
                            f"\r\n*** {sanitize_text(other_user.username)} has left the direct chat.",
                            fg_color=MUTED_COLOR,
                        )
                    )
                    return
                if isinstance(message, QueueOverflowNotice):
                    await deliver(
                        colored(
                            f"\r\n*** {message.dropped_count} message(s) dropped -- you fell behind. ***",
                            fg_color=MUTED_COLOR,
                        )
                    )
                    continue
                # Anything else is already a fully rendered/colored
                # string -- the other side's own message, built by their
                # own send_loop below before broadcasting. No structured
                # envelope/self-message-flag distinction is needed here
                # the way _chat_loop's ChannelMessage handling needs one
                # (no scrollback replay to stay consistent with -- see
                # this function's own docstring).
                await deliver(message, ring=_direct_chat_mention(message, other_user, user, nick, bell))

        async def send_loop() -> None:
            while True:
                line = (
                    await session.read_line(live_buffer=live_buffer, lock=lock, viewport=_input_viewport(session))
                ).strip()

                async with lock:
                    pinned_height = await pinned_ui.sync(session, user, other_user, presence, live_buffer)
                    if pinned_height is not None:
                        # `read_line` has atomically cleared live_buffer
                        # after echoing Enter. Paint that empty state
                        # before the committed line is rendered in the
                        # content region, otherwise the old input remains
                        # visible below an identical `you:` line.
                        await _repaint_input_row(
                            session, live_buffer, pinned_height,
                            accent_color=pinned_ui.accent_color, unicode_style=pinned_ui.unicode_style,
                        )
                        await _enter_content_region(session, pinned_height)

                    if not line:
                        continue
                    if line.lower() == "/close":
                        return
                    if remote_room is not None:
                        # Issue #1368: refused before it is shown as said
                        # (review of #1369).
                        from netbbs.net.link_direct import MAX_DIRECT_MESSAGE_BODY_BYTES

                        if len(line.encode("utf-8")) > MAX_DIRECT_MESSAGE_BODY_BYTES:
                            await session.write_line(colored(
                                f"That line is too long to send to another BBS (at most "
                                f"{MAX_DIRECT_MESSAGE_BODY_BYTES} bytes).", fg_color=MUTED_COLOR,
                            ))
                            continue

                    await session.write_line(
                        _render_direct_chat_message("you", line, self_message=True, accent=accent_color)
                    )
                    if remote_room is not None:
                        # A line the link cannot carry ends the chat as
                        # lost, through the receive side.
                        await remote_room.send_line(line)
                        continue
                    rendered_for_other = _render_direct_chat_message(
                        user.username, line, self_message=False, accent=accent_color
                    )
                    await hub.broadcast(room, rendered_for_other, exclude={participant_id})

        receive_task = asyncio.create_task(receive_loop())
        send_task = asyncio.create_task(send_loop())
        try:
            done, pending = await asyncio.wait({receive_task, send_task}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            # Same reasoning as _chat_loop's own identical handling:
            # asyncio.wait() being cancelled does not cancel the tasks it
            # was waiting on.
            for task in (receive_task, send_task):
                task.cancel()
            await asyncio.gather(receive_task, send_task, return_exceptions=True)
            raise
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            task.result()  # re-raise, e.g. SessionClosedError from a dropped connection

        if receive_task in done and pinned_ui.active:
            try:
                # See _chat_loop's own identical comment: without this,
                # whatever the caller had already typed mid-eviction
                # leaks into whatever screen comes next.
                discard_buffered_input = getattr(session, "discard_buffered_input", None)
                if discard_buffered_input is not None:
                    await discard_buffered_input()
                await session.write(
                    reset_scroll_region() + "\r\n" + continue_prompt()
                )
                await session.read_any_key()
            except SessionClosedError:
                pass
    finally:
        session.pinned_notice_hook = None
        session.chat_bell_hook = None
        session.line_transcript = None
        if pinned_ui is not None and pinned_ui.active:
            try:
                await session.write(reset_scroll_region() + clear_screen())
            except SessionClosedError:
                pass
        if remote_room is not None:
            await remote_room.leave()
        else:
            hub.leave(room, participant_id)
            # Issue #120: this is a mandatory room-lifecycle transition, not
            # lossy chat traffic. A full peer queue may evict an older line
            # to make room, but must never substitute QueueOverflowNotice for
            # the close sentinel and leave the peer stuck in a dead room.
            await hub.broadcast(
                room,
                _DirectChatClosedNotice(),
                exclude={participant_id},
                priority=True,
            )


async def run_direct_chat_invite_flow(
    session: Session,
    lane: DatabaseLane,
    hub: ChatHub,
    presence: PresenceRegistry,
    direct_invites: DirectChatInvites,
    session_registry: ActiveSessionRegistry,
    user: User,
    target: User,
    report: Callable[[str], Awaitable[None]] | None = None,
) -> bool:
    """
    Send a mutual direct-chat invite to `target` and run the whole
    handshake to its conclusion, on `session`'s own behalf (design doc
    §6.3) -- shared by the Who screen's own `[I]nvite to chat` action
    (`netbbs.net.directory_flow._caller_who_screen`) and `/dm` (this
    module's own `_handle_dm`), so the two entry points can never drift
    on behavior.

    Distinct from `/msg`/`/private`: those are one-sided (the sender's
    own lines get redirected or delivered once; the target never agrees
    to anything and is never pulled into any shared view). This sends
    every one of `target`'s currently live sessions
    (`ActiveSessionRegistry.sessions_for_username` -- the same "every
    active session, not just one" reasoning `_deliver_private_message`
    already established for `/msg`) an invite, shows `session`'s own
    blocking "waiting for accept" screen, and -- if more than one of
    `target`'s sessions received an invite -- cancels whichever ones
    didn't resolve first the moment any one of them does, so accepting
    (or declining) from one of an account's several simultaneous
    sessions can never leave the others in limbo.

    An invitation opens only on the target's main menu. A target session
    that is anywhere else is told about it in a one-line notice, unless
    a door or a file transfer owns its terminal, and the waiting screen
    says where the invitation will open (issue #843).

    Returns whether a direct chat ran. It clears the screen on its way
    out. An outcome that ends it without a chat (a refusal, a decline, a
    timeout) goes to `report` -- `session.write_line` by default; the
    Who screen announces it for its redrawn list instead (issue #1124).
    """
    report = report or session.write_line
    if await _refuse_live_message(session, lane, target, user, report):
        return False
    if not presence.is_online(target.username):
        await report(
            colored(f"{sanitize_text(target.username)} is not currently online.", fg_color=MUTED_COLOR)
        )
        return False

    invites: dict[object, DirectChatInvite] = {}
    for target_session in session_registry.sessions_for_username(target.username):
        invite = direct_invites.send(user, target_session)
        if invite is not None:
            invites[target_session] = invite

    if not invites:
        await report(
            colored(
                f"{sanitize_text(target.username)} is currently deciding on another invite -- try again shortly.",
                fg_color=MUTED_COLOR,
            )
        )
        return False

    away = [target_session for target_session in invites if not direct_invites.is_watching(target_session)]
    told = 0
    for target_session in away:
        if getattr(target_session, "door_active", False) or getattr(target_session, "binary_transfer_active", False):
            continue
        told += await session_registry.notify_one(
            target_session,
            colored(
                f"\r\n*** {sanitize_text(user.username)} invites you to a direct chat. "
                "Go back to the main menu within a minute to answer. ***",
                fg_color=ALERT_COLOR, bold=True,
            ),
            ring=f"local:{user.username}",
        )

    future_to_session = {invite.outcome: target_session for target_session, invite in invites.items()}

    with entered(session, "Direct chat"):
        heading = screen_title(
            "Invitation sent",
            breadcrumb=crumbs(session),
            subtitle=f"Waiting for {sanitize_text(target.username)} to respond",
            width=session.terminal_width,
            clear=await lane.run(redraw_in_place_enabled, user),
            unicode_style=await lane.run(unicode_style_enabled, user),
            collapsed=await lane.run(breadcrumb_collapsed_enabled, user),
            header_color=await lane.run(effective_header_color_256),
        node_name_gradient=session.node_name_gradient)
    await session.write_line(f"\r\n{heading}")
    if len(away) == len(invites):
        # Every one of the target's sessions is away from its main menu.
        where = "They have been told, and the" if told else "The"
        await session.write_line(
            colored(
                f"{sanitize_text(target.username)} is not at the main menu. {where} invitation "
                "opens when they get there.",
                fg_color=MUTED_COLOR,
            )
        )
    await session.write(f"{menu_key('C', 'ancel')}: ")

    # Issue #121: this is a real key-dispatch loop, not "any completed
    # read means cancel." Unsupported keys are rejected normally and
    # waiting continues. Outcome precedence is explicit and
    # deterministic when events land in one scheduler cycle:
    #
    #   accepted response > local C > decline/timeout > unsupported key.
    #
    # Acceptance wins because DirectChatInvites.respond() has already
    # committed it and removed the target slot; returning "cancelled"
    # afterward would strand the accepting peer alone in the room.
    resolved: list[tuple[object, str]]
    while True:
        cancel_key_task = asyncio.create_task(session.read_key())
        try:
            done, _pending = await asyncio.wait(
                set(future_to_session) | {cancel_key_task}, return_when=asyncio.FIRST_COMPLETED
            )
        except asyncio.CancelledError:
            cancel_key_task.cancel()
            await asyncio.gather(cancel_key_task, return_exceptions=True)
            for target_session in invites:
                direct_invites.cancel(target_session)
            raise

        # Inspect every outcome future, not only the wait() call's
        # snapshot: an acceptance may commit immediately after wait()
        # returns for C but before this coroutine resumes.
        resolved = [
            (future_to_session[future], future.result())
            for future in future_to_session
            if future.done()
        ]
        accepted = next((item for item in resolved if item[1] == "accepted"), None)
        key = cancel_key_task.result() if cancel_key_task in done else None

        if accepted is not None:
            if cancel_key_task not in done:
                cancel_key_task.cancel()
                await asyncio.gather(cancel_key_task, return_exceptions=True)
            break

        if key is not None and key.lower() == "c":
            for target_session in invites:
                direct_invites.cancel(target_session)
            await report(colored("\r\nInvitation cancelled.", fg_color=MUTED_COLOR))
            return False

        if resolved:
            if cancel_key_task not in done:
                cancel_key_task.cancel()
                await asyncio.gather(cancel_key_task, return_exceptions=True)
            break

        # Only an unsupported key completed. Preserve the existing
        # echo-aware rejection rules (Ctrl-L/Ctrl-R were never echoed)
        # and start another read without disturbing the live invites.
        assert key is not None
        await session.write(reject_unhandled_key(key))

    # Prefer an acceptance if it happens to land in the same wait cycle
    # as another session's decline/timeout or the inviter's C key.
    accepted_session, outcome = next((r for r in resolved if r[1] == "accepted"), resolved[0])
    for target_session, invite in invites.items():
        if target_session != accepted_session:
            direct_invites.cancel(target_session)

    if outcome == "accepted":
        await session.write_line(colored(f"\r\n{sanitize_text(target.username)} accepted.", fg_color=SUCCESS_COLOR))
        await run_direct_chat_loop(
            session, hub, presence, user, target, invites[accepted_session].room_token,
            redraw_in_place=await lane.run(redraw_in_place_enabled, user),
            unicode_style=await lane.run(unicode_style_enabled, user),
            collapsed=await lane.run(breadcrumb_collapsed_enabled, user),
            accent_color=await lane.run(effective_accent_color_256),
            header_color=await lane.run(effective_header_color_256),
            bell=await lane.run(bell_level, user),
            nick=await lane.run(get_nick, user),
        )
        return True
    elif outcome == "declined":
        await report(colored(f"\r\n{sanitize_text(target.username)} declined.", fg_color=MUTED_COLOR))
    else:  # "timed_out" -- "cancelled" never reaches here (that's only ever this same inviter's own cancel_key_task path above)
        await report(
            colored(f"\r\n{sanitize_text(target.username)} didn't respond in time.", fg_color=MUTED_COLOR)
        )
    return False


#: Issue #1368: how long a caller waits for another node's caller to answer,
#: the same as for a local invitation. This side's clock decides.
REMOTE_INVITE_TIMEOUT_SECONDS = 60.0


async def run_remote_direct_chat_invite_flow(
    session: Session,
    lane: DatabaseLane,
    hub: ChatHub,
    presence: PresenceRegistry,
    user: User,
    address: str,
    *,
    link_context: LinkContext | None,
    report: Callable[[str], Awaitable[None]] | None = None,
) -> bool:
    """`/dm name@TheirBBS` and Who's [I]nvite on a remote entry (issue
    #1368): invite a caller of another node to a direct chat and run the
    handshake, as `run_direct_chat_invite_flow` does for a local one --
    the same waiting screen, C to cancel, and outcomes. A caller who
    blocks this one, has opted out, or is not online reads as not
    reachable, never as a reason. Returns whether a chat ran."""
    from netbbs.chat.direct_invites import RemotePeer
    from netbbs.link.node_profiles import link_address_label
    from netbbs.link.realtime_dm import LOST, DirectChatRefused
    from netbbs.net.link_direct import (
        UNREACHABLE_NOTE,
        _identity_caution,
        _node_label,
        check_live_reachability,
        parse_remote_address,
    )

    report = report or session.write_line
    chats = link_context.direct_chats if link_context is not None else None
    if chats is None:
        await report(colored("Direct chats with callers of other BBSes aren't available here.", fg_color=MUTED_COLOR))
        return False
    fingerprint = await check_live_reachability(session, address, link_context=link_context, report=report)
    if fingerprint is None:
        return False
    target_user, _node = parse_remote_address(address)
    node_label = sanitize_text(_node_label(link_context, fingerprint))
    label = link_address_label(sanitize_text(target_user), node_label)
    if not chats.peer_capable(fingerprint):
        await report(colored(
            f"{node_label} doesn't support direct chats yet; /msg {label} still works.", fg_color=MUTED_COLOR,
        ))
        return False
    caution = await lane.run(_identity_caution, fingerprint)
    if caution:
        await session.write_line(colored(sanitize_text(caution), fg_color=MUTED_COLOR, bold=True))
    try:
        invite = await chats.invite(
            fingerprint, from_user=user.username,
            from_label=sanitize_text(await lane.run(display_label, user)), to_user=target_user, peer_label=label,
        )
    except DirectChatRefused:
        await report(colored(f"{label} {UNREACHABLE_NOTE}", fg_color=MUTED_COLOR))
        return False

    with entered(session, "Direct chat"):
        heading = screen_title(
            "Invitation sent",
            breadcrumb=crumbs(session),
            subtitle=f"Waiting for {label} to respond",
            width=session.terminal_width,
            clear=await lane.run(redraw_in_place_enabled, user),
            unicode_style=await lane.run(unicode_style_enabled, user),
            collapsed=await lane.run(breadcrumb_collapsed_enabled, user),
            header_color=await lane.run(effective_header_color_256),
        node_name_gradient=session.node_name_gradient)
    await session.write_line(f"\r\n{heading}")
    await session.write(f"{menu_key('C', 'ancel')}: ")

    # The same precedence as a local invitation: an acceptance beats this
    # caller's C in the same turn; the other side was told it is accepted.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + REMOTE_INVITE_TIMEOUT_SECONDS
    outcome: str | None = None
    try:
        while outcome is None:
            key_task = asyncio.create_task(session.read_key())
            try:
                done, _pending = await asyncio.wait(
                    {key_task, invite.answer}, timeout=max(0.0, deadline - loop.time()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                if not key_task.done():
                    key_task.cancel()
                    await asyncio.gather(key_task, return_exceptions=True)
            if invite.answer.done():
                outcome = invite.answer.result()
            elif key_task in done and key_task.result().lower() == "c":
                outcome = "cancelled"
                await chats.withdraw(invite, "cancelled")
                await report(colored("\r\nInvitation cancelled.", fg_color=MUTED_COLOR))
                return False
            elif not done:
                await chats.withdraw(invite, "timed_out")
                outcome = "timed_out"
            elif key_task in done:
                await session.write(reject_unhandled_key(key_task.result()))
    finally:
        # Review of #1369: a dropped connection or any other way out while
        # waiting withdraws it too, so a later accept opens no orphan room.
        if outcome is None:
            await chats.withdraw(invite, "cancelled")

    if outcome == "accepted" and invite.room is not None:
        await session.write_line(colored(f"\r\n{label} accepted.", fg_color=SUCCESS_COLOR))
        await run_direct_chat_loop(
            session, hub, presence, user,
            RemotePeer(username=label, user_id=target_user, node_fingerprint=fingerprint, caution=caution),
            invite.chat_id,
            redraw_in_place=await lane.run(redraw_in_place_enabled, user),
            unicode_style=await lane.run(unicode_style_enabled, user),
            collapsed=await lane.run(breadcrumb_collapsed_enabled, user),
            accent_color=await lane.run(effective_accent_color_256),
            header_color=await lane.run(effective_header_color_256),
            bell=await lane.run(bell_level, user),
            nick=await lane.run(get_nick, user),
            remote_room=invite.room,
        )
        return True
    if outcome == "declined":
        await report(colored(f"\r\n{label} declined.", fg_color=MUTED_COLOR))
    elif outcome == "busy":
        await report(colored(
            f"\r\n{label} is currently deciding on another invite -- try again shortly.", fg_color=MUTED_COLOR,
        ))
    elif outcome == "timed_out":
        await report(colored(f"\r\n{label} didn't respond in time.", fg_color=MUTED_COLOR))
    else:  # unavailable, or the link was lost
        note = UNREACHABLE_NOTE if outcome != LOST else "could not be reached: the connection was lost."
        await report(colored(f"\r\n{label} {note}", fg_color=MUTED_COLOR))
    return False
