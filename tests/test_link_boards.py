"""
Tests for `netbbs.link.boards` — the local-origination bridge turning
an existing local board/post into a signed `board_genesis`/`board_post`
event.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from netbbs.auth.users import SYSOP_LEVEL, create_user
from netbbs.communities import create_community
from netbbs.boards.boards import create_board, get_board_by_name
from netbbs.boards.posts import approve_post, create_post, edit_post, tombstone_post
from netbbs.link.remote_attestation import (
    build_remote_attestation,
    configure_attestation_authority,
    ingest_remote_attestation,
)
from netbbs.link.trust import TrustSubject, register_subject
from netbbs.link.boards import (
    BoardCarryLimitError,
    LinkBoardsError,
    accept_board_origin_transfer,
    board_origin_fingerprint,
    carried_board_count,
    close_board_if_linked,
    is_board_closed,
    is_board_linked,
    is_board_origin_orphaned,
    link_board,
    load_own_board_events,
    materialize_carried_board,
    materialize_carried_board_closure,
    materialize_carried_board_post_moderator_edit,
    materialize_carried_board_post_tombstone,
    materialize_carried_post,
    materialize_carried_post_edit,
    offer_board_origin_transfer,
    queue_board_post_edit_if_linked,
    queue_board_post_if_linked,
    queue_board_post_moderator_edit_if_linked,
    queue_board_post_tombstone_if_linked,
    rebuild_carried_post_materialization,
    record_board_origin_change,
)
from netbbs.link.events import (
    BoardGenesis,
    BoardPostEdit,
    build_board_closure,
    build_board_genesis,
    build_board_origin_transfer_offer,
    build_board_post,
    build_board_post_edit,
    build_board_post_moderator_edit,
    build_board_post_tombstone,
    build_key_transition,
)
from netbbs.link.node_identity import bootstrap_node_identity
from netbbs.link.protocol import PeerRecord
from netbbs.moderation.roles import BoardPermission, grant_permissions
from netbbs.storage.database import Database
from netbbs.timeutil import utc_iso


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "node.db")
    yield database
    database.close()


@pytest.fixture
def alice(db):
    return create_user(db, "alice", password="hunter2", user_level=10)


@pytest.fixture
def node_identity():
    return bootstrap_node_identity("roanoke")


# -- link_board ---------------------------------------------------------------


def test_link_board_references_existing_board_id_not_a_new_one(db, alice, node_identity):
    board = create_board(db, "general", description="General discussion", creator=alice)

    genesis = link_board(db, board, node_identity=node_identity)

    assert genesis.payload["board_id"] == board.board_id
    assert genesis.payload["origin_fingerprint"] == node_identity.fingerprint


def test_link_board_persists_genesis_on_the_board_row(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    assert not is_board_linked(db, board)

    genesis = link_board(db, board, node_identity=node_identity)

    assert is_board_linked(db, board)
    row = db.connection.execute(
        "SELECT link_genesis_json FROM boards WHERE id = ?", (board.id,)
    ).fetchone()
    assert row["link_genesis_json"] is not None
    assert BoardGenesis.from_dict(json.loads(row["link_genesis_json"])).content_id == genesis.content_id


def test_link_board_refuses_to_relink_an_already_linked_board(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)

    with pytest.raises(LinkBoardsError, match="is already Linked"):
        link_board(db, board, node_identity=node_identity)


def test_link_board_carries_cascading_scalar_defaults(db, alice, node_identity):
    board = create_board(db, "general", creator=alice, min_read_level=0, min_write_level=1, moderated=True)

    genesis = link_board(
        db,
        board,
        node_identity=node_identity,
        default_min_read_level=0,
        default_min_write_level=1,
        default_moderated=True,
        default_max_post_age_days=90,
    )

    assert genesis.payload["default_min_read_level"] == 0
    assert genesis.payload["default_min_write_level"] == 1
    assert genesis.payload["default_moderated"] is True
    assert genesis.payload["default_max_post_age_days"] == 90


def test_link_board_defaults_description_to_the_boards_own(db, alice, node_identity):
    board = create_board(db, "general", description="General discussion", creator=alice)

    genesis = link_board(db, board, node_identity=node_identity)

    assert genesis.payload["description"] == "General discussion"


def test_link_board_carries_forked_from(db, alice, node_identity):
    original = create_board(db, "original", creator=alice)
    link_board(db, original, node_identity=node_identity)
    fork = create_board(db, "fork-of-original", creator=alice)

    genesis = link_board(db, fork, node_identity=node_identity, forked_from=original.board_id)

    assert genesis.payload["forked_from"] == original.board_id


# -- materialize_carried_board (design doc §9/issue #53) -----------------


@pytest.fixture
def remote_node_identity():
    return bootstrap_node_identity("elsewhere")


def _remote_genesis(remote_node_identity, *, board_id="remote-board-id", name="Remote Discussion", **kwargs):
    return build_board_genesis(
        signing_identity=remote_node_identity.signing_key,
        origin_fingerprint=remote_node_identity.fingerprint,
        board_id=board_id,
        name=name,
        created_at="2026-01-01T00:00:00Z",
        **kwargs,
    )


def test_materialize_carried_board_creates_a_local_row_with_the_genesis_board_id(db, remote_node_identity):
    genesis = _remote_genesis(remote_node_identity)

    board = materialize_carried_board(db, genesis)

    assert board.board_id == genesis.payload["board_id"]
    assert board.name == "Remote Discussion"
    row = db.connection.execute("SELECT link_genesis_json FROM boards WHERE id = ?", (board.id,)).fetchone()
    assert BoardGenesis.from_dict(json.loads(row["link_genesis_json"])).content_id == genesis.content_id


def test_materialize_carried_board_is_idempotent(db, remote_node_identity):
    genesis = _remote_genesis(remote_node_identity)

    first = materialize_carried_board(db, genesis)
    second = materialize_carried_board(db, genesis)

    assert first.id == second.id
    assert len(db.connection.execute("SELECT 1 FROM boards WHERE board_id = ?", (genesis.payload["board_id"],)).fetchall()) == 1


def test_materialize_carried_board_seeds_settings_from_defaults(db, remote_node_identity):
    genesis = _remote_genesis(
        remote_node_identity,
        default_min_read_level=5,
        default_min_write_level=10,
        default_moderated=True,
        default_max_post_age_days=30,
    )

    board = materialize_carried_board(db, genesis)

    assert board.min_read_level == 5
    assert board.min_write_level == 10
    assert board.moderated is True
    assert board.max_post_age_days == 30


def test_materialize_carried_board_is_locally_browsable(db, remote_node_identity):
    # The actual point of materialization -- an ordinary local lookup
    # (the same one every other board-browsing screen uses) now finds
    # it, not just netbbs.link's own internal state.
    genesis = _remote_genesis(remote_node_identity)
    materialize_carried_board(db, genesis)

    found = get_board_by_name(db, "Remote Discussion")
    assert found.board_id == genesis.payload["board_id"]


# -- carried-board count quota (design doc §13.9, issue #60's third --------
# -- operational slice) -----------------------------------------------------


def test_materialize_carried_board_rejects_a_new_board_once_at_cap(db, remote_node_identity, node_identity):
    first_genesis = _remote_genesis(remote_node_identity, board_id="remote-board-a")
    materialize_carried_board(
        db, first_genesis, own_fingerprint=node_identity.fingerprint, max_carried_boards=1
    )

    second_genesis = _remote_genesis(remote_node_identity, board_id="remote-board-b")
    with pytest.raises(BoardCarryLimitError):
        materialize_carried_board(
            db, second_genesis, own_fingerprint=node_identity.fingerprint, max_carried_boards=1
        )

    assert get_board_by_name(db, "Remote Discussion") is not None  # the first board is still there
    assert (
        len(db.connection.execute("SELECT 1 FROM boards WHERE board_id = ?", ("remote-board-b",)).fetchall()) == 0
    )


def test_materialize_carried_board_idempotent_resend_is_exempt_from_the_cap(db, remote_node_identity, node_identity):
    genesis = _remote_genesis(remote_node_identity)
    first = materialize_carried_board(
        db, genesis, own_fingerprint=node_identity.fingerprint, max_carried_boards=1
    )

    # Already at the cap (1/1) -- a *resend* of the same, already-
    # materialized genesis must still succeed, not be refused.
    second = materialize_carried_board(
        db, genesis, own_fingerprint=node_identity.fingerprint, max_carried_boards=1
    )

    assert first.id == second.id


def test_materialize_carried_board_is_unbounded_by_default(db, remote_node_identity):
    first = materialize_carried_board(
        db, _remote_genesis(remote_node_identity, board_id="remote-board-a", name="Board A")
    )
    second = materialize_carried_board(
        db, _remote_genesis(remote_node_identity, board_id="remote-board-b", name="Board B")
    )

    assert first.board_id != second.board_id


def test_carried_board_count_excludes_self_originated_boards(db, alice, node_identity, remote_node_identity):
    local_board = create_board(db, "local-board", creator=alice)
    link_board(db, local_board, node_identity=node_identity)  # self-originated -- not "carried"
    materialize_carried_board(db, _remote_genesis(remote_node_identity))  # genuinely carried

    assert carried_board_count(db, node_identity.fingerprint) == 1


# -- materialize_carried_post/_edit (design doc §9.3, issue #73) -----------


def _carried_board(db, remote_node_identity, *, board_id="remote-board-id"):
    genesis = _remote_genesis(remote_node_identity, board_id=board_id)
    materialize_carried_board(db, genesis)
    return board_id


def _remote_post(remote_node_identity, *, board_id="remote-board-id", **kwargs):
    return build_board_post(
        signing_identity=remote_node_identity.signing_key,
        home_node_fingerprint=remote_node_identity.fingerprint,
        local_user_id="wanderer",
        board_id=board_id,
        subject=kwargs.pop("subject", "hello"),
        body=kwargs.pop("body", "first post"),
        created_at=kwargs.pop("created_at", "2026-01-01T00:00:00Z"),
        **kwargs,
    )


def test_materialize_carried_post_creates_a_local_row(db, remote_node_identity):
    board_id = _carried_board(db, remote_node_identity)
    post = _remote_post(remote_node_identity, board_id=board_id)

    materialized = materialize_carried_post(db, post, sender_fingerprint=remote_node_identity.fingerprint)

    assert materialized is not None
    assert materialized.post_id == post.content_id
    assert materialized.root_post_id == post.content_id
    assert materialized.subject == "hello"
    assert materialized.body == "first post"
    assert materialized.status == "approved"
    assert materialized.author_user_id is None
    assert materialized.author_label == f"wanderer@{remote_node_identity.fingerprint}"

    row = db.connection.execute(
        "SELECT 1 FROM link_events WHERE content_id = ?", (post.content_id,)
    ).fetchone()
    assert row is not None  # the underlying signed event was persisted too, same call


def test_materialize_carried_post_is_idempotent(db, remote_node_identity):
    board_id = _carried_board(db, remote_node_identity)
    post = _remote_post(remote_node_identity, board_id=board_id)

    first = materialize_carried_post(db, post, sender_fingerprint=remote_node_identity.fingerprint)
    second = materialize_carried_post(db, post, sender_fingerprint=remote_node_identity.fingerprint)

    assert first.id == second.id
    assert len(db.connection.execute("SELECT 1 FROM posts WHERE post_id = ?", (post.content_id,)).fetchall()) == 1


def test_materialize_carried_post_returns_none_if_board_not_locally_carried(db, remote_node_identity):
    # No _carried_board call -- the board was never materialized (e.g.
    # refused by issue #60's max_carried_boards cap), even though the
    # protocol layer might otherwise have accepted the post's own
    # board_genesis.
    post = _remote_post(remote_node_identity, board_id="never-materialized-board-id")

    result = materialize_carried_post(db, post, sender_fingerprint=remote_node_identity.fingerprint)

    assert result is None
    assert db.connection.execute("SELECT 1 FROM posts").fetchone() is None


def test_materialize_carried_post_orphaned_reply_becomes_top_level(db, remote_node_identity):
    board_id = _carried_board(db, remote_node_identity)
    # References a parent that was never itself materialized.
    post = _remote_post(remote_node_identity, board_id=board_id, parent_post_id="never-arrived-content-id")

    materialized = materialize_carried_post(db, post, sender_fingerprint=remote_node_identity.fingerprint)

    assert materialized.parent_post_id is None


def test_materialize_carried_post_sets_parent_when_already_materialized(db, remote_node_identity):
    board_id = _carried_board(db, remote_node_identity)
    parent = _remote_post(remote_node_identity, board_id=board_id, subject="root")
    materialize_carried_post(db, parent, sender_fingerprint=remote_node_identity.fingerprint)

    reply = _remote_post(
        remote_node_identity, board_id=board_id, subject="reply",
        created_at="2026-01-01T00:01:00Z", parent_post_id=parent.content_id,
    )
    materialized = materialize_carried_post(db, reply, sender_fingerprint=remote_node_identity.fingerprint)

    assert materialized.parent_post_id == parent.content_id


def test_materialize_carried_post_indexes_for_search(db, remote_node_identity):
    board_id = _carried_board(db, remote_node_identity)
    post = _remote_post(remote_node_identity, board_id=board_id, subject="unique-searchable-subject")

    materialized = materialize_carried_post(db, post, sender_fingerprint=remote_node_identity.fingerprint)

    row = db.connection.execute(
        "SELECT root_post_id FROM post_search WHERE root_post_id = ?", (materialized.root_post_id,)
    ).fetchone()
    assert row is not None


def test_materialize_carried_post_edit_creates_a_new_revision(db, remote_node_identity):
    board_id = _carried_board(db, remote_node_identity)
    post = _remote_post(remote_node_identity, board_id=board_id)
    materialize_carried_post(db, post, sender_fingerprint=remote_node_identity.fingerprint)

    edit = build_board_post_edit(
        signing_identity=remote_node_identity.signing_key,
        author=post.payload["author"],
        board_id=board_id,
        root_post_id=post.content_id,
        previous_event_id=post.content_id,
        subject="hello (edited)",
        body="first post, edited",
        created_at="2026-01-01T00:05:00Z",
    )

    materialized = materialize_carried_post_edit(db, edit, sender_fingerprint=remote_node_identity.fingerprint)

    assert materialized is not None
    assert materialized.post_id == edit.content_id
    assert materialized.root_post_id == post.content_id
    assert materialized.edit_of_post_id == post.content_id
    assert materialized.subject == "hello (edited)"

    # The resolved current version (what a reader actually sees) reflects the edit.
    current = db.connection.execute(
        "SELECT subject FROM posts WHERE root_post_id = ? AND status = 'approved' ORDER BY created_at DESC, id DESC LIMIT 1",
        (post.content_id,),
    ).fetchone()
    assert current["subject"] == "hello (edited)"


def test_materialize_carried_post_edit_is_idempotent(db, remote_node_identity):
    board_id = _carried_board(db, remote_node_identity)
    post = _remote_post(remote_node_identity, board_id=board_id)
    materialize_carried_post(db, post, sender_fingerprint=remote_node_identity.fingerprint)
    edit = build_board_post_edit(
        signing_identity=remote_node_identity.signing_key,
        author=post.payload["author"],
        board_id=board_id,
        root_post_id=post.content_id,
        previous_event_id=post.content_id,
        subject="edited",
        body="edited",
        created_at="2026-01-01T00:05:00Z",
    )

    first = materialize_carried_post_edit(db, edit, sender_fingerprint=remote_node_identity.fingerprint)
    second = materialize_carried_post_edit(db, edit, sender_fingerprint=remote_node_identity.fingerprint)

    assert first.id == second.id
    assert len(db.connection.execute("SELECT 1 FROM posts WHERE post_id = ?", (edit.content_id,)).fetchall()) == 1


def test_materialize_carried_post_edit_returns_none_if_root_missing(db, remote_node_identity):
    board_id = _carried_board(db, remote_node_identity)
    edit = build_board_post_edit(
        signing_identity=remote_node_identity.signing_key,
        author={"kind": "node_vouched_user", "home_node_fingerprint": remote_node_identity.fingerprint, "local_user_id": "wanderer"},
        board_id=board_id,
        root_post_id="never-materialized-root",
        previous_event_id="never-materialized-root",
        subject="edited",
        body="edited",
        created_at="2026-01-01T00:05:00Z",
    )

    result = materialize_carried_post_edit(db, edit, sender_fingerprint=remote_node_identity.fingerprint)

    assert result is None


def test_rebuild_carried_post_materialization_repairs_a_gap(db, remote_node_identity):
    board_id = _carried_board(db, remote_node_identity)
    post = _remote_post(remote_node_identity, board_id=board_id)

    # Simulate the pre-this-feature gap: the event was persisted (as
    # save_event alone used to do) but never projected into posts.
    db.connection.execute(
        "INSERT INTO link_events (content_id, sender_fingerprint, object_type, envelope_json, received_at) "
        "VALUES (?, ?, 'board_post', ?, ?)",
        (post.content_id, remote_node_identity.fingerprint, json.dumps(post.to_dict()), "2026-01-01T00:00:00Z"),
    )
    db.connection.commit()
    assert db.connection.execute("SELECT 1 FROM posts").fetchone() is None

    rebuilt = rebuild_carried_post_materialization(db)

    assert rebuilt == 1
    row = db.connection.execute("SELECT subject FROM posts WHERE post_id = ?", (post.content_id,)).fetchone()
    assert row["subject"] == "hello"


def test_rebuild_carried_post_materialization_resolves_a_multi_step_gap(db, remote_node_identity):
    board_id = _carried_board(db, remote_node_identity)
    post = _remote_post(remote_node_identity, board_id=board_id)
    edit = build_board_post_edit(
        signing_identity=remote_node_identity.signing_key,
        author=post.payload["author"],
        board_id=board_id,
        root_post_id=post.content_id,
        previous_event_id=post.content_id,
        subject="edited",
        body="edited",
        created_at="2026-01-01T00:05:00Z",
    )
    # Both the root and its edit are un-materialized gaps -- a single
    # pass that processes them in the wrong order would fail to attach
    # the edit; rebuild_carried_post_materialization must still resolve
    # both since it orders by received_at and loops until no progress.
    for event, object_type, received_at in [
        (post, "board_post", "2026-01-01T00:00:00Z"),
        (edit, "board_post_edit", "2026-01-01T00:05:00Z"),
    ]:
        db.connection.execute(
            "INSERT INTO link_events (content_id, sender_fingerprint, object_type, envelope_json, received_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (event.content_id, remote_node_identity.fingerprint, object_type, json.dumps(event.to_dict()), received_at),
        )
    db.connection.commit()

    rebuilt = rebuild_carried_post_materialization(db)

    assert rebuilt == 2
    assert db.connection.execute("SELECT 1 FROM posts WHERE post_id = ?", (post.content_id,)).fetchone() is not None
    assert db.connection.execute("SELECT 1 FROM posts WHERE post_id = ?", (edit.content_id,)).fetchone() is not None


def test_rebuild_carried_post_materialization_is_a_noop_when_nothing_is_missing(db, remote_node_identity):
    board_id = _carried_board(db, remote_node_identity)
    post = _remote_post(remote_node_identity, board_id=board_id)
    materialize_carried_post(db, post, sender_fingerprint=remote_node_identity.fingerprint)

    assert rebuild_carried_post_materialization(db) == 0


# -- board_origin_fingerprint (design doc §9/issue #53) ------------------


def test_board_origin_fingerprint_falls_back_to_genesis_when_no_transfer_happened(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)

    assert board_origin_fingerprint(db, board) == node_identity.fingerprint


def test_board_origin_fingerprint_uses_override_once_a_transfer_completes(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)

    record_board_origin_change(db, board.board_id, "some-other-node-fingerprint")

    assert board_origin_fingerprint(db, board) == "some-other-node-fingerprint"


def test_board_origin_fingerprint_raises_for_an_unlinked_board(db, alice):
    board = create_board(db, "general", creator=alice)

    with pytest.raises(LinkBoardsError, match="board 'general' is not Linked"):
        board_origin_fingerprint(db, board)


# -- offer_board_origin_transfer (design doc §9/issue #53) ---------------


def test_offer_board_origin_transfer_builds_a_valid_offer(db, alice, node_identity, remote_node_identity):
    board = create_board(db, "general", creator=alice)
    genesis = link_board(db, board, node_identity=node_identity)

    offer = offer_board_origin_transfer(
        db, board, node_identity=node_identity, new_origin_fingerprint=remote_node_identity.fingerprint
    )

    assert offer.payload["board_id"] == board.board_id
    assert offer.payload["previous_event_id"] == genesis.content_id
    assert offer.payload["old_origin_fingerprint"] == node_identity.fingerprint
    assert offer.payload["new_origin_fingerprint"] == remote_node_identity.fingerprint
    row = db.connection.execute("SELECT link_lifecycle_json FROM boards WHERE id = ?", (board.id,)).fetchone()
    assert json.loads(row["link_lifecycle_json"])["envelope"]["payload"]["board_id"] == board.board_id


def test_offer_board_origin_transfer_refuses_when_not_the_current_origin(db, alice, node_identity, remote_node_identity):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)
    record_board_origin_change(db, board.board_id, remote_node_identity.fingerprint)

    with pytest.raises(LinkBoardsError, match="this node is not board 'general''s current origin"):
        offer_board_origin_transfer(
            db, board, node_identity=node_identity, new_origin_fingerprint=remote_node_identity.fingerprint
        )


def test_offer_board_origin_transfer_refuses_a_second_outstanding_offer(db, alice, node_identity, remote_node_identity):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)
    offer_board_origin_transfer(
        db, board, node_identity=node_identity, new_origin_fingerprint=remote_node_identity.fingerprint
    )

    third_party = bootstrap_node_identity("third-party")
    with pytest.raises(LinkBoardsError, match="already has an outstanding, unaccepted transfer offer"):
        offer_board_origin_transfer(
            db, board, node_identity=node_identity, new_origin_fingerprint=third_party.fingerprint
        )


# -- accept_board_origin_transfer (design doc §9/issue #53) --------------


def test_accept_board_origin_transfer_builds_a_valid_acceptance_and_updates_origin(
    db, alice, node_identity, remote_node_identity
):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)
    offer = offer_board_origin_transfer(
        db, board, node_identity=node_identity, new_origin_fingerprint=remote_node_identity.fingerprint
    )

    accepted = accept_board_origin_transfer(db, board, node_identity=remote_node_identity, offer=offer)

    assert accepted.payload["board_id"] == board.board_id
    assert accepted.payload["previous_event_id"] == offer.content_id
    assert accepted.payload["new_origin_fingerprint"] == remote_node_identity.fingerprint
    assert board_origin_fingerprint(db, board) == remote_node_identity.fingerprint


def test_accept_board_origin_transfer_refuses_an_offer_not_naming_this_node(
    db, alice, node_identity, remote_node_identity
):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)
    third_party = bootstrap_node_identity("third-party")
    offer = offer_board_origin_transfer(
        db, board, node_identity=node_identity, new_origin_fingerprint=third_party.fingerprint
    )

    with pytest.raises(LinkBoardsError, match="this offer does not name this node as the proposed new origin"):
        accept_board_origin_transfer(db, board, node_identity=remote_node_identity, offer=offer)


# -- record_board_origin_change (design doc §9/issue #53) ----------------


def test_record_board_origin_change_is_a_no_op_for_an_unknown_board_id(db):
    # Defensive only -- must not raise even if this node has no local
    # row for the board at all.
    record_board_origin_change(db, "no-such-board-id", "some-fingerprint")


# -- is_board_origin_orphaned (design doc §9/issue #53) ------------------


def _peer_record(identity, *, revoked: bool = False) -> PeerRecord:
    transitions = identity.transitions
    if revoked:
        signing_transitions = [t for t in transitions if t.payload["purpose"] == "signing"]
        revoke = build_key_transition(
            root=identity.root,
            purpose="signing",
            action="revoke",
            operational_key=identity.signing_key.verify_key,
            previous_transition_id=signing_transitions[-1].content_id,
            created_at="2026-01-01T00:00:00Z",
        )
        transitions = transitions + (revoke,)
    return PeerRecord(
        fingerprint=identity.fingerprint,
        root_public_key=bytes(identity.root.verify_key),
        transitions=transitions,
        descriptor=None,
    )


def test_is_board_origin_orphaned_false_for_a_live_signing_key(remote_node_identity):
    peer = _peer_record(remote_node_identity, revoked=False)
    assert is_board_origin_orphaned(peer) is False


def test_is_board_origin_orphaned_true_once_the_signing_key_is_revoked_with_no_replacement(remote_node_identity):
    peer = _peer_record(remote_node_identity, revoked=True)
    assert is_board_origin_orphaned(peer) is True


# -- queue_board_post_if_linked -------------------------------------------------


def test_queue_board_post_is_a_noop_when_board_is_not_linked(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    post = create_post(db, board, alice, "hello", "world")

    result = queue_board_post_if_linked(db, post, board, node_identity=node_identity)

    assert result is None
    row = db.connection.execute(
        "SELECT link_event_json FROM posts WHERE post_id = ?", (post.post_id,)
    ).fetchone()
    assert row["link_event_json"] is None


def test_queue_board_post_is_a_noop_for_a_still_pending_post(db, alice, node_identity):
    board = create_board(db, "general", creator=alice, moderated=True)
    link_board(db, board, node_identity=node_identity)
    post = create_post(db, board, alice, "hello", "world")
    assert post.status == "pending"

    result = queue_board_post_if_linked(db, post, board, node_identity=node_identity)

    assert result is None


def test_queue_board_post_builds_and_persists_for_an_approved_post_on_a_linked_board(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)
    post = create_post(db, board, alice, "hello", "world")
    assert post.status == "approved"

    board_post = queue_board_post_if_linked(db, post, board, node_identity=node_identity)

    assert board_post is not None
    assert board_post.payload["board_id"] == board.board_id
    assert board_post.payload["author"] == {
        "kind": "node_vouched_user",
        "home_node_fingerprint": node_identity.fingerprint,
        "local_user_id": "alice",
    }
    row = db.connection.execute(
        "SELECT link_event_json FROM posts WHERE post_id = ?", (post.post_id,)
    ).fetchone()
    assert row["link_event_json"] is not None


def test_queue_board_post_after_moderated_approval(db, alice, node_identity):
    moderator = create_user(db, "modmin", password="hunter2", user_level=10)
    board = create_board(db, "general", creator=alice, moderated=True)
    grant_permissions(
        db, moderator, object_type="board", object_id=board.id, permissions=BoardPermission.APPROVE, granted_by=alice
    )
    link_board(db, board, node_identity=node_identity)
    post = create_post(db, board, alice, "hello", "world")
    approved = approve_post(db, post, approved_by=moderator)

    board_post = queue_board_post_if_linked(db, approved, board, node_identity=node_identity)

    assert board_post is not None


def test_queue_board_post_is_idempotent(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)
    post = create_post(db, board, alice, "hello", "world")

    first = queue_board_post_if_linked(db, post, board, node_identity=node_identity)
    second = queue_board_post_if_linked(db, post, board, node_identity=node_identity)

    assert first.content_id == second.content_id


def test_queue_board_post_links_parent_when_parent_is_itself_linked(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)
    root = create_post(db, board, alice, "hello", "world")
    root_board_post = queue_board_post_if_linked(db, root, board, node_identity=node_identity)

    reply = create_post(db, board, alice, "re: hello", "reply body", parent_post_id=root.post_id)
    reply_board_post = queue_board_post_if_linked(db, reply, board, node_identity=node_identity)

    assert reply_board_post.payload["parent_post_id"] == root_board_post.content_id


def test_queue_board_post_omits_parent_when_parent_predates_linking(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    # root created *before* the board goes Linked -- no board_post of
    # its own, per the "no backfill" decision.
    root = create_post(db, board, alice, "hello", "world")
    link_board(db, board, node_identity=node_identity)
    reply = create_post(db, board, alice, "re: hello", "reply body", parent_post_id=root.post_id)

    reply_board_post = queue_board_post_if_linked(db, reply, board, node_identity=node_identity)

    assert "parent_post_id" not in reply_board_post.payload


# -- queue_board_post_edit_if_linked (design doc §9) ----------------


def test_queue_board_post_edit_builds_and_persists(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)
    post = create_post(db, board, alice, "hello", "world")
    board_post = queue_board_post_if_linked(db, post, board, node_identity=node_identity)

    edited = edit_post(db, post, board, subject="hello (edited)", body="world, edited", edited_by=alice)
    edit = queue_board_post_edit_if_linked(db, edited, board, node_identity=node_identity, edited_by=alice)

    assert edit is not None
    # root_post_id is the *Link event's* own content_id, not the local
    # post_id -- the two hash schemes are deliberately different
    # (full-envelope hash vs. the local flat-dict scheme).
    assert edit.payload["root_post_id"] == board_post.content_id
    assert edit.payload["previous_event_id"] == board_post.content_id
    assert edit.payload["subject"] == "hello (edited)"
    row = db.connection.execute(
        "SELECT link_event_json FROM posts WHERE post_id = ?", (edited.post_id,)
    ).fetchone()
    assert row["link_event_json"] is not None


def test_queue_board_post_edit_chains_a_second_edit(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)
    post = create_post(db, board, alice, "hello", "world")
    board_post = queue_board_post_if_linked(db, post, board, node_identity=node_identity)

    first_edit = edit_post(db, post, board, subject="hello (v2)", body="world v2", edited_by=alice)
    first = queue_board_post_edit_if_linked(db, first_edit, board, node_identity=node_identity, edited_by=alice)

    second_edit = edit_post(db, first_edit, board, subject="hello (v3)", body="world v3", edited_by=alice)
    second = queue_board_post_edit_if_linked(db, second_edit, board, node_identity=node_identity, edited_by=alice)

    assert second.payload["previous_event_id"] == first.content_id
    assert second.payload["root_post_id"] == first.payload["root_post_id"] == board_post.content_id


def test_queue_board_post_edit_is_a_noop_for_a_moderator_edit(db, alice, node_identity):
    moderator = create_user(db, "modmin", password="hunter2", user_level=10)
    board = create_board(db, "general", creator=alice)
    grant_permissions(
        db, moderator, object_type="board", object_id=board.id, permissions=BoardPermission.EDIT, granted_by=alice
    )
    link_board(db, board, node_identity=node_identity)
    post = create_post(db, board, alice, "hello", "world")
    queue_board_post_if_linked(db, post, board, node_identity=node_identity)

    edited = edit_post(db, post, board, subject="moderator changed this", body="world", edited_by=moderator)
    result = queue_board_post_edit_if_linked(db, edited, board, node_identity=node_identity, edited_by=moderator)

    assert result is None
    row = db.connection.execute(
        "SELECT link_event_json FROM posts WHERE post_id = ?", (edited.post_id,)
    ).fetchone()
    assert row["link_event_json"] is None


def test_queue_board_post_edit_is_a_noop_when_root_predates_linking(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    post = create_post(db, board, alice, "hello", "world")  # created before Linking
    link_board(db, board, node_identity=node_identity)

    edited = edit_post(db, post, board, subject="hello (edited)", body="world, edited", edited_by=alice)
    result = queue_board_post_edit_if_linked(db, edited, board, node_identity=node_identity, edited_by=alice)

    assert result is None


def test_queue_board_post_edit_is_idempotent(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)
    post = create_post(db, board, alice, "hello", "world")
    queue_board_post_if_linked(db, post, board, node_identity=node_identity)
    edited = edit_post(db, post, board, subject="hello (edited)", body="world, edited", edited_by=alice)

    first = queue_board_post_edit_if_linked(db, edited, board, node_identity=node_identity, edited_by=alice)
    second = queue_board_post_edit_if_linked(db, edited, board, node_identity=node_identity, edited_by=alice)

    assert first.content_id == second.content_id


def test_queue_board_post_edit_author_matches_root_post_exactly(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)
    post = create_post(db, board, alice, "hello", "world")
    board_post = queue_board_post_if_linked(db, post, board, node_identity=node_identity)
    edited = edit_post(db, post, board, subject="hello (edited)", body="world, edited", edited_by=alice)

    edit = queue_board_post_edit_if_linked(db, edited, board, node_identity=node_identity, edited_by=alice)

    assert edit.payload["author"] == board_post.payload["author"]


# -- load_own_board_events -------------------------------------------------------


def test_load_own_board_events_returns_genesis_and_posts(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    genesis = link_board(db, board, node_identity=node_identity)
    post = create_post(db, board, alice, "hello", "world")
    board_post = queue_board_post_if_linked(db, post, board, node_identity=node_identity)

    events = load_own_board_events(db, node_identity.fingerprint)

    content_ids = {e.content_id for e in events}
    assert genesis.content_id in content_ids
    assert board_post.content_id in content_ids


def test_load_own_board_events_includes_edits_and_distinguishes_them_by_type(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)
    post = create_post(db, board, alice, "hello", "world")
    board_post = queue_board_post_if_linked(db, post, board, node_identity=node_identity)
    edited = edit_post(db, post, board, subject="hello (edited)", body="world, edited", edited_by=alice)
    edit = queue_board_post_edit_if_linked(db, edited, board, node_identity=node_identity, edited_by=alice)

    events = load_own_board_events(db, node_identity.fingerprint)

    by_content_id = {e.content_id: e for e in events}
    assert isinstance(by_content_id[board_post.content_id], type(board_post))
    assert isinstance(by_content_id[edit.content_id], BoardPostEdit)


def test_load_own_board_events_empty_when_nothing_linked(db, alice, node_identity):
    create_board(db, "general", creator=alice)

    assert load_own_board_events(db, node_identity.fingerprint) == []


# -- issue #72: node-local arrival order for unread state --------------
#
# A carried post's own claimed created_at is the remote author's
# chronology, not this node's. These prove the real materialize_carried_
# post path (not a simulated row) still reports a late-arriving post as
# unread even though its authored timestamp predates a cursor that was
# already advanced past a different, locally-visible post.


def test_late_arriving_carried_post_with_an_old_timestamp_is_still_unread(db, alice, remote_node_identity):
    from netbbs.activity import record_post_opened, unread_post_count

    board_id = _carried_board(db, remote_node_identity)
    board = get_board_by_name(db, "Remote Discussion")

    # A normal post arrives and reaches the newest page; alice visits and
    # her cursor advances past it.
    normal_post = _remote_post(
        remote_node_identity, board_id=board_id, subject="normal", body="on time",
        created_at="2026-06-01T00:00:00Z",
    )
    materialized_normal = materialize_carried_post(db, normal_post, sender_fingerprint=remote_node_identity.fingerprint)
    record_post_opened(db, alice, board, materialized_normal)

    assert unread_post_count(db, alice, board) == 0

    # A second post -- authored well *before* the cursor's own post, but
    # only now materializing on this node (a partition healing, or a
    # future inventory/pull catch-up) -- must still count as unread.
    late_post = _remote_post(
        remote_node_identity, board_id=board_id, subject="late", body="delayed by a partition",
        created_at="2026-01-01T00:00:00Z",
    )
    materialize_carried_post(db, late_post, sender_fingerprint=remote_node_identity.fingerprint)

    assert unread_post_count(db, alice, board) == 1


def test_peer_clock_skew_cannot_hide_newly_materialized_activity(db, alice, remote_node_identity):
    from netbbs.activity import record_post_opened, unread_post_count

    board_id = _carried_board(db, remote_node_identity)
    board = get_board_by_name(db, "Remote Discussion")

    normal_post = _remote_post(
        remote_node_identity, board_id=board_id, subject="normal", body="on time",
        created_at="2026-06-01T00:00:00Z",
    )
    materialized_normal = materialize_carried_post(db, normal_post, sender_fingerprint=remote_node_identity.fingerprint)
    record_post_opened(db, alice, board, materialized_normal)

    # A wildly clock-skewed peer claims a timestamp far in the future --
    # arrival order must not be fooled the other direction either.
    skewed_post = _remote_post(
        remote_node_identity, board_id=board_id, subject="skewed", body="clock skew",
        created_at="2099-01-01T00:00:00Z",
    )
    materialize_carried_post(db, skewed_post, sender_fingerprint=remote_node_identity.fingerprint)

    assert unread_post_count(db, alice, board) == 1


def test_duplicate_materialization_does_not_double_count_or_advance_arrival_twice(db, alice, remote_node_identity):
    from netbbs.activity import board_read_cursor, record_post_opened, unread_post_count

    board_id = _carried_board(db, remote_node_identity)
    board = get_board_by_name(db, "Remote Discussion")

    post = _remote_post(remote_node_identity, board_id=board_id, created_at="2026-01-01T00:00:00Z")
    first = materialize_carried_post(db, post, sender_fingerprint=remote_node_identity.fingerprint)
    record_post_opened(db, alice, board, first)
    cursor_after_first = board_read_cursor(db, alice, board)

    # A retried/duplicate delivery of the identical event -- materialize_
    # carried_post is documented idempotent, keyed on content_id.
    second = materialize_carried_post(db, post, sender_fingerprint=remote_node_identity.fingerprint)

    assert second.id == first.id  # same row, not a new one
    assert unread_post_count(db, alice, board) == 0
    assert board_read_cursor(db, alice, board) == cursor_after_first


def test_typo_edit_does_not_reopen_an_already_read_root_post_as_unread(db, alice, remote_node_identity):
    from netbbs.activity import record_post_opened, unread_post_count

    board_id = _carried_board(db, remote_node_identity)
    board = get_board_by_name(db, "Remote Discussion")

    post = _remote_post(remote_node_identity, board_id=board_id, created_at="2026-01-01T00:00:00Z")
    materialized = materialize_carried_post(db, post, sender_fingerprint=remote_node_identity.fingerprint)
    record_post_opened(db, alice, board, materialized)
    assert unread_post_count(db, alice, board) == 0

    edit = build_board_post_edit(
        signing_identity=remote_node_identity.signing_key,
        author=post.payload["author"],
        board_id=board_id,
        root_post_id=post.content_id,
        previous_event_id=post.content_id,
        subject="hello (typo fixed)",
        body="first post",
        created_at="2026-01-02T00:00:00Z",
    )
    materialize_carried_post_edit(db, edit, sender_fingerprint=remote_node_identity.fingerprint)

    # The existing #56 rule: an edit to an already-read root must not
    # make it unread again -- unread_post_count only ever looks at root
    # rows, and record_post_opened's cursor already covers this root's
    # own arrival id.
    assert unread_post_count(db, alice, board) == 0


# -- close_board_if_linked / is_board_closed (design doc §9.5, issue #88) --


def test_close_board_if_linked_builds_a_valid_closure(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    genesis = link_board(db, board, node_identity=node_identity)

    closure = close_board_if_linked(db, board, node_identity=node_identity, reason="archived")

    assert closure.payload["board_id"] == board.board_id
    assert closure.payload["previous_event_id"] == genesis.content_id
    assert closure.payload["reason"] == "archived"
    assert is_board_closed(db, board) is True


def test_close_board_if_linked_is_a_noop_when_board_is_not_linked(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)

    assert close_board_if_linked(db, board, node_identity=node_identity) is None
    assert is_board_closed(db, board) is False


def test_close_board_if_linked_refuses_when_not_the_current_origin(db, alice, node_identity, remote_node_identity):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)
    record_board_origin_change(db, board.board_id, remote_node_identity.fingerprint)

    with pytest.raises(LinkBoardsError, match="this node is not board 'general''s current origin"):
        close_board_if_linked(db, board, node_identity=node_identity)


def test_close_board_if_linked_refuses_an_already_closed_board(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)
    close_board_if_linked(db, board, node_identity=node_identity)

    with pytest.raises(LinkBoardsError, match="is already closed"):
        close_board_if_linked(db, board, node_identity=node_identity)


def test_is_board_closed_false_for_an_unlinked_board(db, alice):
    board = create_board(db, "general", creator=alice)
    assert is_board_closed(db, board) is False


def test_materialize_carried_board_closure_sets_link_closed_at(db, remote_node_identity):
    genesis = _remote_genesis(remote_node_identity)
    board = materialize_carried_board(db, genesis)
    closure = build_board_closure(
        signing_identity=remote_node_identity.signing_key,
        board_id=genesis.payload["board_id"],
        previous_event_id=genesis.content_id,
        reason=None,
        created_at="2026-01-02T00:00:00Z",
    )

    materialize_carried_board_closure(db, closure)

    assert is_board_closed(db, board) is True


def test_materialize_carried_board_closure_is_a_noop_for_an_unknown_board(db, remote_node_identity):
    # Defensive only -- must not raise even if this node has no local
    # row for the closed board_id at all.
    closure = build_board_closure(
        signing_identity=remote_node_identity.signing_key,
        board_id="never-carried-board-id",
        previous_event_id="some-genesis-content-id",
        reason=None,
        created_at="2026-01-02T00:00:00Z",
    )
    materialize_carried_board_closure(db, closure)


# -- queue_board_post_moderator_edit_if_linked (design doc §9.5, issue #88) --


def test_queue_board_post_moderator_edit_builds_and_persists(db, alice, node_identity):
    moderator = create_user(db, "modmin", password="hunter2", user_level=10)
    board = create_board(db, "general", creator=alice)
    grant_permissions(
        db, moderator, object_type="board", object_id=board.id, permissions=BoardPermission.EDIT, granted_by=alice
    )
    link_board(db, board, node_identity=node_identity)
    post = create_post(db, board, alice, "hello", "world")
    board_post = queue_board_post_if_linked(db, post, board, node_identity=node_identity)

    edited = edit_post(db, post, board, subject="redacted", body="redacted", edited_by=moderator)
    mod_edit = queue_board_post_moderator_edit_if_linked(
        db, edited, board, node_identity=node_identity, edited_by=moderator
    )

    assert mod_edit is not None
    assert mod_edit.payload["root_post_id"] == board_post.content_id
    assert mod_edit.payload["previous_event_id"] == board_post.content_id
    assert "author" not in mod_edit.payload
    row = db.connection.execute(
        "SELECT link_event_json FROM posts WHERE post_id = ?", (edited.post_id,)
    ).fetchone()
    assert row["link_event_json"] is not None


def test_queue_board_post_moderator_edit_is_a_noop_for_a_self_authored_edit(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)
    post = create_post(db, board, alice, "hello", "world")
    queue_board_post_if_linked(db, post, board, node_identity=node_identity)
    edited = edit_post(db, post, board, subject="hello (edited)", body="world, edited", edited_by=alice)

    assert queue_board_post_moderator_edit_if_linked(
        db, edited, board, node_identity=node_identity, edited_by=alice
    ) is None


def test_queue_board_post_moderator_edit_is_a_noop_when_this_node_is_not_the_origin(
    db, alice, node_identity, remote_node_identity
):
    moderator = create_user(db, "modmin", password="hunter2", user_level=10)
    board = create_board(db, "general", creator=alice)
    grant_permissions(
        db, moderator, object_type="board", object_id=board.id, permissions=BoardPermission.EDIT, granted_by=alice
    )
    link_board(db, board, node_identity=node_identity)
    post = create_post(db, board, alice, "hello", "world")
    queue_board_post_if_linked(db, post, board, node_identity=node_identity)
    record_board_origin_change(db, board.board_id, remote_node_identity.fingerprint)

    edited = edit_post(db, post, board, subject="redacted", body="redacted", edited_by=moderator)

    # This node merely carries the board now -- a local moderator edit
    # stays purely local, never propagated (no origin authority to
    # assert it network-wide).
    assert queue_board_post_moderator_edit_if_linked(
        db, edited, board, node_identity=node_identity, edited_by=moderator
    ) is None


def test_queue_board_post_moderator_edit_is_idempotent(db, alice, node_identity):
    moderator = create_user(db, "modmin", password="hunter2", user_level=10)
    board = create_board(db, "general", creator=alice)
    grant_permissions(
        db, moderator, object_type="board", object_id=board.id, permissions=BoardPermission.EDIT, granted_by=alice
    )
    link_board(db, board, node_identity=node_identity)
    post = create_post(db, board, alice, "hello", "world")
    queue_board_post_if_linked(db, post, board, node_identity=node_identity)
    edited = edit_post(db, post, board, subject="redacted", body="redacted", edited_by=moderator)

    first = queue_board_post_moderator_edit_if_linked(
        db, edited, board, node_identity=node_identity, edited_by=moderator
    )
    second = queue_board_post_moderator_edit_if_linked(
        db, edited, board, node_identity=node_identity, edited_by=moderator
    )

    assert first.content_id == second.content_id


def test_materialize_carried_board_post_moderator_edit_preserves_root_authorship(db, remote_node_identity):
    board_id = _carried_board(db, remote_node_identity)
    post = _remote_post(remote_node_identity, board_id=board_id)
    materialize_carried_post(db, post, sender_fingerprint=remote_node_identity.fingerprint)

    mod_edit = build_board_post_moderator_edit(
        signing_identity=remote_node_identity.signing_key,
        board_id=board_id,
        root_post_id=post.content_id,
        previous_event_id=post.content_id,
        subject="redacted",
        body="redacted",
        created_at="2026-01-02T00:00:00Z",
    )

    materialized = materialize_carried_board_post_moderator_edit(
        db, mod_edit, sender_fingerprint=remote_node_identity.fingerprint
    )

    assert materialized is not None
    assert materialized.subject == "redacted"
    assert materialized.author_label == f"wanderer@{remote_node_identity.fingerprint}"  # unchanged from root


def test_materialize_carried_board_post_moderator_edit_is_idempotent(db, remote_node_identity):
    board_id = _carried_board(db, remote_node_identity)
    post = _remote_post(remote_node_identity, board_id=board_id)
    materialize_carried_post(db, post, sender_fingerprint=remote_node_identity.fingerprint)
    mod_edit = build_board_post_moderator_edit(
        signing_identity=remote_node_identity.signing_key,
        board_id=board_id,
        root_post_id=post.content_id,
        previous_event_id=post.content_id,
        subject="redacted",
        body="redacted",
        created_at="2026-01-02T00:00:00Z",
    )

    first = materialize_carried_board_post_moderator_edit(db, mod_edit, sender_fingerprint=remote_node_identity.fingerprint)
    second = materialize_carried_board_post_moderator_edit(db, mod_edit, sender_fingerprint=remote_node_identity.fingerprint)

    assert first.id == second.id


# -- queue_board_post_tombstone_if_linked (design doc §9.5, issue #88) ----


def test_queue_board_post_tombstone_builds_and_persists(db, alice, node_identity):
    moderator = create_user(db, "modmin", password="hunter2", user_level=10)
    board = create_board(db, "general", creator=alice)
    grant_permissions(
        db, moderator, object_type="board", object_id=board.id, permissions=BoardPermission.DELETE, granted_by=alice
    )
    link_board(db, board, node_identity=node_identity)
    post = create_post(db, board, alice, "hello", "world")
    board_post = queue_board_post_if_linked(db, post, board, node_identity=node_identity)

    tombstoned = tombstone_post(db, post, board, tombstoned_by=moderator)
    tombstone = queue_board_post_tombstone_if_linked(db, tombstoned, board, node_identity=node_identity)

    assert tombstone is not None
    assert tombstone.payload["root_post_id"] == board_post.content_id
    assert tombstone.payload["previous_event_id"] == board_post.content_id


def test_queue_board_post_tombstone_is_a_noop_when_not_tombstoned(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)
    post = create_post(db, board, alice, "hello", "world")
    queue_board_post_if_linked(db, post, board, node_identity=node_identity)

    assert queue_board_post_tombstone_if_linked(db, post, board, node_identity=node_identity) is None


def test_queue_board_post_tombstone_is_idempotent(db, alice, node_identity):
    moderator = create_user(db, "modmin", password="hunter2", user_level=10)
    board = create_board(db, "general", creator=alice)
    grant_permissions(
        db, moderator, object_type="board", object_id=board.id, permissions=BoardPermission.DELETE, granted_by=alice
    )
    link_board(db, board, node_identity=node_identity)
    post = create_post(db, board, alice, "hello", "world")
    queue_board_post_if_linked(db, post, board, node_identity=node_identity)
    tombstoned = tombstone_post(db, post, board, tombstoned_by=moderator)

    first = queue_board_post_tombstone_if_linked(db, tombstoned, board, node_identity=node_identity)
    second = queue_board_post_tombstone_if_linked(db, tombstoned, board, node_identity=node_identity)

    assert first.content_id == second.content_id


def test_materialize_carried_board_post_tombstone_sets_tombstoned_at(db, remote_node_identity):
    board_id = _carried_board(db, remote_node_identity)
    post = _remote_post(remote_node_identity, board_id=board_id)
    materialize_carried_post(db, post, sender_fingerprint=remote_node_identity.fingerprint)

    tombstone = build_board_post_tombstone(
        signing_identity=remote_node_identity.signing_key,
        board_id=board_id,
        root_post_id=post.content_id,
        previous_event_id=post.content_id,
        subject="[removed by moderator]",
        body="[removed by moderator]",
        reason=None,
        created_at="2026-01-02T00:00:00Z",
    )

    materialized = materialize_carried_board_post_tombstone(db, tombstone, sender_fingerprint=remote_node_identity.fingerprint)

    assert materialized is not None
    assert materialized.tombstoned_at is not None


def test_rebuild_carried_post_materialization_repairs_a_moderator_edit_gap(db, remote_node_identity):
    """Design doc §9.5, issue #88: the repair pass must also catch up a
    board_post_moderator_edit whose materialize call was skipped (e.g. a
    crash between save_event and its own follow-up)."""
    board_id = _carried_board(db, remote_node_identity)
    post = _remote_post(remote_node_identity, board_id=board_id)
    materialize_carried_post(db, post, sender_fingerprint=remote_node_identity.fingerprint)
    mod_edit = build_board_post_moderator_edit(
        signing_identity=remote_node_identity.signing_key,
        board_id=board_id,
        root_post_id=post.content_id,
        previous_event_id=post.content_id,
        subject="redacted",
        body="redacted",
        created_at="2026-01-02T00:00:00Z",
    )
    # Simulate the event having been persisted to link_events (e.g. by
    # netbbs.link.transport) without its own materialization follow-up
    # ever completing.
    db.connection.execute(
        "INSERT INTO link_events (content_id, sender_fingerprint, object_type, envelope_json, received_at, board_id) "
        "VALUES (?, ?, 'board_post_moderator_edit', ?, ?, ?)",
        (mod_edit.content_id, remote_node_identity.fingerprint, json.dumps(mod_edit.to_dict()), "2026-01-02T00:00:00Z", board_id),
    )
    db.connection.commit()

    rebuilt = rebuild_carried_post_materialization(db)

    assert rebuilt == 1
    row = db.connection.execute("SELECT subject FROM posts WHERE post_id = ?", (mod_edit.content_id,)).fetchone()
    assert row["subject"] == "redacted"


# -- load_own_board_events includes issue #88's new event types -----------


def test_load_own_board_events_includes_closure(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)
    closure = close_board_if_linked(db, board, node_identity=node_identity)

    events = load_own_board_events(db, node_identity.fingerprint)

    assert closure.content_id in {e.content_id for e in events}


def test_load_own_board_events_includes_moderator_edit_and_tombstone(db, alice, node_identity):
    moderator = create_user(db, "modmin", password="hunter2", user_level=10)
    board = create_board(db, "general", creator=alice)
    grant_permissions(
        db, moderator, object_type="board", object_id=board.id, permissions=BoardPermission.EDIT, granted_by=alice
    )
    grant_permissions(
        db, moderator, object_type="board", object_id=board.id, permissions=BoardPermission.DELETE, granted_by=alice
    )
    link_board(db, board, node_identity=node_identity)
    post = create_post(db, board, alice, "hello", "world")
    queue_board_post_if_linked(db, post, board, node_identity=node_identity)
    edited = edit_post(db, post, board, subject="redacted", body="redacted", edited_by=moderator)
    mod_edit = queue_board_post_moderator_edit_if_linked(
        db, edited, board, node_identity=node_identity, edited_by=moderator
    )
    tombstoned = tombstone_post(db, edited, board, tombstoned_by=moderator)
    tombstone = queue_board_post_tombstone_if_linked(db, tombstoned, board, node_identity=node_identity)

    events = load_own_board_events(db, node_identity.fingerprint)

    content_ids = {e.content_id for e in events}
    assert mod_edit.content_id in content_ids
    assert tombstone.content_id in content_ids


# -- a carried board's own age/name gate, applied to a remote author --------
# -- (design doc §5.5/§12.8, issue #584) ------------------------------------


def _gate_board(db, remote_node_identity, *, min_age=None, name_requirement=None):
    """A carried board with a local identity gate on it."""
    board_id = _carried_board(db, remote_node_identity)
    db.connection.execute(
        "UPDATE boards SET min_age = ?, name_requirement = ? WHERE board_id = ?",
        (min_age, name_requirement, board_id),
    )
    db.connection.commit()
    return board_id


def _accept_remote_attestation(
    db, remote_node_identity, *, attribute="age", value="1990-04-01"
):
    """What a subscriber holds once it has pulled and accepted an attestation.

    Built through the ingest path rather than by writing the tables, so the
    projection under test is the one a real pull produces.
    """
    # Materializing a post reads the real clock, so the attestation has to be
    # live on whatever day the suite runs (issue #1635).
    now = datetime.now(timezone.utc)
    subject = TrustSubject.user(remote_node_identity.fingerprint, "wanderer")
    register_subject(
        db, subject, first_accepted_at=utc_iso(now - timedelta(days=45)),
        now_iso=utc_iso(now),
    )
    configure_attestation_authority(
        db, remote_node_identity.fingerprint, attributes=["age", "name"],
        reason="peer operator", now_iso=utc_iso(now),
    )
    ingest_remote_attestation(
        db,
        build_remote_attestation(
            remote_node_identity.signing_key.signing_key,
            issuer_fingerprint=remote_node_identity.fingerprint,
            subject=subject,
            attribute=attribute,
            attested_value=value,
            subject_opt_in=True,
            issued_at=utc_iso(now - timedelta(hours=1)),
            expires_at=utc_iso(now + timedelta(days=77)),
        ),
        issuer_verify_key=remote_node_identity.signing_key.verify_key,
        now_iso=utc_iso(now),
    )
    return subject


def test_an_ungated_carried_board_still_takes_every_remote_post(db, remote_node_identity):
    """The gate must cost nothing on the ordinary board, which has neither."""
    board_id = _gate_board(db, remote_node_identity)
    post = _remote_post(remote_node_identity, board_id=board_id)

    assert materialize_carried_post(
        db, post, sender_fingerprint=remote_node_identity.fingerprint
    ) is not None


def test_an_age_gated_board_refuses_a_remote_author_with_no_attestation(
    db, remote_node_identity
):
    board_id = _gate_board(db, remote_node_identity, min_age=18)
    post = _remote_post(remote_node_identity, board_id=board_id)

    result = materialize_carried_post(
        db, post, sender_fingerprint=remote_node_identity.fingerprint
    )

    assert result is None
    assert db.connection.execute("SELECT 1 FROM posts").fetchone() is None
    # Honest exclusion, not deletion: the signed event is retained, which is
    # what makes the rebuild recovery real. This assertion read `is None`
    # when it was written, and passed -- the refusal returned before the
    # `link_events` insert, so the post was simply lost, and the test agreed
    # with the bug instead of with the documented behaviour.
    assert db.connection.execute(
        "SELECT 1 FROM link_events WHERE content_id = ?", (post.content_id,)
    ).fetchone() is not None


def test_an_age_gated_board_takes_a_remote_author_who_meets_it(db, remote_node_identity):
    board_id = _gate_board(db, remote_node_identity, min_age=18)
    _accept_remote_attestation(db, remote_node_identity)
    post = _remote_post(remote_node_identity, board_id=board_id)

    assert materialize_carried_post(
        db, post, sender_fingerprint=remote_node_identity.fingerprint
    ) is not None


def test_an_age_gated_board_refuses_a_remote_author_who_is_too_young(
    db, remote_node_identity
):
    board_id = _gate_board(db, remote_node_identity, min_age=18)
    _accept_remote_attestation(db, remote_node_identity, value="2020-04-01")
    post = _remote_post(remote_node_identity, board_id=board_id)

    assert materialize_carried_post(
        db, post, sender_fingerprint=remote_node_identity.fingerprint
    ) is None


def test_a_name_gated_board_refuses_until_a_name_attestation_is_accepted(
    db, remote_node_identity
):
    board_id = _gate_board(db, remote_node_identity, name_requirement="verified")
    post = _remote_post(remote_node_identity, board_id=board_id)
    assert materialize_carried_post(
        db, post, sender_fingerprint=remote_node_identity.fingerprint
    ) is None

    _accept_remote_attestation(
        db, remote_node_identity, attribute="name", value="Wanda Erer"
    )

    assert materialize_carried_post(
        db, post, sender_fingerprint=remote_node_identity.fingerprint
    ) is not None


def test_a_post_refused_for_a_missing_attestation_materializes_on_rebuild(
    db, remote_node_identity
):
    """The recovery path the refusal relies on: the event was accepted and
    retained, so once the attestation arrives the SysOp's rebuild pass
    projects the post rather than the post being lost."""
    board_id = _gate_board(db, remote_node_identity, min_age=18)
    post = _remote_post(remote_node_identity, board_id=board_id)
    # The refusal itself has to leave the event behind: `materialize_carried_
    # post` is the only thing that writes a board post to `link_events`
    # (`persist_accepted_events` skips its generic path for exactly this type),
    # so a refusal that returned before that insert lost the post outright and
    # this rebuild had nothing to find. Nothing is hand-inserted here for that
    # reason -- the refusal below is what must persist it.
    assert materialize_carried_post(
        db, post, sender_fingerprint=remote_node_identity.fingerprint
    ) is None
    assert db.connection.execute(
        "SELECT 1 FROM link_events WHERE content_id = ?", (post.content_id,)
    ).fetchone() is not None
    assert rebuild_carried_post_materialization(db) == 0

    _accept_remote_attestation(db, remote_node_identity)

    assert rebuild_carried_post_materialization(db) == 1


def test_a_carried_board_applies_the_gate_it_inherits_from_its_community(
    db, remote_node_identity
):
    """The local posting path resolves these through the Community cascade.
    Reading the board's own raw columns let a remote author onto a board an
    equivalent local author is refused from (Codex review of #590)."""
    board_id = _carried_board(db, remote_node_identity)
    sysop = create_user(db, "sysop", password="password", user_level=SYSOP_LEVEL)
    community = create_community(
        db, "Adults", description="", default_min_age=18, creator=sysop
    )
    db.connection.execute(
        "UPDATE boards SET community_id = ? WHERE board_id = ?", (community.id, board_id)
    )
    db.connection.commit()
    post = _remote_post(remote_node_identity, board_id=board_id)

    assert materialize_carried_post(
        db, post, sender_fingerprint=remote_node_identity.fingerprint
    ) is None

    _accept_remote_attestation(db, remote_node_identity)
    assert rebuild_carried_post_materialization(db) == 1


# -- issue #676: a recommended maximum post age is at least one day -----------


@pytest.mark.parametrize("bad_age", [0, -7])
def test_link_board_refuses_a_recommended_max_post_age_below_one_day(db, alice, node_identity, bad_age):
    from netbbs.link.boards import LinkBoardsError, is_board_linked

    board = create_board(db, "general", creator=alice)
    with pytest.raises(LinkBoardsError, match="at least 1 day"):
        link_board(db, board, node_identity=node_identity, default_max_post_age_days=bad_age)
    assert is_board_linked(db, board) is False


@pytest.mark.parametrize("bad_age", [0, -7])
def test_a_carried_genesis_recommending_a_max_age_below_one_day_is_stored_without_expiry(
    db, remote_node_identity, bad_age
):
    """The origin's recommendation is unvalidated on the wire. Stored as
    sent, 0 would expire every carried post on the first browse and a
    negative age would hard-delete them; the board is still carried."""
    genesis = _remote_genesis(remote_node_identity, default_max_post_age_days=bad_age)

    board = materialize_carried_board(db, genesis)

    assert board.max_post_age_days is None


# -- issue #669: a deleted Linked resource stays declared as not carried ------


def test_a_deleted_board_this_node_originated_is_declared_not_carried(db, alice, node_identity):
    """Its genesis lived only in the board's own row, so after a plain delete
    it was declared as neither carried nor not carried, and peers carrying it
    resent it on every pass. `retain_linked_genesis` keeps it on file first."""
    from netbbs.boards.boards import delete_board
    from netbbs.link.store import load_link_node, retain_linked_genesis, uncarried_resource_ids

    board = create_board(db, "general", creator=alice)
    genesis = link_board(db, board, node_identity=node_identity)
    assert uncarried_resource_ids(db) == {}

    retain_linked_genesis(db, "boards", board.board_id)
    delete_board(db, board, deleted_by=alice)

    assert uncarried_resource_ids(db) == {"boards": (board.board_id,)}
    # And a restart reads it back like any other accepted genesis.
    assert genesis.content_id in load_link_node(db, node_identity).known_event_ids


def test_retaining_a_board_that_was_never_linked_keeps_nothing(db, alice):
    from netbbs.link.store import retain_linked_genesis

    board = create_board(db, "local-only", creator=alice)
    retain_linked_genesis(db, "boards", board.board_id)

    assert db.connection.execute("SELECT COUNT(*) FROM link_events").fetchone()[0] == 0


def test_retaining_a_carried_board_twice_is_harmless(db, remote_node_identity):
    from netbbs.link.store import retain_linked_genesis

    genesis = _remote_genesis(remote_node_identity)
    materialize_carried_board(db, genesis)
    retain_linked_genesis(db, "boards", genesis.payload["board_id"])
    retain_linked_genesis(db, "boards", genesis.payload["board_id"])

    assert db.connection.execute("SELECT COUNT(*) FROM link_events").fetchone()[0] == 1


# -- issue #711: an art post's layout crosses the Link as an optional field --


def test_an_art_post_carries_its_layout_and_prose_omits_the_field(db, alice, node_identity):
    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)
    art = create_post(db, board, alice, "drawn", "##\n##", layout="art")
    prose = create_post(db, board, alice, "written", "words")

    assert queue_board_post_if_linked(db, art, board, node_identity=node_identity).payload["layout"] == "art"
    assert "layout" not in queue_board_post_if_linked(db, prose, board, node_identity=node_identity).payload


