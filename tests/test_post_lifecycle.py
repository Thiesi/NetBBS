"""
Tests for the moderated-board approval flow and post maintenance/expiry
state machine (design doc §13/§15) in netbbs.boards.posts, built on
top of netbbs.moderation.roles's grants.
"""

from __future__ import annotations

import pytest

from netbbs.auth.users import create_user
from netbbs.boards import posts as posts_module
from netbbs.boards.boards import create_board
from netbbs.boards.posts import (
    PostError,
    approve_post,
    count_visible_posts,
    create_labelled_post,
    create_post,
    delete_post,
    edit_post,
    get_post,
    list_pending_posts,
    list_pinned_posts,
    list_posts_page,
    set_post_exempt,
    set_post_pinned,
    tombstone_post,
)
from netbbs.config import get_expiry_grace_period_days, set_expiry_grace_period_days
from netbbs.moderation import BoardPermission, grant_permissions, list_actions_for_target_user
from netbbs.storage.database import Database


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "node.db")
    yield database
    database.close()


@pytest.fixture
def sysop(db):
    return create_user(db, "sysop", password="hunter2", user_level=100)


@pytest.fixture
def alice(db):
    return create_user(db, "alice", password="hunter2", user_level=10)


@pytest.fixture
def bob(db):
    return create_user(db, "bob", password="hunter2", user_level=10)


def _age_post(db, post, days_old: int) -> None:
    """Backdate a post's created_at by `days_old` days -- same
    direct-SQL-manipulation approach test_boards.py already uses to
    simulate old content, rather than monkeypatching a clock."""
    import datetime

    backdated = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days_old)
    ).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    db.connection.execute("UPDATE posts SET created_at = ? WHERE id = ?", (backdated, post.id))
    db.connection.commit()


# -- moderated approval flow: initial status ---------------------------


def test_post_on_non_moderated_board_starts_approved(db, alice):
    board = create_board(db, "general", creator=alice)
    post = create_post(db, board, alice, "Hello", "Body")
    assert post.status == "approved"


def test_post_on_moderated_board_starts_pending(db, alice):
    board = create_board(db, "reviewed", moderated=True, creator=alice)
    post = create_post(db, board, alice, "Hello", "Body")
    assert post.status == "pending"


def test_create_post_is_refused_on_a_closed_board(db, alice):
    """Design doc §9.5, issue #88: boards.link_closed_at set by a
    verified board_closure -- create_post's own gate, exercised here
    directly against the raw column rather than through the full Link
    stack (netbbs.link.boards.close_board_if_linked's own tests cover
    how that column actually gets set)."""
    board = create_board(db, "general", creator=alice)
    db.connection.execute(
        "UPDATE boards SET link_closed_at = ? WHERE id = ?", ("2026-01-01T00:00:00.000000Z", board.id)
    )
    db.connection.commit()

    with pytest.raises(PostError, match="is closed and no longer accepts new posts"):
        create_post(db, board, alice, "Hello", "Body")


def test_create_post_reply_is_also_refused_on_a_closed_board(db, alice):
    board = create_board(db, "general", creator=alice)
    parent = create_post(db, board, alice, "Hello", "Body")
    db.connection.execute(
        "UPDATE boards SET link_closed_at = ? WHERE id = ?", ("2026-01-01T00:00:00.000000Z", board.id)
    )
    db.connection.commit()

    with pytest.raises(PostError, match="is closed and no longer accepts new posts"):
        create_post(db, board, alice, "Re: Hello", "Reply", parent_post_id=parent.post_id)


@pytest.mark.parametrize(("column", "reason"), [
    ("link_closed_at", "is closed and no longer accepts new posts"),
    ("link_hidden_at", "is no longer available on this node"),
])
@pytest.mark.parametrize("author", ["an account", "a label"])
def test_no_post_reaches_a_closed_or_hidden_board(db, alice, author, column, reason):
    """A label is what a door or a network writes under: another function,
    with checks of its own."""
    board = create_board(db, "general", creator=alice)
    db.connection.execute(f"UPDATE boards SET {column} = '2026-01-01T00:00:00.000000Z' WHERE id = ?", (board.id,))
    db.connection.commit()

    with pytest.raises(PostError, match=reason):
        if author == "an account":
            create_post(db, board, alice, "Hello", "Body")
        else:
            create_labelled_post(db, board, "The Door", "Hello", "Body")
    assert db.connection.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 0


