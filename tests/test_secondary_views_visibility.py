"""Find, "Replies to you", offline packets and file links show a caller no
more than the screen that owns the content would (issue #1623)."""

from __future__ import annotations

import pytest

from netbbs.activity import ensure_board_baseline, follow, unread_replies_to
from netbbs.auth.users import SYSOP_LEVEL, create_user
from netbbs.boards.boards import create_board
from netbbs.boards.posts import create_post, edit_post, set_post_exempt, tombstone_post
from netbbs.chat.channels import create_channel
from netbbs.chat.membership import add_member, create_invitation, has_pending_invitation
from netbbs.chat.moderation import ban_user
from netbbs.chat.scrollback import record_message
from netbbs.file_refs import NO_ACCESS_TEXT, ref_for_entry
from netbbs.files.areas import create_file_area
from netbbs.files.entries import delete_file, set_file_exempt, upload_file
from netbbs.mail import send_mail
from netbbs.net.file_transfer import DOWNLOAD, TransferError, TransferGrants, resolve
from netbbs.qwk.offline import build_caller_packet
from netbbs.qwk.packet import read_packet
from netbbs.search import search_files, search_posts
from netbbs.moderation import ChannelPermission
from netbbs.moderation.roles import grant_permissions
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane
from tests.test_search import _run_main_menu, _visible_text

LONG_AGO = "2020-01-01T00:00:00.000000Z"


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
    return create_user(db, "Carrier", password="hunter2", user_level=SYSOP_LEVEL)


@pytest.fixture
def alice(db):
    return create_user(db, "alice", password="hunter2", user_level=10)


@pytest.fixture
def bob(db):
    return create_user(db, "bob", password="hunter2", user_level=10)


def _age(db, table: str) -> None:
    db.connection.execute(f"UPDATE {table} SET created_at = ?", (LONG_AGO,))
    db.connection.commit()


# -- Find: chat ---------------------------------------------------------------


def _find(db, lane, user, words: str) -> str:
    return _visible_text(_run_main_menu(db, lane, user, ["/", words, "b", "l", "y"]))


def _channel(db, sysop, line: str, **settings):
    channel = create_channel(db, "lounge", creator=sysop, **settings)
    record_message(db, channel, kind="message", author_label="Carrier", author_fingerprint=None,
                   author_user_id=sysop.id, body=line)
    return channel


def test_find_shows_chat_of_a_members_only_channel_to_its_members(db, lane, sysop, alice, bob):
    channel = _channel(db, sysop, "zebra crossing", members_only=True)
    add_member(db, channel, bob, granted_by=sysop)

    assert "zebra crossing" not in _find(db, lane, alice, "zebra")
    assert "zebra crossing" in _find(db, lane, bob, "zebra")


def test_find_shows_chat_of_a_members_only_channel_to_whoever_may_enter_it_by_right(db, lane, sysop, alice, bob):
    """A SysOp, and a manager of its members, without being on its list (issue #1629)."""
    channel = _channel(db, sysop, "zebra crossing", members_only=True)
    grant_permissions(db, alice, object_type="channel", object_id=channel.id,
                      permissions=ChannelPermission.MANAGE_MEMBERS, granted_by=sysop)
    grant_permissions(db, bob, object_type="channel", object_id=channel.id,
                      permissions=ChannelPermission.MODERATE, granted_by=sysop)

    assert "zebra crossing" in _find(db, lane, sysop, "zebra")
    assert "zebra crossing" in _find(db, lane, alice, "zebra")
    assert "zebra crossing" not in _find(db, lane, bob, "zebra")


def test_find_neither_uses_up_nor_counts_a_pending_invitation(db, lane, sysop, alice):
    channel = _channel(db, sysop, "zebra crossing", members_only=True)
    create_invitation(db, channel, alice, invited_by=sysop)

    assert "zebra crossing" not in _find(db, lane, alice, "zebra")
    assert has_pending_invitation(db, channel, alice)


def test_find_shows_no_chat_of_a_channel_that_wants_a_verified_name(db, lane, sysop, alice):
    _channel(db, sysop, "zebra crossing", name_requirement="verified")
    assert "zebra crossing" not in _find(db, lane, alice, "zebra")


def test_find_shows_no_chat_of_a_channel_the_caller_is_banned_from(db, lane, sysop, alice, bob):
    channel = _channel(db, sysop, "zebra crossing")
    ban_user(db, channel, alice, duration=None, reason=None, banned_by=sysop)

    assert "zebra crossing" not in _find(db, lane, alice, "zebra")
    assert "zebra crossing" in _find(db, lane, bob, "zebra")


# -- Find and file links: age limits ------------------------------------------


def test_find_leaves_out_a_post_past_its_boards_age_limit(db, sysop):
    ads = create_board(db, "Ads", creator=sysop, max_post_age_days=30)
    kept = create_board(db, "Kept", creator=sysop)
    create_post(db, ads, sysop, "zebra for sale", "x")
    exempt = create_post(db, ads, sysop, "zebra rules", "x")
    forever = create_post(db, kept, sysop, "zebra facts", "x")
    set_post_exempt(db, exempt, True, changed_by=sysop)
    _age(db, "posts")
    fresh = create_post(db, ads, sysop, "zebra wanted", "x")

    found = {hit.root_post_id for hit in search_posts(db, sysop, "zebra")}
    assert found == {exempt.post_id, forever.post_id, fresh.post_id}