def test_a_carried_post_takes_its_layout_from_the_event(db, remote_node_identity):
    board_id = _carried_board(db, remote_node_identity)

    art = materialize_carried_post(
        db, _remote_post(remote_node_identity, board_id=board_id, subject="art", layout="art"),
        sender_fingerprint=remote_node_identity.fingerprint,
    )
    plain = materialize_carried_post(
        db, _remote_post(remote_node_identity, board_id=board_id, subject="prose"),
        sender_fingerprint=remote_node_identity.fingerprint,
    )
    unknown = materialize_carried_post(
        db, _remote_post(remote_node_identity, board_id=board_id, subject="future", layout="hologram"),
        sender_fingerprint=remote_node_identity.fingerprint,
    )

    assert art.layout == "art"
    assert plain.layout == "prose"
    assert unknown.layout == "prose"  # a layout this node does not know is prose


def test_an_edit_of_an_art_post_stays_art(db, alice):
    from netbbs.boards.posts import get_post, list_posts_page

    board = create_board(db, "general", creator=alice)
    post = create_post(db, board, alice, "drawn", "##", layout="art")
    edit_post(db, post, board, subject="drawn", body="###", edited_by=alice)

    shown = list_posts_page(db, board, alice).posts[0]
    assert shown.body == "###" and shown.layout == "art"
    assert get_post(db, post.post_id).layout == "art"


