"""A deleted item's row number goes to the next item made (issue #1626).

SQLite hands the newest row's number out again once it is deleted. A screen
that opened an item before that still holds the old object, and a table
without a foreign key may still hold the old number. Neither may act on, or
fall to, the newer item.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import itertools
import sqlite3
from dataclasses import replace

import pytest

from netbbs import communities as communities_module
from netbbs import mail as mail_module
from netbbs.activity import follow, is_following
from netbbs.auth.users import SYSOP_LEVEL, create_user
from netbbs.boards.boards import BoardError, create_board, delete_board, get_board_by_id, move_board, update_board
from netbbs.boards.posts import (
    BoardGoneError,
    PostError,
    approve_post,
    create_crosspost,
    create_post,
    delete_post,
    list_pending_posts,
    list_posts_page,
)
from netbbs.chat.channels import ChannelError, TopicError, create_channel, delete_channel, set_topic, update_channel
from netbbs.chat.membership import (
    MembershipError,
    accept_invitation,
    add_member,
    create_invitation,
    has_pending_invitation,
    list_members,
)
from netbbs.chat.moderation import ChatModerationError, ban_user, list_channel_restrictions
from netbbs.communities import create_community, delete_community
from netbbs.file_refs import mail_refs
from netbbs.files.areas import (
    FileAreaError,
    create_file_area,
    delete_file_area,
    get_file_area_by_area_id,
    update_file_area,
)
from netbbs.files.entries import (
    FileAreaGoneError,
    FileEntryError,
    approve_file,
    delete_file,
    list_files_page,
    list_pending_files,
    upload_file,
)
from netbbs.ftn.address import FtnAddress
from netbbs.ftn.networks import FtnNetwork, FtnNetworkError, get_network, save_network
from netbbs.mail import (
    MailError,
    delete_for_recipient,
    delete_for_sender,
    delete_letters,
    list_inbox,
    mark_read,
    send_mail,
    set_kept,
)
from netbbs.moderation.roles import (
    BoardPermission,
    ChannelPermission,
    ModeratorGrantError,
    grant_permissions,
    list_grants_for_user,
)
from netbbs.net import admin_chat, board_flow, file_flow, ftn_console
from netbbs.net.notices import pending_notices
from netbbs.row_identity import permanent_id
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane
from tests.test_admin_flow import FakeSession as ConsoleSession
from tests.test_board_list_and_reader import FakeSession as BoardSession
from tests.test_file_flow_remote import FakeSession as FileSession
from tests.test_ftn_netmail_extras import ATTR_FILE_ATTACHED, _netmail, _packet, _toss_session


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "node.db")
    yield database
    database.close()


@pytest.fixture
def lane(db):
    database_lane = DatabaseLane(db.path)
    yield database_lane
    database_lane.close()


@pytest.fixture
def sysop(db):
    return create_user(db, "sysop", password="hunter2pw", user_level=SYSOP_LEVEL)


@pytest.fixture
def alice(db):
    return create_user(db, "alice", password="hunter2pw", user_level=10)


@pytest.fixture
def bob(db):
    return create_user(db, "bob", password="hunter2pw", user_level=10)


@pytest.fixture
def network(db, sysop):
    return save_network(db, FtnNetwork(
        name="fsxNet", domain="fsxnet", our_address=FtnAddress(21, 1, 199), uplink_address=FtnAddress(21, 1, 100),
        uplink_host="127.0.0.1", session_password="SECRET", enabled=True, netmail_min_level=10,
    ))


def _status(db, table, column, value):
    row = db.connection.execute(f"SELECT status FROM {table} WHERE {column} = ?", (value,)).fetchone()
    return row["status"] if row is not None else None


def _settings_of(resource, update):
    """What an admin screen that opened `resource` saves with `update`."""
    return {
        name: getattr(resource, name) for name in inspect.signature(update).parameters if hasattr(resource, name)
    }


@pytest.fixture
def ticking(monkeypatch):
    """Letters and Communities are told apart by their time of creation, and
    two made within one tick of a Windows clock can share it; a caller's
    screen is never that fast."""
    seconds = itertools.count()
    for module in (mail_module, communities_module):
        monkeypatch.setattr(module, "utc_now_iso", lambda: f"2026-01-01T00:00:{next(seconds):02d}.000000Z")


# -- moderating held posts and files -------------------------------------------


@pytest.fixture
def replaced_post(db, sysop, alice):
    """A held post as a moderator read it, and the unread one that has its
    number since another moderator rejected the first."""
    board = create_board(db, "general", moderated=True, creator=sysop)
    create_post(db, board, alice, "Reviewed", "body")
    [seen] = list_pending_posts(db, board, requesting_user=sysop)
    delete_post(db, seen, deleted_by=sysop)
    newer = create_post(db, board, alice, "Never reviewed", "body")
    assert newer.id == seen.id
    return seen, newer


def test_approving_never_publishes_a_post_the_moderator_did_not_see(db, sysop, replaced_post):
    seen, newer = replaced_post

    with pytest.raises(PostError):
        approve_post(db, seen, approved_by=sysop)

    assert _status(db, "posts", "post_id", newer.post_id) == "pending"


def test_rejecting_never_deletes_a_post_the_moderator_did_not_see(db, sysop, replaced_post):
    seen, newer = replaced_post

    with pytest.raises(PostError):
        delete_post(db, seen, deleted_by=sysop, reason="off topic")

    assert _status(db, "posts", "post_id", newer.post_id) == "pending"


@pytest.fixture
def replaced_file(db, sysop, alice):
    area = create_file_area(db, "uploads", moderated=True, creator=sysop)
    upload_file(db, area, alice, "seen.zip", b"seen")
    [seen] = list_pending_files(db, area, requesting_user=sysop)
    delete_file(db, seen, deleted_by=sysop)
    newer = upload_file(db, area, alice, "unseen.zip", b"unseen")
    assert newer.id == seen.id
    return seen, newer


def test_approving_never_publishes_a_file_the_moderator_did_not_see(db, sysop, replaced_file):
    seen, newer = replaced_file

    with pytest.raises(FileEntryError):
        approve_file(db, seen, approved_by=sysop)

    assert _status(db, "files", "file_id", newer.file_id) == "pending"


def test_rejecting_never_deletes_a_file_the_moderator_did_not_see(db, sysop, replaced_file):
    seen, newer = replaced_file

    with pytest.raises(FileEntryError):
        delete_file(db, seen, deleted_by=sysop)

    assert _status(db, "files", "file_id", newer.file_id) == "pending"


# -- a board or file area deleted under its caller -------------------------------


@pytest.fixture
def replaced_board(db, sysop):
    old = create_board(db, "Lounge", max_post_age_days=1, creator=sysop)
    delete_board(db, old, deleted_by=sysop)
    new = create_board(db, "Staff only", creator=sysop)
    assert new.id == old.id
    return old, new


def test_a_caller_on_a_deleted_board_neither_reads_nor_posts_on_its_successor(db, sysop, alice, replaced_board):
    old, new = replaced_board
    create_post(db, new, sysop, "Not for the lounge", "body")

    with pytest.raises(BoardGoneError):
        list_posts_page(db, old, alice)
    with pytest.raises(BoardGoneError):
        create_post(db, old, alice, "Hello lounge", "body")
    with pytest.raises(PostError):
        create_crosspost(db, [old], alice, "Hello lounge", "body")

    assert [post.subject for post in list_posts_page(db, new, sysop).posts] == ["Not for the lounge"]


def test_no_board_is_deleted_between_the_check_and_the_write_of_a_post(db, sysop, alice, monkeypatch):
    """The checks hold the write lock, so a deletion on another connection
    comes before them or after the post."""
    from netbbs.boards import posts as posts_module

    board = create_board(db, "Lounge", creator=sysop)
    checked = posts_module._refuse_new_post

    def _deleted_meanwhile(*args, **kwargs):
        checked(*args, **kwargs)
        with contextlib.closing(sqlite3.connect(db.path, timeout=0)) as other:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("DELETE FROM boards")
        tried.append(True)

    tried = []
    monkeypatch.setattr(posts_module, "_refuse_new_post", _deleted_meanwhile)
    create_post(db, board, alice, "Hello lounge", "body")
    monkeypatch.undo()
    delete_board(db, board, deleted_by=sysop)
    with pytest.raises(BoardGoneError):
        create_post(db, board, alice, "Hello again", "body")

    assert tried and not db.connection.in_transaction


def test_a_deleted_boards_age_limit_does_not_expire_its_successors_posts(db, sysop, replaced_board):
    from netbbs.boards.posts import sweep_expired_posts

    old, new = replaced_board
    post = create_post(db, new, sysop, "Old but kept", "body")
    db.connection.execute("UPDATE posts SET created_at = '2020-01-01T00:00:00.000000Z'")
    db.connection.commit()

    sweep_expired_posts(db, old)

    assert _status(db, "posts", "post_id", post.post_id) == "approved"


def test_changing_or_deleting_a_deleted_board_leaves_its_successor_alone(db, sysop, replaced_board):
    old, new = replaced_board

    with pytest.raises(BoardError):
        update_board(db, old, **_settings_of(old, update_board), changed_by=sysop)
    with pytest.raises(BoardError):
        move_board(db, old, 1, moved_by=sysop)
    with pytest.raises(BoardError):
        delete_board(db, old, deleted_by=sysop)

    assert get_board_by_id(db, new.id) == new
    deletions = db.connection.execute("SELECT COUNT(*) FROM moderation_log WHERE action = 'delete_board'").fetchone()
    assert deletions[0] == 1, "a refused deletion is not logged as made"


def test_the_board_screen_closes_when_its_board_is_replaced(db, sysop, alice):
    board = create_board(db, "Lounge", creator=sysop)
    create_post(db, board, sysop, "Welcome", "body")

    class _ReplacedWhileReading(BoardSession):
        async def read_editor_key(self, *, distinguish_ctrl_h=False):
            delete_board(db, board, deleted_by=sysop)
            create_board(db, "Staff only", creator=sysop)
            return await super().read_editor_key(distinguish_ctrl_h=distinguish_ctrl_h)

    session = _ReplacedWhileReading(["f"])
    asyncio.run(board_flow._show_board(session, db, board, alice))

    assert not is_following(db, alice, "board", board.id)
    assert "The message board 'Lounge' no longer exists." in "".join(pending_notices(session))


@pytest.fixture
def replaced_area(db, sysop):
    old = create_file_area(db, "Uploads", max_file_age_days=1, creator=sysop)
    delete_file_area(db, old, deleted_by=sysop)
    new = create_file_area(db, "Staff files", creator=sysop)
    assert new.id == old.id
    return old, new


def test_a_caller_in_a_deleted_file_area_neither_lists_nor_fills_its_successor(db, sysop, alice, replaced_area):
    old, new = replaced_area
    upload_file(db, new, sysop, "payroll.zip", b"private")

    with pytest.raises(FileAreaGoneError):
        list_files_page(db, old, alice)
    with pytest.raises(FileAreaGoneError):
        upload_file(db, old, alice, "game.zip", b"game")

    assert [entry.filename for entry in list_files_page(db, new, sysop).entries] == ["payroll.zip"]


def test_changing_or_deleting_a_deleted_file_area_leaves_its_successor_alone(db, sysop, replaced_area):
    old, new = replaced_area

    with pytest.raises(FileAreaError):
        update_file_area(db, old, **_settings_of(old, update_file_area), changed_by=sysop)
    with pytest.raises(FileAreaError):
        delete_file_area(db, old, deleted_by=sysop)

    assert get_file_area_by_area_id(db, new.area_id) == new


@pytest.mark.parametrize("filled", [False, True])
def test_unfollowing_a_deleted_file_area_keeps_following_its_successor(db, lane, sysop, alice, filled):
    """From the empty screen and from the list."""
    area = create_file_area(db, "Uploads", creator=sysop)
    if filled:
        upload_file(db, area, sysop, "game.zip", b"game")
    follow(db, alice, "file_area", area.id)

    class _ReplacedWhileReading(FileSession):
        async def read_key(self, echo=True):
            if not made:
                delete_file_area(db, area, deleted_by=sysop)
                made.append(create_file_area(db, "Staff files", creator=sysop))
                follow(db, alice, "file_area", made[0].id)
            return await super().read_key(echo)

    made = []
    session = _ReplacedWhileReading(["f"])
    asyncio.run(file_flow._show_area(session, lane, area, alice))

    assert made[0].id == area.id
    assert is_following(db, alice, "file_area", area.id)
    assert "The file area 'Uploads' no longer exists." in "".join(pending_notices(session))


def test_lifting_a_ban_on_a_channel_deleted_meanwhile_says_so(db, lane, sysop, alice, monkeypatch):
    channel = create_channel(db, "lobby", creator=sysop)
    ban_user(db, channel, alice, duration=None, reason=None, banned_by=sysop)

    async def _yes_but_deleted_meanwhile(session, question, *, default):
        delete_channel(db, channel, deleted_by=sysop)
        return True

    monkeypatch.setattr(admin_chat, "prompt_yes_no", _yes_but_deleted_meanwhile)
    session = ConsoleSession(["0", "1"])
    asyncio.run(admin_chat._channel_restrictions_screen(session, lane, sysop, channel))

    shown = "".join(session.written) + "".join(pending_notices(session))
    assert "Not lifted" in shown and "no longer exists" in shown


def test_the_file_area_screen_closes_when_its_area_is_replaced(db, lane, sysop, alice):
    area = create_file_area(db, "Uploads", creator=sysop)

    class _ReplacedWhileReading(FileSession):
        async def read_key(self, echo=True):
            delete_file_area(db, area, deleted_by=sysop)
            create_file_area(db, "Staff files", creator=sysop)
            return await super().read_key(echo)

    session = _ReplacedWhileReading(["f"])
    asyncio.run(file_flow._show_area(session, lane, area, alice))

    assert not is_following(db, alice, "file_area", area.id)
    assert "The file area 'Uploads' no longer exists." in "".join(pending_notices(session))


# -- a chat channel deleted under its moderator ------------------------------------


def test_actions_on_a_deleted_channel_leave_its_successor_alone(db, sysop, alice):
    old = create_channel(db, "lounge", creator=sysop)
    delete_channel(db, old, deleted_by=sysop)
    new = create_channel(db, "staff", members_only=True, creator=sysop)
    assert new.id == old.id

    with pytest.raises(ChatModerationError):
        ban_user(db, old, alice, duration=None, reason=None, banned_by=sysop)
    with pytest.raises(MembershipError):
        add_member(db, old, alice, granted_by=sysop)
    with pytest.raises(MembershipError):
        create_invitation(db, old, alice, invited_by=sysop)
    with pytest.raises(TopicError):
        set_topic(db, old, "Lounge talk", set_by=sysop)
    with pytest.raises(ChannelError):
        update_channel(db, old, **_settings_of(old, update_channel), changed_by=sysop)
    with pytest.raises(ChannelError):
        delete_channel(db, old, deleted_by=sysop)

    assert list_channel_restrictions(db, new) == []
    assert list_members(db, new) == []
    assert db.connection.execute("SELECT name, topic, members_only FROM channels").fetchone()[:] == ("staff", None, 1)


def test_joining_a_deleted_channel_does_not_use_up_an_invitation_to_its_successor(db, sysop, alice):
    old = create_channel(db, "lounge", creator=sysop)
    delete_channel(db, old, deleted_by=sysop)
    new = create_channel(db, "staff", members_only=True, creator=sysop)
    create_invitation(db, new, alice, invited_by=sysop)

    assert accept_invitation(db, old, alice) is False

    assert has_pending_invitation(db, new, alice)


# -- letters -------------------------------------------------------------------


def _delete_from_both_sides(db, message, sender, recipient):
    delete_for_sender(db, sender, message)
    delete_for_recipient(db, recipient, message)


def test_acting_on_a_deleted_letter_leaves_the_one_with_its_number_alone(db, sysop, alice, ticking):
    seen = send_mail(db, sysop, alice, "Old news", "body")
    _delete_from_both_sides(db, seen, sysop, alice)
    newer = send_mail(db, sysop, alice, "Unread", "body")
    assert newer.id == seen.id

    with pytest.raises(MailError):
        mark_read(db, alice, seen)
    with pytest.raises(MailError):
        delete_for_recipient(db, alice, seen)
    assert set_kept(db, alice, [(seen.id, seen.created_at)], kept=True) == 0
    assert delete_letters(db, alice, [(seen.id, seen.created_at)], sent=False) == 0
    assert list_inbox(db, alice) == [newer]

    assert set_kept(db, alice, [(newer.id, newer.created_at)], kept=True) == 1
    assert delete_letters(db, alice, [(newer.id, newer.created_at)], sent=False) == 1


def test_a_deleted_letter_does_not_keep_the_next_one_out_of_an_offline_packet(db, sysop, alice):
    seen = send_mail(db, sysop, alice, "Old news", "body")
    db.connection.execute(
        "INSERT INTO qwk_sent (user_id, kind, ref_id, ref_key, sent_at) VALUES (?, 'mail', ?, ?, ?)",
        (alice.id, seen.id, str(seen.id), seen.created_at),
    )
    db.connection.commit()

    _delete_from_both_sides(db, seen, sysop, alice)

    assert db.connection.execute("SELECT COUNT(*) FROM qwk_sent").fetchone()[0] == 0


# -- numbers kept without a foreign key ------------------------------------------


def test_deleting_an_area_clears_the_networks_attach_area(db, sysop, network):
    private = create_file_area(db, "Private", min_read_level=200, creator=sysop)
    save_network(db, replace(network, attach_area_id=private.id))

    delete_file_area(db, private, deleted_by=sysop)
    public = create_file_area(db, "Public", creator=sysop)

    assert public.id == private.id
    assert get_network(db, network.id).attach_area_id is None


def test_the_network_editor_refuses_an_area_replaced_while_it_was_open(db, lane, sysop, network, monkeypatch):
    picked = create_file_area(db, "Private", min_read_level=200, creator=sysop)

    async def _editor(session, lane, *, draft, save, **kwargs):
        draft.update(attach_area_id=picked.id, attach_area_key=picked.area_id)
        delete_file_area(db, picked, deleted_by=sysop)
        assert create_file_area(db, "Public", creator=sysop).id == picked.id
        with pytest.raises(FtnNetworkError):
            await save(draft)

    monkeypatch.setattr(ftn_console, "edit_resource_draft", _editor)
    asyncio.run(ftn_console.edit_network(FileSession([]), lane, sysop, network))

    assert get_network(db, network.id).attach_area_id is None


def test_a_session_open_since_before_the_deletion_stores_nothing_in_the_new_area(db, sysop, alice, network):
    private = create_file_area(db, "Private", min_read_level=200, creator=sysop)
    held_by_session = save_network(db, replace(network, attach_area_id=private.id))
    delete_file_area(db, private, deleted_by=sysop)
    public = create_file_area(db, "Public", creator=sysop)

    result = _toss_session(db, held_by_session, [
        ("0000beef.pkt", _packet(_netmail(subject="PAYROLL.ZIP", attributes=ATTR_FILE_ATTACHED))),
        ("PAYROLL.ZIP", b"PK private"),
    ])

    assert (result.files, result.held) == (0, 1)
    assert list_files_page(db, public, sysop).entries == []


def test_a_file_a_deleted_letter_waited_for_is_not_put_on_the_next_letter(db, sysop, alice, bob, network):
    area = create_file_area(db, "netmail files", creator=sysop)
    network = save_network(db, replace(network, attach_area_id=area.id))
    _toss_session(db, network, [
        ("0000beef.pkt", _packet(_netmail(subject="SECRET.ZIP", attributes=ATTR_FILE_ATTACHED))),
    ])
    [waiting] = list_inbox(db, alice)
    delete_for_recipient(db, alice, waiting)
    letter = send_mail(db, sysop, bob, "Hello Bob", "body")
    assert letter.id == waiting.id

    result = _toss_session(db, network, [("SECRET.ZIP", b"PK private")])

    assert mail_refs(db, letter.id) == []
    # The file itself is still stored for the SysOp, as without a letter.
    assert result.files == 1


# -- moderator grants ----------------------------------------------------------


@pytest.mark.parametrize(("object_type", "create", "delete", "permission"), [
    ("board", create_board, delete_board, BoardPermission.APPROVE),
    ("file_area", create_file_area, delete_file_area, BoardPermission.APPROVE),
    ("channel", create_channel, delete_channel, ChannelPermission.MODERATE),
])
def test_a_grant_on_something_deleted_meanwhile_is_refused(
    db, sysop, alice, object_type, create, delete, permission
):
    picked = create(db, "picked", creator=sysop)
    delete(db, picked, deleted_by=sysop)

    def _grant(**key):
        grant_permissions(
            db, alice, object_type=object_type, object_id=picked.id, permissions=permission, granted_by=sysop, **key
        )

    with pytest.raises(ModeratorGrantError):
        _grant()
    # Its successor has the number now: the identifier picked tells them apart.
    create(db, "successor", creator=sysop)
    with pytest.raises(ModeratorGrantError):
        _grant(object_key=permanent_id(object_type, picked))

    assert list_grants_for_user(db, alice) == []
    logged = db.connection.execute("SELECT COUNT(*) FROM moderation_log WHERE action = 'grant'").fetchone()[0]
    assert logged == 0, "a refused grant is not logged as made"


def test_a_blanket_grant_on_a_deleted_community_is_refused(db, sysop, alice, ticking):
    picked = create_community(db, "picked", creator=sysop)
    delete_community(db, picked, deleted_by=sysop)
    create_community(db, "successor", creator=sysop)

    with pytest.raises(ModeratorGrantError):
        grant_permissions(
            db, alice, object_type="board", object_id=None, permissions=BoardPermission.APPROVE, granted_by=sysop,
            community_id=picked.id, community_key=permanent_id("community", picked),
        )

    assert list_grants_for_user(db, alice) == []


# -- upgrading a node that already has dangling numbers -----------------------------


def test_the_upgrade_clears_numbers_whose_item_is_already_gone(tmp_path, monkeypatch):
    from netbbs.storage import database as database_module
    from netbbs.storage.migrations import MIGRATIONS

    index = next(i for i, m in enumerate(MIGRATIONS) if m.description.startswith("Issue #1626"))
    monkeypatch.setattr(database_module, "MIGRATIONS", MIGRATIONS[:index])
    old = Database(tmp_path / "node.db")
    sysop = create_user(old, "sysop", password="hunter2pw", user_level=SYSOP_LEVEL)
    alice = create_user(old, "alice", password="hunter2pw", user_level=10)
    board = create_board(old, "general", creator=sysop)
    area = create_file_area(old, "netmail files", creator=sysop)
    letter = send_mail(old, sysop, alice, "Still here", "body")
    conn = old.connection
    for network_id, name, area_id in ((1, "kept", area.id), (2, "dangling", 99)):
        conn.execute(
            "INSERT INTO ftn_networks (id, name, domain, our_address, uplink_address, session_password, created_at,"
            " attach_area_id) VALUES (?, ?, ?, '21:1/199', '21:1/100', 'x', '2026-01-01T00:00:00.000000Z', ?)",
            (network_id, name, name, area_id),
        )
    for mail_id in (letter.id, 99):
        conn.execute(
            "INSERT INTO ftn_attach_waits (network_id, mail_id, file_key, file_name, sender_label, origin, created_at)"
            " VALUES (1, ?, 'a.zip', 'A.ZIP', 'Joe', '21:1/110', '2026-01-01T00:00:00.000000Z')",
            (mail_id,),
        )
    for object_id in (board.id, 99, None):
        conn.execute(
            "INSERT INTO moderator_grants (user_id, object_type, object_id, permissions, granted_by_user_id,"
            " created_at) VALUES (?, 'board', ?, 16, ?, '2026-01-01T00:00:00.000000Z')",
            (alice.id, object_id, sysop.id),
        )
    conn.commit()
    old.close()
    monkeypatch.setattr(database_module, "MIGRATIONS", MIGRATIONS)

    db = Database(tmp_path / "node.db")

    areas = db.connection.execute("SELECT attach_area_id FROM ftn_networks ORDER BY id").fetchall()
    waits = db.connection.execute("SELECT mail_id FROM ftn_attach_waits ORDER BY id").fetchall()
    assert [row[0] for row in areas] == [area.id, None]
    assert [row[0] for row in waits] == [letter.id, 0]
    assert {grant.object_id for grant in list_grants_for_user(db, alice)} == {board.id, None}
    db.close()


def test_the_upgrade_keeps_grants_for_everything_on_a_node_that_has_nothing_yet(tmp_path, monkeypatch):
    """A grant for every board has no number, and in SQLite `NULL NOT IN` an
    empty table is true."""
    from netbbs.storage import database as database_module
    from netbbs.storage.migrations import MIGRATIONS

    index = next(i for i, m in enumerate(MIGRATIONS) if m.description.startswith("Issue #1626"))
    monkeypatch.setattr(database_module, "MIGRATIONS", MIGRATIONS[:index])
    old = Database(tmp_path / "node.db")
    sysop = create_user(old, "sysop", password="hunter2pw", user_level=SYSOP_LEVEL)
    alice = create_user(old, "alice", password="hunter2pw", user_level=10)
    for table in ("boards", "file_areas", "channels"):
        old.connection.execute(f"DELETE FROM {table}")
    for object_type in ("board", "file_area", "channel"):
        for object_id in (None, 99):
            old.connection.execute(
                "INSERT INTO moderator_grants (user_id, object_type, object_id, permissions, granted_by_user_id,"
                " created_at) VALUES (?, ?, ?, 16, ?, '2026-01-01T00:00:00.000000Z')",
                (alice.id, object_type, object_id, sysop.id),
            )
    old.connection.commit()
    old.close()
    monkeypatch.setattr(database_module, "MIGRATIONS", MIGRATIONS)

    db = Database(tmp_path / "node.db")

    kept = {(grant.object_type, grant.object_id) for grant in list_grants_for_user(db, alice)}
    assert kept == {("board", None), ("file_area", None), ("channel", None)}
    db.close()