def test_a_later_edit_keeps_an_old_post_in_find(db, sysop):
    ads = create_board(db, "Ads", creator=sysop, max_post_age_days=30)
    post = create_post(db, ads, sysop, "zebra for sale", "x")
    _age(db, "posts")
    edit_post(db, post, ads, subject="zebra still for sale", body="x", edited_by=sysop)
    assert [hit.subject for hit in search_posts(db, sysop, "zebra")] == ["zebra still for sale"]


def test_old_posts_do_not_crowd_out_current_ones(db, sysop, monkeypatch):
    monkeypatch.setattr("netbbs.search._OVERFETCH_LIMIT", 5)
    ads = create_board(db, "Ads", creator=sysop, max_post_age_days=30)
    for index in range(8):
        create_post(db, ads, sysop, "zebra", f"old {index}")
    _age(db, "posts")
    create_post(db, ads, sysop, "about a zebra and many other animals", "in the zoo")
    assert len(search_posts(db, sysop, "zebra")) == 1


def test_find_leaves_out_a_file_past_its_areas_age_limit(db, sysop):
    area = create_file_area(db, "Uploads", creator=sysop, max_file_age_days=30)
    upload_file(db, area, sysop, "zebra-old.zip", b"1")
    set_file_exempt(db, upload_file(db, area, sysop, "zebra-exempt.zip", b"2"), True, changed_by=sysop)
    _age(db, "files")
    upload_file(db, area, sysop, "zebra-new.zip", b"3")
    assert {hit.filename for hit in search_files(db, sysop, "zebra")} == {"zebra-exempt.zip", "zebra-new.zip"}


def test_an_unused_file_link_ends_with_the_files_age_limit(db, sysop, alice):
    area = create_file_area(db, "Uploads", creator=sysop, max_file_age_days=30)
    entry = upload_file(db, area, alice, "zebra.zip", b"1")
    grants = TransferGrants()

    def link(user):
        return grants.issue(direction=DOWNLOAD, user=user, area=area, file_id=entry.file_id)

    assert resolve(db, link(alice)).entry.file_id == entry.file_id
    _age(db, "files")
    with pytest.raises(TransferError, match="expired"):
        resolve(db, link(alice))
    assert resolve(db, link(sysop)).entry.file_id == entry.file_id  # who may still recover it


# -- Replies to you -----------------------------------------------------------


def test_replies_to_you_shows_the_reply_as_its_board_does(db, lane, sysop, alice, bob):
    board = create_board(db, "General", creator=sysop)
    question = create_post(db, board, alice, "Question", "?")
    ensure_board_baseline(db, alice, board)
    removed = create_post(db, board, bob, "Lives at 12 Elm Street", "x", parent_post_id=question.post_id)
    edited = create_post(db, board, bob, "Call 555 0100", "x", parent_post_id=question.post_id)
    tombstone_post(db, removed, board, tombstoned_by=sysop)
    edit_post(db, edited, board, subject="Never mind", body="x", edited_by=bob)

    assert [reply.subject for reply in unread_replies_to(db, alice)] == ["Never mind"]
    text = _visible_text(_run_main_menu(db, lane, alice, ["n", "r", "b", "b", "l", "y"]))
    assert "Never mind" in text
    assert "Elm Street" not in text and "555 0100" not in text


# -- offline packets ----------------------------------------------------------


def _bodies(db, user) -> list[str]:
    return [message.body for message in read_packet(build_caller_packet(db, user, include_sent=False).data).messages]


def test_a_packet_names_files_as_the_caller_would_see_them(db, sysop, alice):
    board = create_board(db, "General", creator=sysop)
    follow(db, alice, "board", board.id)
    ensure_board_baseline(db, alice, board)
    staff = create_file_area(db, "Staff only", creator=sysop, min_read_level=50)
    public = create_file_area(db, "Uploads", creator=sysop)
    entries = [(upload_file(db, staff, sysop, "salary.zip", b"1"), staff),
               (upload_file(db, public, sysop, "game.zip", b"2"), public),
               (upload_file(db, public, sysop, "gone.zip", b"3"), public)]
    create_post(db, board, sysop, "Look", "Three files", files=[ref_for_entry(entry, area) for entry, area in entries])
    delete_file(db, entries[2][0], deleted_by=sysop)

    (body,) = _bodies(db, alice)
    lines = body.splitlines()
    assert lines[:3] == ["Three files", "", NO_ACCESS_TEXT]
    assert lines[3].startswith('File: game.zip (1 B) in file area "Uploads" on ')
    assert lines[4:] == ["File: gone.zip -- no longer available"]


def test_a_packets_letter_names_its_files(db, sysop, alice):
    area = create_file_area(db, "Uploads", creator=sysop)
    entry = upload_file(db, area, sysop, "map.zip", b"1")
    send_mail(db, sysop, alice, "The map", "Here it is", files=[ref_for_entry(entry, area)])
    (body,) = _bodies(db, alice)
    assert body.startswith('Here it is\n\nFile: map.zip (1 B) in file area "Uploads" on ')