def test_pending_post_is_hidden_from_normal_listing(db, alice, bob):
    board = create_board(db, "reviewed", moderated=True, creator=alice)
    create_post(db, board, alice, "Hello", "Body")
    page = list_posts_page(db, board, bob)
    assert page.posts == []


# -- moderation queue: list_pending_posts --------------------------------


def test_list_pending_posts_visible_to_approve_holder(db, sysop, alice, bob):
    board = create_board(db, "reviewed", moderated=True, creator=alice)
    create_post(db, board, bob, "Hello", "Body")
    grant_permissions(db, sysop, object_type="board", object_id=board.id, permissions=BoardPermission.APPROVE, granted_by=sysop)

    pending = list_pending_posts(db, board, requesting_user=sysop)
    assert len(pending) == 1


def test_list_pending_posts_shows_only_own_posts_without_approve(db, alice, bob):
    board = create_board(db, "reviewed", moderated=True, creator=alice)
    create_post(db, board, alice, "Alice's post", "Body")
    create_post(db, board, bob, "Bob's post", "Body")

    pending = list_pending_posts(db, board, requesting_user=alice)
    assert [p.subject for p in pending] == ["Alice's post"]


def test_list_pending_posts_empty_for_uninvolved_user(db, alice, bob):
    board = create_board(db, "reviewed", moderated=True, creator=alice)
    create_post(db, board, alice, "Hello", "Body")

    pending = list_pending_posts(db, board, requesting_user=bob)
    assert pending == []


# -- approve_post ---------------------------------------------------------


def test_approve_post_requires_approve_permission(db, alice, bob):
    board = create_board(db, "reviewed", moderated=True, creator=alice)
    post = create_post(db, board, bob, "Hello", "Body")
    with pytest.raises(PostError, match="does not hold APPROVE permission on this board"):
        approve_post(db, post, approved_by=bob)


def test_approve_post_transitions_to_approved_and_becomes_visible(db, sysop, alice, bob):
    board = create_board(db, "reviewed", moderated=True, creator=alice)
    grant_permissions(db, sysop, object_type="board", object_id=board.id, permissions=BoardPermission.APPROVE, granted_by=sysop)
    post = create_post(db, board, bob, "Hello", "Body")

    approved = approve_post(db, post, approved_by=sysop)
    assert approved.status == "approved"

    page = list_posts_page(db, board, bob)
    assert [p.subject for p in page.posts] == ["Hello"]


def test_approve_post_is_logged(db, sysop, alice, bob):
    board = create_board(db, "reviewed", moderated=True, creator=alice)
    grant_permissions(db, sysop, object_type="board", object_id=board.id, permissions=BoardPermission.APPROVE, granted_by=sysop)
    post = create_post(db, board, bob, "Hello", "Body")

    approve_post(db, post, approved_by=sysop)
    entries = list_actions_for_target_user(db, bob.id)
    assert any(e.action == "approve" for e in entries)


# -- delete_post (and reject-via-delete) -----------------------------------


def test_delete_post_requires_delete_permission(db, alice, bob):
    board = create_board(db, "general", creator=alice)
    post = create_post(db, board, bob, "Hello", "Body")
    with pytest.raises(PostError, match="does not hold DELETE permission on this board"):
        delete_post(db, post, deleted_by=bob)


def test_delete_post_removes_it_from_listing(db, sysop, alice, bob):
    board = create_board(db, "general", creator=alice)
    grant_permissions(db, sysop, object_type="board", object_id=board.id, permissions=BoardPermission.DELETE, granted_by=sysop)
    post = create_post(db, board, bob, "Hello", "Body")

    delete_post(db, post, deleted_by=sysop)
    page = list_posts_page(db, board, bob)
    assert page.posts == []