def test_create_post_refuses_an_unknown_layout(db, alice):
    from netbbs.boards.posts import PostError

    board = create_board(db, "general", creator=alice)
    with pytest.raises(PostError, match="layout"):
        create_post(db, board, alice, "x", "y", layout="hologram")


def test_a_pending_edit_of_an_art_post_is_art_in_the_queue(db, alice):
    from netbbs.boards.posts import list_pending_posts

    sysop = create_user(db, "sysop", password="hunter2", user_level=SYSOP_LEVEL)
    board = create_board(db, "general", creator=alice, moderated=True)
    post = approve_post(db, create_post(db, board, alice, "drawn", "##", layout="art"), approved_by=sysop)
    edit_post(db, post, board, subject="drawn", body="###", edited_by=alice)

    pending = list_pending_posts(db, board, requesting_user=sysop)

    assert [p.layout for p in pending] == ["art"]


def test_queue_board_post_links_a_carried_parent(db, alice, node_identity, remote_node_identity):
    """A local reply to a post from another node names that post as its
    parent on the Link (issue #675). The carried post keeps its signed
    event in `link_events`, not in `link_event_json`."""
    board_id = _carried_board(db, remote_node_identity)
    carried = _remote_post(remote_node_identity, board_id=board_id)
    materialize_carried_post(db, carried, sender_fingerprint=remote_node_identity.fingerprint)
    from netbbs.link.boards import _board_from_row

    board = _board_from_row(db.connection.execute("SELECT * FROM boards WHERE board_id = ?", (board_id,)).fetchone())

    reply = create_post(db, board, alice, "Re: hello", "reply body", parent_post_id=carried.content_id)
    queued = queue_board_post_if_linked(db, reply, board, node_identity=node_identity)

    assert queued.payload["parent_post_id"] == carried.content_id


