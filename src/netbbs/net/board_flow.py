"""
Message-board browsing and posting: `[M]essage boards` (and every route
into it -- a Community's page, `[N]ew scan`,
`[/] Find`), one bounded page of posts at a time (design doc, issue #10),
composing/editing/tombstoning a post, and quoted-reply rendering.

Split out of `netbbs.net.login_flow` (that module's own maintenance
split -- see its module docstring): the largest single concern pulled
out of that file, but a genuinely self-contained one -- nothing here
calls back into `login_flow` itself, only outward into shared
preference/rendering/domain modules. `_show_board` is this module's own
main entry point from elsewhere in the split (the main menu, `[N]ew
scan`, `[/] Find` search-hit selection) -- extracted before those other
pieces specifically so they could import it cleanly from here rather
than from `login_flow` (which will, once every other screen group is
also split out, hold only session-entry/auth logic).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from netbbs.activity import (
    ensure_board_baseline,
    follow,
    is_following,
    mark_board_read,
    record_post_opened,
    unread_post_count,
    unread_post_ids,
    unfollow,
)
from netbbs.attestation import format_stored_name_for_resource, meets_name_requirement
from netbbs.auth.users import User, get_user_by_id
from netbbs.boards import (
    MAX_BODY_BYTES,
    MAX_SUBJECT_BYTES,
    Board,
    Post,
    PostError,
    PostPage,
    create_post,
    edit_post,
    list_boards,
    list_posts_page,
    set_post_exempt,
    set_post_pinned,
    shown_post_refs,
    WITHDRAWN_PLACEHOLDER,
    list_post_revisions,
    tombstone_post,
    visible_post,
    withdraw_post,
)
from netbbs.boards.boards import current_board
from netbbs.boards.categories import Category, list_subcategories, list_top_level_categories
from netbbs.boards.categories import get_category_by_id as get_board_category_by_id
from netbbs.boards.posts import BoardGoneError, count_pending_posts, sweep_expired_posts, visible_crosspost_copies
from netbbs.config import get_crosspost_board_limit
from netbbs.boards.polls import (
    PollError,
    PollSpec,
    answers_locked,
    close_poll,
    get_poll,
    has_votes,
    may_manage_poll,
    poll_approved,
    poll_closed,
    tally,
    update_poll,
    user_vote,
)
from netbbs.communities import (
    get_community,
    get_effective_min_write_level,
    get_effective_name_requirement,
    meets_read_gate,
    meets_resource_age,
    meets_write_gate,
    resource_age_gate,
    resource_age_visible,
    resource_needs_verification,
)
from netbbs.age_requirement import age_verification_refusal
from netbbs.link.node_profiles import identity_for_fingerprint, present_link_author_label
from netbbs.link.trust import TrustSubject
from netbbs.link.boards import (
    LinkContext,
    board_origin_fingerprint,
    is_board_closed,
    is_board_linked,
    linked_board_ids,
    posting_here,
    posting_refusal,
    queue_board_post_edit_if_linked,
    queue_board_post_if_linked,
    queue_board_post_moderator_edit_if_linked,
    queue_board_post_tombstone_if_linked,
)
from netbbs.permissions import InsufficientLevelError
from netbbs.link.polls import queue_board_poll_vote_if_linked
from netbbs.moderation import BoardPermission, has_permission
from netbbs.ftn.networks import is_board_ftn
from netbbs.qwknet.networks import is_board_qwknet
from netbbs.qwknet.exchange import queue_post_if_qwknet
from netbbs.ftn.scanner import export_post_if_ftn, real_name_refusal
from netbbs.mail import MAX_MAIL_SUBJECT_BYTES
from netbbs.file_refs import FileRef, body_with_link_text, open_ref, refs_some_readers_cannot_open
from netbbs.net.board_list_banner import load_board_list_banner, load_board_list_slot_art
from netbbs.net.art_pacing import art_speed, art_time_limit
from netbbs.net.list_art import BOARD_LIST, list_slot_fields
from netbbs.net.breadcrumb_preference import breadcrumb_collapsed_enabled
from netbbs.net.chat_flow import NAME_GATE_NOTE
from netbbs.net.char_input import HELP_KEY, REDRAW_KEY, EditorKey, EditorKeyKind, help_key_label, page_step, reject_unhandled_key
from netbbs.net.row_numbers import ROW_NUMBER_WIDTH, read_row_number, row_number_label, row_range_label
from netbbs.net.color_depth_preference import effective_truecolor
from netbbs.net.composition import (
    ReviewAction,
    characters_over,
    edit_line_body,
    ReviewPlace,
    read_subject,
    review_composition,
    show_compose_screen,
    too_long_message,
)
from netbbs.net.confirm import prompt_yes_no
from netbbs.net.detail_view import show_detail
from netbbs.net.draft_storage import (
    delete_draft,
    draft_under_review,
    drafts_directory,
    forget_draft,
    load_draft,
    load_draft_fields,
    offer_draft_recovery,
    save_draft_fields,
)
from netbbs.net.editor_preference import fullscreen_editor_enabled
from netbbs.net.file_ref_view import (
    attached_rows,
    change_attached_files,
    file_actions,
    get_referenced_file,
    ref_rows,
)
from netbbs.net.file_transfer import TransferGrants
from netbbs.net.help_overlay import show_help, show_menu_help
from netbbs.net.mail_flow import (
    caller_mail_refusal, mail_blocked_notice, mail_someone, post_reply_key, split_link_address,
)
from netbbs.net.live_access import Visit, board_refusal, visiting
from netbbs.net.location import crumbs, entered
from netbbs.net.menu_description_preference import menu_description_level
from netbbs.net.node_theme import (
    effective_accent_color,
    effective_accent_color_256,
    effective_header_color,
    effective_header_color_256,
)
from netbbs.net.notices import announce, pending_notice_rows, take_notices, write_notices
from netbbs.net.picker import ListColumn, pick_item
from netbbs.net import poll_view
from netbbs.net.prose_editor import EditorHeader, edit_prose
from netbbs.net.ansi_editor import edit_ansi_art
from netbbs.net.post_color_preference import post_colors_enabled
from netbbs.net.redraw_preference import redraw_in_place_enabled
from netbbs.gate_summary import gates_line, resource_gates, unmet_gates, unmet_gates_shown
from netbbs.net.session import Session, physical_terminal_width, post_body_width, write_prompt
from netbbs.net.crosspost_flow import (
    CROSSPOST_KEY,
    CrosspostTargets,
    choose_crosspost_boards,
    crosspost_action,
    crosspost_rows,
    publish_crosspost,
)
from netbbs.net.shared_account import (
    authored_earlier_by_shared_account,
    earlier_guest_refusal,
    note_created_this_call,
)
from netbbs.net.session_activity import records_activity
from netbbs.net.sort_ui import SORT_MODE_LABELS, prompt_sort_change
from netbbs.net.unicode_style_preference import unicode_style_enabled
from netbbs.rendering import (
    LABEL_COLOR,
    METADATA_COLOR,
    MUTED_COLOR,
    RULE_COLOR,
    SUCCESS_COLOR,
    MenuEntry,
    badge,
    colored,
    empty_state,
    list_rule,
    list_width,
    menu_key,
    menu_row,
    reflow,
    sanitize_text,
    screen_title,
)
from netbbs.rendering.ansi import strip_ansi
from netbbs.rendering.charset import art_glyphs_to_cp437_controls, ellipsis_for
from netbbs.rendering.detail import Section, Styled
from netbbs.rendering.post_body import (
    art_body_from_editor,
    art_styles_editable,
    plain_post_body,
    post_body_mode,
    post_body_rows,
    post_body_text,
    split_signature,
    styled_post_body,
)
from netbbs.rendering.reflow import wrap_terminal_text
from netbbs.rendering.rot13 import rot13
from netbbs.rendering.width import cut_to_width, display_width, wrap_to_width
from netbbs.quoting import quote_body, reply_subject
from netbbs.row_identity import still_exists
from netbbs.signature import append_signature, get_signature
from netbbs.sort_preferences import get_effective_sort_mode, set_sort_preference
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane
from netbbs.timeutil import content_date_for_display

_MAX_PLAIN_POST_LINES = 200


# The board list's table (issue #679): activity is fixed-width so it can be
# scanned down the page; "about" is the flexible last column.
# What the board list's columns say, for its help screen.
_BOARD_LIST_HELP = (
    "Each board says what is new for you: \"not visited yet\", \"caught up\", or how many "
    "posts you have not opened. A name in [brackets] is a category holding more boards. "
    "\"needs verification\" means the board asks for a verified name or age before you take part."
)


_BOARD_LIST_COLUMNS = [
    ListColumn("activity", len("not visited yet"), MUTED_COLOR),
    ListColumn("about", 30, MUTED_COLOR),
]


@records_activity("Boards")
async def _browse_boards(
    session: Session,
    db: Database,
    user: User,
    *,
    community_id: int | None = None,
    community_scoped: bool = False,
    link_context: LinkContext | None = None,
    transfers: TransferGrants | None = None,
) -> None:
    """Entry point: browse from the top level (no category selected yet).
    `transfers` is the node's browser-transfer grants, for downloading a
    file a post points at (issue #842). Everything under it is under
    "Message boards" (`netbbs.net.location`)."""
    with entered(session, "Message boards"):
        await _browse_boards_in_category(
            session, db, user, category_id=None,
            community_id=community_id, community_scoped=community_scoped,
            link_context=link_context, transfers=transfers,
        )


def visible_boards(db: Database, user: User, *, community_id: int | None, community_scoped: bool) -> list[Board]:
    """Every board `user` can see under the given Community filter --
    what a Community's page offers and counts (design doc §16, issue
    #838)."""
    boards = [
        b for b in list_boards(db)
        if meets_read_gate(db, user, b) and resource_age_visible(db, user, b)
    ]
    if community_scoped:
        boards = [b for b in boards if b.community_id == community_id]
    return boards


async def _browse_boards_in_category(
    session: Session,
    db: Database,
    user: User,
    *,
    category_id: int | None,
    community_id: int | None = None,
    community_scoped: bool = False,
    link_context: LinkContext | None = None,
    transfers: TransferGrants | None = None,
) -> None:
    """
    Browse boards within a category (or the top level, if `category_id`
    is `None`), picking via the shared picker (`netbbs.net.picker`)
    instead of typing exact names — see design doc phasing sign-off notes
    for why. Directly answers a real usability problem: a flat list mixes
    unrelated topics together (e.g. one politics board sitting in the
    middle of a dozen vintage-computing boards under any sort order),
    which categories are meant to fix.

    Categories and boards are shown together in one mixed list — pick a
    category to drill in (recursing into this same function, naturally
    capped at two levels since a sub-category has no further
    sub-categories to recurse into), or pick a board directly to open it.
    Falls back to a flat board-only list at any level with no categories,
    identical to the pre-category browsing experience.

    One correctness detail: `Category` and `Board` rows come from
    different tables, so their database IDs can collide (both start at
    1) — mixed into one picker call, two different rows would share one
    identity (the picker reopens a list on a row by it). Disambiguated
    by negating category IDs for picker purposes only (`-item.id`) —
    boards keep their real, positive ID unchanged.

    `community_id`/`community_scoped` (design doc §16) narrow
    browsing to one Community's boards (`community_scoped=True`,
    `community_id=X`), boards outside every Community
    (`community_scoped=True`, `community_id=None` --
    `board.community_id == None` filters identically to the
    real-Community case, no special-casing needed), or no filter at all
    (`community_scoped=False`, the default, and what the main menu's
    `[M]essage boards` uses -- issue #838). The unfiltered list is
    titled "Available message boards", a Community's "Message boards",
    and a category's list its name; each is the frame of the screen that
    named itself (`netbbs.net.location`, issue #1246), so the Community
    and the category show in the breadcrumb as the path walked.
    Category leak prevention ("only show/offer categories
    currently used by ≥1 resource in this Community") only applies when
    `community_scoped` -- the unfiltered path shows every category
    exactly as it always has.

    Sort mode (design doc, dogfood feature request): unlike
    `netbbs.net.chat_flow._pick_channel`, `list_boards` already
    supports every mode (`"activity"`/`"alphabetical"`/`"recent"`/
    `"volume"`) directly against real, persisted columns -- no
    in-memory hub state to separately combine in, so a mode switch is
    just re-calling `_load` with a different `order_by`.
    `get_effective_sort_mode` resolves against this call's own
    `category_id`/Community scope, exactly the scope the `[O]rder`
    command's own save-scope prompt offers. This module has no
    `DatabaseLane` (unlike chat's long-running loop, board browsing
    here just calls `Database` directly), so persistence is a plain
    synchronous `set_sort_preference` call wrapped in an async closure
    for `netbbs.net.sort_ui.prompt_sort_change`'s own `persist` seam.
    """
    # name_requirement deliberately does not gate reading here -- it's a
    # participation/accountability requirement (design doc §18 point 7:
    # "mutual visible accountability" among people posting), not a
    # content-restriction the way min_age is; see can_post's own check,
    # below, for where it actually applies.
    effective_community_id = community_id if community_scoped else None
    # GitHub issue #176: resolved once, reused for both pick_item calls
    # below (flat and mixed-with-categories) -- shows at every level of
    # board browsing this recursive function reaches (top level, a
    # category, a Community's scope), not only the very
    # first unfiltered screen, matching this feature's own scoping
    # decision.
    board_masthead = load_board_list_banner(db, max_width=physical_terminal_width(session))
    # The SysOp's art as the list itself (issue #929), or None.
    board_slot_art = load_board_list_slot_art(db)
    board_slot_fields = list_slot_fields(session, db, user) if board_slot_art is not None else None
    # The list's art plays at its speed on the first visit (issue #929).
    board_art_speed = art_speed(db, BOARD_LIST)
    board_art_limit = art_time_limit(db, BOARD_LIST)

    def _load(order_by: str) -> tuple[list[Board], list[Category]]:
        all_boards = [
            b for b in list_boards(db, order_by=order_by)
            if meets_read_gate(db, user, b)
            and resource_age_visible(db, user, b)
        ]
        if community_scoped:
            all_boards = [b for b in all_boards if b.community_id == community_id]
        boards_here = [b for b in all_boards if b.category_id == category_id]

        categories_here = (
            list_top_level_categories(db) if category_id is None else list_subcategories(db, category_id)
        )
        if community_scoped:
            used_category_ids = {b.category_id for b in all_boards if b.category_id is not None}
            if category_id is None:
                categories_here = [
                    c for c in categories_here
                    if c.id in used_category_ids
                    or any(sub.id in used_category_ids for sub in list_subcategories(db, c.id))
                ]
            else:
                categories_here = [c for c in categories_here if c.id in used_category_ids]
        return boards_here, categories_here

    current_mode = get_effective_sort_mode(
        db, user, "board", community_id=effective_community_id, category_id=category_id
    )
    category_name = get_board_category_by_id(db, category_id).name if category_id is not None else None
    community = get_community(db, effective_community_id)
    community_name = community.name if community is not None else None
    mode_box = {"mode": current_mode}

    async def _persist_sort_choice(mode: str, scope_kwargs: dict) -> None:
        set_sort_preference(db, user, "board", mode, **scope_kwargs)

    async def _run_sort_prompt() -> str | None:
        return await prompt_sort_change(
            session, persist=_persist_sort_choice,
            community_id=effective_community_id, community_name=community_name,
            category_id=category_id, category_name=category_name, sysop_order=True,
        )

    def _sort_label() -> str:
        return SORT_MODE_LABELS[mode_box["mode"]]

    unicode_style = unicode_style_enabled(db, user)
    collapsed = breadcrumb_collapsed_enabled(db, user)
    redraw_in_place = redraw_in_place_enabled(db, user)
    accent_color = effective_accent_color(session, db)
    header_color = effective_header_color(session, db)
    if category_name is not None:
        title = sanitize_text(category_name)
    else:
        title = "Message boards" if community_scoped else "Available message boards"
    description_level = menu_description_level(db, user)
    about_separator = " · " if unicode_style else " - "

    # What `[N]ew scan` already knows, on the list a caller picks from
    # (issue #679): whether a board has anything new, and whether it is
    # Linked or asks for a verified name before posting (design doc §3.6
    # puts the gate note ahead of the free-form description).
    def _activity(item: Category | Board) -> tuple[str, int]:
        if isinstance(item, Category):
            return "", MUTED_COLOR
        count = unread_post_count(db, user, item)
        if count is None:
            return "not visited yet", MUTED_COLOR
        if count == 0:
            return "caught up", MUTED_COLOR
        return f"{count} new", SUCCESS_COLOR

    def _about(item: Category | Board) -> str:
        if isinstance(item, Category):
            return item.description or "(category)"
        # Linked is said by the name's colour now (issue #1104), not a
        # "[LINK]" word here that a narrow terminal or slot art dropped.
        parts = []
        if resource_needs_verification(db, user, item):
            parts.append(NAME_GATE_NOTE)
        if item.description:
            parts.append(item.description)
        return about_separator.join(parts)

    def _columns_of(item: Category | Board) -> list[str | tuple[str, int]]:
        return [_activity(item), _about(item)]

    # The one value a row in the SysOp's art has room for: the gate note
    # when the caller can't post yet (design doc §3.6), else what is new.
    # Read once per list below, since the picker asks for every row's
    # value to size the column.
    board_slot_values: dict[int, str] = {}

    def _read_slot_values(boards: list[Board]) -> None:
        board_slot_values.clear()
        for board in boards:
            if resource_needs_verification(db, user, board):
                board_slot_values[board.id] = NAME_GATE_NOTE
            else:
                board_slot_values[board.id] = _activity(board)[0]

    def _slot_column_of(item: Category | Board) -> str:
        return board_slot_values.get(item.id, "") if isinstance(item, Board) else ""

    def _prose_of(item: Category | Board) -> str | None:
        """The same facts as one line, for a terminal too narrow for the
        table -- activity first, since that is what a caller scans for."""
        activity, _ = _activity(item)
        return about_separator.join(part for part in (activity, _about(item)) if part) or None

    # Issue #1389 (design doc §6.10): offline mail is an action of the
    # top-level list, under the key its label starts with -- [O] is this
    # list's [O]rder already.
    offline_keys: dict = {}
    offline_nav: list[MenuEntry] = []
    if category_id is None and not community_scoped:
        async def _offline_mail() -> None:
            from netbbs.net.qwk_flow import offline_mail

            await offline_mail(session, db, user, link_context=link_context, transfers=transfers)
            return None

        offline_keys = {"q": _offline_mail}
        offline_nav = [MenuEntry(label=menu_key("Q", "WK offline mail"), brief="Packets to read offline")]

    # Back from a board or a category comes back to this list, on the row
    # left (issue #839): it used to return past it, to the menu the list
    # was opened from. Reloaded each time, since reading changes what is new.
    reopen_at: int | None = None
    while True:
        boards_here, categories_here = _load(mode_box["mode"])
        linked_boards = linked_board_ids(db)

        def _linked(item: Category | Board, linked_boards: set[int] = linked_boards) -> bool:
            return isinstance(item, Board) and item.id in linked_boards

        if board_slot_art is not None:
            _read_slot_values(boards_here)
        if not categories_here:
            async def on_sort_flat() -> list[Board] | None:
                new_mode = await _run_sort_prompt()
                if new_mode is None:
                    return None
                mode_box["mode"] = new_mode
                new_boards, _ = _load(new_mode)
                return new_boards

            board = await pick_item(
                session,
                boards_here,
                name_of=lambda b: b.name,
                stable_id_of=lambda b: b.id,
                description_of=_prose_of,
                columns=_BOARD_LIST_COLUMNS,
                column_values_of=_columns_of,
                description_level=description_level,
                title=title,
                own=True,
                empty_message="No message boards are available to you yet.",
                help_about=_BOARD_LIST_HELP,
                on_sort=on_sort_flat,
                sort_label=_sort_label,
                redraw_in_place=redraw_in_place,
                unicode_style=unicode_style,
                collapsed=collapsed,
                accent_color=accent_color,
                header_color=header_color,
                masthead=board_masthead,
                start_stable_id=reopen_at,
                slot_art=board_slot_art,
                slot_column_of=_slot_column_of,
                slot_fields=board_slot_fields,
                art_speed=board_art_speed,
                art_limit=board_art_limit,
                art_once=BOARD_LIST,
                linked_of=_linked,
                live_keys=offline_keys or None,
                live_nav=offline_nav,
            )
            if board is None:
                return
            reopen_at = board.id
            await _show_board(session, db, board, user, link_context=link_context, transfers=transfers)
            continue

        mixed: list[Category | Board] = [*categories_here, *boards_here]

        def render_name(item: Category | Board) -> str:
            return f"[{item.name}]" if isinstance(item, Category) else item.name

        def stable_id(item: Category | Board) -> int:
            return item.id if isinstance(item, Board) else -item.id

        async def on_sort_mixed() -> list[Category | Board] | None:
            new_mode = await _run_sort_prompt()
            if new_mode is None:
                return None
            mode_box["mode"] = new_mode
            new_boards, _ = _load(new_mode)
            return [*categories_here, *new_boards]

        selected = await pick_item(
            session,
            mixed,
            name_of=render_name,
            stable_id_of=stable_id,
            on_sort=on_sort_mixed,
            sort_label=_sort_label,
            description_of=_prose_of,
            columns=_BOARD_LIST_COLUMNS,
            column_values_of=_columns_of,
            description_level=description_level,
            title=title,
            own=True,
            empty_message="No message boards are available to you yet.",
            help_about=_BOARD_LIST_HELP,
            redraw_in_place=redraw_in_place,
            unicode_style=unicode_style,
            collapsed=collapsed,
            accent_color=accent_color,
            header_color=header_color,
            masthead=board_masthead,
            start_stable_id=reopen_at,
            slot_art=board_slot_art,
            slot_column_of=_slot_column_of,
            slot_fields=board_slot_fields,
            art_speed=board_art_speed,
            art_limit=board_art_limit,
            art_once=BOARD_LIST,
            linked_of=_linked,
            live_keys=offline_keys or None,
            live_nav=offline_nav,
        )
        if selected is None:
            return
        reopen_at = stable_id(selected)

        if isinstance(selected, Category):
            with entered(session, sanitize_text(selected.name)):
                await _browse_boards_in_category(
                    session, db, user, category_id=selected.id,
                    community_id=community_id, community_scoped=community_scoped,
                    link_context=link_context, transfers=transfers,
                )
        else:
            await _show_board(session, db, selected, user, link_context=link_context, transfers=transfers)


def _can_edit_post(db: Database, post: Post, user: User) -> bool:
    """The post's own original author, no grant needed, or anyone
    holding `BoardPermission.EDIT` -- the exact same authorization
    `netbbs.boards.posts.edit_post` itself enforces, checked here too
    so `[E]dit` only offers itself when it would actually succeed,
    rather than letting a SysOp compose a whole edit only to be
    rejected at the very end. `False` for an already-tombstoned post
    (design doc §9.5, issue #88) -- `edit_post` itself refuses those too."""
    if post.tombstoned_at is not None:
        return False
    return post.author_user_id == user.id or has_permission(
        db, user, object_type="board", object_id=post.board_id, permission=BoardPermission.EDIT
    )


def _earlier_guest_post(session: Session, db: Database, post: Post, user: User) -> bool:
    """Whether `post` is the shared guest account's from before this call,
    so that authorship cannot be this session's (issue #1075). Refused
    outright rather than falling back to `BoardPermission.EDIT`: the guest
    account cannot hold a moderator grant (`netbbs.guest`), and an edit by
    the post's own account is carried over the Link as the author's."""
    if post.author_user_id is None or post.author_user_id != user.id:
        return False
    return authored_earlier_by_shared_account(session, "post", post.root_post_id)


def _can_tombstone_post(db: Database, post: Post, user: User) -> bool:
    """`BoardPermission.DELETE`, no author bypass (design doc §9.5,
    issue #88) -- the exact same authorization `netbbs.boards.posts.
    tombstone_post` itself enforces, checked here so `[T]ombstone` only
    offers itself when it would actually succeed. `False` for an
    already-tombstoned post."""
    if post.tombstoned_at is not None:
        return False
    return has_permission(db, user, object_type="board", object_id=post.board_id, permission=BoardPermission.DELETE)


def _can_pin_post(db: Database, post: Post, user: User) -> bool:
    """`BoardPermission.EDIT`, no author bypass -- what `set_post_pinned`
    and `set_post_exempt` enforce (design doc §5.3). A pin is this
    node's own presentation and is never carried over the Link, so a
    carried board's moderator pins for this node's callers only."""
    if post.tombstoned_at is not None:
        return False
    if post.withdrawn and not (post.pinned or post.exempt_from_expiry):
        # A withdrawn post may be unpinned or un-kept, never pinned or kept.
        return False
    return has_permission(db, user, object_type="board", object_id=post.board_id, permission=BoardPermission.EDIT)


# What each key of the post reader does, for its help screen. One row each:
# a moderator on a poll they started can see every one of them at once.
_READ_POST_HELP = {
    "r": "A reply on this board, for everyone to read",
    "v": "Vote, or change your vote, until the poll closes",
    "m": "A private letter to the author",
    "g": "Download a file this post points at",
    "h": "Earlier versions of this post, as they read then",
    "w": "Replace your text with [withdrawn by author]",
    "e": "Change the text; readers see the new version",
    "t": "Remove the post for its readers; no undo",
    "o": "Yes lists it at the top of the board",
    "k": "Yes keeps it when the board's old posts expire",
    "c": "End the voting now; no undo",
    "d": "Show spoiler text decoded, on your screen only",
    "n": "The next post on this board",
    "p": "The post before this one",
}


def _toggle_post_flag(session: Session, db: Database, post: Post, user: User, *, pin: bool) -> None:
    """Flip `post`'s pin (`pin=True`) or its expiry exemption, and say
    what changed as an outcome above the next screen."""
    try:
        if pin:
            set_post_pinned(db, post, not post.pinned, changed_by=user)
            outcome = (
                "Post unpinned: it is back among the dated posts." if post.pinned
                else "Post pinned: it is listed at the top of this board."
            )
        else:
            set_post_exempt(db, post, not post.exempt_from_expiry, changed_by=user)
            outcome = (
                "Post no longer kept: it expires with the others." if post.exempt_from_expiry
                else "Post kept: it will not expire."
            )
    except PostError as exc:
        announce(session, f"Not changed: {exc}.", tone="error")
        return
    announce(session, outcome, tone="success")


# -- the post list (issue #679) ------------------------------------------------
#
# A board page is a list: one row per post, as many rows as the terminal
# holds, with a cursor. A post is read one at a time in `_read_post`, where its
# actions live. This replaced a page of five posts with their full bodies
# inline, which scrolled its own header away on any post longer than a few
# lines and left actions to pick their post by a typed digit.

# Fewer rows than this are not a list worth paging; more than this is a wall.
_MIN_LIST_ROWS = 3
_MAX_LIST_ROWS = 30
# Below this width the row is prose ("subject -- author, date") instead of
# columns (design doc §3.6: a table that does not fit becomes prose again).
_TABLE_MIN_WIDTH = 60
_NEW_MARKER = "new"
_PIN_MARKER = "pin"
# The caller's own post or edit awaiting a moderator (issue #678).
_HELD_MARKER = "held"
_MARKER_WIDTH = max(len(_NEW_MARKER), len(_PIN_MARKER), len(_HELD_MARKER))
# The row a pinned block adds to the list: the plain rule parting it from
# the dated posts (its labelled "Pinned" rule replaces the top rule).
_PINNED_BLOCK_ROWS = 1
# The two-column lead ("> " or "  ") and the four two-space gaps between
# the five columns. The rows fill `list_width`, which keeps the terminal's
# last column free, and the rules around them are drawn as wide.
_ROW_FURNITURE = 2 + 4 * 2
_AUTHOR_MAX_WIDTH = 24
_SUBJECT_MIN_WIDTH = 8
_HINT_MIN_HEIGHT = 20
_DESCRIPTION_ROWS = 2
# A list with fewer rows than this is worth trading the action bar's
# descriptions for.
_COMFORTABLE_LIST_ROWS = 6
# Rows around the list that are neither header nor action bar: the blank
# row, the column heading, the two rules, the blank row after, the hint
# and the prompt.
_LIST_FURNITURE_ROWS = 7


def _read_only_reason(db: Database, user: User, board: Board, *, closed: bool) -> str | None:
    """Why `[P]ost` is not offered, when the caller can read but not post
    (design doc §3.6: tell a caller why something present will refuse them).
    `None` when they can post. A closed board says so in its own notice."""
    if closed:
        return None
    write_level = get_effective_min_write_level(db, board)
    if not meets_write_gate(db, user, board):
        return f"Read only: posting needs level {write_level}."
    if not meets_name_requirement(db, user, get_effective_name_requirement(db, board)):
        return f"Read only: posting {NAME_GATE_NOTE}."
    if not meets_resource_age(db, user, board):
        return "Read only: posting has an age requirement you do not meet."
    return None


def _linked_note(db: Database, board: Board, link_context: LinkContext | None) -> str | None:
    """"linked from X" for a board this node carries, "Linked" for one it
    originated -- the marker remote files already carry and boards lacked."""
    if not is_board_linked(db, board):
        return None
    origin = board_origin_fingerprint(db, board)
    if link_context is not None and origin == link_context.node_identity.fingerprint:
        return "Linked"
    return f"linked from {identity_for_fingerprint(db, origin).label}"


def _post_row_cells(db: Database, post: Post, *, name_requirement: str | None) -> tuple[str, str, str]:
    """Subject, author and date as plain cells. Tabs become spaces before
    anything is measured: `sanitize_text` keeps a tab, the width helpers
    count it as no column, and the transport writes it as one -- a subject
    full of tabs would otherwise overrun its column and the page budget."""
    subject = sanitize_text(post.subject).replace("\t", " ")
    author = strip_ansi(_author_display_name(db, post, name_requirement=name_requirement)).replace("\t", " ")
    when = content_date_for_display(post.created_at, db)
    return subject, author, when


def _column_widths(
    cells: list[tuple[str, str, str]], *, width: int
) -> tuple[int, int, int] | None:
    """(subject, author, date) widths that fit `width`, or `None` when no
    readable table fits and the rows should be prose instead. The author
    column gives way before the subject does: which post it is matters
    more than who wrote it, and the reader shows the author in full."""
    if width < _TABLE_MIN_WIDTH:
        return None
    date_width = max([display_width(w) for _, _, w in cells] + [len("Posted")])
    available = list_width(width) - ROW_NUMBER_WIDTH - _MARKER_WIDTH - date_width - _ROW_FURNITURE
    author_width = min(
        _AUTHOR_MAX_WIDTH,
        max([display_width(a) for _, a, _ in cells] + [len("Author")]),
        max(len("Author"), available // 3),
    )
    subject_width = available - author_width
    if subject_width < _SUBJECT_MIN_WIDTH:
        return None
    return subject_width, author_width, date_width


def _post_list_rows(
    db: Database,
    posts: list[Post],
    *,
    width: int,
    highlighted: int | None,
    new_ids: set[int],
    name_requirement: str | None,
    accent: int | tuple[int, int, int],
    held_edits: frozenset[str] = frozenset(),
) -> list[str]:
    """One row per post, fitted to `width` in display columns. The number is
    what a digit key opens; the highlighted row is drawn in reverse video,
    the way the file area draws its cursor."""
    cells = [_post_row_cells(db, post, name_requirement=name_requirement) for post in posts]
    rows: list[str] = []
    widths = _column_widths(cells, width=width)
    if widths is None:
        for index, (post, (subject, author, when)) in enumerate(zip(posts, cells)):
            marker = _row_marker(post, new_ids, held_edits)
            marker = f"{marker} " if marker else ""
            # The date goes first when the row is this narrow: subject and
            # author say which post it is, and the reader shows the date.
            plain = cut_to_width(f"{row_number_label(index + 1)} {marker}{subject} -- {author}", list_width(width))
            rows.append(
                colored(plain, reverse=True) if index == highlighted
                else colored(plain, fg_color=MUTED_COLOR if _dimmed(post) else None)
            )
        return rows
    subject_width, author_width, date_width = widths
    marker_width = _MARKER_WIDTH
    for index, (post, (subject, author, when)) in enumerate(zip(posts, cells)):
        number = row_number_label(index + 1)
        subject_cell = _pad(cut_to_width(subject, subject_width), subject_width)
        marker = _row_marker(post, new_ids, held_edits)
        marker_cell = _pad(marker, marker_width)
        author_cell = _pad(cut_to_width(author, author_width), author_width)
        date_cell = _pad(cut_to_width(when, date_width), date_width)
        if index == highlighted:
            rows.append(colored(
                f"> {number}  {subject_cell}  {marker_cell}  {author_cell}  {date_cell}", reverse=True
            ))
            continue
        rows.append(
            "  "
            + colored(number, fg_color=accent)
            + "  "
            + colored(subject_cell, fg_color=MUTED_COLOR if _dimmed(post) else None)
            + "  "
            + (colored(marker_cell, fg_color=SUCCESS_COLOR, bold=True) if marker == _NEW_MARKER
               else colored(marker_cell, fg_color=accent))
            + "  "
            + colored(author_cell, fg_color=METADATA_COLOR)
            + "  "
            + colored(date_cell, fg_color=METADATA_COLOR)
        )
    return rows


def _row_marker(post: Post, new_ids: set[int], held_edits: frozenset[str] = frozenset()) -> str:
    """"held" for the caller's own post awaiting a moderator (issue #678) --
    never news to its author, and listed to nobody else -- else "new"
    for a post this caller has not opened, else "held" for a post with an
    edit of theirs awaiting a moderator, else "pin" for a pinned one (issue
    #675) -- a pinned post is also listed first, so "new" is the one worth
    the column when it is both."""
    if post.status == "pending":
        return _HELD_MARKER
    if post.id in new_ids:
        return _NEW_MARKER
    if post.root_post_id in held_edits:
        return _HELD_MARKER
    return _PIN_MARKER if post.pinned else ""


def _dimmed(post: Post) -> bool:
    """A removed post, or the caller's own post nobody else sees yet."""
    return post.tombstoned_at is not None or post.status == "pending"


def _post_list_heading(posts: list[Post], *, width: int, db: Database, name_requirement: str | None) -> str | None:
    """The column heading row, or `None` below the table width."""
    if not posts:
        return None
    cells = [_post_row_cells(db, post, name_requirement=name_requirement) for post in posts]
    widths = _column_widths(cells, width=width)
    if widths is None:
        return None
    subject_width, author_width, date_width = widths
    marker_width = _MARKER_WIDTH
    text = (
        f"  {'#':>{ROW_NUMBER_WIDTH}}  {_pad('Subject', subject_width)}  {' ' * marker_width}  "
        f"{_pad('Author', author_width)}  {_pad('Posted', date_width)}"
    )
    return colored(text.rstrip(), fg_color=LABEL_COLOR, bold=True)


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - display_width(text))


def _queue_entry(count: int) -> MenuEntry:
    """[Q]ueue for a caller who may approve posts here (issue #678), with
    how many wait."""
    return MenuEntry(label=menu_key("Q", f"ueue ({count})"), brief="Approve or reject held posts")


def _list_options(
    page: PostPage, *, can_post: bool, has_draft: bool, row_count: int, has_unread: bool,
    can_draw: bool = False, following: bool = False, queue_count: int = 0, can_poll: bool = False,
) -> list[MenuEntry]:
    options = []
    if row_count:
        options.append(MenuEntry(label=menu_key(row_range_label(row_count), "/Enter read"), brief="Read a post"))
    if page.has_older:
        options.append(MenuEntry(label=menu_key("<", " Older"), brief="Show older posts"))
    if page.has_newer:
        options.append(MenuEntry(label=menu_key(">", " Newer"), brief="Show newer posts"))
        options.append(MenuEntry(label=menu_key("R", "ecent"), brief="Jump to the newest page"))
    if can_post:
        options.append(MenuEntry(label=menu_key("P", "ost"), brief="Write a new post"))
    if can_draw:
        options.append(MenuEntry(label=menu_key("A", "rt post"), brief="Draw a post in the ANSI art editor"))
    if can_poll:
        options.append(_POLL_MENU_ENTRY)
    if has_draft:
        options.append(_DRAFT_MENU_ENTRY)
    if has_unread:
        options.append(MenuEntry(label=menu_key("M", "ark all read"), brief="Count every post here as read"))
    if queue_count:
        options.append(_queue_entry(queue_count))
    # Issue #675: a followed board is listed first in [N]ew scan.
    options.append(
        MenuEntry(label=menu_key("F", "ollow: on"), brief="Stop following this board") if following
        else MenuEntry(label=menu_key("F", "ollow: off"), brief="List this board first in New scan")
    )
    options.append(MenuEntry(label=menu_key("B", "ack"), brief="Return to the previous menu"))
    return options


def _bounded_rows(text: str, width: int, rows: int) -> list[str]:
    """`text` wrapped to `width` (one column kept free) and cut to `rows`
    rows, the last ending in "..." when anything was cut."""
    wrapped = wrap_to_width(" ".join(text.split()), max(1, width - 1)) or [""]
    if len(wrapped) <= rows:
        return wrapped
    kept = wrapped[:rows]
    kept[-1] = cut_to_width(kept[-1], max(1, width - 4)) + "..."
    return kept


def _count_rows(text: str, width: int) -> int:
    return wrap_terminal_text(text, max(1, width)).count("\r\n") + 1 if text else 0


async def _read_list_key(session: Session) -> tuple[EditorKey, bool]:
    """A structured key, so Up/Down/Enter arrive as keys, with the plain
    `read_key` fallback lightweight sessions need. The flag says whether the
    key was echoed (only a `read_key` echoes), so a rejection erases only
    what was drawn -- the same contract `detail_view` keeps."""
    read_editor_key = getattr(session, "read_editor_key", None)
    if read_editor_key is not None:
        try:
            return await read_editor_key(distinguish_ctrl_h=True), False
        except NotImplementedError:
            pass
    return EditorKey(EditorKeyKind.CHAR, char=await session.read_key()), True


_LIST_HELP = [
    "One row per post: subject, author and date. \"new\" is a post you have not",
    "opened yet, \"pin\" one a moderator keeps at the top, \"held\" your own post",
    "or edit waiting for a moderator; nobody else sees it until it is approved.",
    "",
    "Up/Down, Enter  read the highlighted post, or type its number (05)",
    "< >             older / newer posts (PgUp/PgDn, Left/Right too)",
    "R               back to the newest posts",
    "P               write a post everyone who reads this board sees",
    "A               draw a post in the ANSI art editor",
    "N               start a poll: a question, its answers, a closing date",
    "D               pick up or delete the draft you saved here",
    "Q               approve or reject posts held for a moderator",
    "M               count every post on this board as read",
    "F               follow this board: New scan lists it first",
    "Ctrl-L          draw the list again",
    "B or Esc        back (Esc first clears a highlighted row)",
    "",
    "A key is offered only where it works. Open a post to reply, vote, mail",
    "its author or download the files it points at.",
]


_SAVED_DRAFT_NOTICE = "You have a saved post draft for this message board from an earlier session."
_SAVED_DRAFT_KEPT_NOTICE = "Your draft is still saved -- [D]raft on this board resumes it."
_CLOSED_BOARD_NOTICE = "This message board is closed. It can be read, but it takes no new posts."
_STAYS_LOCAL_NOTICE = "Other nodes carrying this board keep the original: only its origin can change it for them."


def _moderation_stays_local(
    db: Database, board: Board, link_context: LinkContext | None, user: User | None = None,
    permission: str = "EDIT",
) -> bool:
    """Whether a moderator's edit or removal on `board` changes this node's
    copy only. On a Linked board only the origin's moderation is signed
    and sent (`queue_board_post_moderator_edit_if_linked`,
    `queue_board_post_tombstone_if_linked`, design doc §9.5), and a
    delegated Link moderator's (issue #1357); everywhere else it is local,
    and the moderator is told so (issue #677)."""
    if not is_board_linked(db, board):
        return False
    if link_context is None:
        return True
    if board_origin_fingerprint(db, board) == link_context.node_identity.fingerprint:
        return False
    if user is None:
        return True
    from netbbs.link.moderators import holds_link_permission
    from netbbs.moderation.roles import BoardPermission

    return not holds_link_permission(
        db, user, object_type="board", object_id=board.id, permission=BoardPermission[permission],
    )
_DRAFT_MENU_ENTRY = MenuEntry(label=menu_key("D", "raft"), brief="Resume or discard your saved draft")
# Issue #1299: a poll is a post with answers to vote on. The design entry
# named it Po[l]l; a key is its label's first letter (§3.5), and N is free.
_POLL_MENU_ENTRY = MenuEntry(label=menu_key("N", "ew poll"), brief="Ask a question to vote on")


@dataclass(frozen=True)
class _BoardRights:
    """What a board's screen offers one caller, by the settings stored now."""

    closed: bool
    can_post: bool
    may_reply: bool
    can_draw: bool
    can_poll: bool
    can_approve: bool
    body_mode: str
    name_requirement: str | None
    gates: list
    unmet: frozenset
    #: Not compared: it depends on the terminal's width, not only the board.
    read_only_reason: str | None = field(compare=False)


def _board_rights(
    session: Session, db: Database, board: Board, user: User, *, own_fingerprint: str | None, unicode_style: bool,
) -> _BoardRights:
    # A closed Linked board refuses every new post (`create_post`, design
    # doc §9.5), so [P]ost is not offered on one: the caller would write a
    # whole post before learning that (issue #677).
    closed = is_board_closed(db, board)
    passes_gates = (
        not closed
        and meets_write_gate(db, user, board)
        and meets_resource_age(db, user, board)
        and meets_name_requirement(db, user, get_effective_name_requirement(db, board))
    )
    # Issue #1443: a board that sends real names to its FTN network takes no
    # post from an author without a verified one, or with one too long for
    # the network -- a SysOp, whom the name gate lets through, included. Said
    # here, before anything is written for nothing.
    real_name_problem = real_name_refusal(db, board, user) if passes_gates else None
    may_write = passes_gates and real_name_problem is None
    # Issue #993: the board's origin may have kept new threads, or all
    # posting, to its own callers. [P]ost (a new thread) and [R]eply follow
    # it here instead of a post being refused after it was written.
    posting = posting_here(db, board, own_fingerprint=own_fingerprint)
    can_post = may_write and posting == "all"
    may_reply = may_write and posting != "none"
    body_mode = post_body_mode(
        board_allows_color=board.allow_color, reader_wants_color=post_colors_enabled(db, user)
    )
    # The ANSI art editor is a third way to write a post, on a board that
    # shows color (issue #711).
    can_draw = can_post and board.allow_color
    # Issue #1299: a poll is a new thread, never on a board gated to an FTN
    # network, which has no way to carry one. On a Linked board it travels
    # with its post, and its votes as signed events.
    can_poll = can_post and not is_board_ftn(db, board) and not is_board_qwknet(db, board)  # issue #1481
    name_requirement = get_effective_name_requirement(db, board)
    # The gates this board applies, named under its title (issue #1105),
    # with the ones this caller does not meet marked (issue #1115).
    board_gates = resource_gates(db, board)
    board_unmet = unmet_gates(db, user, board)
    if can_post:
        read_only_reason = None
    elif real_name_problem is not None:
        read_only_reason = f"Read only: {real_name_problem}"
    elif may_write:
        read_only_reason = posting_refusal(db, board, own_fingerprint=own_fingerprint, is_reply=False)
    elif unmet_gates_shown(
        board_gates, board_unmet, width=session.terminal_width, unicode_style=unicode_style,
        ellipsis=ellipsis_for(session, unicode_style=unicode_style),
    ):
        # The marked gate on the "Requires:" line already says why; a
        # second "Read only: posting needs level N." repeated it (#1115).
        # Only when the line really shows it: a narrow screen cuts the line
        # (review on #1116), and then the separate reason stays.
        read_only_reason = None
    else:
        read_only_reason = _read_only_reason(db, user, board, closed=closed)
    # Issue #678: a caller who may approve posts here decides on them here,
    # not only a SysOp in the console.
    can_approve = has_permission(
        db, user, object_type="board", object_id=board.id, permission=BoardPermission.APPROVE
    )
    return _BoardRights(
        closed=closed, can_post=can_post, may_reply=may_reply, can_draw=can_draw, can_poll=can_poll,
        can_approve=can_approve, body_mode=body_mode, name_requirement=name_requirement,
        gates=board_gates, unmet=board_unmet, read_only_reason=read_only_reason,
    )


@records_activity(lambda args: args["board"].name)
async def _show_board(
    session: Session,
    db: Database,
    board: Board,
    user: User,
    *,
    link_context: LinkContext | None = None,
    initial_cursor: tuple[str, str] | None = None,
    transfers: TransferGrants | None = None,
) -> None:
    """`board`'s screen, named after the board, so a post, a reply and a
    review are under it in the breadcrumb (`netbbs.net.location`)."""
    # A caller put out while inside (issue #1625) returns from here too, with
    # the reason announced for the list they came from.
    async with visiting(session, db.path, lambda asked: board_refusal(asked, board, user)) as visit:
        with entered(session, sanitize_text(board.name)):
            try:
                await _board_screen(
                    session, db, board, user, visit,
                    link_context=link_context, initial_cursor=initial_cursor, transfers=transfers,
                )
            except BoardGoneError:
                # Deleted while the caller was on it. Its number may be a newer
                # board's by now, which this caller did not open (issue #1626).
                announce(session, f"The message board {board.name!r} no longer exists.", tone="error")
            except InsufficientLevelError:
                # Refused between two looks at the board: an ordinary refusal,
                # never a lost connection.
                visit.check(db)
                announce(session, f"You may no longer do that on {board.name}.", tone="error")


async def _board_screen(
    session: Session,
    db: Database,
    board: Board,
    user: User,
    visit: Visit,
    *,
    link_context: LinkContext | None = None,
    initial_cursor: tuple[str, str] | None = None,
    transfers: TransferGrants | None = None,
) -> None:
    """
    Show `board`, one bounded page of posts at a time (design doc,
    issue #10) — never the whole board, however large its history.

    The page is a list, one row per post, as many rows as the terminal
    holds (issue #679); a post is read one at a time in `_read_post`,
    which is also where the post's own actions are. The board's own
    frame draws with `own=True`; a post, a composition and a review draw
    as its children.

    Opens on the *newest* page, confirmed with Thiesi over keeping the
    old oldest-first default: an active board's most recent activity is
    what's actually useful to see on arrival, not its oldest history —
    directly answers the original complaint that returning to a board
    re-rendered everything, most of which was already read. `initial_
    cursor` (issue #56's `[N]ew scan` "jump to first unread"), if given,
    overrides this just for the very first render -- opens on the page
    immediately *after* that cursor instead of the newest page; every
    later Older/Newer/Recent navigation in this same call is unaffected.

    Composing a new post is a first-class `[P]ost` menu option inside
    the browsing loop (GitHub issue #40), not something a `[B]ack`
    choice used to silently fall through into on its way out (GitHub
    issue #39) -- `[B]ack` now always means back, nothing else.

    `link_context` (design doc), if given, is used by
    `_compose_new_post` to queue a `board_post` event when `board` is
    Linked -- `None` (Link disabled on this node, or a direct test call
    site) simply means a new post here never propagates over Link,
    same degrade-gracefully shape every other optional context uses.
    """
    # A board that wants a verified age is listed for a caller old enough
    # by their own birthdate, marked "needs verification" (issue #1082),
    # so entering it is where they are told what to do. Checked here, on
    # the way in, so every list, scan, search and jump that opens a board
    # refuses the same way.
    if resource_age_gate(db, user, board) == "unverified":
        announce(session, age_verification_refusal("This message board"), tone="error")
        return
    board_name = sanitize_text(board.name)
    description_level = menu_description_level(db, user)
    redraw_in_place = redraw_in_place_enabled(db, user)
    unicode_style = unicode_style_enabled(db, user)
    collapsed = breadcrumb_collapsed_enabled(db, user)
    truecolor = effective_truecolor(session, db, user)
    own_fingerprint = link_context.node_identity.fingerprint if link_context is not None else None

    def _may_do() -> _BoardRights:
        return _board_rights(
            session, db, board, user, own_fingerprint=own_fingerprint, unicode_style=unicode_style,
        )

    visit.check(db)  # it may have changed since the caller's list was read
    board = current_board(db, board) or board
    may = _may_do()

    def _look_again() -> bool:
        """Go by the board as stored now (issue #1625): its settings, and
        what this caller holds on it, can change while they are here. Asked
        after each key and before each page load. Raises `PutOut` for one who
        may no longer read it. Returns whether what the screen offers changed;
        one who may no longer write reads on."""
        nonlocal board, may
        visit.check(db)
        before = may
        board = current_board(db, board) or board
        may = _may_do()
        return may != before

    linked_note = _linked_note(db, board, link_context)

    def _gates_note() -> str | None:
        return gates_line(
            may.gates, width=session.terminal_width, unicode_style=unicode_style,
            ellipsis=ellipsis_for(session, unicode_style=unicode_style), unmet=may.unmet,
        )

    # A first visit counts what is already here as read; from then on a
    # post is read once it is opened, and only then (issue #710).
    ensure_board_baseline(db, user, board)
    unread = {"count": unread_post_count(db, user, board) or 0}
    # Whether the action bar offers [M]ark all read. Decided when a page is
    # fetched, with the page's row budget, and only ever withdrawn between
    # fetches: a bar that grew after the budget was set would push the list
    # off the screen.
    unread["menu"] = bool(unread["count"])
    separator = " · " if unicode_style else " - "
    follows = {"on": is_following(db, user, "board", board.id)}
    def _queue_count() -> int:
        return count_pending_posts(db, board) if may.can_approve else 0

    async def _open_queue() -> None:
        """The board's moderation queue, on the console's own screens. The
        board page reads through `db`; those screens run on a lane, opened
        for as long as the queue is."""
        from netbbs.net.admin_moderation import _pending_posts_screen

        lane = DatabaseLane(db.path)
        try:
            await _pending_posts_screen(session, lane, user, board, link_context=link_context)
        finally:
            lane.close()

    def _toggle_follow() -> None:
        """[F]ollow (issue #675): a followed board is listed first in
        [N]ew scan. Offered on the post list and on an empty board alike."""
        if not still_exists(db, "board", board):
            raise BoardGoneError("this message board no longer exists")
        if follows["on"]:
            unfollow(db, user, "board", board.id)
            announce(session, "No longer following this board.", tone="muted")
        else:
            follow(db, user, "board", board.id)
            announce(session, "Following this board: New scan lists it first.")
        follows["on"] = not follows["on"]

    def _new_ids(current_page: PostPage) -> set[int]:
        return unread_post_ids(db, user, board, current_page.posts)

    def _frame(current_page: PostPage, *, row_count: int | None = None, measuring: bool = False) -> tuple[str, str]:
        """Everything above the list's rows and everything below them."""
        subtitle = ["Older posts" if current_page.has_newer else "Newest posts"]
        if unread["count"]:
            subtitle.append(f"{unread['count']} new")
        if linked_note:
            subtitle.append(linked_note)
        header = screen_title(
            board_name,
            breadcrumb=crumbs(session, own=True),
            subtitle=separator.join(subtitle),
            width=session.terminal_width,
            clear=redraw_in_place,
            unicode_style=unicode_style, collapsed=collapsed,
            header_color=effective_header_color(session, db),
            node_name_gradient=session.node_name_gradient,
        )
        notes = []
        gates_note = _gates_note()
        if gates_note:
            notes.append(gates_note)
        if board.description:
            # At most two rows: a description has no length limit and can
            # arrive over Link, and the list is what the caller came for
            # (Codex review on #719).
            notes.extend(
                colored(row, fg_color=MUTED_COLOR)
                for row in _bounded_rows(sanitize_text(board.description), session.terminal_width, _DESCRIPTION_ROWS)
            )
        if may.closed:
            notes.append(colored(_CLOSED_BOARD_NOTICE, fg_color=MUTED_COLOR))
        elif may.read_only_reason:
            notes.append(colored(may.read_only_reason, fg_color=MUTED_COLOR))
        has_draft = _has_saved_draft()
        if has_draft:
            notes.append(colored(_SAVED_DRAFT_NOTICE, fg_color=MUTED_COLOR))
        above = "\r\n".join(["", header, *notes])
        options = _list_options(
            current_page, can_post=may.can_post, has_draft=has_draft,
            row_count=len(current_page.posts) if row_count is None else row_count,
            # The page budget measures the longer `[F]ollow: off`, so
            # following never changes how many posts fit (Codex review on #788).
            has_unread=unread["menu"], can_draw=may.can_draw, following=follows["on"] and not measuring,
            queue_count=_queue_count(), can_poll=may.can_poll,
        )
        # Descriptions double the action bar. Where they would leave the
        # list fewer rows than a page worth having, the bar goes compact:
        # the posts are what the caller came for (Codex review on #719).
        # Decided against the busiest bar this board can draw, the one the
        # page budget measures, so the budget and the drawn frame agree.
        busiest = menu_row(
            _list_options(
                PostPage(posts=[], has_older=True, has_newer=True),
                can_post=may.can_post, has_draft=has_draft, row_count=9, has_unread=unread["menu"],
                can_draw=may.can_draw, following=True,  # the longer label
                queue_count=999 if may.can_approve else 0, can_poll=may.can_poll,
            ),
            width=session.terminal_width, height=session.terminal_height,
            description_level=description_level,
        )
        room = (
            session.terminal_height - _count_rows(above, session.terminal_width)
            - _count_rows(busiest, session.terminal_width) - _LIST_FURNITURE_ROWS
        )
        compact = description_level != "off" and room < _COMFORTABLE_LIST_ROWS
        menu = menu_row(
            options, width=session.terminal_width, height=session.terminal_height,
            description_level="off" if compact else description_level,
        )
        below_rows = [menu]
        # A hint is the first thing a short terminal can spare: the list's
        # rows are what the caller came for.
        if session.terminal_height >= _HINT_MIN_HEIGHT:
            below_rows.append(colored(f"(Up/Down to move, {help_key_label(session)} for help)", fg_color=MUTED_COLOR))
        below = "\r\n".join(below_rows)
        return above, below

    def _page_limit() -> int:
        """As many rows as fit under the frame, measured against the
        busiest frame this board can draw -- a page does not change size
        because [N]ewer appeared on it."""
        width = session.terminal_width
        unread["menu"] = bool(unread["count"])
        # Nine rows, so the read entry is in the action bar exactly as a
        # populated page draws it (Codex review on #719).
        above, below = _frame(PostPage(posts=[], has_older=True, has_newer=True), row_count=9, measuring=True)
        fixed = (
            _count_rows(above, width) + 1 + (1 if width >= _TABLE_MIN_WIDTH else 0) + 2 + 1
            + _count_rows(below, width) + pending_notice_rows(session) + 1
        )
        return max(_MIN_LIST_ROWS, min(_MAX_LIST_ROWS, session.terminal_height - fixed))

    async def _render(current_page: PostPage, highlighted: int | None) -> None:
        width = session.terminal_width
        above, below = _frame(current_page)
        # As wide as the rows, which fill the terminal less its last column.
        rule_color = 238 if truecolor else RULE_COLOR
        rule = list_rule(width, unicode_style=unicode_style, color=rule_color)
        lines = [above, ""]
        heading = _post_list_heading(current_page.posts, width=width, db=db, name_requirement=may.name_requirement)
        if heading is not None:
            lines.append(heading)
        rows = _post_list_rows(
            db, current_page.posts, width=width, highlighted=highlighted,
            new_ids=_new_ids(current_page), name_requirement=may.name_requirement,
            accent=effective_accent_color(session, db), held_edits=current_page.held_edits,
        )
        pinned = current_page.pinned_count
        if pinned:
            # The pinned block under its own labelled rule, parted from the
            # dated posts by a plain one (issue #675). The labelled rule
            # takes the place of the plain top rule, so the block costs one
            # row -- `_PINNED_BLOCK_ROWS`, which the page budget reserves.
            lines.append(list_rule(width, unicode_style=unicode_style, color=rule_color, label="Pinned"))
            lines.extend(rows[:pinned])
            if rows[pinned:]:
                lines.append(rule)
            lines.extend(rows[pinned:])
        else:
            lines.append(rule)
            lines.extend(rows)
        lines.extend([rule, "", below])
        for line in lines:
            await session.write_line(line)
        await write_notices(session)
        await session.write("Choice: ")

    def _refetch_current_page(*, limit: int | None = None) -> PostPage:
        """Re-fetches whichever page is currently on screen, using the
        exact cursor that produced it -- not always the newest page.
        Needed after an in-place edit (which never moves a post's feed
        position, see netbbs.boards.posts._resolve_current_version)
        so [E]diting a post doesn't also silently jump the SysOp back
        to page one as an unrelated side effect."""
        _look_again()
        rows = limit if limit is not None else _page_limit()
        if page_anchor is None:
            return list_posts_page(
                db, board, user, limit=rows, with_pinned=True, pinned_block_rows=_PINNED_BLOCK_ROWS
            )
        mode, cursor = page_anchor
        return list_posts_page(
            db, board, user, limit=rows, with_pinned=True, pinned_block_rows=_PINNED_BLOCK_ROWS, **{mode: cursor}
        )

    def _refetch_keeping(current_page: PostPage, highlighted: int | None) -> tuple[PostPage, int | None]:
        """The page on screen, refetched at the budget of the moment -- which
        counts an outcome notice just queued, and a resized terminal -- with
        the highlight on the post it was on, not on its row number (Codex
        review on #719 and #723). Should the smaller page lose that post off
        its end, the page keeps its size instead: a row too many is better
        than Enter opening a different post."""
        was_on = (
            current_page.posts[highlighted].post_id
            if highlighted is not None and highlighted < len(current_page.posts) else None
        )
        fresh = _refetch_current_page()
        if was_on is None or not fresh.posts:
            return fresh, None
        for candidate in (fresh, _refetch_current_page(limit=len(current_page.posts))):
            index = next((i for i, listed in enumerate(candidate.posts) if listed.post_id == was_on), None)
            if index is not None:
                return candidate, index
        # The post itself is gone (removed, expired, hidden).
        return fresh, min(highlighted, len(fresh.posts) - 1)

    async def _render_fresh(current_page: PostPage, highlighted: int | None = None) -> None:
        """Render after anything that can change what is unread -- a post
        read, written, removed, or the page refetched. Showing the list
        marks nothing read (issue #710): only opening a post does.

        The unread count is counted once on arrival and kept from there --
        one fewer for each unread post opened, none after [M]ark all read --
        rather than recounted here: a carried board's count checks trust
        post by post (Codex review on #723)."""
        if not unread["count"]:
            unread["menu"] = False
        await _render(current_page, highlighted)

    async def _read_post(index: int) -> int | None:
        """Read `page.posts[index]`, one post to a screen, and step to the
        post before or after it -- across page boundaries -- until
        `[B]ack`. Returns the index, on the page now current, of the post
        last read, so the list comes back with the cursor on it -- or
        `None` when the page emptied while the caller read (a removal, a
        trust change, the expiry sweep) and there is no post to put it on.

        Built on `show_detail`, which keeps the title, the byline and the
        action bar on screen while a long post pages under them."""
        nonlocal page, page_anchor
        detail_page = 0
        # The post shown ROT-13 decoded (issue #1473): a toggle on the post
        # on screen only, so stepping to another post, or back, shows it as
        # it was written. Nothing is stored.
        decoded_post_id: str | None = None
        while True:
            post = page.posts[index]
            # Opening a post is what makes it read (issue #710), recorded as
            # it is shown, so a dropped connection loses nothing already read.
            # Whether it was new is taken first: the byline says so on the
            # screen that opens it (Codex review on #723).
            was_new = bool(unread_post_ids(db, user, board, [post]))
            if was_new:
                unread["count"] = max(0, unread["count"] - 1)
            if record_post_opened(db, user, board, post):
                # The opened-set cap gave other unread posts up as read.
                unread["count"] = unread_post_count(db, user, board) or 0
            width = session.terminal_width
            title = screen_title(
                sanitize_text(post.subject),
                breadcrumb=crumbs(session),
                width=width,
                clear=False,
                unicode_style=unicode_style, collapsed=collapsed,
                header_color=effective_header_color(session, db),
                node_name_gradient=session.node_name_gradient,
            )
            # The caller's own post awaiting a moderator (issue #678): nothing
            # can be done with it until it is approved or rejected.
            held = post.status == "pending"
            byline = _post_byline(
                db, post, name_requirement=may.name_requirement, is_new=was_new,
                separator=separator, width=width,
                held="post" if held else "edit" if post.root_post_id in page.held_edits else None,
                also_in=[copy_board.name for copy_board, _copy in visible_crosspost_copies(db, user, post)],
            )
            can_decode = post.layout != "art" and post.tombstoned_at is None and not post.withdrawn
            decoded = can_decode and decoded_post_id == post.post_id
            body_rows = post_body_rows(
                rot13(post.body) if decoded else post.body, post_body_width(session, post.layout), may.body_mode,
                truecolor=truecolor, layout=post.layout,
            )
            # Files the post points at (issue #842), as this reader finds
            # them: a file in an area closed to them is not named.
            refs = shown_post_refs(db, post)
            byline = [*byline, *ref_rows(
                [open_ref(db, user, ref) for ref in refs], accent=effective_accent_color(session, db),
            )]
            # A poll's answers and results, under the post (issue #1299).
            poll = get_poll(db, post.root_post_id)
            sections = [Section(None, [Styled(body_rows)])]
            can_vote = can_close_poll = False
            if poll is not None:
                closed_poll = poll_closed(db, poll)
                approved_poll = poll_approved(db, poll)
                can_vote = may.may_reply and approved_poll and not closed_poll and not held
                can_close_poll = (
                    not held and not closed_poll and may_manage_poll(db, poll, post.author_user_id, board, user)
                )
                view = poll_view.PollView(
                    poll=poll, tally=tally(db, poll), mine=user_vote(db, poll, user), closed=closed_poll,
                    approved=approved_poll,
                    hidden="taken down" if post.tombstoned_at is not None else "withdrawn" if post.withdrawn else None,
                    can_vote=can_vote, linked=poll.link_root_id is not None,
                )
                sections.append(Section("Poll", [Styled(poll_view.poll_block_rows(
                    db, view, width=width, unicode_style=unicode_style, accent=effective_accent_color(session, db),
                ))]))
            has_previous = index > 0 or (page.has_older and page.oldest_cursor is not None)
            has_next = index < len(page.posts) - 1 or (page.has_newer and page.newest_cursor is not None)
            actions = []
            # Anyone who may post here may answer a post that is still there
            # (issue #675).
            can_reply = may.may_reply and post.tombstoned_at is None and not held
            if can_reply:
                actions.append(("r", menu_key("R", "eply")))
            if can_vote:
                actions.append(("v", menu_key("V", "ote")))
            # A private reply to the author (issue #821), to anyone who may
            # read the post, whether or not they may post here.
            mail_target = (
                _post_author_mail_target(db, post, user, link_context=link_context)
                if post.tombstoned_at is None and not held and caller_mail_refusal(session, db, user) is None
                else None
            )
            if mail_target is not None:
                actions.append(("m", menu_key("M", "ail author")))
            if refs and post.tombstoned_at is None:
                actions.append(("g", menu_key("G", "et file")))
            # An edited or removed post's versions, for moderators only
            # (issue #675, decided with the maintainer).
            can_see_history = not held and (post.is_edited or post.tombstoned_at is not None) and has_permission(
                db, user, object_type="board", object_id=post.board_id, permission=BoardPermission.EDIT
            )
            if can_see_history:
                actions.append(("h", menu_key("H", "istory")))
            # The author takes their own post back (issue #675).
            can_withdraw = (
                post.author_user_id is not None and post.author_user_id == user.id
                and post.tombstoned_at is None and not post.withdrawn and not held
            )
            if can_withdraw:
                actions.append(("w", menu_key("W", "ithdraw")))
            can_edit = not held and _can_edit_post(db, post, user)
            if can_edit:
                actions.append(("e", menu_key("E", "dit")))
            can_tombstone = not held and _can_tombstone_post(db, post, user)
            if can_tombstone:
                actions.append(("t", menu_key("T", "ake down")))
            can_pin = not held and _can_pin_post(db, post, user)
            if can_pin:
                # Toggles show their state (issue #1158); `P` is Previous post.
                actions.append(("o", menu_key("O", "n top: yes" if post.pinned else "n top: no")))
                # Keeping a post only means something where posts expire,
                # or where one was kept before the board stopped expiring.
                if board.max_post_age_days is not None or post.exempt_from_expiry:
                    actions.append(("k", menu_key("K", "ept: yes" if post.exempt_from_expiry else "ept: no")))
            if can_close_poll:
                actions.append(("c", menu_key("C", "lose poll")))
            if can_decode:
                actions.append((
                    "d", menu_key("D", "ecode ROT-13: on") if decoded else menu_key("D", "ecode ROT-13: off"),
                ))
            if has_next:
                actions.append(("n", menu_key("N", "ext post")))
            if has_previous:
                actions.append(("p", menu_key("P", "revious post")))
            actions.append(("b", menu_key("B", "ack")))
            key, detail_page = await show_detail(
                session,
                title=title,
                sections=sections,
                actions=actions,
                redraw_in_place=redraw_in_place,
                unicode_style=unicode_style,
                page=detail_page,
                preamble=byline,
                message="\r\n".join(take_notices(session)) or None,
                help_title="Reading a post",
                help_about="One post, with its files and poll. Next and Previous step through the board.",
                help_entries=[MenuEntry(label=label, brief=_READ_POST_HELP.get(key, "")) for key, label in actions],
            )
            if key == "b":
                return index
            if _look_again():
                continue  # the same post, with what may still be done with it
            if key == "d" and can_decode:
                decoded_post_id = None if decoded else post.post_id
                continue
            if key == "v" and can_vote and poll is not None:
                await _vote(post, poll)
                continue
            if key == "c" and can_close_poll and poll is not None:
                await _close_poll(post, poll)
                continue
            if key == "g" and refs and post.tombstoned_at is None:
                # Downloads run on a lane, as mail's do; the board page reads
                # through `db`, so one is opened for the download.
                file_lane = DatabaseLane(db.path)
                try:
                    await get_referenced_file(
                        session, file_lane, user, refs, noun="post",
                        style=_picker_style(session, db, user),
                        transfers=transfers,
                    )
                finally:
                    file_lane.close()
                continue
            if key == "h" and can_see_history:
                await _show_history(
                    session, db, board, post, user,
                    name_requirement=may.name_requirement, body_mode=may.body_mode, truecolor=truecolor,
                    redraw_in_place=redraw_in_place, unicode_style=unicode_style, collapsed=collapsed,
                    separator=separator,
                )
                continue
            if key == "w" and can_withdraw:
                if await _withdraw_existing_post(session, db, board, post, user, link_context=link_context):
                    root = post.root_post_id
                    page = _refetch_current_page(limit=len(page.posts))
                    found = next((i for i, p in enumerate(page.posts) if p.root_post_id == root), None)
                    if found is None:
                        page_anchor = None
                        page = _refetch_current_page()
                        return None
                    index = found
                continue
            if key == "m" and mail_target is not None:
                # Mail runs on a lane; the board page reads through `db`, so
                # one is opened for as long as the letter is (as the
                # moderation queue does).
                account, address = mail_target
                mail_lane = DatabaseLane(db.path)
                try:
                    await mail_someone(
                        session, mail_lane, user, recipient=account, link_address=address,
                        subject=reply_subject(post.subject, max_bytes=MAX_MAIL_SUBJECT_BYTES),
                        quote=_reply_quote(db, post, board, name_requirement=may.name_requirement),
                        reply_key=post_reply_key(post.root_post_id), link_context=link_context,
                    )
                finally:
                    mail_lane.close()
                continue
            if key == "r" and can_reply:
                if _reply_target(db, post, board) is None:
                    # Expired or removed while this screen was open (Codex
                    # review on #786): back to the list, which no longer
                    # shows it.
                    announce(session, "That post is no longer available to reply to.", tone="error")
                    page_anchor = None
                    page = _refetch_current_page()
                    return None
                if await _compose_new_post(reply_to=post):
                    # A reply lands on the newest page, like any new post.
                    page_anchor = None
                    page = _refetch_current_page()
                    return None
                continue
            if (key == "e" and can_edit) or (key == "t" and can_tombstone) or (key in ("o", "k") and can_pin):
                root = post.root_post_id
                if key == "e":
                    await _edit_existing_post(session, db, board, post, user, link_context=link_context)
                elif key == "t":
                    await _tombstone_existing_post(session, db, board, post, user, link_context=link_context)
                else:
                    _toggle_post_flag(session, db, post, user, pin=key == "o")
                # The same number of rows as the page the reader is on: an
                # outcome notice now pending takes a row from a fresh budget,
                # and a page one post shorter could drop the post just acted
                # on (Codex review on #719).
                page = _refetch_current_page(limit=len(page.posts))
                if not page.posts:
                    page_anchor = None
                    page = _refetch_current_page()
                    return None
                found = next((i for i, p in enumerate(page.posts) if p.root_post_id == root), None)
                if found is None and key in ("o", "k"):
                    # Unpinned off this page: its dated place is on an
                    # older one. Back to the list, rather than showing some
                    # other post as if it were this one (Codex review on
                    # #783).
                    return None
                index = found if found is not None else min(index, len(page.posts) - 1)
                continue
            detail_page = 0
            decoded_post_id = None  # the next post shows as it was written
            if key == "n":
                if index < len(page.posts) - 1:
                    index += 1
                    continue
                page_anchor = ("after", page.newest_cursor)
                page = _refetch_current_page()
                index = 0
            else:
                if index > 0:
                    index -= 1
                    continue
                page_anchor = ("before", page.oldest_cursor)
                page = _refetch_current_page()
                index = len(page.posts) - 1
            if not page.posts:
                # Emptied from under the caller (a post removed, a trust
                # change): back to the newest page rather than a blank one.
                page_anchor = None
                page = _refetch_current_page()
                return None

    async def _compose_poll_post() -> bool:
        """[N]ew poll (issue #1299): the poll draft editor -- the question, the
        answers and the settings -- then the body editor for the post that
        introduces it, then the review screen and `[P]ost`. Nothing is
        stored before `[P]ost`. Returns whether the body editor was
        reached, so the caller moves to the newest page only when a poll
        may exist."""
        discard_buffered_enter = getattr(session, "discard_buffered_enter", None)
        if discard_buffered_enter is not None:
            await discard_buffered_enter()
        chrome = _picker_style(session, db, user)
        with entered(session, "New poll"):
            drafted = await poll_view.edit_poll_draft(session, db, title="New poll", chrome=chrome)
        if drafted is None:
            announce(session, "Poll cancelled.", tone="muted")
            return False
        state = {"spec": drafted.spec}
        draft_path = _post_draft_path(db, kind="poll", board=board, user=user)
        await _compose_screen("New poll")
        body = await _compose_body(
            session, db, user, draft_path=draft_path, keep_pasted_color=board.allow_color,
            header=_editor_header(session, db, board, "New poll", drafted.question),
        )
        if body is None:
            if draft_path.exists():
                announce(
                    session,
                    "Draft saved -- the editor offers its text the next time you start a poll here. "
                    "The answers were not kept.",
                    tone="muted",
                )
            else:
                announce(session, "Poll cancelled.", tone="muted")
            return True
        signature = get_signature(db, user)
        if signature:
            body = append_signature(body, signature)

        async def _edit_poll(subject: str) -> str:
            with entered(session, "Poll"):
                again = await poll_view.edit_poll_draft(
                    session, db, title="New poll", question=subject, spec=state["spec"], chrome=chrome,
                )
            if again is None:
                return subject
            state["spec"] = again.spec
            return again.question

        await _review_and_commit(
            session, db, user, board, subject=drafted.question, body=body, draft_path=draft_path, files=[],
            commit_key="p", commit_label="ost", commit_brief="Publish this poll",
            title="New poll",
            cancelled_notice="Poll cancelled.",
            draft_saved_notice="Draft saved -- the editor offers its text the next time you start a poll here.",
            commit=lambda subject, body, files: _publish(subject, body, files=files, poll=state["spec"]),
            poll=poll_view.ReviewPoll(
                rows=lambda width: poll_view.review_rows(
                    state["spec"], db=db, width=width, accent=effective_accent_color(session, db),
                ),
                edit=_edit_poll,
            ),
        )
        return True

    async def _vote(post: Post, poll) -> None:
        """[V]ote (issue #1299): the answers with the caller's vote ticked.
        The guest account holds one vote, which a later guest call cannot
        change (#1075)."""
        mine = user_vote(db, poll, user)
        if mine is not None and authored_earlier_by_shared_account(session, "vote", poll.root_post_id):
            announce(session, earlier_guest_refusal("this vote"), tone="error")
            return

        def _voted(vote: tuple[int, ...]) -> None:
            note_created_this_call(session, "vote", poll.root_post_id)

        with entered(session, "Vote"):
            vote = await poll_view.vote_on_poll(
                session, db, user, poll, board, mine=mine, linked=poll.link_root_id is not None, question=post.subject,
                chrome=_picker_style(session, db, user), on_voted=_voted,
            )
        if vote is not None:
            if link_context is not None:
                # Issue #1299: a vote on a Linked poll is signed and sent.
                queue_board_poll_vote_if_linked(db, poll, board, user, node_identity=link_context.node_identity)
            announce(session, poll_view.vote_summary(poll, vote), tone="success")

    async def _close_poll(post: Post, poll) -> None:
        """[C]lose poll (issue #1299), for the author and the board's
        moderators: no more votes from now. Asked first, as it cannot be
        undone."""
        if not await prompt_yes_no(session, "Close this poll? It takes no more votes.", default=False):
            announce(session, "The poll stays open.", tone="muted")
            return
        try:
            close_poll(db, poll, post.author_user_id, board, closed_by=user)
        except PollError as exc:
            announce(session, f"Could not close the poll: {exc}.", tone="error")
            return
        announce(session, "Poll closed.", tone="success")
        if poll.link_root_id is not None:
            _send_poll_change(session, db, board, post, user, link_context=link_context)

    async def _compose_screen(title: str) -> None:
        await show_compose_screen(
            session, title=title,
            redraw_in_place=redraw_in_place, unicode_style=unicode_style, collapsed=collapsed,
            header_color=effective_header_color(session, db), accent_color=effective_accent_color(session, db),
        )

    async def _compose_new_post(
        *, initial_body: str | None = None, reply_to: Post | None = None, resumed: bool = False
    ) -> bool:
        """[P]ost, or with `reply_to` a reply to that post (issue #675): the
        subject starts as "Re: ...", the body as the post quoted, with the
        cursor under the quote. Returns whether a post was published.

        `resumed` (issue #814): `initial_body` is the saved new-post draft,
        which stays on disk until the editor replaces it -- a subject left
        empty, or a connection dropped before the first keystroke, no
        longer loses it. A reply's saved draft is offered here instead, before
        its subject is asked: the subject it was kept with (issue #1624) is
        the one to start from, but only if the draft is taken up."""
        # `[P]ost` is a hotkey followed straight by a line prompt: an Enter
        # typed right behind it ("P<Enter>") would otherwise be read as a
        # blank subject and cancel the post. Same guard as mail's compose.
        discard_buffered_enter = getattr(session, "discard_buffered_enter", None)
        if discard_buffered_enter is not None:
            await discard_buffered_enter()
        compose_title = "Reply" if reply_to is not None else "New post"
        # Its own screen, not a prompt under the post list (issue #813).
        await _compose_screen(compose_title)
        if reply_to is None:
            draft_path = _post_draft_path(db, kind="new", board=board, user=user)
            draft_saved_notice = "Draft saved -- you'll be offered it next time you visit this message board."
            draft_kept_notice = _SAVED_DRAFT_KEPT_NOTICE
            cancelled_notice = "Post cancelled."
        else:
            draft_path = _post_draft_path(db, kind="reply", board=board, user=user, root_post_id=reply_to.root_post_id)
            draft_saved_notice = "Draft saved -- you'll be offered it when you reply to this post again."
            draft_kept_notice = draft_saved_notice
            cancelled_notice = "Reply cancelled."
            if draft_path.exists():
                resumed = await _take_up_draft(session, draft_path)
            if resumed:
                initial_body = load_draft(draft_path)
            elif initial_body is None:
                initial_body = _reply_quote(db, reply_to, board, name_requirement=may.name_requirement) or None
        starting_subject = load_draft_fields(draft_path).get("subject") if resumed else None
        if starting_subject is None and reply_to is not None:
            starting_subject = reply_subject(reply_to.subject, max_bytes=MAX_SUBJECT_BYTES)
        # Checked as it is typed, not at Publish (issue #812).
        subject = await read_subject(
            session, max_bytes=MAX_SUBJECT_BYTES, blank_cancels=True, current=starting_subject,
        )
        if not subject:
            announce(session, draft_kept_notice if resumed else cancelled_notice, tone="muted")
            return False
        save_draft_fields(draft_path, {"subject": subject})
        published = {"done": False}
        # [T]o boards (issue #1298): a new post only, never a reply.
        targets = _crosspost_targets("prose") if reply_to is None else None

        async def _commit(commit_subject: str, commit_body: str, commit_files: list[FileRef]) -> bool:
            if reply_to is not None and _reply_target(db, reply_to, board) is None:
                # Gone while the reply was written: the text stays in review
                # to be copied or cancelled, not published under a post no
                # one can reach.
                announce(session, "The post you are replying to is no longer available.", tone="error")
                return False
            if targets is not None and targets.crossposted:
                done = _publish_crosspost(targets, commit_subject, commit_body, commit_files)
                published["done"] = published["done"] or done
                return done
            done = await _publish(
                commit_subject, commit_body, parent_post_id=reply_to.root_post_id if reply_to else None,
                files=commit_files,
            )
            published["done"] = published["done"] or done
            return done

        body = await _compose_body(
            session, db, user, initial_text=initial_body, draft_path=draft_path,
            keep_pasted_color=board.allow_color, cursor_at_end=reply_to is not None,
            header=_editor_header(session, db, board, compose_title, subject), offer_recovery=not resumed,
        )
        if body is not None:
            # `append_signature` is idempotent (its own docstring): a
            # resumed draft (`initial_body`) may or may not already
            # carry the signature depending on exactly when it was
            # saved, and this can't cheaply tell which without that
            # idempotency -- so it's always attempted here, safely,
            # rather than only on a "first, fresh compose" heuristic
            # that missed the /exit-then-resume case entirely.
            signature = get_signature(db, user)
            if signature:
                body = append_signature(body, signature)
        if body is None:
            # Issue #149: /exit or /quit (either editor) leaves the
            # draft on disk instead of deleting it -- that's the one
            # thing distinguishing this from an explicit /cancel here,
            # since both return `None` the same way.
            if draft_path.exists():
                announce(session, draft_saved_notice, tone="muted")
            else:
                forget_draft(draft_path)
                announce(session, cancelled_notice, tone="muted")
            return False
        await _review_and_commit(
            session, db, user, board, subject=subject, body=body, draft_path=draft_path, files=[],
            commit_key="p", commit_label="ost", commit_brief="Publish this reply" if reply_to else "Publish this post",
            title=compose_title,
            cancelled_notice=cancelled_notice,
            draft_saved_notice=draft_saved_notice,
            commit=_commit,
            crosspost=targets,
        )
        return published["done"]

    async def _compose_art_post() -> bool:
        """[A]rt post (issue #711): a subject, then the ANSI art editor,
        then the same review and publishing a written post gets. The post
        keeps its lines. Returns whether the editor was opened, so the
        caller moves to the newest page only when a post may exist."""
        discard_buffered_enter = getattr(session, "discard_buffered_enter", None)
        if discard_buffered_enter is not None:
            await discard_buffered_enter()
        draft_path = _post_draft_path(db, kind="art", board=board, user=user)
        choice = await _art_draft_choice(session, db, user, draft_path)
        if choice == "back":
            return False
        resumed = _recovered_drawing(draft_path) if choice == "resume" else None
        # Before the subject: a terminal the editor cannot open on, or one
        # too small for the resumed drawing, is said so before anything is
        # typed for nothing (Codex review on #753). The draft stays.
        if _art_canvas(session, resumed) is None:
            return False
        await _compose_screen("New art post")
        subject = await read_subject(
            session, max_bytes=MAX_SUBJECT_BYTES, blank_cancels=True,
            current=load_draft_fields(draft_path).get("subject") if resumed is not None else None,
        )
        if not subject:
            announce(session, "Post cancelled.", tone="muted")
            return False
        save_draft_fields(draft_path, {"subject": subject})
        body = await _draw_body(session, db, user, initial_text=resumed, draft_path=draft_path)
        if body is None:
            announce(session, "Post cancelled.", tone="muted")
            return True
        # The signature every composed post gets, as lines under the
        # drawing (Codex review on #753).
        signature = get_signature(db, user)
        if signature:
            # Reset first: a drawing whose last row fills its last column
            # ends without one, and the signature would take its color.
            body = append_signature(body + "\x1b[0m", signature)
        art_targets = _crosspost_targets("art")

        async def _commit_art(commit_subject: str, commit_body: str, commit_files: list[FileRef]) -> bool:
            if art_targets is not None and art_targets.crossposted:
                return _publish_crosspost(art_targets, commit_subject, commit_body, commit_files)
            return await _publish(commit_subject, commit_body, layout="art", files=commit_files)

        await _review_and_commit(
            session, db, user, board, subject=subject, body=body, draft_path=draft_path, files=[],
            commit_key="p", commit_label="ost", commit_brief="Publish this post",
            title="New art post",
            cancelled_notice="Post cancelled.",
            draft_saved_notice="Draft saved -- the art editor offers it the next time you draw here.",
            commit=_commit_art,
            layout="art",
            crosspost=art_targets,
        )
        return True

    def _crosspost_targets(layout: str) -> CrosspostTargets | None:
        """The boards a new post goes to, for `[T]o boards` (issue #1298):
        this one to start with. `None` -- no `[T]o boards` -- while the
        SysOp's cap leaves room for no other board."""
        if get_crosspost_board_limit(db) < 2:
            return None
        return CrosspostTargets(home=board, layout=layout, own_fingerprint=own_fingerprint)

    def _publish_crosspost(
        targets: CrosspostTargets, subject: str, body: str, files: list[FileRef] | None,
    ) -> bool:
        """[P]ost for a post going to several boards (issue #1298)."""
        if publish_crosspost(
            session, db, user, targets, subject=subject, body=body, files=files, link_context=link_context,
        ) is None:
            return False
        unread["count"] = unread_post_count(db, user, board) or 0
        return True

    async def _publish(
        subject: str, body: str, *, layout: str = "prose", parent_post_id: str | None = None,
        files: list[FileRef] | None = None, poll: PollSpec | None = None,
    ) -> bool:
        # Asked again here, not only when the board was drawn: the origin may
        # have changed who posts while this was being written, and a post made
        # anyway would show on this node alone (review of PR #1024). The
        # draft is kept, as for any refused post.
        refusal = posting_refusal(db, board, own_fingerprint=own_fingerprint, is_reply=parent_post_id is not None)
        if refusal is not None:
            announce(session, f"Could not create post: {refusal}", tone="muted")
            return False
        try:
            post = create_post(
                db, board, user, subject, body, layout=layout, parent_post_id=parent_post_id, files=files,
                poll=poll,
            )
        except InsufficientLevelError:
            # The write level was raised, or the grant revoked, meanwhile.
            announce(session, "Could not create post: you may no longer post here.", tone="error")
            return False
        except (PostError, PollError) as exc:
            announce(session, f"Could not create post: {exc}", tone="muted")
            return False
        # A guest may later edit or withdraw what it wrote in this call, and
        # nothing an earlier guest wrote (issue #1075).
        note_created_this_call(session, "post", post.root_post_id)
        # A caller's own post is not news to them (issue #710). A held
        # one is recorded too, so it is not new when it is approved.
        if record_post_opened(db, user, board, post):
            # The opened-set cap gave other unread posts up as read.
            unread["count"] = unread_post_count(db, user, board) or 0
        if link_context is not None:
            queue_board_post_if_linked(db, post, board, node_identity=link_context.node_identity)
        export_post_if_ftn(db, post, board)
        queue_post_if_qwknet(db, post, board)  # issue #1481
        if post.status == "pending":
            # A moderated board holds the post back: only its author sees
            # it, marked "held" (issue #678), until a moderator approves it.
            announce(session, "Submitted. Others will see it once a moderator approves it.")
        else:
            announce(session, "Poll posted." if poll is not None else "Posted.")
        return True

    def _has_saved_draft() -> bool:
        # Gated on `can_post` the same way [P]ost itself already is: no
        # point surfacing a draft the caller couldn't act on to post if
        # they resumed it.
        return may.can_post and _post_draft_path(db, kind="new", board=board, user=user).exists()

    async def _saved_draft_menu(*, from_post: bool = False) -> bool:
        """Issue #149's other half, reshaped by issue #282: the saved
        new-post draft for this exact (user, board) is announced on the
        board page itself and handled behind its own `[D]raft` entry,
        rather than as a modal question fired before the first post was
        rendered on every entry until dealt with. Scoped to `kind="new"`
        only -- an in-progress *edit* of a specific existing post has no
        equally natural board-level moment, so it stays exclusively
        behind the existing recovery-on-reopen path inside
        `_compose_body`.

        `from_post` (Codex review on the same change): `[P]ost` while a
        draft exists comes through here too, because there is exactly
        one autosave slot per (user, board) and composing straight into
        it would let the editor's own crash-recovery prompt -- or the
        fullscreen editor's autosave -- consume the saved draft without
        an explicit choice. In that mode `[D]iscard` deletes the draft
        and then opens a fresh editor. Returns whether an editor was
        actually opened, so the caller only resets its page position
        when a post may have been created.
        """
        draft_path = _post_draft_path(db, kind="new", board=board, user=user)
        if not draft_path.exists():
            if from_post:
                await _compose_new_post()
                return True
            return False
        entries = [
            MenuEntry(label=menu_key("R", "esume"), brief="Open it in the editor"),
            MenuEntry(
                label=menu_key("D", "iscard"),
                brief="Delete it, then start a new post" if from_post else "Delete the draft",
            ),
            MenuEntry(label=menu_key("B", "ack"), brief="Leave it for later"),
        ]

        async def _draw_choices() -> None:
            await session.write_line(
                menu_row(
                    entries, width=session.terminal_width, height=session.terminal_height,
                    description_level=description_level,
                )
            )
            await write_prompt(session, "Choice: ")

        await session.write_line(colored(f"\r\n{_SAVED_DRAFT_NOTICE}", fg_color=MUTED_COLOR))
        await _draw_choices()
        while True:
            choice = (await session.read_key()).lower()
            if choice == HELP_KEY:
                await show_menu_help(
                    session, "Saved draft help", entries,
                    about="A post you started on this board earlier was saved. Pick it up again or let it go.",
                    header_color=effective_header_color(session, db), unicode_style=unicode_style,
                )
                await session.write_line("")
                await _draw_choices()
                continue
            if choice == "b":
                await session.write_line("")
                return False
            if choice == "d":
                forget_draft(draft_path)
                announce(session, "Draft deleted.", tone="muted")
                if from_post:
                    await _compose_new_post()
                    return True
                return False
            if choice == "r":
                await session.write_line("")
                saved_text = load_draft(draft_path)
                # Handed to the editor with `resumed`, which keeps it from
                # asking about the very draft this menu just handed off --
                # and leaves it on disk until the editor replaces it, so a
                # cancelled subject or a dropped connection does not lose
                # it (issue #814).
                await _compose_new_post(initial_body=saved_text, resumed=True)
                return True
            await session.write(reject_unhandled_key(choice))

    page_anchor: tuple[str, tuple[str, str]] | None = ("after", initial_cursor) if initial_cursor else None
    page = (
        list_posts_page(db, board, user, after=initial_cursor, limit=_page_limit(), with_pinned=True)
        if initial_cursor else list_posts_page(db, board, user, limit=_page_limit(), with_pinned=True, pinned_block_rows=_PINNED_BLOCK_ROWS)
    )
    if initial_cursor and not page.posts:
        # Nothing newer than the cursor `[N]ew scan` jumped in with --
        # the user is caught up, not looking at a genuinely empty board.
        # Fall back to the ordinary newest-page view rather than the
        # "has no posts yet" path below, which would falsely claim the
        # board is empty and (worse) prompt to compose the first post.
        page_anchor = None
        page = list_posts_page(db, board, user, limit=_page_limit(), with_pinned=True, pinned_block_rows=_PINNED_BLOCK_ROWS)
    # A [N]ew scan or [/] Find jump puts the cursor on the post it came for.
    # When that post is on the newest page, the jump opens that page, the
    # one an ordinary visit shows, rather than a page starting at the post:
    # that page left out every read post and numbered the rest from 01, so
    # the number a caller remembered picked nothing (issue #839, F095).
    jump_highlight: int | None = None
    if page_anchor is not None and page.posts:
        target = page.posts[0].root_post_id
        newest = list_posts_page(
            db, board, user, limit=_page_limit(), with_pinned=True, pinned_block_rows=_PINNED_BLOCK_ROWS
        )
        # In the dated rows only: a pinned target is also listed in the
        # pinned block, and taking that match could skip the unread posts
        # between it and the newest page's rows (review on #869).
        on_newest = next(
            (
                i for i, listed in enumerate(newest.posts)
                if i >= newest.pinned_count and listed.root_post_id == target
            ),
            None,
        )
        if on_newest is not None:
            page, page_anchor, jump_highlight = newest, None, on_newest
        else:
            jump_highlight = 0
    if not page.posts:
        # Dogfood report: this used to skip straight to composing the
        # first post whenever the caller could write, with no [P]ost/
        # [B]ack choice first -- the exact same "walked into it" problem
        # issue #39/#40 already fixed for the non-empty case, just never
        # extended to this one. Still skips the full Older/Newer/Edit
        # navigation loop (nothing to browse either way), but offers the
        # same explicit choice before composing anything.
        #
        # Issue #680: drawn whole on every pass, and always with a [B]ack
        # bar. A caller who cannot post used to get the empty state and an
        # immediate return, straight into the board list's redraw -- the
        # screen flashed and vanished before it could be read, a closed
        # board's notice with it. And a pass after composing drew its
        # choices under whatever the review screen had left.
        header_color = effective_header_color_256(db)

        async def _draw_empty_board() -> bool:
            has_draft = _has_saved_draft()
            await session.write_line(
                f"\r\n{screen_title(board_name, breadcrumb=crumbs(session, own=True), width=session.terminal_width, clear=redraw_in_place, unicode_style=unicode_style, collapsed=collapsed, header_color=header_color, node_name_gradient=session.node_name_gradient)}"
            )
            gates_note = _gates_note()
            if gates_note:
                await session.write_line(gates_note)
            await session.write_line(
                f"\r\n{empty_state('This message board has no posts yet', detail='It is ready for its first conversation.', width=session.terminal_width, header_color=header_color)}"
            )
            if may.closed:
                await session.write_line(colored(f"\r\n{_CLOSED_BOARD_NOTICE}", fg_color=MUTED_COLOR))
            elif may.read_only_reason:
                await session.write_line(colored(f"\r\n{may.read_only_reason}", fg_color=MUTED_COLOR))
            if has_draft:
                await session.write_line(colored(f"\r\n{_SAVED_DRAFT_NOTICE}", fg_color=MUTED_COLOR))
            options = _empty_board_options(has_draft)
            await session.write_line(
                "\r\n" + menu_row(
                    options, width=session.terminal_width, height=session.terminal_height,
                    description_level=description_level,
                )
            )
            await write_notices(session)
            await session.write("Choice: ")
            return has_draft

        def _empty_board_options(has_draft: bool) -> list[MenuEntry]:
            options = []
            if may.can_post:
                options.append(MenuEntry(label=menu_key("P", "ost"), brief="Write the first post"))
            if may.can_draw:
                options.append(MenuEntry(label=menu_key("A", "rt post"), brief="Draw the first post"))
            if may.can_poll:
                options.append(MenuEntry(label=menu_key("N", "ew poll"), brief="Ask the first question"))
            if has_draft:
                options.append(_DRAFT_MENU_ENTRY)
            # Its readers see no posts, but held ones may wait (issue #678).
            if _queue_count():
                options.append(_queue_entry(_queue_count()))
            # An empty board can be followed too, to be told of its first
            # post (Codex review on #788).
            options.append(
                MenuEntry(label=menu_key("F", "ollow: on"), brief="Stop following this board")
                if follows["on"]
                else MenuEntry(label=menu_key("F", "ollow: off"), brief="List this board first in New scan")
            )
            options.append(MenuEntry(label=menu_key("B", "ack"), brief="Return to the previous menu"))
            return options

        # Redrawn after composing (the review screen replaced it), never
        # after a stray key: `reject_unhandled_key` leaves the prompt as it
        # was, and reprinting the screen per keystroke would stack copies
        # of it without redraw-in-place (Claude review on #701), the same
        # rule the empty file area and the populated board page follow.
        has_draft = await _draw_empty_board()
        while True:
            choice = (await session.read_key()).lower()
            if choice == "b":
                await session.write_line("")
                return
            if _look_again():
                has_draft = await _draw_empty_board()
                continue
            if choice == "f":
                await session.write_line("")
                _toggle_follow()
                has_draft = await _draw_empty_board()
                continue
            if choice == "q" and _queue_count():
                await session.write_line("")
                await _open_queue()
                # As on a populated page: an approved post may be new here.
                unread["count"] = unread_post_count(db, user, board) or 0
                page = _refetch_current_page()
                if page.posts:
                    # An approval gave the board its first post.
                    break
                has_draft = await _draw_empty_board()
                continue
            if (
                (choice == "p" and may.can_post) or (choice == "d" and has_draft) or (choice == "a" and may.can_draw)
                or (choice == "n" and may.can_poll)
            ):
                await session.write_line("")
                if choice == "a":
                    await _compose_art_post()
                elif choice == "n":
                    await _compose_poll_post()
                else:
                    await _saved_draft_menu(from_post=choice == "p")
                page = _refetch_current_page()
                if page.posts:
                    # A post was actually created (not cancelled) --
                    # fall through to the ordinary render+navigation
                    # loop below, same post-then-refresh behavior the
                    # non-empty case's own [P]ost option already has.
                    break
                has_draft = await _draw_empty_board()
                continue
            if choice == HELP_KEY:
                await show_menu_help(
                    session, "Message board help", _empty_board_options(has_draft),
                    about="This board has no posts yet. Its first post starts the conversation here.",
                    header_color=header_color, unicode_style=unicode_style,
                )
                has_draft = await _draw_empty_board()
                continue
            await session.write(reject_unhandled_key(choice))

    # A [N]ew scan or [/] Find jump starts with the cursor on its target, so
    # Enter reads what the caller came for.
    highlighted: int | None = jump_highlight
    await _render_fresh(page, highlighted)
    while True:
        key, echoed = await _read_list_key(session)
        char = key.char.lower() if key.kind == EditorKeyKind.CHAR and key.char else ""

        async def _moved_on() -> None:
            # A key `read_key` echoed leaves the cursor after it; start the
            # next output on a fresh line, as every hotkey here always has.
            if echoed:
                await session.write_line("")

        step = page_step(key)
        leaving = char == "b" or (key.kind == EditorKeyKind.ESCAPE and highlighted is None)
        if not leaving and _look_again():
            # Drawn again with what is offered now, instead of acting on what
            # the old screen offered.
            await _moved_on()
            page, highlighted = _refetch_keeping(page, highlighted)
            await _render_fresh(page, highlighted)
        elif key.kind == EditorKeyKind.ESCAPE:
            # Esc drops the highlight, then is Back (issue #1158).
            if highlighted is not None:
                highlighted = None
                await _render(page, highlighted)
            else:
                return
        elif key.kind in (EditorKeyKind.UP, EditorKeyKind.DOWN) and page.posts:
            step = -1 if key.kind == EditorKeyKind.UP else 1
            if highlighted is None:
                highlighted = 0 if step == 1 else len(page.posts) - 1
            else:
                highlighted = (highlighted + step) % len(page.posts)
            await _render(page, highlighted)
        elif (
            (key.kind == EditorKeyKind.ENTER or char in ("\r", "\n"))
            and highlighted is not None and highlighted < len(page.posts)
        ):
            await _moved_on()
            highlighted = await _read_post(highlighted)
            await _render_fresh(page, highlighted)
        elif len(char) == 1 and char.isascii() and char.isdigit():
            # Two digits, or one and Enter (issue #1158).
            number = await read_row_number(
                session, char, row_count=len(page.posts), first_echoed=echoed,
                read=lambda: _read_list_key(session),
            )
            if number is not None:
                await session.write_line("")
                highlighted = await _read_post(number - 1)
                await _render_fresh(page, highlighted)
        elif (key.kind == EditorKeyKind.CTRL and key.char == "l") or char == REDRAW_KEY:
            page, highlighted = _refetch_keeping(page, highlighted)
            await _render_fresh(page, highlighted)
        elif (key.kind == EditorKeyKind.CTRL and key.char == "h") or char == HELP_KEY:
            await show_help(
                session, "Message board keys", _LIST_HELP,
                header_color=effective_header_color_256(db), unicode_style=unicode_style,
            )
            await _render(page, highlighted)
        elif step == -1 and page.has_older and page.oldest_cursor is not None:
            await _moved_on()
            page_anchor = ("before", page.oldest_cursor)
            page = _refetch_current_page()
            highlighted = None
            await _render_fresh(page)
        elif step == 1 and page.has_newer and page.newest_cursor is not None:
            await _moved_on()
            page_anchor = ("after", page.newest_cursor)
            page = _refetch_current_page()
            highlighted = None
            await _render_fresh(page)
        elif char == "r" and page.has_newer:
            await _moved_on()
            page_anchor = None
            page = _refetch_current_page()
            highlighted = None
            await _render_fresh(page)
        elif char == "p" and may.can_post:
            await _moved_on()
            if await _saved_draft_menu(from_post=True):
                page_anchor = None  # a freshly-created post always lands on the newest page
                highlighted = None
                page = _refetch_current_page()
            else:
                # Nothing was posted: the same page, the highlight kept.
                page, highlighted = _refetch_keeping(page, highlighted)
            await _render_fresh(page, highlighted)
        elif char == "a" and may.can_draw:
            await _moved_on()
            if await _compose_art_post():
                page_anchor = None  # a new post lands on the newest page
                highlighted = None
                page = _refetch_current_page()
            else:
                page, highlighted = _refetch_keeping(page, highlighted)
            await _render_fresh(page, highlighted)
        elif char == "n" and may.can_poll:
            await _moved_on()
            if await _compose_poll_post():
                page_anchor = None  # a new poll lands on the newest page
                highlighted = None
                page = _refetch_current_page()
            else:
                page, highlighted = _refetch_keeping(page, highlighted)
            await _render_fresh(page, highlighted)
        elif char == "d" and _has_saved_draft():
            await _moved_on()
            if await _saved_draft_menu():
                page_anchor = None  # a resumed-and-posted draft lands on the newest page too
                highlighted = None
                page = _refetch_current_page()
            else:
                # Discarded or left: the same page, the highlight kept --
                # "Draft deleted." must not cost the highlighted row (Codex
                # review on #719).
                page, highlighted = _refetch_keeping(page, highlighted)
            await _render_fresh(page, highlighted)
        elif char == "f":
            await _moved_on()
            _toggle_follow()
            # Refetched: the notice takes a row the page was not sized for.
            page, highlighted = _refetch_keeping(page, highlighted)
            await _render_fresh(page, highlighted)
        elif char == "q" and _queue_count():
            await _moved_on()
            await _open_queue()
            # An approved post may be new to the caller, and the page's
            # count and [M]ark all read must say so (Codex review on #796).
            unread["count"] = unread_post_count(db, user, board) or 0
            # Back on the page the caller was reading (Codex review on
            # #796): an approved post joins the list in its dated place.
            page, highlighted = _refetch_keeping(page, highlighted)
            await _render_fresh(page, highlighted)
        elif char == "m" and unread["menu"]:
            await _moved_on()
            mark_board_read(db, user, board)
            unread["count"] = 0
            announce(session, "Every post on this board is marked read.", tone="muted")
            # Refetched: the notice takes a row the page was not sized for.
            page, highlighted = _refetch_keeping(page, highlighted)
            await _render_fresh(page, highlighted)
        elif char == "b":
            await _moved_on()
            return
        else:
            await session.write(reject_unhandled_key(key.char) if echoed and key.char else "\a")


async def _edit_existing_post(
    session: Session,
    db: Database,
    board: Board,
    post: Post,
    user: User,
    *,
    link_context: LinkContext | None = None,
) -> None:
    """
    Edit `post`, the one the reader is showing (issue #679: actions live
    where the post is, rather than asking for a page-relative number).

    Authorization is checked *before* prompting for any new content
    (`_can_edit_post`, the same rule `edit_post` itself enforces) so a
    SysOp who picks a post they can't actually edit finds out
    immediately, not after composing a whole revision.

    `link_context` (design doc), if given, queues a `board_post_edit`
    for a Linked board right after a successful `edit_post` when `user`
    is the post's own original author, or a `board_post_moderator_edit`
    (design doc §9.5, issue #88) when `user` is instead a moderator
    editing someone else's post *and* this node is the board's own
    current origin -- a carrying (non-origin) node's own local moderator
    edit stays purely local, not propagated (see `queue_board_post_
    moderator_edit_if_linked`'s own docstring for why).
    """
    if not _can_edit_post(db, post, user):
        announce(session, "You can't edit that post.", tone="muted")
        return
    if _earlier_guest_post(session, db, post, user):
        announce(session, earlier_guest_refusal("this post"), tone="error")
        return
    # An art post is revised in the editor that drew it (issue #711), with
    # a draft slot of its own: the prose editors' recovery must never be
    # handed a canvas. Its saved draft is offered first; then the drawing
    # chosen -- the draft, or the post -- must fit this terminal, before
    # anything is asked (Codex review on #753).
    art = post.layout == "art"
    initial_body = post.body
    initial_subject = post.subject
    edit_draft_path = _post_draft_path(
        db, kind="art_edit" if art else "edit", board=board, user=user, root_post_id=post.root_post_id
    )
    if art:
        choice = await _art_draft_choice(session, db, user, edit_draft_path)
        if choice == "back":
            return
        if choice == "resume":
            # The drawing from the draft, under this post's own signature.
            signature_block = split_signature(post.body)[1]
            initial_body = _recovered_drawing(edit_draft_path) + (
                f"\x1b[0m{signature_block}" if signature_block else ""
            )
            initial_subject = load_draft_fields(edit_draft_path).get("subject") or post.subject
        if _art_canvas(session, split_signature(initial_body)[0]) is None:
            return  # said why; the draft stays

    # A poll's question is the post's subject, edited with its answers and
    # settings in the poll's draft editor (issue #1299).
    poll = get_poll(db, post.root_post_id) if not art else None
    poll_state: dict = {}
    if poll is not None:
        chrome = _picker_style(session, db, user)
        closing_locked = "the poll is closed" if poll_closed(db, poll) else None
        answers_lock = closing_locked or (
            "fixed once someone has voted" if has_votes(db, poll)
            else "fixed when it was posted to other BBSes" if answers_locked(db, poll) else None
        )

        async def _edit_poll(subject: str) -> str:
            with entered(session, "Poll"):
                again = await poll_view.edit_poll_draft(
                    session, db, title="Edit poll", question=subject, spec=poll_state["spec"],
                    answers_locked=answers_lock, closing_locked=closing_locked, chrome=chrome,
                )
            if again is None:
                return subject
            poll_state["spec"] = again.spec
            return again.question

        poll_state["spec"] = poll.spec
        with entered(session, "Edit poll"):
            drafted = await poll_view.edit_poll_draft(
                session, db, title="Edit poll", question=post.subject, spec=poll.spec,
                answers_locked=answers_lock, closing_locked=closing_locked, chrome=chrome,
            )
        if drafted is None:
            announce(session, "Edit cancelled.", tone="muted")
            return
        poll_state["spec"] = drafted.spec
        subject = drafted.question
    else:
        # Its own screen (issue #813), under the board.
        await show_compose_screen(
            session, title="Edit post",
            redraw_in_place=redraw_in_place_enabled(db, user), unicode_style=unicode_style_enabled(db, user),
            collapsed=breadcrumb_collapsed_enabled(db, user),
            header_color=effective_header_color(session, db), accent_color=effective_accent_color(session, db),
        )
        if not art and edit_draft_path.exists() and await _take_up_draft(session, edit_draft_path):
            initial_body = load_draft(edit_draft_path)
            initial_subject = load_draft_fields(edit_draft_path).get("subject") or post.subject
        subject = await read_subject(session, max_bytes=MAX_SUBJECT_BYTES, current=initial_subject)
        save_draft_fields(edit_draft_path, {"subject": subject})

    draft_saved_notice = "Draft saved -- you'll be offered it next time you edit this post."
    editor = _draw_body if art else partial(
        _compose_body, keep_pasted_color=board.allow_color,
        header=_editor_header(session, db, board, "Edit post", subject),
        # Offered above, before the subject; a poll's is left to the editor.
        offer_recovery=poll is not None,
    )
    body = await editor(session, db, user, initial_text=initial_body, draft_path=edit_draft_path)
    if body is None:
        # Issue #149: /exit or /quit leaves this revision's draft on
        # disk instead of deleting it -- same distinguishing check as
        # _compose_new_post's own. There's no board-entry prompt for an
        # in-progress *edit* (see _offer_saved_draft_if_any's own
        # docstring for why), so it's only ever resurfaced by picking
        # [E]dit on this same post again.
        if edit_draft_path.exists():
            announce(session, draft_saved_notice, tone="muted")
        else:
            forget_draft(edit_draft_path)
            announce(session, "Edit cancelled.", tone="muted")
        return

    # Only the author changes what their post points at (review on #913): a
    # moderator's edit keeps the files as they are, and offers no file keys,
    # so nothing is attached to someone else's post -- or to a carried one --
    # checked only against the moderator's own access.
    own_post = post.author_user_id is not None and post.author_user_id == user.id
    current_files = shown_post_refs(db, post) if own_post else None

    async def _save(subject: str, body: str, files: list[FileRef] | None) -> bool:
        poll_changed = poll is not None and poll_state["spec"] != poll.spec
        if poll_changed:
            try:
                update_poll(db, poll, post.author_user_id, board, poll_state["spec"], changed_by=user)
            except PollError as exc:
                announce(session, f"Could not save the poll: {exc}.", tone="muted")
                return False
        text_unchanged = subject == post.subject and body == post.body and files == current_files
        # A Linked poll's closing date travels as an edit of its post (issue
        # #1299), so a change of it alone is still a revision.
        carried_poll_change = poll_changed and poll.link_root_id is not None
        if text_unchanged and not carried_poll_change:
            announce(session, "Poll updated." if poll_changed else "No changes to save.", tone=(
                "success" if poll_changed else "muted"
            ))
            return True
        try:
            edited = edit_post(
                db, post, board, subject=subject, body=body, edited_by=user, files=files,
                poll_change=carried_poll_change,
            )
        except PostError as exc:
            # Back to review with the revision intact.
            announce(session, f"Could not save edit: {exc}", tone="muted")
            return False
        if link_context is not None:
            queue_board_post_edit_if_linked(
                db, edited, board, node_identity=link_context.node_identity, edited_by=user
            )
            queue_board_post_moderator_edit_if_linked(
                db, edited, board, node_identity=link_context.node_identity, edited_by=user
            )
        if edited.status == "pending":
            announce(session, "Edit submitted. The post keeps its current text until a moderator approves it.")
        else:
            announce(session, "Poll updated." if text_unchanged else "Post updated.")
        if post.author_user_id != user.id and _moderation_stays_local(db, board, link_context, user):
            announce(session, _STAYS_LOCAL_NOTICE, tone="muted")
        return True

    await _review_and_commit(
        session, db, user, board, subject=subject, body=body, draft_path=edit_draft_path, layout=post.layout,
        files=current_files,
        commit_key="s", commit_label="ave", commit_brief="Save this edit",
        title="Edit post",
        cancelled_notice="Edit cancelled.",
        draft_saved_notice=draft_saved_notice,
        commit=_save,
        poll=poll_view.ReviewPoll(
            rows=lambda width: poll_view.review_rows(
                poll_state["spec"], db=db, width=width, accent=effective_accent_color(session, db),
            ),
            edit=_edit_poll,
        ) if poll is not None else None,
    )


def _send_poll_change(
    session: Session, db: Database, board: Board, post: Post, user: User, *, link_context: LinkContext | None,
) -> None:
    """Send a Linked poll's new closing date (issue #1299): a revision of
    its post with the text unchanged, carried as the author's
    `board_post_edit` or, on the board's origin, a moderator's
    `board_post_moderator_edit`. A moderator elsewhere changes this node's
    copy only, and is told so."""
    if link_context is None:
        return
    if post.author_user_id != user.id and _moderation_stays_local(db, board, link_context, user):
        announce(session, _STAYS_LOCAL_NOTICE, tone="muted")
        return
    current = visible_post(db, post.post_id)
    if current is None:
        return
    try:
        revision = edit_post(
            db, post, board, subject=current.subject, body=current.body, edited_by=user, poll_change=True,
        )
    except PostError as exc:
        announce(session, f"The poll closed here, but could not be sent to other BBSes: {exc}.", tone="error")
        return
    queue_board_post_edit_if_linked(db, revision, board, node_identity=link_context.node_identity, edited_by=user)
    queue_board_post_moderator_edit_if_linked(
        db, revision, board, node_identity=link_context.node_identity, edited_by=user
    )


async def _review_and_commit(
    session: Session,
    db: Database,
    user: User,
    board: Board,
    *,
    subject: str,
    body: str,
    draft_path: Path,
    commit_key: str,
    commit_label: str,
    commit_brief: str,
    cancelled_notice: str,
    draft_saved_notice: str,
    commit: Callable[[str, str, list[FileRef] | None], Awaitable[bool]],
    layout: str = "prose",
    title: str = "New post",
    files: list[FileRef] | None = None,
    poll: poll_view.ReviewPoll | None = None,
    crosspost: CrosspostTargets | None = None,
) -> None:
    """The review screen a new post and an edit both pass through
    before anything is stored: the draft is shown whole, its subject and
    body can be revised, and `commit(subject, body)` persists it.

    `commit` returns whether the composition is finished. A `False`
    (the domain refused it -- a subject over the byte cap, a board
    closed meanwhile) keeps the caller in review with the text intact.

    The text is a draft for as long as this lasts (issue #1624): the editor
    leaves it on disk, the subject is kept beside it, and both go once the
    post is stored or the caller discards it. A connection lost here, or a
    caller sent away from the board, loses nothing.

    The draft is previewed as `board`'s readers will see it: in color
    where the board allows it and the caller wants it (issue #711).

    `title` names the composition ("New post", "Reply", "Edit post"): the
    review screen is under it and the board (`netbbs.net.location`), and
    the fullscreen editor's header shows it (issue #813).

    `files` are the files the post points at so far (issue #842), changed
    here with `[A]ttach file` and `[R]emove file` and handed to `commit`
    with the subject and body. `None` -- a moderator editing someone else's
    post -- offers no file keys and hands `commit` `None`: the files stay.

    `poll` (issue #1299) shows a poll under the subject and offers
    `[Q]uestion and answers` to change it; its question is the subject.


    `crosspost` (issue #1298), on a new post's review only, offers `[T]o
    boards` and holds the boards chosen; `commit` reads them from it."""
    with entered(session, title):
        await _review_loop(
            session, db, user, board, subject=subject, body=body, draft_path=draft_path,
            commit_key=commit_key, commit_label=commit_label, commit_brief=commit_brief,
            cancelled_notice=cancelled_notice, draft_saved_notice=draft_saved_notice,
            commit=commit, layout=layout, title=title, files=files, poll=poll, crosspost=crosspost,
        )


async def _review_loop(
    session: Session,
    db: Database,
    user: User,
    board: Board,
    *,
    subject: str,
    body: str,
    draft_path: Path,
    commit_key: str,
    commit_label: str,
    commit_brief: str,
    cancelled_notice: str,
    draft_saved_notice: str,
    commit: Callable[[str, str, list[FileRef] | None], Awaitable[bool]],
    layout: str,
    title: str,
    files: list[FileRef] | None,
    poll: poll_view.ReviewPoll | None = None,
    crosspost: CrosspostTargets | None = None,
) -> None:
    """`_review_and_commit`'s loop, under the composition's name."""
    body_mode = post_body_mode(
        board_allows_color=board.allow_color, reader_wants_color=post_colors_enabled(db, user)
    )
    files = list(files) if files is not None else None
    linked = is_board_linked(db, board)
    while True:
        # Said on arrival, in characters (issue #812), rather than by the
        # domain's byte-counting refusal at Publish: the editors stop a
        # body at the limit, but a signature is added after them.
        too_long = _too_long_to_post(subject, body)
        if too_long is None and files and linked:
            # Other nodes get a line naming each file at the end of the
            # post (issue #842), which counts toward its length there.
            too_long = _file_lines_too_long(body_with_link_text(db, body, files))
        if too_long is not None:
            announce(session, too_long, tone="error")
        review_places: dict[str, ReviewPlace] = {}
        action = await review_composition(
            session, places=review_places,
            recipient=None,
            subject=subject,
            body=body,
            commit_key=commit_key,
            commit_label=commit_label,
            commit_brief=commit_brief,
            description_level=menu_description_level(db, user),
            redraw_in_place=redraw_in_place_enabled(db, user),
            unicode_style=unicode_style_enabled(db, user),
            collapsed=breadcrumb_collapsed_enabled(db, user),
            accent_color=effective_accent_color(session, db),
            header_color=effective_header_color(session, db),
            truecolor=effective_truecolor(session, db, user),
            body_mode=body_mode,
            body_layout=layout,
            extra_rows=(
                *(poll.rows(session.terminal_width) if poll is not None else ()),
                *(crosspost_rows(crosspost, accent=effective_accent_color(session, db)) if crosspost else ()),
                *(_file_rows(db, board, files, accent=effective_accent_color(session, db), linked=linked)
                  if files is not None else ()),
            ),
            extra_actions=(
                *(file_actions(files, noun="post") if files is not None else ()),
                *((crosspost_action(),) if crosspost is not None else ()),
                *((poll_view.REVIEW_POLL_ACTION,) if poll is not None else ()),
            ),
        )
        if poll is not None and action == poll_view.REVIEW_POLL_ACTION[0]:
            subject = await poll.edit(subject)
            continue
        if action == CROSSPOST_KEY and crosspost is not None:
            # [T]o boards (issue #1298): the choice stays on this screen.
            await choose_crosspost_boards(session, db, user, crosspost, style=_picker_style(session, db, user))
            continue
        if isinstance(action, str) and files is not None:
            # `[A]ttach file` or `[R]emove file`: the pickers run on a lane,
            # opened for as long as they are.
            file_lane = DatabaseLane(db.path)
            try:
                files = await change_attached_files(
                    session, file_lane, user, files, action, noun="post",
                    style=_picker_style(session, db, user),
                )
            finally:
                file_lane.close()
            continue
        if action is ReviewAction.CANCEL:
            forget_draft(draft_path)
            announce(session, cancelled_notice, tone="muted")
            return
        if action is ReviewAction.EDIT_SUBJECT:
            subject = await read_subject(
                session, max_bytes=MAX_SUBJECT_BYTES, current=subject, place=review_places.get("u"),
            )
            save_draft_fields(draft_path, {"subject": subject})
            continue
        if action is ReviewAction.EDIT_BODY:
            editor = _draw_body if layout == "art" else partial(
                _compose_body, keep_pasted_color=board.allow_color,
                header=_editor_header(session, db, board, title, subject), offer_recovery=False, revising=True,
            )
            with draft_under_review(draft_path):
                revised = await editor(session, db, user, initial_text=body, draft_path=draft_path)
                # The art editor has no way to leave with the drawing kept.
                left = revised is None and layout != "art" and draft_path.exists()
            if revised is not None:
                body = revised
            elif left:
                # /exit or /quit while revising -- issue #149: this
                # leaves the whole in-progress composition as a saved
                # draft, not just "keep the previous body and stay in
                # review."
                announce(session, draft_saved_notice, tone="muted")
                return
            else:
                announce(session, "Body unchanged.", tone="muted")
            continue
        if too_long is not None:
            continue
        if await commit(subject, body, files):
            forget_draft(draft_path)
            return


def _file_rows(db: Database, board: Board, files: list[FileRef], *, accent, linked: bool) -> list[str]:
    """The review screen's rows for the files a post points at (issue #842):
    each file, then what not every reader will get."""
    rows = attached_rows(files, accent=accent)
    if not files:
        return rows
    narrower = refs_some_readers_cannot_open(db, files, board)
    if narrower:
        names = ", ".join(sanitize_text(ref.filename) for ref in narrower)
        rows.append(colored(
            f"Not everyone who can read this board can open the file area of {names}; "
            "they see only that a file is there.",
            fg_color=MUTED_COLOR,
        ))
    if linked:
        rows.append(colored(
            "Readers on other BBSes get each file's name, size and file area as text at the end of the "
            "post, not a download.",
            fg_color=MUTED_COLOR,
        ))
    return rows


def _file_lines_too_long(link_body: str) -> str | None:
    """Why a post whose Link copy is `link_body` -- the body with its file
    lines (issue #842) -- is too long to publish, or `None`."""
    over = characters_over(link_body, MAX_BODY_BYTES)
    if over:
        return (
            f"{too_long_message('With the file lines added for other BBSes, the post is', over)}"
            " -- shorten it with [E]dit body or [R]emove a file."
        )
    return None


def _picker_style(session: Session, db: Database, user: User) -> dict:
    """`pick_item`'s presentation arguments for the file pickers
    (issue #842)."""
    return {
        "description_level": menu_description_level(db, user),
        "redraw_in_place": redraw_in_place_enabled(db, user),
        "unicode_style": unicode_style_enabled(db, user),
        "collapsed": breadcrumb_collapsed_enabled(db, user),
        "accent_color": effective_accent_color_256(db),
        "header_color": effective_header_color_256(db),
    }


def _too_long_to_post(subject: str, body: str) -> str | None:
    """Why this post cannot be published as it stands, in characters --
    or `None`. The limits `netbbs.boards.posts` enforces in bytes."""
    over = characters_over(subject, MAX_SUBJECT_BYTES)
    if over:
        return f"{too_long_message('The subject is', over)} -- shorten it with [U]pdate subject."
    over = characters_over(body, MAX_BODY_BYTES)
    if over:
        return f"{too_long_message('The post is', over)} -- shorten it with [E]dit body."
    return None


async def _tombstone_existing_post(
    session: Session,
    db: Database,
    board: Board,
    post: Post,
    user: User,
    *,
    link_context: LinkContext | None = None,
) -> None:
    """
    Remove `post`, the one the reader is showing (design doc §9.5, issue
    #88; issue #679 moved the action into the reader). Redacts the post
    to a placeholder revision
    (`netbbs.boards.posts.tombstone_post`) rather than deleting it
    outright, so the edit chain and any reply's `parent_post_id` stay
    intact -- there was no existing live UI action to redact an
    already-published post at all before this issue (the only existing
    `delete_post` call site handles pending-post rejection, a different
    case that never reaches an approved post).

    `link_context`, if given, queues a `board_post_tombstone` right
    after a successful `tombstone_post`, but only when this node is the
    board's own current origin -- same origin-only reasoning as
    `queue_board_post_moderator_edit_if_linked` (see that function's own
    docstring).
    """
    if not _can_tombstone_post(db, post, user):
        announce(session, "You can't remove that post.", tone="muted")
        return

    stays_local = _moderation_stays_local(db, board, link_context, user, permission="DELETE")
    subject = sanitize_text(post.subject)
    question = (
        f"Take down \"{subject}\" on this node only?"
        if stays_local
        else f"Take down \"{subject}\"? This cannot be undone."
    )
    if not await prompt_yes_no(session, question, default=False):
        announce(session, "Cancelled.", tone="muted")
        return

    try:
        tombstoned = tombstone_post(db, post, board, tombstoned_by=user)
    except PostError as exc:
        announce(session, f"Could not remove the post: {exc}", tone="error")
        return
    if link_context is not None:
        queue_board_post_tombstone_if_linked(
            db, tombstoned, board, node_identity=link_context.node_identity, tombstoned_by=user,
        )
    if stays_local:
        announce(session, "Post taken down on this node.")
        announce(session, _STAYS_LOCAL_NOTICE, tone="muted")
    else:
        announce(session, "Post taken down.")


def _post_draft_path(db: Database, *, kind: str, board: Board, user: User, root_post_id: str = "") -> Path:
    """A stable per-(user, board, [post]) draft location, colocated
    with the node's database the same way `netbbs.net.welcome_banner.
    banner_path` already colocates its own single global draft --
    there just needs to be more than one slot here, one per in-progress
    composition/edit, so this lives in its own subdirectory rather than
    a single flat sibling file.

    Shared by both editors (`netbbs.net.prose_editor.edit_prose`'s
    crash-recovery autosave, `netbbs.net.composition.edit_line_body`'s
    `/exit`/`/quit`) and by two different recovery UIs at two different
    moments (issue #149): `_offer_saved_draft_if_any`, proactively, at
    board entry for `kind="new"`; each editor's own on-entry
    `draft_path.exists()` check otherwise, for `kind="edit"` or for a
    `kind="new"` draft the board-entry prompt didn't consume."""
    suffix = f"_{root_post_id}" if root_post_id else ""
    return drafts_directory(db) / f"{kind}_{board.id}_{user.id}{suffix}.draft"


async def _take_up_draft(session: Session, draft_path: Path) -> bool:
    """Offer the draft at `draft_path`; declining deletes it, with the
    subject kept beside it."""
    if await offer_draft_recovery(session):
        return True
    forget_draft(draft_path)
    return False


# The smallest canvas the art editor opens on: the project's 40x12
# terminal floor, less the editor's status rows (Codex review on #753).
_ART_MIN_WIDTH = 40
_ART_MIN_HEIGHT = 9


def _art_canvas(session: Session, drawing: str | None) -> tuple[int, int] | None:
    """The art editor's canvas on this terminal -- as wide as it allows,
    up to 80 columns, and as tall -- or `None`, with the reason announced,
    when the terminal is below the editor's minimum or too small for
    `drawing`, which the canvas would cut (Codex review on #753)."""
    width = min(80, session.terminal_width)
    height = session.terminal_height - 3  # the editor's status line below the canvas
    if width < _ART_MIN_WIDTH or height < _ART_MIN_HEIGHT:
        announce(
            session,
            f"The art editor needs a terminal at least {_ART_MIN_WIDTH} columns wide "
            f"and {_ART_MIN_HEIGHT + 3} rows tall.",
            tone="muted",
        )
        return None
    if drawing:
        try:
            # The canvas holds CP437; anything else would save as "?".
            # Pictographs (☺ ♥ ►) are CP437 too, as their control bytes.
            art_glyphs_to_cp437_controls(strip_ansi(drawing)).encode("cp437")
        except UnicodeEncodeError:
            announce(
                session,
                "This drawing has characters the art editor cannot keep, so it is not opened for editing.",
                tone="muted",
            )
            return None
        if not art_styles_editable(drawing):
            announce(
                session,
                "This drawing uses underline or blink, which the art editor cannot keep, "
                "so it is not opened for editing.",
                tone="muted",
            )
            return None
        lines = drawing.replace("\t", " ").split("\n")
        drawn_width = max(display_width(strip_ansi(line)) for line in lines)
        if drawn_width > width or len(lines) > height:
            announce(
                session,
                f"This drawing is {drawn_width}x{len(lines)}: editing it needs a terminal at least "
                f"{drawn_width} columns wide and {len(lines) + 3} rows tall, or part of it would be cut.",
                tone="muted",
            )
            return None
    return width, height


async def _art_draft_choice(session: Session, db: Database, user: User, draft_path: Path) -> str:
    """An art draft left by an earlier session, offered before anything
    else is asked: ``"resume"``, ``"discard"`` (deleted, and said so), or
    ``"back"``; ``"none"`` when there is no draft. A drawing is never lost
    to an unlabeled default (Codex review on #753)."""
    if not draft_path.exists():
        return "none"
    entries = [
        MenuEntry(label=menu_key("R", "esume"), brief="Open it in the art editor"),
        MenuEntry(label=menu_key("D", "iscard"), brief="Delete it and start over"),
        MenuEntry(label=menu_key("B", "ack"), brief="Leave it for later"),
    ]

    async def _draw_choices() -> None:
        await session.write_line(menu_row(
            entries, width=session.terminal_width, height=session.terminal_height,
            description_level=menu_description_level(db, user),
        ))
        await write_prompt(session, "Choice: ")

    await session.write_line(colored(
        "\r\nYou have a saved drawing from an earlier session.", fg_color=MUTED_COLOR
    ))
    await _draw_choices()
    while True:
        choice = (await session.read_key()).lower()
        if choice == HELP_KEY:
            await show_menu_help(
                session, "Saved drawing help", entries,
                about="A drawing you started earlier was saved. Pick it up again or let it go.",
                header_color=effective_header_color(session, db),
                unicode_style=unicode_style_enabled(db, user),
            )
            await session.write_line("")
            await _draw_choices()
            continue
        if choice == "r":
            await session.write_line("")
            return "resume"
        if choice == "d":
            await session.write_line("")
            forget_draft(draft_path)
            announce(session, "Drawing deleted.", tone="muted")
            return "discard"
        if choice == "b":
            await session.write_line("")
            return "back"
        await session.write(reject_unhandled_key(choice))


def _recovered_drawing(draft_path: Path) -> str:
    """The drawing an art draft holds, as a body."""
    return art_body_from_editor(draft_path.read_bytes())


async def _draw_body(
    session: Session, db: Database, user: User, *, initial_text: str | None, draft_path: Path
) -> str | None:
    """An art post's body, drawn (or redrawn) in the ANSI art editor
    (issue #711): a canvas as wide as the terminal allows, up to 80
    columns, and as tall as it allows. `None` when the caller quits
    without saving or saves an empty canvas -- or when the editor cannot
    open: a terminal below the editor's minimum, or one too small for the
    drawing being revised, which the canvas would cut (Codex review on
    #753)."""
    # The signature block under a drawing is not part of the canvas: it is
    # set aside and put back as it was, so it neither takes canvas rows nor
    # goes through the canvas's trimming (Codex review on #753).
    signature_block = ""
    if initial_text:
        # The editor's canvas holds text and the styles it can keep:
        # untrusted controls in a carried body are filtered as for a reader,
        # tabs are one column as a reader sees them (Codex review on #753).
        initial_text, signature_block = split_signature(initial_text)
        initial_text = styled_post_body(initial_text, pipe_codes=False).replace("\t", " ")
    # A saved draft is the caller's to offer (`_art_draft_choice`), so the
    # editor never asks -- or discards one on a bare Enter (Codex review on
    # #753). A resumed draft arrives as `initial_text`, checked like any.
    canvas = _art_canvas(session, initial_text)
    if canvas is None:
        return None
    width, height = canvas
    initial_bytes = initial_text.replace("\n", "\r\n").encode("utf-8") if initial_text else None
    data = await edit_ansi_art(
        session,
        initial_bytes=initial_bytes,
        draft_path=draft_path,
        width=width,
        height=height,
        redraw_in_place=redraw_in_place_enabled(db, user),
        unicode_style=unicode_style_enabled(db, user),
        collapsed=breadcrumb_collapsed_enabled(db, user),
        offer_recovery=False,
        keep_draft=True,
    )
    if data is None:
        return None
    drawn = art_body_from_editor(data)
    if not drawn:
        delete_draft(draft_path)
        return None
    return f"{drawn}\x1b[0m{signature_block}" if signature_block else drawn


def _editor_header(session: Session, db: Database, board: Board, title: str, subject: str) -> EditorHeader:
    """What the fullscreen editor shows above a post (issue #813): the
    composition, the board it goes to and its subject."""
    return EditorHeader(
        title, (("Board", board.name), ("Subject", subject)), color=effective_header_color(session, db),
    )


async def _compose_body(
    session: Session,
    db: Database,
    user: User,
    *,
    initial_text: str | None = None,
    draft_path: Path,
    keep_pasted_color: bool = False,
    cursor_at_end: bool = False,
    header: EditorHeader | None = None,
    offer_recovery: bool = True,
    revising: bool = False,
) -> str | None:
    """The single place a post body (or an edit of one) is actually
    entered: the fullscreen prose editor if `user` has opted in,
    otherwise the shared logical-line editor. Both paths accept
    `initial_text`, return a complete draft, and return `None` for
    either an explicit cancel (draft deleted) or an explicit save-and-
    leave (draft kept -- issue #149, see `edit_line_body`'s/
    `edit_prose`'s own docstrings) -- `draft_path.exists()` after a
    `None` return tells the two apart. Neither path persists a real
    post itself.

    `keep_pasted_color` is the board's "Color in posts" setting (issue
    #754): where pipe codes are color, pasted color is typed in as them;
    where they are text, it is dropped rather than left as ``|04``.

    `offer_recovery` False: `initial_text` already is the saved draft
    (issue #814), so neither editor asks about it again. `revising`: it is
    the text the review screen holds (`edit_prose`).

    The finished text stays on disk as the draft (issue #1624): every
    caller shows it on the review screen, which deletes the draft once the
    text is posted or discarded."""
    if fullscreen_editor_enabled(db, user):
        return await edit_prose(
            session, initial_text=initial_text, draft_path=draft_path, max_bytes=MAX_BODY_BYTES,
            unicode_style=unicode_style_enabled(db, user), keep_pasted_color=keep_pasted_color,
            cursor_at_end=cursor_at_end, header=header, offer_recovery=offer_recovery,
            keep_draft=True, revising=revising,
        )
    return await edit_line_body(
        session,
        initial_text=initial_text,
        max_bytes=MAX_BODY_BYTES,
        max_lines=_MAX_PLAIN_POST_LINES,
        draft_path=draft_path,
        keep_pasted_color=keep_pasted_color,
        offer_recovery=offer_recovery,
        keep_draft=True,
    )


async def _withdraw_existing_post(
    session: Session, db: Database, board: Board, post: Post, user: User, *, link_context: LinkContext | None
) -> bool:
    """[W]ithdraw (issue #675): the author replaces their post's text with
    `WITHDRAWN_PLACEHOLDER`, after saying yes. An ordinary author edit, so
    it is carried like one and can be edited again. Returns whether the
    post was withdrawn."""
    if _earlier_guest_post(session, db, post, user):
        announce(session, earlier_guest_refusal("this post"), tone="error")
        return False
    # Says what withdrawing does and does not do (issue #675): the text is
    # hidden, not deleted -- other nodes keep the signed original, and a
    # moderator can still read it in the post's history.
    await session.write_line(colored(
        f"Its text will read {WITHDRAWN_PLACEHOLDER} here and on every node that carries the board. "
        "This hides it but does not delete it: a moderator can still read it, and you can edit the "
        "post again later."
        + (" Its poll closes, and its results are hidden." if get_poll(db, post.root_post_id) is not None else ""),
        fg_color=MUTED_COLOR,
    ))
    if not await prompt_yes_no(session, "Withdraw this post?", default=False):
        announce(session, "Post not withdrawn.", tone="muted")
        return False
    try:
        withdrawn = withdraw_post(db, post, board, withdrawn_by=user)
    except PostError as exc:
        announce(session, f"Could not withdraw: {exc}.", tone="error")
        return False
    sent = (
        queue_board_post_edit_if_linked(db, withdrawn, board, node_identity=link_context.node_identity, edited_by=user)
        if link_context is not None else None
    )
    if is_board_linked(db, board) and sent is None:
        # The post's local chain has a gap the Link cannot extend (an edit
        # made while Link was off), so other nodes keep the old text. Said,
        # not hidden behind "withdrawn" (Codex review on #789).
        announce(
            session,
            "Post withdrawn here, but it could not be sent to other nodes: they keep showing the old text.",
            tone="error",
        )
        return True
    announce(session, "Post withdrawn.")
    return True


async def _show_history(
    session: Session,
    db: Database,
    board: Board,
    post: Post,
    user: User,
    *,
    name_requirement: str | None,
    body_mode: str,
    truecolor: bool,
    redraw_in_place: bool,
    unicode_style: bool,
    collapsed: bool,
    separator: str,
) -> None:
    """[H]istory (issue #675): the versions of `post`, newest first, each
    opened read-only on the same reader a post is read on. For moderators
    only (`list_post_revisions`)."""
    try:
        revisions = list_post_revisions(db, post, board, requesting_user=user)
    except PostError as exc:
        announce(session, f"Not available: {exc}.", tone="error")
        return
    removed = post.tombstoned_at is not None
    # A removed post's one version is what it said before it was removed,
    # which is what a moderator opens it for (claude review on #789).
    if len(revisions) < (1 if removed else 2):
        announce(session, "There are no earlier versions of this post to show.", tone="muted")
        return
    newest_first = list(reversed(revisions))
    labels = {
        id(revision): _revision_label(revision, index, len(revisions), removed=removed)
        for index, revision in enumerate(revisions)
    }

    def _when(revision) -> str:
        return content_date_for_display(revision.post.created_at, db)

    while True:
        chosen = await pick_item(
            session, newest_first,
            name_of=_when,
            stable_id_of=lambda revision: newest_first.index(revision) + 1,
            description_of=lambda revision: labels[id(revision)],
            title=f"Versions of {sanitize_text(post.subject)}",
            empty_message="No versions to show.",
            help_about=(
                "Every version of this post, newest first, by when it was written: the original, "
                "each edit (marked when a moderator made it), and a withdrawal. Only moderators see this list."
            ),
            redraw_in_place=redraw_in_place,
            unicode_style=unicode_style,
            collapsed=collapsed,
            accent_color=effective_accent_color(session, db),
            header_color=effective_header_color(session, db),
        )
        if chosen is None:
            return
        version = chosen.post
        byline = [
            colored(separator, fg_color=METADATA_COLOR).join([
                _author_display_name(db, post, name_requirement=name_requirement),
                colored(_when(chosen), fg_color=METADATA_COLOR),
                badge(labels[id(chosen)]),
            ])
        ]
        with entered(session, "Versions"):
            title = screen_title(
                sanitize_text(version.subject),
                breadcrumb=crumbs(session),
                width=session.terminal_width,
                clear=False,
                unicode_style=unicode_style, collapsed=collapsed,
                header_color=effective_header_color(session, db),
                node_name_gradient=session.node_name_gradient,
            )
        page = 0
        while True:
            key, page = await show_detail(
                session,
                title=title,
                sections=[Section(None, [Styled(post_body_rows(
                    version.body, post_body_width(session, post.layout), body_mode, truecolor=truecolor,
                    layout=post.layout,
                ))])],
                actions=[("b", menu_key("B", "ack"))],
                redraw_in_place=redraw_in_place,
                unicode_style=unicode_style,
                page=page,
                preamble=byline,
                help_title="Post version",
                help_about="One earlier version of the post, as it read then. Nothing here can be changed.",
            )
            if key == "b":
                break


def _revision_label(revision, index: int, count: int, *, removed: bool = False) -> str:
    """What one version is: the one shown now, the one first posted, or
    an edit -- and whether a moderator made it. A removed post has no
    current version: what is shown now is the placeholder."""
    if index == count - 1 and not removed:
        kind = "current, withdrawn" if revision.post.withdrawn else "current"
    elif revision.post.withdrawn:
        kind = "withdrawn"
    elif revision.post.post_id == revision.post.root_post_id:
        kind = "original"
    else:
        kind = "edit"
    return f"{kind}, by a moderator" if revision.by_moderator else kind


def _reply_target(db: Database, post: Post, board: Board) -> Post | None:
    """`post` as a reader would find it now, or `None` when a reply to it
    must not be written: expired, pending, hidden by trust, or removed.

    Expiry is swept first: it is applied lazily, by the reads that show a
    board, and a post can pass its age while its reader is open (Codex
    review on #786)."""
    sweep_expired_posts(db, board)
    current = visible_post(db, post.root_post_id)
    if current is None or current.tombstoned_at is not None:
        return None
    return current


def _post_author_mail_target(
    db: Database, post: Post, user: User, *, link_context: LinkContext | None,
) -> tuple[User | None, str | None] | None:
    """Whom `[M]ail author` writes to (issue #821): `(account, None)` for
    a post written here, `(None, "user@<fingerprint>")` for one carried
    from another BBS -- the author's stable Link address, checked when the
    key is pressed -- or `None` when there is nobody to write to: the
    caller's own post, a deleted account, an author here who has blocked
    the caller (issue #953, the letter would be refused; the reader has no
    line to say so, so the key is simply not offered), and a carried post
    while this node has Link off. A carried post's author is offered even
    so: their node's block list is not visible here."""
    if post.author_user_id is not None:
        account = get_user_by_id(db, post.author_user_id)
        if account is None or account.id == user.id:
            return None
        if mail_blocked_notice(db, account, sender=user) is not None:
            return None
        return account, None
    if link_context is None:
        return None
    if split_link_address(post.author_label) is None:
        return None
    return None, post.author_label


def _reply_quote(db: Database, post: Post, board: Board, *, name_requirement: str | None) -> str:
    """`post` quoted for a reply (issue #675): its text as a reader with
    color off sees it -- where pipe codes are color they are dropped, where
    they are text they stay -- under "<author> wrote:". An art post is a
    drawing, and a quote of it is not text anyone can answer, so it quotes
    nothing."""
    if post.layout == "art":
        return ""
    text = plain_post_body(post.body) if board.allow_color else post_body_text(post.body)
    author = strip_ansi(_author_display_name(db, post, name_requirement=name_requirement))
    return quote_body(text, author=author)


def _author_display_name(db: Database, post: Post, *, name_requirement: str | None) -> str:
    """
    The author label to render for one post (design doc §18, §5.5).

    On a board that displays verified names (`name_requirement` is
    `verified_and_displayed`, asked now) a post written while it displayed
    them is shown under what it was shown under then -- the primary name and
    the attested real name frozen on it (`Post.author_shown_name`/
    `author_verified_name`), never the author's current ones: a later
    verification, replacement, revocation, rename or display-name change
    does not rewrite who an old post says wrote it. The trusted `(=...=)`
    unit is still made by `netbbs.attestation.verified_name_unit` alone,
    from a value this node froze from an attestation.

    Every other case renders the plain, already-sanitized `author_label`
    exactly as it always has: a board that no longer displays names shows
    no unit, and a post written before its board displayed them shows its
    label, as it was written. `author_label` is deliberately denormalized so
    a post's history still reads correctly even if the account is later
    renamed or removed.

    The one resolution that *is* applied: a Link-carried post's
    `user@<home-node-fingerprint>` label is presented by the home node's
    current friendly identity (`present_link_author_label`) -- the
    fingerprint stays in persistence, the presentation follows renames.
    """
    label = sanitize_text(present_link_author_label(db, post.author_label))
    if name_requirement != "verified_and_displayed" or post.author_shown_name is None:
        return label
    # A carried post's primary name is its label, presented as above; a
    # local post's is the display name or username frozen on it.
    carried = post.author_user_id is None and _remote_author_subject(post.author_label) is not None
    return format_stored_name_for_resource(
        label if carried else post.author_shown_name, post.author_verified_name,
        name_requirement=name_requirement,
    )


def _remote_author_subject(author_label: str) -> TrustSubject | None:
    """The Link identity behind a carried post's `user@fingerprint` label.

    `None` for a local label, which has no `@` -- and for a malformed one,
    since a label this node cannot resolve to a stable Link identity is
    exactly a label whose attested name it must not go looking for.
    """
    local_user_id, separator, home = author_label.rpartition("@")
    if not separator or not local_user_id or not home:
        return None
    return TrustSubject.user(home, local_user_id)


def _post_byline(
    db: Database, post: Post, *, name_requirement: str | None, is_new: bool, separator: str,
    width: int, held: str | None = None, also_in: Sequence[str] = (),
) -> list[str]:
    """The reader's lines under the subject: who, when, and what state the
    post is in -- edited, new to this caller -- and then which post it
    answers, on a row of its own cut to `width`: a parent's subject runs to
    `MAX_SUBJECT_BYTES`, and wrapped it would take the rows the body is
    paged into (Codex review on #719).

    `also_in` names the boards of the post's other copies this reader can
    open (issue #1298), "also in X, Y" on a row of its own, cut the same
    way."""
    parts = [
        _author_display_name(db, post, name_requirement=name_requirement),
        colored(content_date_for_display(post.created_at, db), fg_color=METADATA_COLOR),
    ]
    if post.is_edited:
        parts.append(badge("edited"))
    if post.pinned:
        parts.append(badge("pinned"))
    if post.exempt_from_expiry:
        parts.append(badge("kept"))
    if is_new:
        parts.append(badge("new", tone="success"))
    # The caller's own post, or an edit of theirs, awaiting a moderator
    # (issue #678).
    if held == "post":
        parts.append(badge("awaiting approval", tone="warning"))
    elif held == "edit":
        parts.append(badge("your edit awaits approval", tone="warning"))
    rows = [colored(separator, fg_color=METADATA_COLOR).join(parts)]
    if post.parent_post_id is not None:
        # As the feed shows the parent now: its current subject, and nothing
        # at all for a parent that is expired, pending or trust-hidden.
        parent = visible_post(db, post.parent_post_id)
        if parent is not None:
            reply = f'reply to "{sanitize_text(parent.subject)}"'
            if display_width(reply) > width - 1:
                reply = cut_to_width(reply, max(1, width - 4)) + "..."
            rows.append(colored(reply, fg_color=METADATA_COLOR))
    if also_in:
        also = "also in " + ", ".join(sanitize_text(name) for name in also_in)
        if display_width(also) > width - 1:
            also = cut_to_width(also, max(1, width - 4)) + "..."
        rows.append(colored(also, fg_color=METADATA_COLOR))
    return rows