def test_delete_pending_post_logs_reject_not_delete(db, sysop, alice, bob):
    board = create_board(db, "reviewed", moderated=True, creator=alice)
    grant_permissions(db, sysop, object_type="board", object_id=board.id, permissions=BoardPermission.DELETE, granted_by=sysop)
    post = create_post(db, board, bob, "Hello", "Body")
    assert post.status == "pending"

    delete_post(db, post, deleted_by=sysop)
    entries = list_actions_for_target_user(db, bob.id)
    assert entries[-1].action == "reject"


def test_delete_approved_post_logs_delete(db, sysop, alice, bob):
    board = create_board(db, "general", creator=alice)
    grant_permissions(db, sysop, object_type="board", object_id=board.id, permissions=BoardPermission.DELETE, granted_by=sysop)
    post = create_post(db, board, bob, "Hello", "Body")
    assert post.status == "approved"

    delete_post(db, post, deleted_by=sysop)
    entries = list_actions_for_target_user(db, bob.id)
    assert entries[-1].action == "delete"


def test_delete_post_with_a_reply_is_refused_not_crashed(db, sysop, alice, bob):
    """Regression test for GitHub issue #37: the explicit moderator
    delete_post() path used to attempt a raw DELETE with no reference
    check, raising sqlite3.IntegrityError (potentially crashing the
    session) instead of a catchable domain error -- unlike
    _sweep_expired_posts, which already leaves a still-referenced
    post alone."""
    board = create_board(db, "general", creator=alice)
    grant_permissions(db, sysop, object_type="board", object_id=board.id, permissions=BoardPermission.DELETE, granted_by=sysop)
    parent = create_post(db, board, bob, "Parent", "Body")
    create_post(db, board, alice, "Reply", "Body", parent_post_id=parent.post_id)

    with pytest.raises(PostError, match="it has one or more replies"):
        delete_post(db, parent, deleted_by=sysop)
    still_there = get_post(db, parent.post_id)
    assert still_there.status == "approved"


def test_delete_post_that_was_edited_is_refused(db, sysop, alice):
    board = create_board(db, "general", creator=alice)
    grant_permissions(db, sysop, object_type="board", object_id=board.id, permissions=BoardPermission.DELETE, granted_by=sysop)
    grant_permissions(db, alice, object_type="board", object_id=board.id, permissions=BoardPermission.EDIT, granted_by=sysop)
    original = create_post(db, board, alice, "Subject", "Original")
    edit_post(db, original, board, subject="Subject", body="Revised", edited_by=alice)

    with pytest.raises(PostError, match="it is the root of an edit chain"):
        delete_post(db, original, deleted_by=sysop)


def test_delete_intermediate_edit_referenced_by_a_later_edit_is_refused(db, sysop, alice):
    board = create_board(db, "general", creator=alice)
    grant_permissions(db, sysop, object_type="board", object_id=board.id, permissions=BoardPermission.DELETE, granted_by=sysop)
    grant_permissions(db, alice, object_type="board", object_id=board.id, permissions=BoardPermission.EDIT, granted_by=sysop)
    original = create_post(db, board, alice, "Subject", "v1")
    _age_post(db, original, days_old=2)  # guarantee strict created_at ordering below,
    v2 = edit_post(db, original, board, subject="Subject", body="v2", edited_by=alice)
    _age_post(db, v2, days_old=1)  # not real-time timing between fast successive calls
    edit_post(db, get_post(db, v2.post_id), board, subject="Subject", body="v3", edited_by=alice)

    with pytest.raises(PostError, match="referenced as the predecessor of a later edit"):
        delete_post(db, v2, deleted_by=sysop)


def test_delete_post_with_no_references_still_works(db, sysop, alice, bob):
    board = create_board(db, "general", creator=alice)
    grant_permissions(db, sysop, object_type="board", object_id=board.id, permissions=BoardPermission.DELETE, granted_by=sysop)
    post = create_post(db, board, bob, "Hello", "Body")

    delete_post(db, post, deleted_by=sysop)
    with pytest.raises(PostError):
        get_post(db, post.post_id)