# -- author withdrawal (issue #675) --------------------------------------------------


def _carried_moderated_root(db, remote_node_identity):
    """A post from another node on a board this node carries with its own
    moderation on."""
    board_id = _carried_board(db, remote_node_identity)
    db.connection.execute("UPDATE boards SET moderated = 1 WHERE board_id = ?", (board_id,))
    db.connection.commit()
    root = _remote_post(remote_node_identity, board_id=board_id, subject="Plans", body="what I regret")
    materialize_carried_post(db, root, sender_fingerprint=remote_node_identity.fingerprint)
    db.connection.execute("UPDATE posts SET status = 'approved' WHERE post_id = ?", (root.content_id,))
    db.connection.commit()
    return board_id, root


def _remote_edit(
    remote_node_identity, root, *, subject="Plans", body=None, withdrawn=False,
    previous=None, created_at="2026-01-01T00:05:00Z",
):
    from netbbs.boards.posts import WITHDRAWN_PLACEHOLDER

    return build_board_post_edit(
        signing_identity=remote_node_identity.signing_key,
        author=root.payload["author"],
        board_id=root.payload["board_id"],
        root_post_id=root.content_id,
        previous_event_id=previous or root.content_id,
        subject=subject,
        body=WITHDRAWN_PLACEHOLDER if body is None else body,
        created_at=created_at,
        withdrawn=withdrawn,
    )


