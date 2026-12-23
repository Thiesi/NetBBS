"""
Local-origination bridge for linked boards (design doc) -- turns an
existing local board/post into a signed
`board_genesis`/`board_post` Link event, persists it on the board's/
post's own row, and (for a board's genesis specifically) registers it
with the running node so it's reachable both ways: recognized when a
remote user's `board_post` for it arrives, and pushed out to peers by
`netbbs.link.sync` like any other of this node's own originated events.

Deliberately lives here, not in `netbbs.boards` -- `netbbs.boards` is
Phase 1/2 scope with zero Link dependency (a standalone, non-Link node
must never pull in Phase 3 code just by using its board_ package);
`netbbs.link` already depends on `netbbs.boards` one-way (`netbbs.link.
events` already reuses its content-ID canonicalization), never the
reverse. The two real call sites that create/approve a post
(`netbbs.net.login_flow`, `netbbs.net.admin_flow`) call `queue_board_
post_if_linked` themselves, explicitly, right after the local
operation succeeds (design doc, confirmed with Thiesi) --
`netbbs.boards.posts` itself stays untouched.

Every function here is plain and synchronous, `db`-first -- the same
calling convention `netbbs.link.store`'s persistence functions already
use, dispatched via `DatabaseLane.run` from async call sites. None of
them mutate `netbbs.link.protocol.LinkNode` directly (see `link_board`'s
own docstring for why that step belongs to the caller instead, on the
event loop, never inside a lane-dispatched function body).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING

from netbbs.auth.users import User, get_user_by_id
from netbbs.boards.boards import Board, usable_max_age_days
from netbbs.boards.posts import (
    WITHDRAWN_PLACEHOLDER,
    Post,
    crosspost_group_of,
    frozen_author_of,
    set_frozen_author_without_commit,
)
from netbbs.age_requirement import carried_age_requirement, row_age_requirement
from netbbs.communities import get_effective_min_age, get_effective_name_requirement
from netbbs.file_refs import body_with_link_text, post_refs
from netbbs.link.enforcement import decide_event_authorship, ensure_event_author_subject
from netbbs.link.events import (
    BOARD_CLOSURE_OBJECT_TYPE,
    BOARD_ORIGIN_TRANSFER_OFFER_OBJECT_TYPE,
    BOARD_POSTING_MODES,
    BOARD_POST_EDIT_OBJECT_TYPE,
    BOARD_POST_MODERATOR_EDIT_OBJECT_TYPE,
    BOARD_POST_OBJECT_TYPE,
    BOARD_POST_TOMBSTONE_OBJECT_TYPE,
    BoardClosure,
    BoardGenesis,
    BoardOriginTransferAccepted,
    BoardOriginTransferOffer,
    BoardPost,
    BoardPosting,
    BoardPostEdit,
    BoardPostModeratorEdit,
    BoardPostTombstone,
    build_board_closure,
    build_board_genesis,
    build_board_origin_transfer_accepted,
    build_board_origin_transfer_offer,
    build_board_post,
    build_board_posting,
    build_board_post_edit,
    build_board_post_moderator_edit,
    build_board_post_tombstone,
    event_content_id,
)
from netbbs.link.local_names import free_local_name
from netbbs.link.polls import (
    apply_carried_closing_without_commit,
    closing_field,
    mark_linked_without_commit,
    own_vote_events,
    poll_field,
    project_retained_votes_without_commit,
    write_carried_poll_without_commit,
)
from netbbs.boards.polls import close_poll_for_removal_without_commit, get_poll
from netbbs.link.node_identity import NodeIdentity, resolve_current_operational_key
from netbbs.link.protocol import LinkNode, PeerRecord
from netbbs.link.remote_attestation import (
    remote_meets_age,
    remote_meets_name_requirement,
    remote_verified_name_to_freeze,
)
from netbbs.link.trust import TrustSubject
from netbbs.search import reindex_post
from netbbs.storage.database import Database
from netbbs.timeutil import carried_utc_iso, utc_now_iso

if TYPE_CHECKING:
    # Deferred to type-checking only -- `netbbs.link.transport` imports
    # *this* module (for board materialization), so an eager import here
    # would be circular. Safe as a `LinkContext` field annotation because
    # `from __future__ import annotations` above (PEP 563) means the
    # annotation itself is never evaluated at runtime.
    from netbbs.link.realtime_channels import LiveChannelBridge
    from netbbs.link.transport import LinkRealtimeSessionRegistry
    from netbbs.link.realtime_direct import LiveDirectChat
    from netbbs.link.realtime_dm import LinkDirectChats
    from netbbs.link.realtime_relay import RealtimeRelay


@dataclass(frozen=True)
class LinkConfigSnapshot:
    """
    Read-only copy of just the `netbbs.net.nodeconfig.LinkConfig`
    fields issue #60's SysOp Link-status screen needs -- plain
    primitives, not the `LinkConfig` object itself, so this module
    never has to import `netbbs.net.nodeconfig`. `netbbs.link` depends
    on `netbbs.boards` one-way, never the reverse (see this module's
    own docstring); `netbbs.net` is exactly the same kind of reverse
    dependency `LinkContext` must not introduce, since `netbbs.net`
    already imports from `netbbs.link`, not the other way around.
    """

    outgoing_only: bool
    advertised_host: str | None
    advertised_port: int | None
    seeds: tuple[str, ...]
    sync_interval_seconds: float
    relay_serving_enabled: bool
    max_relay_clients: int
    # Design doc §13.9 (issue #60's third operational slice).
    max_peers: int
    max_carried_boards: int
    # Design doc §9.6, issue #87: same "own default, real config value
    # lives in netbbs.net.nodeconfig.LinkConfig" split as max_carried_
    # boards above, the channel-side counterpart.
    max_carried_channels: int
    # Issue #683: the Link status readout covers file areas too. Defaulted so
    # older constructions keep working; the real value comes from LinkConfig.
    max_carried_file_areas: int = 500
    # Issue #683: accepting a file area reprojects its stored catalogue under
    # the same per-area cap intake applies.
    max_remote_files_per_area: int = 5000


@dataclass(frozen=True)
class LinkContext:
    """Everything an in-session `[L]ink this board` command needs,
    bundled as one optional parameter -- same shape as `netbbs.net.
    shutdown.NodeControls`, and for the same reason: threaded through
    `netbbs.net.login_flow`'s whole call chain down to `netbbs.net.
    admin_flow`'s board screens, `None` whenever this node has Link
    disabled (design doc: Phase 3 is opt-in/experimental) or
    when reached via the standalone `netbbs.admin` CLI, which has no
    running `LinkNode` at all.

    `link_config` (issue #60) is `None` under the exact same conditions
    as everything else here -- it additionally stays `None` for callers
    (tests, mainly) that build a `LinkContext` without needing config-
    derived display, since it's optional and additive.

    `realtime_registry`/`realtime_bridge` (design doc §8.10.2, issue
    #148) are this node's one shared `LinkRealtimeSessionRegistry`/
    `LiveChannelBridge` singletons -- same lifetime and construction
    shape as `hub`/`presence`/`mailbox`, just threaded through here
    instead of as `handle_session`'s own separate parameters, since
    both only ever matter together with `link_node`/`node_identity`
    (`ensure_live_subscription` needs all four at once). `None` under
    the exact same conditions as `link_node` -- a node with Link
    disabled constructs neither.

    `node_identity` is read through `link_node` rather than held, because
    a session lives across a key rotation (issue #624): a caller who
    opened a screen before the SysOp rotated the signing key would
    otherwise go on signing posts with the key just revoked."""

    link_node: LinkNode
    link_config: LinkConfigSnapshot | None = None
    realtime_registry: LinkRealtimeSessionRegistry | None = None
    realtime_bridge: LiveChannelBridge | None = None
    # Issue #168: this node's live-relay server half (for the SysOp Link
    # status screen) and the direct-message layer (for /msg and Who's
    # online) -- `None` under the same conditions as the two above.
    relay: RealtimeRelay | None = None
    direct_chat: LiveDirectChat | None = None
    # Issue #1368: direct chats with callers of other nodes, beside it.
    direct_chats: "LinkDirectChats | None" = None

    @property
    def node_identity(self) -> NodeIdentity:
        return self.link_node.identity


class LinkBoardsError(Exception):
    """Raised for re-Linking an already-Linked board."""


class BoardCarryLimitError(Exception):
    """Raised by `materialize_carried_board` when this node's own `max_
    carried_boards` quota (design doc §13.9, issue #60's third
    operational slice) is already reached. Deliberately a distinct
    exception, not `LinkBoardsError` -- the caller (`netbbs.link.
    transport.LinkServer._handle_events`) must treat this differently
    from every other rejection in that method: the underlying `board_
    genesis` event itself was already verified, accepted, and persisted
    (`save_event`, before this function ever runs) and keeps gossiping
    normally to other nodes regardless -- only *this node's own* local
    materialization is refused, an honest "not carried on this node"
    outcome (design doc §9.3's own already-specified shape for a local
    exclusion), never a silent, indistinguishable drop of the event
    itself."""


class BoardCarryRefusedError(BoardCarryLimitError):
    """Raised by `materialize_carried_board` when no local name is free for
    the board (issue #671; see `netbbs.link.local_names`). A subclass of
    `BoardCarryLimitError` so the caller's existing tolerance applies."""


def is_board_linked(db: Database, board: Board) -> bool:
    """Whether `board` already has a `board_genesis` on file -- the
    single source of truth for "is this board Linked," queried
    directly against its row rather than duplicated into the `Board`
    dataclass itself (design doc: `netbbs.boards` stays
    Link-unaware)."""
    row = db.connection.execute(
        "SELECT link_genesis_json FROM boards WHERE id = ?", (board.id,)
    ).fetchone()
    return row is not None and row["link_genesis_json"] is not None


def linked_board_ids(db: Database) -> set[int]:
    """Every board id with a genesis on file, in one query -- what a list
    asks (issue #1104) instead of one `is_*_linked` query per row."""
    rows = db.connection.execute("SELECT id FROM boards WHERE link_genesis_json IS NOT NULL")
    return {row["id"] for row in rows}


def link_board(
    db: Database,
    board: Board,
    *,
    node_identity: NodeIdentity,
    description: str | None = None,
    default_min_read_level: int | None = None,
    default_min_write_level: int | None = None,
    default_moderated: bool | None = None,
    default_max_post_age_days: int | None = None,
    default_min_age: int | None = None,
    default_name_requirement: str | None = None,
    default_age_requirement: str | None = None,
    forked_from: str | None = None,
) -> BoardGenesis:
    """
    Put `board` into Link scope: build and sign a `board_genesis`
    event referencing its existing `board_id` (design doc --
    never mints a new one; this is exactly the "promote an existing
    local board" case confirmed as the normal one, not a
    special one) and persist it on the board's own row.

    `forked_from` (design doc §13, issue #53) optionally names
    a different, already-Linked board's own `board_id` this one started
    as a copy of -- purely a non-authoritative discoverability pointer,
    see `build_board_genesis`'s own docstring for why nothing here
    verifies or acts on it.

    Raises `LinkBoardsError` if `board` is already Linked -- one
    genesis per board, ever (design doc: transfer is a
    separate, later object type -- see issue #53's
    `offer_board_origin_transfer`).

    Deliberately does **not** register the result with a live
    `netbbs.link.protocol.LinkNode` -- that mutation must happen on the
    event loop directly, the same division of responsibility `netbbs.
    link.transport`'s `_handle_hello`/`_handle_events` already use
    (`LinkNode` mutation always direct, persistence always via a
    separate `DatabaseLane.run` call) -- doing it here instead, inside
    a lane-dispatched function running on the lane's own worker thread,
    would mutate `LinkNode.boards`/`known_event_ids`/`events` from a
    thread other than the one `handle_events`/`netbbs.link.sync`
    already read and write it from, a real data race. Callers (the
    `[L]ink` admin command) do this themselves, right after this
    function returns.
    """
    if is_board_linked(db, board):
        raise LinkBoardsError(f"board {board.name!r} is already Linked")
    # Design doc §6.8: a board is local, Linked or FTN, never two -- an FTN
    # network may forbid gating its echoes, and Link would sign them as ours.
    if db.connection.execute(
        "SELECT 1 FROM boards WHERE id = ? AND ftn_network_id IS NOT NULL AND ftn_area_tag IS NOT NULL", (board.id,)
    ).fetchone() is not None:
        raise LinkBoardsError(f"board {board.name!r} carries an FTN echo; a board is Linked or FTN, not both")
    # Issue #1481: nor a QWKnet conference -- the network would carry what
    # Link signs as ours, and Link what the network sent.
    from netbbs.qwknet.networks import is_board_qwknet

    if is_board_qwknet(db, board):
        raise LinkBoardsError(f"board {board.name!r} carries a QWKnet conference; a board is Linked or QWKnet, not both")
    if default_max_post_age_days is not None and usable_max_age_days(default_max_post_age_days) is None:
        raise LinkBoardsError(
            f"recommended maximum post age must be at least 1 day, got {default_max_post_age_days}"
        )

    genesis = build_board_genesis(
        signing_identity=node_identity.signing_key,
        origin_fingerprint=node_identity.fingerprint,
        board_id=board.board_id,
        name=board.name,
        created_at=utc_now_iso(),
        description=description if description is not None else board.description,
        default_min_read_level=default_min_read_level,
        default_min_write_level=default_min_write_level,
        default_moderated=default_moderated,
        default_max_post_age_days=default_max_post_age_days,
        default_min_age=default_min_age,
        default_name_requirement=default_name_requirement,
        default_age_requirement=default_age_requirement,
        forked_from=forked_from,
    )

    db.connection.execute(
        "UPDATE boards SET link_genesis_json = ? WHERE id = ?",
        (json.dumps(genesis.to_dict()), board.id),
    )
    db.connection.commit()

    return genesis


def _board_from_row(row) -> Board:
    """Local row->`Board` mapping, deliberately not reusing `netbbs.
    boards.boards`'s own private `_row_to_board` -- this module already
    talks to the `boards`/`posts` tables directly by raw SQL everywhere
    else (see `link_board`'s own docstring for why `netbbs.link` never
    routes through `netbbs.boards`'s functions), so staying consistent
    with that boundary here too, rather than reaching into another
    module's private helper, is worth the few duplicated lines."""
    return Board(
        id=row["id"], board_id=row["board_id"], name=row["name"], description=row["description"],
        min_read_level=row["min_read_level"], min_write_level=row["min_write_level"],
        category_id=row["category_id"], pinned=bool(row["pinned"]), created_at=row["created_at"],
        moderated=bool(row["moderated"]), max_post_age_days=row["max_post_age_days"],
        min_age=row["min_age"], name_requirement=row["name_requirement"], community_id=row["community_id"],
        age_requirement=row_age_requirement(row),
        allow_color=bool(row["allow_color"]) if "allow_color" in row.keys() else False,
    )


def carried_board_count(db: Database, own_fingerprint: str) -> int:
    """How many boards this node currently carries -- every Linked
    board whose own genesis names an `origin_fingerprint` other than
    `own_fingerprint` (a board this node originated itself, via `link_
    board`, is never counted here regardless of what `netbbs.link.
    protocol.LinkNode.current_board_origin` might say today: origin can
    change hands after the fact, but whether a row was created by
    `materialize_carried_board` in the first place never does). Scans
    and parses `link_genesis_json` in Python rather than a SQL `json_
    extract` filter -- this codebase's established convention (see the
    origin-succession migration's own docstring in `netbbs.storage.
    migrations`), and cheap enough at this project's declared small-
    network scale (design doc §14)."""
    count = 0
    for row in db.connection.execute("SELECT link_genesis_json FROM boards WHERE link_genesis_json IS NOT NULL AND link_hidden_at IS NULL"):
        genesis = json.loads(row["link_genesis_json"])
        if genesis["envelope"]["payload"].get("origin_fingerprint") != own_fingerprint:
            count += 1
    return count


def materialize_carried_board(
    db: Database, genesis: BoardGenesis, *, own_fingerprint: str | None = None, max_carried_boards: int | None = None,
    commit: bool = True,
) -> Board:
    """
    Turn a *received* (not self-originated) `board_genesis` into a real,
    locally browsable `Board` row (design doc §13's default-carry
    policy, issue #53) -- before
    this, a node that merely relayed/stored a peer's `board_genesis`
    had nothing a user could actually read or post to through this
    node's own UI; "carrying" meant holding opaque signed bytes, not a
    usable board. Called once per newly-accepted genesis, from
    `netbbs.link.transport.LinkServer._handle_events` -- never for a
    board this node itself originated (`link_board`'s own genesis never
    passes through `handle_events` at all, see that function's own
    docstring for why).

    Idempotent, keyed on `genesis.payload["board_id"]` -- a resend of an
    already-materialized genesis, or a second peer relaying the same
    genesis this node already carries, returns the existing row
    unchanged rather than raising or duplicating. Note this means the
    idempotent case is exempt from `max_carried_boards` below by
    construction -- a board already materialized never gets re-refused
    just because the cap was reached sometime after it landed.

    Deliberately bypasses `netbbs.boards.boards.create_board` -- that
    function always mints a fresh content-addressed `board_id` from the
    *local* creator/timestamp, which would silently give this board a
    different `board_id` than its own genesis names, breaking every
    future `board_post`/`board_post_edit` lookup by `board_id`. A direct
    insert instead, using the genesis's own `board_id` verbatim (the
    same reasoning `link_board` already documents for why it never mints
    a new one either).

    The genesis's `default_*` fields seed this new row's own settings
    (matching `link_board`'s reverse-direction reasoning: recommended,
    not binding -- this node's own SysOp can freely change them
    afterward via the ordinary board-edit screen, same as any other
    local board, since a carrying node's own local value always wins
    per `build_board_genesis`'s own docstring).

    `own_fingerprint`/`max_carried_boards` (design doc §13.9, issue #60's
    third operational slice): both default to `None`, preserving every
    existing caller that doesn't pass either -- unbounded, exactly as
    before this slice. The real caller (`netbbs.link.transport.
    LinkServer._handle_events`) always supplies both together; `own_
    fingerprint` is unused unless `max_carried_boards` is also given.
    Raises `BoardCarryLimitError` for a genuinely *new* board_id once
    the cap is reached -- see that exception's own docstring for why
    the caller must not treat this the same as every
    other `handle_events`-adjacent rejection.
    """
    existing = db.connection.execute(
        "SELECT * FROM boards WHERE board_id = ?", (genesis.payload["board_id"],)
    ).fetchone()
    if existing is not None:
        return _board_from_row(existing)

    if max_carried_boards is not None and carried_board_count(db, own_fingerprint) >= max_carried_boards:
        raise BoardCarryLimitError(
            f"cannot carry board {genesis.payload['board_id']!r}: already at this node's own "
            f"max_carried_boards limit ({max_carried_boards})"
        )

    payload = genesis.payload
    # Issue #671: a name already in use here would make the insert fail.
    local_name = free_local_name(db, "boards", str(payload["name"]), payload["board_id"])
    if local_name is None:
        raise BoardCarryRefusedError(
            f"cannot carry board {payload['board_id']!r}: no free local name for {payload['name']!r}"
        )
    db.connection.execute(
        """
        INSERT INTO boards
            (board_id, name, description, min_read_level, min_write_level,
             category_id, pinned, created_at, moderated, max_post_age_days,
             min_age, name_requirement, community_id, link_genesis_json)
        VALUES (?, ?, ?, ?, ?, NULL, 0, ?, ?, ?, ?, ?, NULL, ?)
        """,
        (
            payload["board_id"],
            local_name,
            payload.get("description"),
            payload.get("default_min_read_level", 0),
            payload.get("default_min_write_level", 0),
            payload["created_at"],
            int(payload.get("default_moderated", False)),
            usable_max_age_days(payload.get("default_max_post_age_days")),
            payload.get("default_min_age"),
            payload.get("default_name_requirement"),
            json.dumps(genesis.to_dict()),
        ),
    )
    # Issue #1082: written apart from the INSERT, which stays valid on every
    # schema a carried row can be written on.
    if carried_age_requirement(payload) is not None:
        db.connection.execute(
            "UPDATE boards SET age_requirement = ? WHERE board_id = ?",
            (carried_age_requirement(payload), payload["board_id"]),
        )
    # Issue #683: `commit=False` lets `netbbs.link.carry` write this and the
    # carry decision it belongs with in one transaction.
    if commit:
        db.connection.commit()

    return _board_from_row(
        db.connection.execute("SELECT * FROM boards WHERE board_id = ?", (payload["board_id"],)).fetchone()
    )


def _post_from_row(row) -> Post:
    """Local row->`Post` mapping, mirroring `_board_from_row`'s own
    "direct SQL, don't reach into another module's private helper"
    reasoning (see that function's own docstring)."""
    return Post(
        id=row["id"], post_id=row["post_id"], board_id=row["board_id"],
        parent_post_id=row["parent_post_id"], author_user_id=row["author_user_id"],
        author_label=row["author_label"], author_fingerprint=row["author_fingerprint"],
        subject=row["subject"], body=row["body"], created_at=row["created_at"],
        status=row["status"], pinned=bool(row["pinned"]), exempt_from_expiry=bool(row["exempt_from_expiry"]),
        root_post_id=row["root_post_id"], edit_of_post_id=row["edit_of_post_id"],
        tombstoned_at=row["tombstoned_at"],
        layout=row["layout"] if "layout" in row.keys() else "prose",
        withdrawn=bool(row["withdrawn"]) if "withdrawn" in row.keys() else False,
        author_shown_name=frozen_author_of(row)[0],
        author_verified_name=frozen_author_of(row)[1],
    )


def materialize_carried_post(
    db: Database, post: BoardPost, *, sender_fingerprint: str,
    initial_status: str = "approved",
) -> Post | None:
    """
    Turn a *received* `board_post` into a real, locally browsable
    `posts` row (design doc §9.3, issue #73) -- before this, an
    accepted `board_post` was verified and persisted into `link_events`
    only, leaving a carried board that could verifiably receive posts
    while still showing empty to every reader. Called once per newly
    accepted `board_post`, from `netbbs.link.transport.LinkServer.
    _handle_events`, replacing that method's own generic `save_event`
    dispatch for this object type (see below for why).

    Idempotent, keyed on `post.content_id`, which becomes the local
    `post_id` **verbatim** -- the same "never mint a second ID for the
    same thing" precedent `materialize_carried_board` already
    established for `board_id`.

    Persists the underlying signed event (the `link_events` row
    `netbbs.link.store.save_event` would otherwise write) and the
    `posts` projection in this one call/one transaction -- unlike
    `materialize_carried_board`, which is a separate `lane.run` call
    from its own `save_event` (a real, pre-existing crash-window gap
    for genesis materialization this function does not repeat).

    Returns `None`, not an error, if `payload["board_id"]` names a
    board this node's own protocol layer has accepted a genesis for
    (`handle_events` already required that before ever accepting this
    event) but has no *locally materialized* `boards` row for -- a
    real, normal state (a crash between genesis materialization and
    this post arriving, or issue #60's `max_carried_boards` cap
    refusing to carry it) that must not crash the whole request, the
    same "not carried on this node" honest-exclusion principle §9.3
    already establishes for the board-level cap.

    A reply's `parent_post_id` is only set if that parent is already
    locally materialized -- an orphaned reply (parent not yet received,
    or never will be) is materialized as a top-level post rather than
    blocked or speculatively queued, the same "no backfill, no
    speculative storage" rule this project applies everywhere gossip
    can arrive out of order.

    `netbbs.search.reindex_post` is called here, not left to a
    follow-up step -- the same "every `posts` write path indexes
    itself" convention `netbbs.boards.posts.create_post` already
    follows.
    """
    existing = db.connection.execute("SELECT * FROM posts WHERE post_id = ?", (post.content_id,)).fetchone()
    if existing is not None:
        return _post_from_row(existing)

    payload = post.payload
    board_row = db.connection.execute(
        "SELECT * FROM boards WHERE board_id = ?", (payload["board_id"],)
    ).fetchone()
    if board_row is None or board_row["link_hidden_at"] is not None:
        # Issue #683: a hidden board takes nothing new; Restore lets pull
        # bring what arrived meanwhile.
        return None
    board_local_id = board_row["id"]
    if board_row["moderated"]:
        # This node's own "Moderated" setting holds carried posts for
        # review exactly as it holds local ones: an origin recommendation
        # never overrides local moderation (design doc §9.3, issue #677).
        initial_status = "pending"

    parent_post_id = payload.get("parent_post_id")
    if parent_post_id is not None:
        parent_exists = db.connection.execute(
            "SELECT 1 FROM posts WHERE post_id = ? AND board_id = ?", (parent_post_id, board_local_id)
        ).fetchone()
        if parent_exists is None:
            parent_post_id = None

    author = payload["author"]
    author_label = f"{author['local_user_id']}@{author['home_node_fingerprint']}"

    db.connection.execute(
        """
        INSERT INTO link_events (content_id, sender_fingerprint, object_type, envelope_json, received_at, board_id)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(content_id) DO NOTHING
        """,
        (
            post.content_id, sender_fingerprint, BOARD_POST_OBJECT_TYPE, json.dumps(post.to_dict()), utc_now_iso(),
            payload["board_id"],
        ),
    )
    if (
        _rejected_here(db, post.content_id)
        or not _remote_author_meets_board_identity_policy(db, payload["author"], board_row)
        # Design doc §9.5, issue #1021: a closed board takes no new post,
        # from anywhere -- not only from this node's own callers.
        or board_row["link_closed_at"] is not None
        or not _posting_allows(db, board_row, payload, is_reply=parent_post_id is not None)
    ):
        # The signed event is kept, only its projection is refused -- which is
        # what makes the rebuild path below a real recovery rather than a
        # claim. Committed, not rolled back: `link_events` is the record that
        # this node accepted these bytes, and losing it would mean re-fetching
        # the post from a peer that has no reason to send it again.
        db.connection.commit()
        return None
    # Asked before the INSERT: the attestation lookup commits what this
    # transaction holds so far, as the identity gate above already does.
    frozen_name = _remote_author_name_to_freeze(db, payload["author"], board_row)
    db.connection.execute(
        """
        INSERT INTO posts
            (post_id, board_id, parent_post_id, author_user_id, author_label,
             author_fingerprint, subject, body, created_at, status, root_post_id)
        VALUES (?, ?, ?, NULL, ?, NULL, ?, ?, ?, ?, ?)
        """,
        (
            post.content_id, board_local_id, parent_post_id, author_label,
            payload["subject"], payload["body"], carried_utc_iso(payload["created_at"]), initial_status, post.content_id,
        ),
    )
    if frozen_name is not None:
        set_frozen_author_without_commit(db, post.content_id, author_label, frozen_name[0])
    if payload.get("layout") == "art":
        # Issue #711: the only layout besides the default. Anything else --
        # absent, or a value this node does not know -- is prose.
        db.connection.execute("UPDATE posts SET layout = 'art' WHERE post_id = ?", (post.content_id,))
    group = carried_crosspost_group(payload) if parent_post_id is None else None
    if group is not None:
        # Issue #1298: copies of one cross-post this node carries on several
        # boards are tied together here, as the author's node ties its own.
        db.connection.execute("UPDATE posts SET crosspost_group = ? WHERE post_id = ?", (group, post.content_id))
    if "poll" in payload and parent_post_id is None and payload.get("parent_post_id") is None:
        # Issue #1299: the poll travels with its post. One this node cannot
        # read is left off, and the post shows as a plain post. Votes that
        # came before it are counted now.
        if write_carried_poll_without_commit(db, post.content_id, payload["poll"]):
            project_retained_votes_without_commit(db, post.content_id, payload["board_id"])
    reindex_post(db, board_local_id, post.content_id)
    db.connection.commit()

    return _post_from_row(
        db.connection.execute("SELECT * FROM posts WHERE post_id = ?", (post.content_id,)).fetchone()
    )


def _remote_author_subject(author: dict) -> TrustSubject | None:
    """The Link identity a carried post's `author` names, as the board's
    identity gate asks it, or `None` for an incomplete one."""
    home = author.get("home_node_fingerprint")
    opaque = author.get("opaque_user_id") or author.get("local_user_id")
    if not home or not opaque:
        return None
    return TrustSubject.user(home, opaque)


def _remote_author_name_to_freeze(db: Database, author: dict, board_row) -> tuple[str | None] | None:
    """What a carried post by `author` keeps of its author's verified name
    when this node stores it (design doc §5.5): `None` when the board does
    not display verified names (nothing is frozen), else a one-tuple of the
    real name this node accepts for the author now -- `None` inside when it
    accepts none. Frozen once, when the post is stored; a later acceptance,
    revocation or replacement leaves the post as it is."""
    requirement = get_effective_name_requirement(db, _board_from_row(board_row))
    if requirement != "verified_and_displayed":
        return None
    subject = _remote_author_subject(author)
    if subject is None:
        return (None,)
    return (remote_verified_name_to_freeze(db, subject, name_requirement=requirement),)


def _remote_author_meets_board_identity_policy(db: Database, author: dict, board_row) -> bool:
    """Apply a carried board's own age/name gate to a remote author.

    Design doc §5.5: remote propagation of attestations exists so a receiving
    node can decide whether to trust a remote verifier, and §12.8 puts the
    enforcement point before remotely influenced persistence. This is that
    point for a carried board post -- the gate the board already applies to
    local posters, asked of the attestation the author's home node signed and
    this node accepted.

    Refusal is the same honest exclusion as a board this node does not carry:
    the signed event stays in `link_events`, nothing is materialized, and if
    the attestation arrives later the SysOp's rebuild pass materializes the
    post then. Silence is deliberate -- telling the network which of its users
    fail a local gate would leak exactly the policy §12.8 keeps undisclosed.

    Only the root post is gated, deliberately. `materialize_carried_post_edit`
    already requires its root to be materialized, so an edit inherits this
    decision transitively; re-asking the gate there would strand an edit chain
    on a post the board has already admitted, which is a revision of admitted
    content rather than a fresh admission.
    """
    board = _board_from_row(board_row)
    # Through the Community cascade, exactly as the local posting path does:
    # a board that inherits its gate from its Community must apply the same
    # one to a remote author, or a remote poster gets onto a board a local
    # poster is refused from.
    min_age = get_effective_min_age(db, board)
    name_requirement = get_effective_name_requirement(db, board)
    if not min_age and name_requirement is None:
        return True
    subject = _remote_author_subject(author)
    if subject is None:
        return False
    return (
        remote_meets_age(db, subject, min_age)
        and remote_meets_name_requirement(db, subject, name_requirement)
    )


def materialize_carried_post_edit(
    db: Database, edit: BoardPostEdit, *, sender_fingerprint: str, initial_status: str = "approved"
) -> Post | None:
    """
    Turn a *received* `board_post_edit` into a new `posts` revision row
    (design doc §9.3, issue #73) -- the edit-side counterpart of
    `materialize_carried_post`, same call site, same reasoning.

    `edit.content_id` becomes the new row's local `post_id`, exactly as
    `materialize_carried_post` does for a root -- with a direct payoff
    here: since a `board_post_edit`'s own `root_post_id`/`previous_
    event_id` payload fields already name other events' `content_id`s,
    and those became the corresponding local `post_id`s the same way,
    `posts.root_post_id`/`edit_of_post_id` resolve straight from the
    Link payload with no separate ID-translation table.

    Returns `None` (not an error) if the root post or the immediate
    predecessor this edit extends (`payload["previous_event_id"]`) is
    not yet locally materialized -- `handle_events` already verified
    this edit correctly extends *its own peer's* view of the chain
    before ever accepting it, but this node's own local materialization
    can still lag that (a gap `rebuild_carried_post_materialization`
    closes later, not something to force here by inserting a `posts.
    edit_of_post_id` foreign key this node can't yet satisfy).

    `author_label`/`parent_post_id` are re-derived from this edit's own
    payload/the root row rather than copied from whichever row
    `previous_event_id` pointed at -- both are invariant across a
    chain (`handle_events` already enforces the author never changes;
    a `board_post_edit` never carries reply information at all), so
    reading them from the root is exactly as correct and simpler than
    threading them through every intermediate revision.
    """
    existing = db.connection.execute("SELECT * FROM posts WHERE post_id = ?", (edit.content_id,)).fetchone()
    if existing is not None:
        return _post_from_row(existing)

    payload = edit.payload
    root_row = db.connection.execute(
        "SELECT * FROM posts WHERE post_id = ?", (payload["root_post_id"],)
    ).fetchone()
    if root_row is None:
        # A root kept here but not shown -- rejected (issue #692), or refused
        # by the board's identity gate -- still has a chain to relay: keep
        # this revision, show nothing (Codex review on #780).
        if _event_retained(db, payload["root_post_id"]):
            _retain_only(db, edit, BOARD_POST_EDIT_OBJECT_TYPE, sender_fingerprint, payload["board_id"])
        return None
    if _board_is_hidden(db, root_row["board_id"]):
        return None
    # An author's own edit follows local moderation and the author's
    # trust decision, as a new post does (issue #677) -- except a
    # withdrawal, which only takes text away (issue #675): held, this node
    # would go on showing what the author took back until a moderator here
    # got to it. A tombstone still ends the chain, and a post nobody here
    # approved stays unpublished either way.
    withdrawal = is_withdrawal_edit(db, edit)
    status = _carried_revision_status(
        db, payload["root_post_id"], local_moderation=not withdrawal,
        requested="approved" if withdrawal else initial_status,
    )
    # Past a local tombstone nothing is projected, so a predecessor that was
    # itself retained but never projected must not keep this event from
    # being retained too: a chain of edits after a tombstone would otherwise
    # lose every edit after the first from durable storage.
    #
    # The same holds past a rejected edit (issue #692): its signed event is
    # kept, its text never shown. A later edit building on it is kept for
    # relay but not shown either -- nor any edit after that, since each one's
    # predecessor is then retained and unprojected in turn (Codex review on
    # #780). A predecessor this node has not received at all still refuses.
    predecessor_projected = _predecessor_projected(db, payload["previous_event_id"])
    if status is not None and not predecessor_projected and not _event_retained(db, payload["previous_event_id"]):
        return None

    board_local_id = root_row["board_id"]
    author = payload["author"]
    author_label = f"{author['local_user_id']}@{author['home_node_fingerprint']}"

    db.connection.execute(
        """
        INSERT INTO link_events (content_id, sender_fingerprint, object_type, envelope_json, received_at, board_id)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(content_id) DO NOTHING
        """,
        (
            edit.content_id, sender_fingerprint, BOARD_POST_EDIT_OBJECT_TYPE, json.dumps(edit.to_dict()), utc_now_iso(),
            payload["board_id"],
        ),
    )
    if status is None or not predecessor_projected or _rejected_here(db, edit.content_id):
        db.connection.commit()
        return None
    # `withdrawn` is named only on a withdrawal, as `edit_post` does.
    withdrawn_column, withdrawn_value = (", withdrawn", ", 1") if withdrawal else ("", "")
    db.connection.execute(
        f"""
        INSERT INTO posts
            (post_id, board_id, parent_post_id, author_user_id, author_label,
             author_fingerprint, subject, body, created_at, status,
             root_post_id, edit_of_post_id{withdrawn_column})
        VALUES (?, ?, ?, NULL, ?, NULL, ?, ?, ?, ?, ?, ?{withdrawn_value})
        """,
        (
            edit.content_id, board_local_id, root_row["parent_post_id"], author_label,
            payload["subject"], payload["body"], carried_utc_iso(payload["created_at"]), status,
            payload["root_post_id"], payload["previous_event_id"],
        ),
    )
    # An edit is shown under what its post was first shown under (§5.5).
    set_frozen_author_without_commit(db, edit.content_id, *frozen_author_of(root_row))
    # Issue #1299: an edit of a poll's post carries its closing date, and a
    # withdrawal closes the poll.
    if "poll" in payload:
        apply_carried_closing_without_commit(db, payload["root_post_id"], payload["poll"])
    if withdrawal:
        close_poll_for_removal_without_commit(db, payload["root_post_id"])
    reindex_post(db, board_local_id, payload["root_post_id"])
    db.connection.commit()

    return _post_from_row(
        db.connection.execute("SELECT * FROM posts WHERE post_id = ?", (edit.content_id,)).fetchone()
    )


def is_withdrawal_edit(db: Database, edit: BoardPostEdit) -> bool:
    """Whether a received `board_post_edit` is its author's withdrawal of
    the post (issue #675, design doc §16), and so is let through without
    local moderation.

    The flag alone is not enough: an author could otherwise put new text
    past every carrying node's moderators by marking an ordinary edit
    withdrawn. It counts only when the edit takes the text away and
    changes nothing else -- the body is exactly the placeholder and the
    subject is the one it replaces. Anything else carrying the flag is an
    ordinary edit, moderated as one."""
    payload = edit.payload
    if payload.get("withdrawn") is not True or payload.get("body") != WITHDRAWN_PLACEHOLDER:
        return False
    # The subject must be the one readers here see now -- the post's
    # current approved revision -- not merely its predecessor's: a held
    # edit's new subject, copied into the withdrawal, would otherwise be
    # published past the moderation holding it, while a held edit that
    # changed only the body must not keep a real withdrawal from showing
    # (Codex review on #789).
    if db.connection.execute(
        "SELECT 1 FROM posts WHERE post_id = ?", (payload.get("previous_event_id"),)
    ).fetchone() is None:
        return False
    shown = db.connection.execute(
        "SELECT subject FROM posts WHERE root_post_id = ? AND status = 'approved' ORDER BY id DESC LIMIT 1",
        (payload.get("root_post_id"),),
    ).fetchone()
    return shown is not None and shown["subject"] == payload.get("subject")


def _retain_only(db: Database, event, object_type: str, sender_fingerprint: str, board_id: str) -> None:
    """Keep `event`'s signed bytes for relay without showing it: a revision
    of content this node keeps but does not show (Codex review on #780).
    Not on a board hidden here (issue #683), which takes nothing new."""
    board = db.connection.execute("SELECT link_hidden_at FROM boards WHERE board_id = ?", (board_id,)).fetchone()
    if board is None or board["link_hidden_at"] is not None:
        return
    db.connection.execute(
        """
        INSERT INTO link_events (content_id, sender_fingerprint, object_type, envelope_json, received_at, board_id)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(content_id) DO NOTHING
        """,
        (event.content_id, sender_fingerprint, object_type, json.dumps(event.to_dict()), utc_now_iso(), board_id),
    )
    db.connection.commit()


def _event_retained(db: Database, content_id: str) -> bool:
    """Whether this node keeps the signed event `content_id`."""
    return db.connection.execute(
        "SELECT 1 FROM link_events WHERE content_id = ?", (content_id,)
    ).fetchone() is not None


def _rejected_here(db: Database, content_id: str) -> bool:
    """Whether a moderator here rejected the post or edit `content_id`
    (issue #692). Its signed event is still kept; it is only never shown
    again, whichever path would project it."""
    return db.connection.execute(
        "SELECT 1 FROM post_rejections WHERE post_id = ?", (content_id,)
    ).fetchone() is not None


def _rebuild_status(db: Database, envelope: dict, sender_fingerprint: str) -> str:
    """The status sync would give a post or author edit it projects: held
    when the author's trust says their posts need approval. Local
    moderation is applied by the materialize functions themselves."""
    ensure_event_author_subject(db, envelope)
    decision = decide_event_authorship(db, envelope, transport_peer_fingerprint=sender_fingerprint)
    return "pending" if decision.requires_approval else "approved"


def _predecessor_projected(db: Database, previous_event_id: str) -> bool:
    return db.connection.execute(
        "SELECT 1 FROM posts WHERE post_id = ?", (previous_event_id,)
    ).fetchone() is not None


def _carried_revision_status(
    db: Database, root_post_id: str, *, local_moderation: bool, requested: str = "approved"
) -> str | None:
    """The status a received revision of `root_post_id`'s chain is stored
    with here, or `None` when it must not replace what readers see.

    - `None` when this node has tombstoned the chain. Removing a post is
      terminal on the node that did it; without this a later revision
      would sort above the tombstone and bring the content back (issue
      #677). The signed event is still retained for relay. A tombstone
      counts whatever its status: the expiry sweep ages a tombstone
      revision like any other, and an expired tombstone is no less a
      removal.
    - `'pending'` when no revision of the chain is approved here yet (a
      root held for review, or rejected-and-rematerialized): a revision
      must not publish a post nobody approved.
    - `'pending'` when `local_moderation` applies and this node's copy of
      the board is moderated, the same rule `edit_post` applies to a
      local edit.
    - `requested` otherwise (the transport passes `'pending'` for an
      author trust holds for approval)."""
    tombstoned = db.connection.execute(
        """
        SELECT 1 FROM posts
        WHERE root_post_id = ? AND tombstoned_at IS NOT NULL
        """,
        (root_post_id,),
    ).fetchone()
    if tombstoned is not None:
        return None
    approved = db.connection.execute(
        "SELECT 1 FROM posts WHERE root_post_id = ? AND status = 'approved'", (root_post_id,)
    ).fetchone()
    if approved is None:
        return "pending"
    if local_moderation:
        moderated = db.connection.execute(
            "SELECT b.moderated FROM posts p JOIN boards b ON b.id = p.board_id WHERE p.post_id = ?",
            (root_post_id,),
        ).fetchone()
        if moderated is not None and moderated["moderated"]:
            return "pending"
    return requested


def _local_chain_ids(db: Database, root_link_id: str, previous_link_id: str):
    """`(root row, local root id, local id of the predecessor or None)` for a
    received revision of the post `root_link_id`, or `None` when no such
    post is here. A carried post is stored under its signed content id; this
    node's own post is not -- it has a local id, and its signed event on the
    row -- so it is looked up by that event (issue #1359: a delegated
    moderator's edit or removal of the origin's own post is the first
    received revision such a post gets)."""
    root_row = db.connection.execute("SELECT * FROM posts WHERE post_id = ?", (root_link_id,)).fetchone()
    if root_row is None:
        board_rows = db.connection.execute(
            "SELECT * FROM posts WHERE root_post_id = post_id AND link_event_json IS NOT NULL "
            "AND json_extract(link_event_json, '$.envelope.object_type') = ?",
            (BOARD_POST_OBJECT_TYPE,),
        )
        for row in board_rows:
            if event_content_id(json.loads(row["link_event_json"])["envelope"]) == root_link_id:
                root_row = row
                break
    if root_row is None:
        return None
    local_root = root_row["post_id"]
    if previous_link_id == root_link_id:
        return root_row, local_root, local_root
    previous = db.connection.execute("SELECT post_id FROM posts WHERE post_id = ?", (previous_link_id,)).fetchone()
    if previous is not None:
        return root_row, local_root, previous["post_id"]
    for row in db.connection.execute(
        "SELECT post_id, link_event_json FROM posts WHERE root_post_id = ? AND post_id != root_post_id "
        "AND link_event_json IS NOT NULL",
        (local_root,),
    ):
        if event_content_id(json.loads(row["link_event_json"])["envelope"]) == previous_link_id:
            return root_row, local_root, row["post_id"]
    return root_row, local_root, None


def materialize_carried_board_post_moderator_edit(
    db: Database, edit: BoardPostModeratorEdit, *, sender_fingerprint: str
) -> Post | None:
    """
    Turn a *received* `board_post_moderator_edit` into a new `posts`
    revision row (design doc §9.5, issue #88) -- mirrors
    `materialize_carried_post_edit` exactly, with one difference:
    `author_label`/`author_fingerprint`/`author_user_id` are copied
    from the *root post's own row*, not from this edit's payload (which
    has no `author` field at all -- a moderator edit never changes who
    the post is attributed to, the same "authorship is invariant across
    a chain" reasoning `materialize_carried_post_edit` already applies,
    just reading it from a local row instead of a payload dict since
    there's no payload copy to read here).
    """
    existing = db.connection.execute("SELECT * FROM posts WHERE post_id = ?", (edit.content_id,)).fetchone()
    if existing is not None:
        return _post_from_row(existing)

    payload = edit.payload
    resolved = _local_chain_ids(db, payload["root_post_id"], payload["previous_event_id"])
    root_row = resolved[0] if resolved is not None else None
    if root_row is None:
        # A root kept here but not shown -- rejected (issue #692), or refused
        # by the board's identity gate -- still has a chain to relay: keep
        # this revision, show nothing (Codex review on #780).
        if _event_retained(db, payload["root_post_id"]):
            _retain_only(db, edit, BOARD_POST_MODERATOR_EDIT_OBJECT_TYPE, sender_fingerprint, payload["board_id"])
        return None
    if _board_is_hidden(db, root_row["board_id"]):
        return None
    # The origin's moderator edit is the origin's own moderation, so this
    # node's "Moderated" flag does not hold it -- but it may neither undo
    # a local tombstone nor publish a chain nobody approved here. Past a
    # tombstone it is retained whether or not its predecessor was
    # projected, as `materialize_carried_post_edit` explains.
    _root_row, local_root, local_previous = resolved
    status = _carried_revision_status(db, local_root, local_moderation=False)
    predecessor_projected = local_previous is not None and _predecessor_projected(db, local_previous)
    if status is not None and not predecessor_projected and not _event_retained(db, payload["previous_event_id"]):
        return None

    db.connection.execute(
        """
        INSERT INTO link_events (content_id, sender_fingerprint, object_type, envelope_json, received_at, board_id)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(content_id) DO NOTHING
        """,
        (
            edit.content_id, sender_fingerprint, BOARD_POST_MODERATOR_EDIT_OBJECT_TYPE,
            json.dumps(edit.to_dict()), utc_now_iso(), payload["board_id"],
        ),
    )
    if status is None or not predecessor_projected:
        db.connection.commit()
        return None
    db.connection.execute(
        """
        INSERT INTO posts
            (post_id, board_id, parent_post_id, author_user_id, author_label,
             author_fingerprint, subject, body, created_at, status,
             root_post_id, edit_of_post_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            edit.content_id, root_row["board_id"], root_row["parent_post_id"],
            root_row["author_user_id"], root_row["author_label"], root_row["author_fingerprint"],
            payload["subject"], payload["body"], carried_utc_iso(payload["created_at"]), status,
            local_root, local_previous,
        ),
    )
    set_frozen_author_without_commit(db, edit.content_id, *frozen_author_of(root_row))
    if "poll" in payload:
        # Issue #1299: the origin's moderator changed a poll's closing date.
        apply_carried_closing_without_commit(db, local_root, payload["poll"])
    reindex_post(db, root_row["board_id"], local_root)
    db.connection.commit()

    return _post_from_row(
        db.connection.execute("SELECT * FROM posts WHERE post_id = ?", (edit.content_id,)).fetchone()
    )


def materialize_carried_board_post_tombstone(
    db: Database, tombstone: BoardPostTombstone, *, sender_fingerprint: str
) -> Post | None:
    """
    Turn a *received* `board_post_tombstone` into a new, terminal
    `posts` revision row (design doc §9.5, issue #88) -- mirrors
    `materialize_carried_board_post_moderator_edit` exactly, plus
    setting `tombstoned_at` so `netbbs.boards.posts.edit_post`/
    `tombstone_post` both correctly refuse to extend this chain any
    further, the local mirror of `handle_events`' own terminality check.
    """
    existing = db.connection.execute("SELECT * FROM posts WHERE post_id = ?", (tombstone.content_id,)).fetchone()
    if existing is not None:
        return _post_from_row(existing)

    payload = tombstone.payload
    resolved = _local_chain_ids(db, payload["root_post_id"], payload["previous_event_id"])
    root_row = resolved[0] if resolved is not None else None
    if root_row is None:
        # A root kept here but not shown -- rejected (issue #692), or refused
        # by the board's identity gate -- still has a chain to relay: keep
        # this revision, show nothing (Codex review on #780).
        if _event_retained(db, payload["root_post_id"]):
            _retain_only(db, tombstone, BOARD_POST_TOMBSTONE_OBJECT_TYPE, sender_fingerprint, payload["board_id"])
        return None
    if _board_is_hidden(db, root_row["board_id"]):
        return None
    _root_row, local_root, local_previous = resolved
    if local_previous is None:
        # Past a revision kept here but not shown, keep this one too.
        if _event_retained(db, payload["previous_event_id"]):
            _retain_only(db, tombstone, BOARD_POST_TOMBSTONE_OBJECT_TYPE, sender_fingerprint, payload["board_id"])
        return None

    db.connection.execute(
        """
        INSERT INTO link_events (content_id, sender_fingerprint, object_type, envelope_json, received_at, board_id)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(content_id) DO NOTHING
        """,
        (
            tombstone.content_id, sender_fingerprint, BOARD_POST_TOMBSTONE_OBJECT_TYPE,
            json.dumps(tombstone.to_dict()), utc_now_iso(), payload["board_id"],
        ),
    )
    db.connection.execute(
        """
        INSERT INTO posts
            (post_id, board_id, parent_post_id, author_user_id, author_label,
             author_fingerprint, subject, body, created_at, status,
             root_post_id, edit_of_post_id, tombstoned_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'approved', ?, ?, ?)
        """,
        (
            tombstone.content_id, root_row["board_id"], root_row["parent_post_id"],
            root_row["author_user_id"], root_row["author_label"], root_row["author_fingerprint"],
            payload["subject"], payload["body"], carried_utc_iso(payload["created_at"]),
            local_root, local_previous, carried_utc_iso(payload["created_at"]),
        ),
    )
    set_frozen_author_without_commit(db, tombstone.content_id, *frozen_author_of(root_row))
    # Issue #1299: a takedown closes the poll and hides its totals.
    close_poll_for_removal_without_commit(db, local_root)
    reindex_post(db, root_row["board_id"], local_root)
    db.connection.commit()

    return _post_from_row(
        db.connection.execute("SELECT * FROM posts WHERE post_id = ?", (tombstone.content_id,)).fetchone()
    )


def _board_is_hidden(db: Database, board_local_id: int) -> bool:
    """Issue #683: whether the local board a post row belongs to is hidden."""
    row = db.connection.execute("SELECT link_hidden_at FROM boards WHERE id = ?", (board_local_id,)).fetchone()
    return row is not None and row["link_hidden_at"] is not None


def materialize_carried_board_closure(db: Database, closure: BoardClosure, *, commit: bool = True) -> None:
    """
    Record a *received* `board_closure` locally (design doc §9.5, issue
    #88) -- sets `boards.link_closed_at` so `netbbs.boards.posts.
    create_post`'s own gate takes effect for a carrying (non-origin)
    node too, not just the closing origin itself
    (`close_board_if_linked` sets this directly for the origin's own
    case). A silent no-op if this node has no local row for the
    closure's `board_id` at all, mirroring `record_board_origin_
    change`'s own defensive shape.
    """
    board_id = closure.payload["board_id"]
    db.connection.execute(
        "UPDATE boards SET link_closed_at = ? WHERE board_id = ? AND link_closed_at IS NULL",
        (closure.payload["created_at"], board_id),
    )
    if commit:
        db.connection.commit()


def _posting_allows(db: Database, board_row, payload: dict, *, is_reply: bool) -> bool:
    """Whether the board's posting setting (design doc §9.3, issue #993)
    lets this carried `board_post` in: under `origin_only` only an author
    whose home is the board's current origin, and under `origin_threads`
    anyone's reply but only such an author's new thread. `is_reply` is
    whether its parent is here: a post naming a parent this board does not
    have would be shown as a new thread, so it is not let in as a reply
    (review of PR #1024). Such a reply waits as a kept event, and a rebuild
    takes it in once its parent has arrived."""
    # Absent only while an upgrade test runs this on an older schema.
    mode = board_row["link_posting"] if "link_posting" in board_row.keys() else None
    if mode is None or mode == "anyone":
        return True
    if mode == "origin_threads" and is_reply:
        return True
    origin = board_row["link_origin_fingerprint"] or BoardGenesis.from_dict(
        json.loads(board_row["link_genesis_json"])
    ).payload["origin_fingerprint"]
    return payload["author"].get("home_node_fingerprint") == origin


def board_posting_mode(db: Database, board: Board) -> str:
    """The posting setting in force on `board`: `anyone` unless its origin
    set otherwise (design doc §9.3, issue #993)."""
    row = db.connection.execute("SELECT link_posting FROM boards WHERE id = ?", (board.id,)).fetchone()
    return (row["link_posting"] if row is not None else None) or "anyone"


def posting_here(db: Database, board: Board, *, own_fingerprint: str | None) -> str:
    """What this node's own callers may post on `board`: `all`, `replies`
    or `none`. The origin's callers may always post; elsewhere the board's
    posting setting decides. A board that is not Linked is `all`."""
    mode = board_posting_mode(db, board)
    if mode == "anyone" or not is_board_linked(db, board):
        return "all"
    if own_fingerprint is None:
        # Link is off here, which does not un-Link a board: the fingerprint
        # cached at every startup still tells whether this node is the
        # origin, whose callers always post (review of PR #1024).
        from netbbs.managed_dns.state import get_node_fingerprint

        own_fingerprint = get_node_fingerprint(db)
    if own_fingerprint is not None and board_origin_fingerprint(db, board) == own_fingerprint:
        return "all"
    return "replies" if mode == "origin_threads" else "none"


def posting_refusal(db: Database, board: Board, *, own_fingerprint: str | None, is_reply: bool) -> str | None:
    """Why this node's callers may not post this on `board`, or `None`.
    Checked before a post is written, so a refused post is never created
    here to sit unsent."""
    allowed = posting_here(db, board, own_fingerprint=own_fingerprint)
    if allowed == "all" or (allowed == "replies" and is_reply):
        return None
    if allowed == "replies":
        return "Only the board's origin node starts threads here; you can reply."
    return "Only the board's origin node posts on this board."


def set_board_posting(
    db: Database, board: Board, posting: str, *, node_identity: NodeIdentity,
) -> BoardPosting:
    """Set who may post on `board`, as its current origin (design doc §9.3,
    issue #993): sign a `board_posting`, keep it as this node's own latest
    (re-pushed and served like its lifecycle event), and apply it here.
    Raises `LinkBoardsError` if `board` is not Linked, this node is not its
    origin, or the mode is unknown."""
    if posting not in BOARD_POSTING_MODES:
        raise LinkBoardsError(f"unknown posting mode {posting!r}")
    if not is_board_linked(db, board):
        raise LinkBoardsError(f"board {board.name!r} is not Linked")
    if board_origin_fingerprint(db, board) != node_identity.fingerprint:
        raise LinkBoardsError(f"this node is not board {board.name!r}'s current origin")
    event = build_board_posting(
        signing_identity=node_identity.signing_key,
        origin_fingerprint=node_identity.fingerprint,
        board_id=board.board_id,
        posting=posting,
        created_at=utc_now_iso(),
    )
    db.connection.execute(
        "UPDATE boards SET link_posting = ?, link_posting_at = ?, link_posting_json = ? WHERE id = ?",
        (posting, event.payload["created_at"], json.dumps(event.to_dict()), board.id),
    )
    db.connection.commit()
    return event


def materialize_carried_board_posting(db: Database, posting: BoardPosting, *, commit: bool = True) -> None:
    """Apply a received `board_posting` (design doc §9.3, issue #993) if it
    is newer than the setting in force; `handle_events` already checked it
    is signed by the board's current origin. Posts already shown stay."""
    payload = posting.payload
    db.connection.execute(
        """UPDATE boards SET link_posting = ?, link_posting_at = ?
            WHERE board_id = ? AND (link_posting_at IS NULL OR link_posting_at < ?)""",
        (payload["posting"], payload["created_at"], payload["board_id"], payload["created_at"]),
    )
    if commit:
        db.connection.commit()


def rebuild_carried_post_materialization(db: Database, *, board_id: str | None = None) -> int:
    """
    Repair pass (design doc §9.3, issue #73's own "supported rebuild
    path" acceptance criterion): materializes every accepted
    `board_post`/`board_post_edit`/`board_post_moderator_edit`/`board_
    post_tombstone` (the latter two, issue #88) in `link_events` that
    has no corresponding `posts` row yet.

    Only needed for a gap that predates this feature (persistence and
    projection are atomic for every *new* event going forward, via
    `materialize_carried_post`/`_edit`/`_moderator_edit`/`_tombstone`
    themselves -- see their own docstrings) or a chain with more than
    one missing link at once. Loops until a full pass makes no further
    progress, so a multi-edit gap resolves in dependency order in one
    call rather than needing one invocation per missing link;
    terminates either because everything is caught up or because
    whatever remains is permanently unmaterializable (e.g. a board this
    node never carried), the same "derived state rebuildable from
    authoritative data" principle issue #74 applies to FTS indexes.
    Returns how many rows were newly materialized.

    `board_id` limits the pass to one board (issue #683: accepting an offer
    reprojects only that board's stored content). The unscoped pass would also
    recreate posts the expiry sweep deleted on every other carried board,
    whose events are kept on purpose.

    A post or edit a moderator rejected here is never re-materialized
    (issue #692: `post_rejections`), and one that is gets the status sync
    would have given it -- this node's moderation and the author's trust.
    """
    scope = "" if board_id is None else " AND board_id = ?"
    scope_args = () if board_id is None else (board_id,)
    rebuilt = 0
    while True:
        progressed = 0
        gaps = db.connection.execute(
            """
            SELECT content_id, sender_fingerprint, object_type, envelope_json
            FROM link_events
            WHERE object_type IN (?, ?, ?, ?) AND content_id NOT IN (SELECT post_id FROM posts)
              AND content_id NOT IN (SELECT post_id FROM post_rejections)"""
            + scope + """
            ORDER BY received_at ASC
            """,
            (
                BOARD_POST_OBJECT_TYPE, BOARD_POST_EDIT_OBJECT_TYPE,
                BOARD_POST_MODERATOR_EDIT_OBJECT_TYPE, BOARD_POST_TOMBSTONE_OBJECT_TYPE,
                *scope_args,
            ),
        ).fetchall()
        for row in gaps:
            envelope = json.loads(row["envelope_json"])
            if row["object_type"] == BOARD_POST_OBJECT_TYPE:
                result = materialize_carried_post(
                    db, BoardPost.from_dict(envelope), sender_fingerprint=row["sender_fingerprint"],
                    initial_status=_rebuild_status(db, envelope, row["sender_fingerprint"]),
                )
            elif row["object_type"] == BOARD_POST_EDIT_OBJECT_TYPE:
                result = materialize_carried_post_edit(
                    db, BoardPostEdit.from_dict(envelope), sender_fingerprint=row["sender_fingerprint"],
                    initial_status=_rebuild_status(db, envelope, row["sender_fingerprint"]),
                )
            elif row["object_type"] == BOARD_POST_MODERATOR_EDIT_OBJECT_TYPE:
                result = materialize_carried_board_post_moderator_edit(
                    db, BoardPostModeratorEdit.from_dict(envelope), sender_fingerprint=row["sender_fingerprint"]
                )
            else:
                result = materialize_carried_board_post_tombstone(
                    db, BoardPostTombstone.from_dict(envelope), sender_fingerprint=row["sender_fingerprint"]
                )
            if result is not None:
                progressed += 1
        rebuilt += progressed
        if progressed == 0:
            return rebuilt


def board_origin_fingerprint(db: Database, board: Board) -> str:
    """
    The fingerprint currently authoritative for `board` (design doc §13,
    issue #53) -- checks the mutable `link_origin_fingerprint`
    override column first (only ever written once a `board_origin_
    transfer_accepted` is verified/accepted, whether this node was a
    party to that transfer or merely witnessed it -- see `netbbs.link.
    transport.LinkServer._handle_events`), falling back to the
    immutable genesis's own `origin_fingerprint` claim when no transfer
    has ever completed for this board. Never read either column alone.

    Raises `LinkBoardsError` if `board` isn't Linked at all -- there is
    no origin to resolve for a purely local board.
    """
    row = db.connection.execute(
        "SELECT link_origin_fingerprint, link_genesis_json FROM boards WHERE id = ?", (board.id,)
    ).fetchone()
    if row is None or row["link_genesis_json"] is None:
        raise LinkBoardsError(f"board {board.name!r} is not Linked")
    if row["link_origin_fingerprint"] is not None:
        return row["link_origin_fingerprint"]
    genesis = BoardGenesis.from_dict(json.loads(row["link_genesis_json"]))
    return genesis.payload["origin_fingerprint"]


def is_board_closed(db: Database, board: Board) -> bool:
    """Whether `board` has a verified `board_closure` on file (design
    doc §9.5, issue #88) -- `False` for a board that isn't Linked at
    all, same as `is_board_linked`'s own "not Linked" framing, since
    there's nothing to be closed for a purely local board."""
    row = db.connection.execute("SELECT link_closed_at FROM boards WHERE id = ?", (board.id,)).fetchone()
    return row is not None and row["link_closed_at"] is not None


def _current_lifecycle_head(db: Database, board: Board) -> str:
    """The content_id a *new* lifecycle event (an offer or an
    acceptance) for `board` must reference as its own `previous_event_
    id` -- the latest self-originated lifecycle event on file
    (`link_lifecycle_json`) if one exists, else the board's own genesis.
    Deliberately local-row-only: verifying a *received* lifecycle event
    against the network's actual current head is `netbbs.link.protocol.
    LinkNode`'s own job (it tracks `board_lifecycle_head` from every
    accepted event, not just this node's own), not this function's."""
    row = db.connection.execute(
        "SELECT link_genesis_json, link_lifecycle_json FROM boards WHERE id = ?", (board.id,)
    ).fetchone()
    if row["link_lifecycle_json"] is not None:
        return event_content_id(json.loads(row["link_lifecycle_json"])["envelope"])
    return BoardGenesis.from_dict(json.loads(row["link_genesis_json"])).content_id


def offer_board_origin_transfer(
    db: Database, board: Board, *, node_identity: NodeIdentity, new_origin_fingerprint: str,
) -> BoardOriginTransferOffer:
    """
    Build, sign, and persist a `board_origin_transfer_offer` proposing
    `new_origin_fingerprint` as `board`'s next origin (design doc §13,
    issue #53) -- the current origin's half of the mutual-
    consent handoff; see `BoardOriginTransferOffer`'s own docstring for
    why this alone changes nothing until a matching acceptance is seen.

    Raises `LinkBoardsError` if this node isn't currently `board`'s own
    origin (only the current origin may propose handing it off), or if
    an offer for this board is already outstanding -- at most one may
    be in flight at a time, a known, accepted limitation of this slice
    (see `BoardOriginTransferOffer`'s own docstring), not a gap found
    late.
    """
    current_origin = board_origin_fingerprint(db, board)
    if current_origin != node_identity.fingerprint:
        raise LinkBoardsError(f"this node is not board {board.name!r}'s current origin")

    row = db.connection.execute(
        "SELECT link_lifecycle_json FROM boards WHERE id = ?", (board.id,)
    ).fetchone()
    if row["link_lifecycle_json"] is not None:
        pending = json.loads(row["link_lifecycle_json"])
        if pending["envelope"]["object_type"] == BOARD_ORIGIN_TRANSFER_OFFER_OBJECT_TYPE:
            raise LinkBoardsError(f"board {board.name!r} already has an outstanding, unaccepted transfer offer")

    offer = build_board_origin_transfer_offer(
        signing_identity=node_identity.signing_key,
        board_id=board.board_id,
        previous_event_id=_current_lifecycle_head(db, board),
        old_origin_fingerprint=current_origin,
        new_origin_fingerprint=new_origin_fingerprint,
        created_at=utc_now_iso(),
    )

    db.connection.execute(
        "UPDATE boards SET link_lifecycle_json = ? WHERE id = ?",
        (json.dumps(offer.to_dict()), board.id),
    )
    db.connection.commit()

    return offer


def accept_board_origin_transfer(
    db: Database, board: Board, *, node_identity: NodeIdentity, offer: BoardOriginTransferOffer,
) -> BoardOriginTransferAccepted:
    """
    Build, sign, and persist a `board_origin_transfer_accepted` for
    `offer` (design doc §13, issue #53) -- the new origin's
    consent-completing half; see `BoardOriginTransferAccepted`'s own
    docstring for why nothing else about the board's authority changes
    until this specific event is seen. Immediately records this node's
    own new origin status locally too (`record_board_origin_change`),
    since a node accepting its own offer already knows the outcome
    without waiting to see its own event echoed back.

    Raises `LinkBoardsError` if `offer` doesn't actually name this node
    as the proposed new origin -- accepting somebody else's offer makes
    no sense and would build an event no other node would ever verify
    anyway (`netbbs.link.protocol.LinkNode.handle_events` independently
    enforces the same check on the receiving end).
    """
    if offer.payload.get("new_origin_fingerprint") != node_identity.fingerprint:
        raise LinkBoardsError("this offer does not name this node as the proposed new origin")

    accepted = build_board_origin_transfer_accepted(
        signing_identity=node_identity.signing_key,
        board_id=board.board_id,
        previous_event_id=offer.content_id,
        new_origin_fingerprint=node_identity.fingerprint,
        created_at=utc_now_iso(),
    )

    db.connection.execute(
        "UPDATE boards SET link_lifecycle_json = ? WHERE id = ?",
        (json.dumps(accepted.to_dict()), board.id),
    )
    db.connection.commit()
    record_board_origin_change(db, board.board_id, node_identity.fingerprint)

    return accepted


def record_board_origin_change(
    db: Database, board_id: str, new_origin_fingerprint: str, *, commit: bool = True
) -> None:
    """
    Update the locally-materialized board's own `link_origin_fingerprint`
    override to `new_origin_fingerprint` (design doc §13, issue
    #53) -- called for *every* verified `board_origin_transfer_accepted`
    this node ever sees, whether this node was the accepting party
    (`accept_board_origin_transfer` calls this itself) or merely a
    carrying bystander witnessing a transfer between two other nodes
    (`netbbs.link.transport.LinkServer._handle_events` calls this for
    every such accepted event generically). Without the bystander case,
    a carrying node's own local view of "who currently owns this board"
    would silently go stale the moment it wasn't a direct party to a
    transfer -- `netbbs.link.protocol.LinkNode.board_origin` already
    tracks this correctly in memory for verification purposes; this is
    that same fact, persisted so the local admin UI reflects it too.

    A silent no-op if this node has no local row for `board_id` at all
    (defensive only -- carry-materialization means this shouldn't
    normally happen for a board whose transfer this node could even
    verify, since verifying requires knowing about the board's genesis
    in the first place).
    """
    db.connection.execute(
        "UPDATE boards SET link_origin_fingerprint = ? WHERE board_id = ?",
        (new_origin_fingerprint, board_id),
    )
    # Issue #993: a former origin stops pushing and serving its own posting
    # setting -- signed by a node that is no longer the origin, it is
    # nothing a peer can apply. The setting stays in force here until the
    # new origin sets one (design doc §9.3).
    row = db.connection.execute(
        "SELECT id, link_posting_json FROM boards WHERE board_id = ?", (board_id,)
    ).fetchone()
    if row is not None and row["link_posting_json"] is not None:
        own = BoardPosting.from_dict(json.loads(row["link_posting_json"]))
        if own.payload["origin_fingerprint"] != new_origin_fingerprint:
            db.connection.execute("UPDATE boards SET link_posting_json = NULL WHERE id = ?", (row["id"],))
    if commit:
        db.connection.commit()


def close_board_if_linked(
    db: Database, board: Board, *, node_identity: NodeIdentity, reason: str | None = None,
) -> BoardClosure | None:
    """
    Build, sign, and persist a `board_closure` for `board` (design doc
    §9.5, issue #88) -- a terminal board-lifecycle event, the same
    authority model `offer_board_origin_transfer` already uses (only the
    board's *current* origin may act; no separate `BoardPermission`
    check, since only a SysOp reaches this call site in the first
    place). Extends `_current_lifecycle_head` exactly like a transfer
    offer would.

    Returns `None` (not an error) if `board` isn't Linked at all -- there
    is nothing to close on the network side for a purely local board.
    Raises `LinkBoardsError` if this node isn't currently the origin, or
    if `board` is already closed.
    """
    if not is_board_linked(db, board):
        return None
    current_origin = board_origin_fingerprint(db, board)
    if current_origin != node_identity.fingerprint:
        raise LinkBoardsError(f"this node is not board {board.name!r}'s current origin")

    row = db.connection.execute(
        "SELECT link_closed_at FROM boards WHERE id = ?", (board.id,)
    ).fetchone()
    if row["link_closed_at"] is not None:
        raise LinkBoardsError(f"board {board.name!r} is already closed")

    closure = build_board_closure(
        signing_identity=node_identity.signing_key,
        board_id=board.board_id,
        previous_event_id=_current_lifecycle_head(db, board),
        reason=reason,
        created_at=utc_now_iso(),
    )

    db.connection.execute(
        "UPDATE boards SET link_lifecycle_json = ?, link_closed_at = ? WHERE id = ?",
        (json.dumps(closure.to_dict()), closure.payload["created_at"], board.id),
    )
    db.connection.commit()

    return closure


def is_board_origin_orphaned(peer: PeerRecord) -> bool:
    """
    Whether `peer` (a board's current origin) has no currently-
    authorized signing key left -- their most recent `key_transition`
    for the `signing` purpose is an unreplaced `revoke` (design doc §13,
    issue #53). Purely a computed property of data this node
    already has from directly hello-ing `peer` at some point (verifying
    their `board_genesis`/lifecycle events requires exactly that) --
    no new event type, no network-wide signal (the design doc's own framing:
    "no cryptographic proof an origin is gone versus merely offline," so
    no single node's observation gets an automatic network-wide
    effect). A board whose origin is orphaned keeps existing exactly as
    last known -- it simply accepts no further origin-authorized events
    (a fresh transfer offer, most concretely) from that origin, since
    nothing could validly sign one anymore.
    """
    return resolve_current_operational_key(
        peer.transitions, root_verify_key=peer.root_verify_key, subject_fingerprint=peer.fingerprint, purpose="signing",
    ) is None


def queue_board_post_if_linked(
    db: Database,
    post: Post,
    board: Board,
    *,
    node_identity: NodeIdentity,
) -> BoardPost | None:
    """
    If `board` is Linked and `post` is currently `'approved'`, build
    and sign a `board_post` event for it and store it on the post's
    own row for `netbbs.link.sync` to push -- a no-op returning `None`
    otherwise (design doc: a board_post is only ever built
    once a post reaches `'approved'`, never while still `'pending'` --
    a moderated board's queue must never leak onto the Link before its
    own moderation acts on it).

    Idempotent: a post that already has a queued event returns it
    as-is rather than building (and re-signing, with a fresh `nonce`
    and `created_at`) a second, different one for the same logical
    post -- called from both of the two places a post can reach
    `'approved'` (`netbbs.boards.posts.create_post` on an unmoderated
    board, `approve_post` on a moderated one), so a caller never needs
    to know which path got it there.

    Only the `node_vouched_user` author tier is built (design doc)
    -- `local_user_id` is always `post.author_label` (the plain
    username), never `post.author_fingerprint`, regardless of whether
    the author happens to hold a personal keypair: that fingerprint is
    a local display/attestation detail (§18), not a signal that `user_
    key`-tier signing is available, which is not yet built
    (see `build_board_post`'s own docstring for why).

    `parent_post_id` is set only if `post`'s local parent (if any) is
    *itself* already Linked (has its own queued `board_post`) -- a
    reply to a post that predates this board going Linked has no
    Link-native parent to point at (design doc: pre-Link
    history lives in an incompatible ID space, never backfilled), so
    it's queued as a Link-native top-level post instead of silently
    dropping the reply relationship or referencing an ID nothing else
    can resolve.
    """
    if post.status != "approved":
        return None
    if not is_board_linked(db, board):
        return None
    if is_carried_post(db, post):
        # Received from another node, so it already exists on the network
        # under its author's own signed event. Signing it again here would
        # publish a second copy attributed to this node (issue #677) -- the
        # path a moderator's approval of a held carried post used to take.
        return None

    existing = db.connection.execute(
        "SELECT link_event_json FROM posts WHERE post_id = ?", (post.post_id,)
    ).fetchone()
    if existing is not None and existing["link_event_json"] is not None:
        return BoardPost.from_dict(json.loads(existing["link_event_json"]))

    link_parent_post_id: str | None = None
    if post.parent_post_id is not None:
        parent_row = db.connection.execute(
            "SELECT link_event_json FROM posts WHERE post_id = ?", (post.parent_post_id,)
        ).fetchone()
        if parent_row is not None and parent_row["link_event_json"] is not None:
            parent_post = BoardPost.from_dict(json.loads(parent_row["link_event_json"]))
            link_parent_post_id = parent_post.content_id
        elif parent_row is not None and db.connection.execute(
            "SELECT 1 FROM link_events WHERE content_id = ? AND object_type = 'board_post'",
            (post.parent_post_id,),
        ).fetchone() is not None:
            # A carried parent (issue #675): its local `post_id` is its
            # signed event's content id, kept in `link_events` rather than
            # in `link_event_json` (`_chain_row_event`). Without this a
            # reply to a post from another node went out as a new thread.
            link_parent_post_id = post.parent_post_id

    poll = get_poll(db, post.root_post_id) if post.parent_post_id is None else None
    board_post = build_board_post(
        signing_identity=node_identity.signing_key,
        home_node_fingerprint=node_identity.fingerprint,
        local_user_id=post.author_label,
        board_id=board.board_id,
        subject=post.subject,
        # Files the post points at go as text (issue #842): no reference
        # crosses Link.
        body=carried_post_body(db, post),
        created_at=post.created_at,
        parent_post_id=link_parent_post_id,
        layout=post.layout if post.layout != "prose" else None,
        crosspost=_own_crosspost_group(db, post),
        # Issue #1299: a poll travels with its post.
        poll=poll_field(poll) if poll is not None else None,
    )

    db.connection.execute(
        "UPDATE posts SET link_event_json = ? WHERE post_id = ?",
        (json.dumps(board_post.to_dict()), post.post_id),
    )
    if poll is not None:
        mark_linked_without_commit(db, post.post_id, board_post.content_id)
    db.connection.commit()

    return board_post


def _own_crosspost_group(db: Database, post: Post) -> str | None:
    """The group id a copy of a cross-post written here carries over Link
    (issue #1298), or `None`. Only a group this node made: a carried
    copy's is `<id>@<home node fingerprint>`, and a carried copy is never
    queued again anyway."""
    group = crosspost_group_of(db, post)
    if group is None or "@" in group or post.parent_post_id is not None:
        return None
    return group


#: The longest `"crosspost"` group id a carried `board_post` may name, and
#: the characters it may use (issue #1298). This node's own are 16 hex digits.
_MAX_CROSSPOST_ID_LENGTH = 64
_CROSSPOST_ID_CHARACTERS = frozenset("0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ-_")


def carried_crosspost_group(payload: dict) -> str | None:
    """The local group a carried `board_post` belongs to (issue #1298): its
    `"crosspost"` id scoped by its author's home node, `<id>@<fingerprint>`,
    so two nodes' groups never meet. `None` for an ordinary post, a reply
    (a reply is never cross-posted), and an id this node will not store."""
    group = payload.get("crosspost")
    if (
        not isinstance(group, str) or not group or len(group) > _MAX_CROSSPOST_ID_LENGTH
        or not set(group) <= _CROSSPOST_ID_CHARACTERS or payload.get("parent_post_id") is not None
    ):
        return None
    home = payload.get("author", {}).get("home_node_fingerprint")
    if not isinstance(home, str) or not home:
        return None
    return f"{group}@{home}"


def carried_post_body(db: Database, revision: Post) -> str:
    """`revision`'s body as it goes over Link (issue #842): one
    `netbbs.file_refs.link_text_line` per file it points at, at its end,
    after a blank line -- a node that receives it gets no reference, only
    the file's name, size, area and this node's name in words. Unchanged
    for a revision without files."""
    return body_with_link_text(db, revision.body, post_refs(db, revision.post_id))


def is_carried_post(db: Database, post: Post) -> bool:
    """Whether `post` (any revision) was materialized from another node's
    signed event rather than written here. A carried row's local `post_id`
    is its event's `content_id` (`materialize_carried_post`), so the
    retained event is found under the same key; a locally written row's
    `post_id` is a local content hash no event shares."""
    return db.connection.execute(
        "SELECT 1 FROM link_events WHERE content_id = ?", (post.post_id,)
    ).fetchone() is not None


def queue_approved_board_post_if_linked(
    db: Database, post: Post, board: Board, *, node_identity: NodeIdentity
) -> None:
    """Queue the Link event for a revision a moderator just approved out of
    the pending queue (issue #677).

    Approval publishes whatever the pending row is, and a pending row is
    not always a new post: on a moderated board every edit waits too
    (`edit_post`). A root is a `board_post`. An edit is a `board_post_edit`
    when its author made it and a `board_post_moderator_edit` when a
    moderator did -- and only the moderation log records who made it,
    since `edit_post` carries the author forward onto every revision.
    Treating every approval as a new post signed a duplicate top-level
    post for an approved edit and never sent the edit itself.

    A carried revision is never queued: it is already on the network."""
    if is_carried_post(db, post):
        return
    if post.edit_of_post_id is None:
        queue_board_post_if_linked(db, post, board, node_identity=node_identity)
        return
    if _superseded_by_a_newer_approved_revision(db, post):
        # Approved after a newer edit of the same post already was: readers
        # here see the newer text, so sending this one would leave the
        # network's head on older text than this node shows.
        return
    editor = _revision_editor(db, post)
    if editor is None:
        return
    queue_board_post_edit_if_linked(db, post, board, node_identity=node_identity, edited_by=editor)
    queue_board_post_moderator_edit_if_linked(db, post, board, node_identity=node_identity, edited_by=editor)


def _superseded_by_a_newer_approved_revision(db: Database, revision: Post) -> bool:
    """Whether an approved revision of `revision`'s post sorts after it, in
    `_resolve_current_version`'s own order: local receipt order (`id`),
    never the authored `created_at` (Codex review on #789)."""
    row = db.connection.execute("SELECT id FROM posts WHERE post_id = ?", (revision.post_id,)).fetchone()
    if row is None:
        return False
    return db.connection.execute(
        """
        SELECT 1 FROM posts
        WHERE root_post_id = ? AND board_id = ? AND status = 'approved' AND post_id != ? AND id > ?
        LIMIT 1
        """,
        (revision.root_post_id, revision.board_id, revision.post_id, row["id"]),
    ).fetchone() is not None


def _revision_editor(db: Database, revision: Post) -> User | None:
    """Who made edit revision `revision`, from the "edit" entry
    `edit_post` logs with the new revision's `post_id` as its detail.
    `None` if the entry or the account is gone, in which case the edit
    stays local rather than being signed under a guessed identity."""
    row = db.connection.execute(
        """
        SELECT actor_user_id FROM moderation_log
        WHERE action = 'edit' AND object_type = 'board' AND detail = ?
        ORDER BY id DESC LIMIT 1
        """,
        (revision.post_id,),
    ).fetchone()
    if row is None or row["actor_user_id"] is None:
        return None
    return get_user_by_id(db, row["actor_user_id"])


def queue_board_post_edit_if_linked(
    db: Database,
    edited_post: Post,
    board: Board,
    *,
    node_identity: NodeIdentity,
    edited_by: User,
) -> BoardPostEdit | None:
    """
    If `board` is Linked, `edited_post` is currently `'approved'`, and
    `edited_by` is the post's *original author*, build and sign a
    `board_post_edit` for it and store it on the edited revision's own
    row. If `edited_by` is instead a moderator editing someone else's
    post, this returns `None` -- see `queue_board_post_moderator_edit_
    if_linked` (design doc §9.5, issue #88) for that case, a distinct
    origin-authorized event type, not a variant of this one.

    `netbbs.boards.posts.edit_post` copies `author_user_id` forward
    unchanged across every revision regardless of who actually
    performed a given edit -- `edited_by` is the only place "who edited
    this, this time" is actually known, which is why it's a required
    parameter here rather than inferred from `edited_post` itself.

    Requires an **unbroken** local chain back to a Linked root: both
    the root post (`edited_post.root_post_id`) and the immediate local
    predecessor (`edited_post.edit_of_post_id`) must already have their
    own queued Link event, or this returns `None` rather than guessing
    at a `previous_event_id` to reference. A gap appears only if the
    board was Linked partway through a post's edit history (some
    revisions predate Linking) -- an edge case accepted
    rather than solved, the same "no backfill" shape already
    applies to pre-Link posts generally.

    `author` is copied **verbatim** from the root `board_post`'s own
    payload (never reconstructed) -- guarantees the "self-authored
    only" check `netbbs.link.protocol.handle_events` performs on the
    receiving end actually matches by construction.
    """
    if edited_post.status != "approved":
        return None
    if not is_board_linked(db, board):
        return None
    if edited_by.id != edited_post.author_user_id:
        return None

    existing = db.connection.execute(
        "SELECT link_event_json FROM posts WHERE post_id = ?", (edited_post.post_id,)
    ).fetchone()
    if existing is not None and existing["link_event_json"] is not None:
        return BoardPostEdit.from_dict(json.loads(existing["link_event_json"]))

    chain = _resolve_edit_chain_predecessors(db, edited_post)
    if chain is None:
        return None
    root_post, previous_event_id = chain

    edit = build_board_post_edit(
        signing_identity=node_identity.signing_key,
        author=root_post.payload["author"],
        board_id=board.board_id,
        root_post_id=root_post.content_id,
        previous_event_id=previous_event_id,
        subject=edited_post.subject,
        body=carried_post_body(db, edited_post),
        created_at=edited_post.created_at,
        withdrawn=edited_post.withdrawn,
        poll=_poll_closing(db, edited_post),
    )

    db.connection.execute(
        "UPDATE posts SET link_event_json = ? WHERE post_id = ?",
        (json.dumps(edit.to_dict()), edited_post.post_id),
    )
    db.connection.commit()

    return edit


def _resolve_edit_chain_predecessors(db: Database, edited_post: Post) -> tuple[BoardPost, str] | None:
    """
    `edited_post`'s own root `BoardPost` and the `content_id` the chain's
    current head was queued under -- the shared "requires an unbroken
    local chain back to a Linked root" lookup `queue_board_post_edit_if_
    linked`/`_moderator_edit_if_linked`/`_tombstone_if_linked` all need
    identically. Returns `None` if either isn't queued locally yet (see
    `queue_board_post_edit_if_linked`'s own docstring for why that's a
    real, accepted gap, not an error).

    The head is the newest *other* approved revision, the same ordering
    `edit_post` uses to pick `edit_of_post_id`, so for an edit queued as
    it is saved the two are the same row. They differ when an edit waited
    for approval (issue #677): two pending edits both name the head they
    were written against, and once the first is approved and sent the
    network's head has moved. Signing the second against its stored
    `edit_of_post_id` would give peers a `previous_event_id` they refuse.
    """
    root_row = db.connection.execute(
        "SELECT post_id, link_event_json FROM posts WHERE post_id = ?", (edited_post.root_post_id,)
    ).fetchone()
    if root_row is None:
        return None
    root_envelope = _chain_row_event(db, root_row)
    if root_envelope is None:
        return None
    root_post = BoardPost.from_dict(root_envelope)

    predecessor_row = db.connection.execute(
        """
        SELECT post_id, link_event_json FROM posts
        WHERE root_post_id = ? AND board_id = ? AND status = 'approved' AND post_id != ?
        ORDER BY id DESC
        LIMIT 1
        """,
        (edited_post.root_post_id, edited_post.board_id, edited_post.post_id),
    ).fetchone()
    if predecessor_row is None:
        return None
    predecessor_envelope = _chain_row_event(db, predecessor_row)
    if predecessor_envelope is None:
        return None
    previous_event_id = event_content_id(predecessor_envelope["envelope"])

    return root_post, previous_event_id


def _chain_row_event(db: Database, row: sqlite3.Row) -> dict | None:
    """The signed event behind one revision row of a post's chain: the event
    this node queued for it (`link_event_json`), or, for a row materialized
    from another node, the retained envelope its `post_id` names in
    `link_events`. `None` for a revision that is on no chain the network
    knows (written before the board was Linked, or kept local).

    Carried rows keep their event only in `link_events`. Reading only
    `link_event_json` made every post by a remote author look off-chain, so
    the origin's moderator edits and tombstones of those posts -- the case
    §9.5 exists for -- were never signed (issue #677)."""
    if row["link_event_json"] is not None:
        return json.loads(row["link_event_json"])
    retained = db.connection.execute(
        "SELECT envelope_json FROM link_events WHERE content_id = ?", (row["post_id"],)
    ).fetchone()
    return None if retained is None else json.loads(retained["envelope_json"])


def queue_board_post_moderator_edit_if_linked(
    db: Database,
    edited_post: Post,
    board: Board,
    *,
    node_identity: NodeIdentity,
    edited_by: User,
) -> BoardPostModeratorEdit | None:
    """
    Origin-authorized counterpart to `queue_board_post_edit_if_linked`
    (design doc §9.5, issue #88): if `board` is Linked, `edited_post` is
    currently `'approved'`, `edited_by` is *not* the post's original
    author (a moderator edit -- `netbbs.boards.posts.edit_post` itself
    already required `edited_by` to hold `BoardPermission.EDIT` to reach
    this point at all), and *this node is `board`'s own current origin*,
    build and sign a `board_post_moderator_edit`.

    That last condition is the whole point: only the origin's assertion
    is recognized network-wide (design doc §9.5 -- this is deliberately
    not a new cross-network moderator-grant primitive). A carrying
    (non-origin) node's own local moderator editing a post it doesn't
    own returns `None` here -- the edit stays purely local, exactly as
    `edit_post` already allowed before this issue, just never
    propagated, since this node has no origin authority to assert an
    edit the rest of the network would recognize.
    """
    if edited_post.status != "approved":
        return None
    if not is_board_linked(db, board):
        return None
    if edited_by.id == edited_post.author_user_id:
        return None
    moderator = _delegated_moderator(db, board, node_identity=node_identity, user=edited_by, permission="EDIT")
    if board_origin_fingerprint(db, board) != node_identity.fingerprint and moderator is None:
        return None

    existing = db.connection.execute(
        "SELECT link_event_json FROM posts WHERE post_id = ?", (edited_post.post_id,)
    ).fetchone()
    if existing is not None and existing["link_event_json"] is not None:
        return BoardPostModeratorEdit.from_dict(json.loads(existing["link_event_json"]))

    chain = _resolve_edit_chain_predecessors(db, edited_post)
    if chain is None:
        return None
    root_post, previous_event_id = chain

    edit = build_board_post_moderator_edit(
        signing_identity=node_identity.signing_key,
        board_id=board.board_id,
        root_post_id=root_post.content_id,
        previous_event_id=previous_event_id,
        subject=edited_post.subject,
        body=carried_post_body(db, edited_post),
        created_at=edited_post.created_at,
        poll=_poll_closing(db, edited_post),
        moderator=moderator,
    )

    db.connection.execute(
        "UPDATE posts SET link_event_json = ? WHERE post_id = ?",
        (json.dumps(edit.to_dict()), edited_post.post_id),
    )
    db.connection.commit()

    return edit


def _poll_closing(db: Database, revision: Post) -> dict | None:
    """The `"poll"` field an edit of `revision`'s post carries: the poll's
    closing date, for a poll that travels (issue #1299)."""
    poll = get_poll(db, revision.root_post_id)
    if poll is None or poll.link_root_id is None:
        return None
    return closing_field(poll)


def _delegated_moderator(db: Database, board: Board, *, node_identity: NodeIdentity, user: User | None, permission: str):
    """The signed `moderator` reference for `user`'s action on `board`, when
    this node is not the board's origin and the origin's roster delegates
    `permission` ("EDIT", "DELETE") to them (issue #1357, Decision 2) -- this
    node then signs it for everyone. `None` otherwise: a carrier's own
    moderation stays on this node."""
    if user is None or board_origin_fingerprint(db, board) == node_identity.fingerprint:
        return None
    from netbbs.link.moderators import holds_link_permission
    from netbbs.moderation.roles import BoardPermission

    if not holds_link_permission(
        db, user, object_type="board", object_id=board.id, permission=BoardPermission[permission],
    ):
        return None
    return {"kind": "node_vouched_user", "home_node_fingerprint": node_identity.fingerprint,
            "local_user_id": user.username}


def queue_board_post_tombstone_if_linked(
    db: Database, tombstoned_post: Post, board: Board, *, node_identity: NodeIdentity,
    tombstoned_by: User | None = None,
) -> BoardPostTombstone | None:
    """
    If `board` is Linked, `tombstoned_post` was just produced by
    `netbbs.boards.posts.tombstone_post` (its own `tombstoned_at` is
    set), and this node is `board`'s current origin, build and sign a
    `board_post_tombstone` -- same origin-only authorization reasoning
    as `queue_board_post_moderator_edit_if_linked` (design doc §9.5,
    issue #88); `tombstone_post` itself already required
    `BoardPermission.DELETE` to reach this point.
    """
    if tombstoned_post.tombstoned_at is None:
        return None
    if not is_board_linked(db, board):
        return None
    moderator = _delegated_moderator(db, board, node_identity=node_identity, user=tombstoned_by, permission="DELETE")
    if board_origin_fingerprint(db, board) != node_identity.fingerprint and moderator is None:
        return None

    existing = db.connection.execute(
        "SELECT link_event_json FROM posts WHERE post_id = ?", (tombstoned_post.post_id,)
    ).fetchone()
    if existing is not None and existing["link_event_json"] is not None:
        return BoardPostTombstone.from_dict(json.loads(existing["link_event_json"]))

    chain = _resolve_edit_chain_predecessors(db, tombstoned_post)
    if chain is None:
        return None
    root_post, previous_event_id = chain

    tombstone = build_board_post_tombstone(
        signing_identity=node_identity.signing_key,
        board_id=board.board_id,
        root_post_id=root_post.content_id,
        previous_event_id=previous_event_id,
        subject=tombstoned_post.subject,
        body=tombstoned_post.body,
        reason=None,
        created_at=tombstoned_post.created_at,
        moderator=moderator,
    )

    db.connection.execute(
        "UPDATE posts SET link_event_json = ? WHERE post_id = ?",
        (json.dumps(tombstone.to_dict()), tombstoned_post.post_id),
    )
    db.connection.commit()

    return tombstone


_OwnBoardEvent = (
    BoardGenesis
    | BoardPost
    | BoardPostEdit
    | BoardPostModeratorEdit
    | BoardPostTombstone
    | BoardOriginTransferOffer
    | BoardOriginTransferAccepted
    | BoardClosure
)


def load_own_board_events(db: Database, own_fingerprint: str) -> list[_OwnBoardEvent]:
    """
    This node's own originated `board_genesis`/`board_post`/`board_
    post_edit`/`board_post_moderator_edit`/`board_post_tombstone`
    (issue #88)/`board_origin_transfer_offer`/`board_origin_transfer_
    accepted`/`board_closure` (issue #88) events, read directly off the
    `boards`/`posts` tables' own columns -- what `netbbs.link.sync`'s
    push loop sends to every seed every pass, mirroring how `node.
    identity.transitions` is already re-pushed in full regardless of
    per-peer delivery history (the same "harmless no-op" model) rather
    than tracked per-peer here either.

    `own_fingerprint` (design doc, issue #53) is
    needed to tell a board this node actually *originated* apart
    from one it merely *carries*: both populate `boards.link_genesis_
    json`, but only the former is this node's own to re-push -- a
    carried board's genesis was signed by (and belongs to) its own
    origin, not this node, and the "no relay from a stranger"
    scope note means this node re-pushing it as if it were its own
    would misrepresent who actually originated it. `link_lifecycle_
    json` (an offer, an acceptance, or a closure) has no such
    ambiguity -- it's only ever populated by this node's own
    `offer_board_origin_transfer`/`accept_board_origin_transfer`/
    `close_board_if_linked` calls in the first place, always
    self-originated by construction.

    `posts.link_event_json` holds a `board_post` on a root row or a
    `board_post_edit`/`board_post_moderator_edit`/`board_post_tombstone`
    on a later revision row -- decided by peeking at the stored
    envelope's own `object_type`, not by which row it came from, since
    that's already unambiguous and avoids a second local-schema-dependent
    branch. A `board_post_moderator_edit`/`board_post_tombstone` this
    node holds is always self-originated too: `queue_board_post_
    moderator_edit_if_linked`/`_tombstone_if_linked` only ever build one
    when this node is the board's own current origin.
    """
    events: list[_OwnBoardEvent] = []
    for row in db.connection.execute(
        "SELECT link_genesis_json, link_lifecycle_json, link_posting_json, link_origin_fingerprint FROM boards "
        "WHERE link_genesis_json IS NOT NULL AND link_hidden_at IS NULL"
    ):
        genesis = BoardGenesis.from_dict(json.loads(row["link_genesis_json"]))
        if genesis.payload["origin_fingerprint"] == own_fingerprint:
            events.append(genesis)
        if row["link_posting_json"] is not None:
            # Issue #993: only ever this node's own, set as origin, and only
            # pushed while it still is: `record_board_origin_change` drops it
            # when the origin moves, this is the belt to that.
            own_posting = BoardPosting.from_dict(json.loads(row["link_posting_json"]))
            current_origin = row["link_origin_fingerprint"] or genesis.payload["origin_fingerprint"]
            if own_posting.payload["origin_fingerprint"] == current_origin:
                events.append(own_posting)
        if row["link_lifecycle_json"] is not None:
            raw = json.loads(row["link_lifecycle_json"])
            lifecycle_object_type = raw["envelope"]["object_type"]
            if lifecycle_object_type == BOARD_ORIGIN_TRANSFER_OFFER_OBJECT_TYPE:
                events.append(BoardOriginTransferOffer.from_dict(raw))
            elif lifecycle_object_type == BOARD_CLOSURE_OBJECT_TYPE:
                events.append(BoardClosure.from_dict(raw))
            else:
                events.append(BoardOriginTransferAccepted.from_dict(raw))
    # Issue #683: nothing is pushed for a board this node has hidden.
    for row in db.connection.execute(
        """SELECT p.link_event_json FROM posts AS p JOIN boards AS b ON b.id = p.board_id
            WHERE p.link_event_json IS NOT NULL AND b.link_hidden_at IS NULL"""
    ):
        raw = json.loads(row["link_event_json"])
        post_object_type = raw["envelope"]["object_type"]
        if post_object_type == BOARD_POST_EDIT_OBJECT_TYPE:
            events.append(BoardPostEdit.from_dict(raw))
        elif post_object_type == BOARD_POST_MODERATOR_EDIT_OBJECT_TYPE:
            events.append(BoardPostModeratorEdit.from_dict(raw))
        elif post_object_type == BOARD_POST_TOMBSTONE_OBJECT_TYPE:
            events.append(BoardPostTombstone.from_dict(raw))
        else:
            events.append(BoardPost.from_dict(raw))
    # Issue #1299: this node's callers' votes on Linked polls.
    events.extend(own_vote_events(db))
    return events