# -- tombstone: redact without breaking the chain (design doc §9.5, issue #88) --


def test_tombstone_post_requires_delete_permission(db, alice, bob):
    board = create_board(db, "general", creator=alice)
    post = create_post(db, board, bob, "Hello", "Body")
    with pytest.raises(PostError, match="does not hold DELETE permission on this board"):
        tombstone_post(db, post, board, tombstoned_by=bob)


def test_tombstone_post_requires_delete_permission_even_for_the_original_author(db, alice):
    """Mirrors delete_post's own "no author bypass" rule exactly (design
    doc §9.5) -- unlike edit_post, tombstoning is never self-service."""
    board = create_board(db, "general", creator=alice)
    post = create_post(db, board, alice, "Hello", "Body")
    with pytest.raises(PostError, match="does not hold DELETE permission on this board"):
        tombstone_post(db, post, board, tombstoned_by=alice)


def test_tombstone_post_replaces_content_with_a_placeholder(db, sysop, alice, bob):
    board = create_board(db, "general", creator=alice)
    grant_permissions(db, sysop, object_type="board", object_id=board.id, permissions=BoardPermission.DELETE, granted_by=sysop)
    post = create_post(db, board, bob, "Hello", "Body")

    tombstoned = tombstone_post(db, post, board, tombstoned_by=sysop)

    assert tombstoned.tombstoned_at is not None
    assert tombstoned.subject == tombstoned.body == "[removed by moderator]"
    # A further content-addressed revision, not an in-place mutation --
    # the original row is untouched and still individually reachable.
    original = get_post(db, post.post_id)
    assert original.subject == "Hello" and original.tombstoned_at is None


def test_tombstone_post_preserves_the_edit_chain_and_reply_references(db, sysop, alice, bob):
    """Unlike delete_post, tombstoning never removes the row -- proves a
    reply's parent_post_id and the post's own root_post_id/edit_of_
    post_id all still resolve after tombstoning."""
    board = create_board(db, "general", creator=alice)
    grant_permissions(db, sysop, object_type="board", object_id=board.id, permissions=BoardPermission.DELETE, granted_by=sysop)
    post = create_post(db, board, bob, "Hello", "Body")
    reply = create_post(db, board, alice, "Re: Hello", "Reply body", parent_post_id=post.post_id)

    tombstone_post(db, post, board, tombstoned_by=sysop)

    still_there = get_post(db, post.post_id)
    assert still_there.root_post_id == post.post_id
    reply_still_there = get_post(db, reply.post_id)
    assert reply_still_there.parent_post_id == post.post_id


def test_tombstone_post_is_refused_once_already_tombstoned(db, sysop, alice, bob):
    board = create_board(db, "general", creator=alice)
    grant_permissions(db, sysop, object_type="board", object_id=board.id, permissions=BoardPermission.DELETE, granted_by=sysop)
    post = create_post(db, board, bob, "Hello", "Body")
    tombstoned = tombstone_post(db, post, board, tombstoned_by=sysop)

    with pytest.raises(PostError, match="this post has already been tombstoned"):
        tombstone_post(db, tombstoned, board, tombstoned_by=sysop)


def test_edit_post_is_refused_once_tombstoned(db, sysop, alice, bob):
    """A tombstone is terminal for its chain -- edit_post must refuse to
    extend past it, mirroring handle_events' own rejection on the Link
    side (design doc §9.5)."""
    board = create_board(db, "general", creator=alice)
    grant_permissions(db, sysop, object_type="board", object_id=board.id, permissions=BoardPermission.DELETE, granted_by=sysop)
    grant_permissions(db, sysop, object_type="board", object_id=board.id, permissions=BoardPermission.EDIT, granted_by=sysop)
    post = create_post(db, board, bob, "Hello", "Body")
    tombstone_post(db, post, board, tombstoned_by=sysop)

    with pytest.raises(PostError, match="has been tombstoned and can no longer be edited"):
        edit_post(db, post, board, subject="Hello", body="new body", edited_by=sysop)


# -- pin/exempt: require edit permission -----------------------------------