def test_a_carried_withdrawal_is_not_held_on_a_moderated_board(db, remote_node_identity):
    """Held, this node would go on showing what the author took back."""
    from netbbs.boards.posts import WITHDRAWN_PLACEHOLDER, visible_post

    _, root = _carried_moderated_root(db, remote_node_identity)
    db.connection.execute("UPDATE posts SET pinned = 1, exempt_from_expiry = 1 WHERE post_id = ?", (root.content_id,))
    db.connection.commit()
    edit = _remote_edit(remote_node_identity, root, withdrawn=True)

    materialized = materialize_carried_post_edit(db, edit, sender_fingerprint=remote_node_identity.fingerprint)

    assert materialized.status == "approved" and materialized.withdrawn
    shown = visible_post(db, root.content_id)
    assert shown.body == WITHDRAWN_PLACEHOLDER and shown.withdrawn
    # A withdrawal clears the pin and the keep, as a removal does.
    assert not shown.pinned and not shown.exempt_from_expiry


@pytest.mark.parametrize(
    "kwargs",
    [
        {"body": "brand new text", "withdrawn": True},  # the flag on real content
        {"subject": "A new subject", "withdrawn": True},  # the flag with a new subject
        {"withdrawn": False},  # an older node: the placeholder as an ordinary edit
    ],
)
def test_anything_but_a_real_withdrawal_is_moderated_as_an_edit(db, remote_node_identity, kwargs):
    """The flag cannot carry new text past this node's moderators."""
    _, root = _carried_moderated_root(db, remote_node_identity)
    edit = _remote_edit(remote_node_identity, root, **kwargs)

    materialized = materialize_carried_post_edit(db, edit, sender_fingerprint=remote_node_identity.fingerprint)

    assert materialized.status == "pending"
    assert not materialized.withdrawn


def test_a_local_withdrawal_is_sent_with_the_flag(db, alice, node_identity):
    from netbbs.boards.posts import WITHDRAWN_PLACEHOLDER, withdraw_post

    board = create_board(db, "general", creator=alice)
    link_board(db, board, node_identity=node_identity)
    post = create_post(db, board, alice, "Plans", "what I regret")
    queue_board_post_if_linked(db, post, board, node_identity=node_identity)

    withdrawn = withdraw_post(db, post, board, withdrawn_by=alice)
    event = queue_board_post_edit_if_linked(db, withdrawn, board, node_identity=node_identity, edited_by=alice)

    assert event.payload["withdrawn"] is True
    assert event.payload["body"] == WITHDRAWN_PLACEHOLDER
    # An ordinary edit carries no flag at all (the omission rule).
    again = edit_post(db, withdrawn, board, subject="Plans", body="on second thought", edited_by=alice)
    ordinary = queue_board_post_edit_if_linked(db, again, board, node_identity=node_identity, edited_by=alice)
    assert "withdrawn" not in ordinary.payload


def test_a_carried_withdrawal_shows_even_when_its_clock_runs_behind(db, remote_node_identity):
    """The author's clock is display metadata; the chain decides which
    revision is current (Codex review on #789)."""
    from netbbs.boards.posts import WITHDRAWN_PLACEHOLDER, visible_post

    _, root = _carried_moderated_root(db, remote_node_identity)
    edit = _remote_edit(remote_node_identity, root, withdrawn=True, created_at="2025-06-01T00:00:00Z")
    materialize_carried_post_edit(db, edit, sender_fingerprint=remote_node_identity.fingerprint)
    assert visible_post(db, root.content_id).body == WITHDRAWN_PLACEHOLDER