def test_set_post_pinned_requires_edit_permission(db, alice, bob):
    board = create_board(db, "general", creator=alice)
    post = create_post(db, board, bob, "Hello", "Body")
    with pytest.raises(PostError, match="does not hold EDIT permission on this board"):
        set_post_pinned(db, post, True, changed_by=bob)


def test_set_post_pinned_marks_post_pinned(db, sysop, alice, bob):
    board = create_board(db, "general", creator=alice)
    grant_permissions(db, sysop, object_type="board", object_id=board.id, permissions=BoardPermission.EDIT, granted_by=sysop)
    post = create_post(db, board, bob, "Hello", "Body")

    pinned = set_post_pinned(db, post, True, changed_by=sysop)
    assert pinned.pinned is True


def test_set_post_exempt_requires_edit_permission(db, alice, bob):
    board = create_board(db, "general", creator=alice)
    post = create_post(db, board, bob, "Hello", "Body")
    with pytest.raises(PostError, match="does not hold EDIT permission on this board"):
        set_post_exempt(db, post, True, changed_by=bob)


def test_set_post_exempt_marks_post_exempt(db, sysop, alice, bob):
    board = create_board(db, "general", creator=alice)
    grant_permissions(db, sysop, object_type="board", object_id=board.id, permissions=BoardPermission.EDIT, granted_by=sysop)
    post = create_post(db, board, bob, "Hello", "Body")

    exempted = set_post_exempt(db, post, True, changed_by=sysop)
    assert exempted.exempt_from_expiry is True


# -- list_pinned_posts ------------------------------------------------------


def test_list_pinned_posts_returns_only_pinned(db, sysop, alice, bob):
    board = create_board(db, "general", creator=alice)
    grant_permissions(db, sysop, object_type="board", object_id=board.id, permissions=BoardPermission.EDIT, granted_by=sysop)
    pinned_post = create_post(db, board, bob, "Pinned", "Body")
    create_post(db, board, bob, "Not pinned", "Body")
    set_post_pinned(db, pinned_post, True, changed_by=sysop)

    pinned = list_pinned_posts(db, board, requesting_user=bob)
    assert [p.subject for p in pinned] == ["Pinned"]


def test_list_pinned_posts_empty_by_default(db, alice, bob):
    board = create_board(db, "general", creator=alice)
    create_post(db, board, bob, "Hello", "Body")
    assert list_pinned_posts(db, board, requesting_user=bob) == []


# -- count_visible_posts -----------------------------------------------------


def test_count_visible_posts_on_an_empty_board(db, alice):
    board = create_board(db, "general", creator=alice)
    count, last_created_at = count_visible_posts(db, board)
    assert count == 0
    assert last_created_at is None


def test_count_visible_posts_counts_approved_roots_and_reports_latest(db, alice, bob):
    board = create_board(db, "general", creator=alice)
    create_post(db, board, bob, "First", "Body")
    newest = create_post(db, board, bob, "Second", "Body")

    count, last_created_at = count_visible_posts(db, board)
    assert count == 2
    assert last_created_at == newest.created_at


def test_count_visible_posts_excludes_pending_posts(db, alice, bob):
    board = create_board(db, "general", creator=alice, moderated=True)
    create_post(db, board, bob, "Needs approval", "Body")

    count, last_created_at = count_visible_posts(db, board)
    assert count == 0
    assert last_created_at is None


def test_count_visible_posts_reflects_an_edit_without_double_counting(db, sysop, alice, bob):
    board = create_board(db, "general", creator=alice)
    grant_permissions(db, sysop, object_type="board", object_id=board.id, permissions=BoardPermission.EDIT, granted_by=sysop)
    post = create_post(db, board, bob, "Original", "Body")
    edit_post(db, post, board, subject="Edited", body="New body", edited_by=bob)

    count, _last_created_at = count_visible_posts(db, board)
    assert count == 1


# -- expiry sweep -----------------------------------------------------------