def test_a_withdrawal_cannot_publish_a_held_subject(db, remote_node_identity):
    """A held edit's new subject, copied into a withdrawal, stays held
    (Codex review on #789)."""
    _, root = _carried_moderated_root(db, remote_node_identity)
    held = _remote_edit(remote_node_identity, root, subject="A new subject", body="new text")
    assert materialize_carried_post_edit(db, held, sender_fingerprint=remote_node_identity.fingerprint).status == "pending"
    withdrawal = _remote_edit(
        remote_node_identity, root, subject="A new subject", withdrawn=True, previous=held.content_id,
        created_at="2026-01-01T00:06:00Z",
    )
    materialized = materialize_carried_post_edit(db, withdrawal, sender_fingerprint=remote_node_identity.fingerprint)
    assert materialized.status == "pending" and not materialized.withdrawn


def test_a_withdrawal_after_a_held_body_edit_still_shows(db, remote_node_identity):
    """A held edit that changed only the body keeps the subject readers
    see, so the withdrawal after it is still one (Codex review on #789)."""
    from netbbs.boards.posts import WITHDRAWN_PLACEHOLDER, visible_post

    _, root = _carried_moderated_root(db, remote_node_identity)
    held = _remote_edit(remote_node_identity, root, body="a revised body")
    assert materialize_carried_post_edit(db, held, sender_fingerprint=remote_node_identity.fingerprint).status == "pending"
    withdrawal = _remote_edit(
        remote_node_identity, root, withdrawn=True, previous=held.content_id, created_at="2026-01-01T00:06:00Z",
    )
    materialized = materialize_carried_post_edit(db, withdrawal, sender_fingerprint=remote_node_identity.fingerprint)
    assert materialized.status == "approved" and materialized.withdrawn
    assert visible_post(db, root.content_id).body == WITHDRAWN_PLACEHOLDER