def test_post_within_max_age_stays_approved(db, alice, bob):
    board = create_board(db, "general", max_post_age_days=30, creator=alice)
    post = create_post(db, board, bob, "Hello", "Body")
    _age_post(db, post, days_old=5)

    page = list_posts_page(db, board, bob)
    assert [p.subject for p in page.posts] == ["Hello"]


def test_post_past_max_age_becomes_expired_and_is_delisted(db, alice, bob):
    board = create_board(db, "general", max_post_age_days=30, creator=alice)
    post = create_post(db, board, bob, "Hello", "Body")
    _age_post(db, post, days_old=31)

    page = list_posts_page(db, board, bob)
    assert page.posts == []

    from netbbs.boards.posts import get_post

    still_there = get_post(db, post.post_id)
    assert still_there.status == "expired"


def test_exempt_post_never_expires(db, sysop, alice, bob):
    board = create_board(db, "general", max_post_age_days=30, creator=alice)
    grant_permissions(db, sysop, object_type="board", object_id=board.id, permissions=BoardPermission.EDIT, granted_by=sysop)
    post = create_post(db, board, bob, "Hello", "Body")
    set_post_exempt(db, post, True, changed_by=sysop)
    _age_post(db, post, days_old=365)

    page = list_posts_page(db, board, bob)
    assert [p.subject for p in page.posts] == ["Hello"]


def test_post_with_no_max_age_never_expires(db, alice, bob):
    board = create_board(db, "general", creator=alice)  # max_post_age_days=None
    post = create_post(db, board, bob, "Hello", "Body")
    _age_post(db, post, days_old=10_000)

    page = list_posts_page(db, board, bob)
    assert [p.subject for p in page.posts] == ["Hello"]


def test_expired_post_past_grace_period_is_actually_deleted(db, alice, bob):
    board = create_board(db, "general", max_post_age_days=30, creator=alice)
    set_expiry_grace_period_days(db, 5)
    post = create_post(db, board, bob, "Hello", "Body")
    _age_post(db, post, days_old=40)  # 30 (age) + 5 (grace) + margin

    list_posts_page(db, board, bob)  # triggers the sweep

    from netbbs.boards.posts import PostError, get_post

    with pytest.raises(PostError):
        get_post(db, post.post_id)


def test_expired_post_still_referenced_by_a_reply_is_not_deleted(db, alice, bob):
    """Regression test for a real, pre-existing bug (found while
    testing post-editing behavior, fixed independently of it): deleting
    a post that still has a live
    reply pointing at it via parent_post_id used to raise
    `sqlite3.IntegrityError: FOREIGN KEY constraint failed` -- the
    sweep now leaves a still-referenced post in `'expired'` status
    indefinitely instead of attempting (and failing) to purge it."""
    board = create_board(db, "general", max_post_age_days=30, creator=alice)
    set_expiry_grace_period_days(db, 5)
    parent = create_post(db, board, bob, "Parent", "Body")
    create_post(db, board, alice, "Reply", "Body", parent_post_id=parent.post_id)
    _age_post(db, parent, days_old=40)  # past both age and grace period

    list_posts_page(db, board, bob)  # triggers the sweep -- must not raise

    still_there = get_post(db, parent.post_id)
    assert still_there.status == "expired"


def test_expired_post_still_referenced_by_an_edit_is_not_deleted(db, sysop, alice):
    """Same regression, for the root_post_id/edit_of_post_id chain a
    still-live edit creates -- the root must survive as long as any
    edit of it still exists, even
    once the root row itself has individually aged past deletion."""
    board = create_board(db, "general", max_post_age_days=30, creator=alice)
    set_expiry_grace_period_days(db, 5)
    grant_permissions(
        db, alice, object_type="board", object_id=board.id, permissions=BoardPermission.EDIT, granted_by=sysop
    )
    original = create_post(db, board, alice, "Subject", "Original")
    edited = edit_post(db, original, board, subject="Subject", body="Edited", edited_by=alice)
    _age_post(db, original, days_old=40)  # only the root ages past deletion, not the edit

    list_posts_page(db, board, alice)  # triggers the sweep -- must not raise

    still_there = get_post(db, original.post_id)
    assert still_there.status == "expired"
    still_referenced = get_post(db, edited.post_id)
    assert still_referenced.root_post_id == original.post_id