def test_supersession_follows_receipt_order_not_the_clock(db, alice):
    """An older-received revision stamped later is still superseded by a
    newer-received approved one (Codex review on #789)."""
    from netbbs.boards.posts import get_post
    from netbbs.link.boards import _superseded_by_a_newer_approved_revision

    board = create_board(db, "general", creator=alice)
    post = create_post(db, board, alice, "Plans", "v1")
    first = edit_post(db, post, board, subject="Plans", body="v2", edited_by=alice)
    second = edit_post(db, get_post(db, first.post_id), board, subject="Plans", body="v3", edited_by=alice)
    # The first edit claims a later time than the second.
    later = utc_iso(datetime.now(timezone.utc) + timedelta(days=365))
    db.connection.execute("UPDATE posts SET created_at = ? WHERE id = ?", (later, first.id))
    db.connection.commit()
    assert _superseded_by_a_newer_approved_revision(db, get_post(db, first.post_id))
    assert not _superseded_by_a_newer_approved_revision(db, get_post(db, second.post_id))


# -- a carried post's verified name is frozen when this node stores it ------
# -- (design doc §5.5) -------------------------------------------------------


def test_a_carried_post_keeps_the_remote_name_accepted_when_it_was_stored(db, remote_node_identity):
    from netbbs.net.board_flow import _author_display_name
    from netbbs.rendering.ansi import strip_ansi

    board_id = _gate_board(db, remote_node_identity, name_requirement="verified_and_displayed")
    _accept_remote_attestation(db, remote_node_identity, attribute="name", value="Wanda Erer")
    root = _remote_post(remote_node_identity, board_id=board_id)
    stored = materialize_carried_post(db, root, sender_fingerprint=remote_node_identity.fingerprint)
    assert stored.author_shown_name == stored.author_label
    assert stored.author_verified_name == "Wanda Erer"

    # The home node replaces the attestation: the stored post is unchanged.
    db.connection.execute("UPDATE link_remote_attestations SET attested_value = 'Wanda Other'")
    db.connection.commit()
    edit = _remote_edit(remote_node_identity, root, body="second thoughts")
    edited = materialize_carried_post_edit(db, edit, sender_fingerprint=remote_node_identity.fingerprint)
    # An edit is shown under what its post was first shown under.
    assert edited.author_verified_name == "Wanda Erer"
    rendered = strip_ansi(_author_display_name(db, stored, name_requirement="verified_and_displayed"))
    assert "(=Wanda Erer=)" in rendered and "Other" not in rendered


def test_a_carried_post_on_a_board_not_displaying_names_freezes_nothing(db, remote_node_identity):
    board_id = _gate_board(db, remote_node_identity, name_requirement="verified")
    _accept_remote_attestation(db, remote_node_identity, attribute="name", value="Wanda Erer")
    stored = materialize_carried_post(
        db, _remote_post(remote_node_identity, board_id=board_id), sender_fingerprint=remote_node_identity.fingerprint
    )
    assert (stored.author_shown_name, stored.author_verified_name) == (None, None)