def test_expired_post_within_grace_period_is_not_yet_deleted(db, alice, bob):
    board = create_board(db, "general", max_post_age_days=30, creator=alice)
    set_expiry_grace_period_days(db, 30)
    post = create_post(db, board, bob, "Hello", "Body")
    _age_post(db, post, days_old=31)  # expired, but well within the 30-day grace period

    list_posts_page(db, board, bob)

    from netbbs.boards.posts import get_post

    still_there = get_post(db, post.post_id)
    assert still_there.status == "expired"


def test_default_grace_period_is_seven_days(db):
    assert get_expiry_grace_period_days(db) == 7


def test_set_expiry_grace_period_days_rejects_negative(db):
    with pytest.raises(ValueError):
        set_expiry_grace_period_days(db, -1)


# -- reply to an expired post is still allowed -----------------------------


def test_can_reply_to_an_expired_post(db, alice, bob):
    board = create_board(db, "general", max_post_age_days=30, creator=alice)
    parent = create_post(db, board, bob, "Hello", "Body")
    _age_post(db, parent, days_old=31)
    list_posts_page(db, board, bob)  # sweep -> parent becomes 'expired'

    reply = create_post(db, board, bob, "Re: Hello", "A reply", parent_post_id=parent.post_id)
    assert reply.parent_post_id == parent.post_id


# -- issue #676: tombstones are not edits; approval needs a pending post ------


def _grant(db, moderator, board, permissions):
    grant_permissions(
        db, moderator, object_type="board", object_id=board.id, permissions=permissions, granted_by=moderator
    )


def test_a_tombstoned_post_is_not_reported_as_edited(db, sysop, alice, bob):
    """A tombstone is a later revision of the chain, but the page must not
    call it an edit: "[removed by moderator] [edited]" reads as though the
    placeholder itself had been revised."""
    board = create_board(db, "general", creator=alice)
    _grant(db, sysop, board, BoardPermission.DELETE)
    post = create_post(db, board, bob, "Hello", "Body")
    tombstone_post(db, post, board, tombstoned_by=sysop)

    shown = list_posts_page(db, board, alice).posts[0]
    assert shown.tombstoned_at is not None
    assert shown.is_edited is False


def test_an_edited_then_tombstoned_post_is_not_reported_as_edited(db, sysop, alice, bob):
    board = create_board(db, "general", creator=alice)
    _grant(db, sysop, board, BoardPermission.DELETE)
    post = create_post(db, board, bob, "Hello", "Body")
    edit_post(db, post, board, subject="Hello", body="Body, revised", edited_by=bob)
    tombstone_post(db, post, board, tombstoned_by=sysop)

    assert list_posts_page(db, board, alice).posts[0].is_edited is False


def test_approving_a_post_that_is_no_longer_pending_is_refused(db, sysop, alice, bob):
    """The queue is drawn once and acted on later: another moderator may
    have approved or rejected the post, or the sweep expired it, meanwhile.
    An expired post in particular must not be brought back by the click."""
    board = create_board(db, "general", creator=alice, moderated=True)
    _grant(db, sysop, board, BoardPermission.APPROVE)
    post = create_post(db, board, bob, "Hello", "Body")
    approve_post(db, post, approved_by=sysop)

    with pytest.raises(PostError, match="no longer waiting for approval"):
        approve_post(db, post, approved_by=sysop)


def test_approving_an_expired_post_does_not_bring_it_back(db, sysop, alice, bob):
    board = create_board(db, "general", creator=alice, moderated=True)
    _grant(db, sysop, board, BoardPermission.APPROVE)
    post = create_post(db, board, bob, "Hello", "Body")
    db.connection.execute("UPDATE posts SET status = 'expired' WHERE id = ?", (post.id,))
    db.connection.commit()

    with pytest.raises(PostError, match="no longer waiting for approval"):
        approve_post(db, post, approved_by=sysop)
    assert get_post(db, post.post_id).status == "expired"
