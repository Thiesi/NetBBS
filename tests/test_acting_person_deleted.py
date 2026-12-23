"""What a SysOp or moderator placed on others outlives their account (issue
#1642): blocks, channel bans and mutes, channel memberships and moderator
grants stay in force, and keep the name of whoever placed them. Only the
invitations they sent go with them.
"""

from __future__ import annotations

import asyncio
import re

import pytest

from netbbs.auth.renames import rename_user
from netbbs.auth.users import SYSOP_LEVEL, create_user, delete_user
from netbbs.boards.boards import create_board
from netbbs.chat.channels import create_channel, get_channel_by_name
from netbbs.chat.membership import (
    accept_invitation,
    add_member,
    create_invitation,
    has_pending_invitation,
    is_member,
)
from netbbs.chat.moderation import ban_user, is_banned, is_muted, mute_user
from netbbs.communities import create_community
from netbbs.moderation.blocklist import block_user, get_block, is_blocked, list_blocklist
from netbbs.moderation.roles import (
    BoardPermission,
    ChannelPermission,
    get_grant,
    grant_everywhere,
    grant_permissions,
    list_grants_for_user,
)
from netbbs.net.admin_chat import _channel_restrictions_screen
from netbbs.net.admin_users import _delete_user_confirm, _draw_user_detail
from netbbs.storage import database as database_module
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane
from netbbs.storage.migrations import MIGRATIONS
from tests.test_board_list_and_reader import FakeSession

_THIS_MIGRATION = next(i for i, m in enumerate(MIGRATIONS) if m.description.startswith("Issue #1642"))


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
def kim(db, sysop):
    """The second SysOp, whose account is the one deleted."""
    return create_user(db, "kim", password="hunter2pw", user_level=SYSOP_LEVEL)


@pytest.fixture
def alice(db):
    return create_user(db, "alice", password="hunter2pw", user_level=10)


def _shown(session) -> str:
    """The screen as one line: a long value may be wrapped."""
    return re.sub(r"[\s│|]+", " ", session.visible())


# -- what stays, and what goes ----------------------------------------------------


def test_a_blocked_person_stays_blocked_after_the_blocking_sysop_is_deleted(db, sysop, kim, alice):
    block_user(db, alice, blocked_by=kim, reason="spam")

    delete_user(db, kim, deleted_by=sysop)

    assert is_blocked(db, alice)
    block = get_block(db, alice)
    assert (block.reason, block.blocked_by_user_id, block.blocked_by_label) == ("spam", None, "kim")


def test_bans_mutes_memberships_and_grants_stay_after_their_giver_is_deleted(db, sysop, kim, alice):
    lobby = create_channel(db, "lobby", creator=sysop)
    ban_user(db, lobby, alice, duration=None, reason="flooding", banned_by=kim)
    mute_user(db, lobby, alice, duration=None, reason=None, muted_by=kim)
    add_member(db, lobby, alice, granted_by=kim)
    grant_permissions(
        db, alice, object_type="channel", object_id=lobby.id, permissions=ChannelPermission.MODERATE, granted_by=kim,
    )

    delete_user(db, kim, deleted_by=sysop)

    ban, mute = is_banned(db, lobby, alice), is_muted(db, lobby, alice)
    assert (ban.reason, ban.imposed_by_user_id, ban.imposed_by_label) == ("flooding", None, "kim")
    assert (mute.imposed_by_user_id, mute.imposed_by_label) == (None, "kim")
    assert is_member(db, lobby, alice)
    [grant] = list_grants_for_user(db, alice)
    assert (grant.object_id, grant.granted_by_user_id, grant.granted_by_label) == (lobby.id, None, "kim")


def test_an_inviters_pending_invitation_goes_but_an_accepted_one_leaves_its_membership(db, sysop, kim, alice):
    pending = create_channel(db, "pending", members_only=True, creator=sysop)
    accepted = create_channel(db, "accepted", members_only=True, creator=sysop)
    for channel in (pending, accepted):
        create_invitation(db, channel, alice, invited_by=kim)
    accept_invitation(db, accepted, alice)

    delete_user(db, kim, deleted_by=sysop)

    assert not has_pending_invitation(db, pending, alice)
    assert is_member(db, accepted, alice)


def test_deleting_the_person_concerned_still_removes_what_was_placed_on_them(db, sysop, kim, alice):
    lobby = create_channel(db, "lobby", creator=sysop)
    block_user(db, alice, blocked_by=kim)
    ban_user(db, lobby, alice, duration=None, reason=None, banned_by=kim)
    add_member(db, lobby, alice, granted_by=kim)

    delete_user(db, alice, deleted_by=sysop)

    for table in ("blocklist", "channel_restrictions", "channel_members"):
        assert db.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


# -- the name that is kept ---------------------------------------------------------


def test_the_kept_name_is_the_one_held_at_the_deletion(db, sysop, kim, alice):
    block_user(db, alice, blocked_by=kim)
    _before, renamed = rename_user(db, kim, "kimberly", renamed_by=sysop)

    delete_user(db, renamed, deleted_by=sysop)

    assert get_block(db, alice).blocked_by_label == "kimberly"


def test_placing_it_again_replaces_the_deleted_persons_name(db, sysop, kim, alice):
    lobby = create_channel(db, "lobby", creator=sysop)
    ban_user(db, lobby, alice, duration=None, reason=None, banned_by=kim)
    add_member(db, lobby, alice, granted_by=kim)
    delete_user(db, kim, deleted_by=sysop)

    ban_user(db, lobby, alice, duration=None, reason=None, banned_by=sysop)
    add_member(db, lobby, alice, granted_by=sysop)

    ban = is_banned(db, lobby, alice)
    assert (ban.imposed_by_user_id, ban.imposed_by_label) == (sysop.id, None)
    member = db.connection.execute("SELECT granted_by_user_id, granted_by_label FROM channel_members").fetchone()
    assert tuple(member) == (sysop.id, None)


def test_adding_to_a_grant_replaces_the_deleted_persons_name(db, sysop, kim, alice):
    board = create_board(db, "general", creator=sysop)
    for giver in (kim, sysop):
        grant_permissions(db, alice, object_type="board", object_id=board.id, granted_by=giver,
                          permissions=BoardPermission.EDIT if giver is kim else BoardPermission.APPROVE)
        grant_everywhere(db, alice, board_permissions=BoardPermission.EDIT,
                         channel_permissions=ChannelPermission.MODERATE, granted_by=giver)
        if giver is kim:
            delete_user(db, kim, deleted_by=sysop)
            assert {grant.granted_by_label for grant in list_grants_for_user(db, alice)} == {"kim"}

    grants = list_grants_for_user(db, alice)
    assert len(grants) == 4
    assert {(grant.granted_by_user_id, grant.granted_by_label) for grant in grants} == {(sysop.id, None)}


# -- the console -------------------------------------------------------------------


def _detail(lane, target):
    session = FakeSession([], width=80, height=40)
    asyncio.run(_draw_user_detail(session, lane, target, "brief", False, True, False))
    return _shown(session)


def test_the_account_screen_names_who_placed_the_block(db, lane, sysop, kim, alice):
    block_user(db, alice, blocked_by=kim)
    assert "yes (local blocklist), placed by kim " in _detail(lane, alice)

    delete_user(db, kim, deleted_by=sysop)

    assert "placed by kim (deleted)" in _detail(lane, alice)


def test_the_restrictions_screen_names_a_deleted_moderator(db, lane, sysop, kim, alice):
    lobby = create_channel(db, "lobby", creator=sysop)
    ban_user(db, lobby, alice, duration=None, reason=None, banned_by=kim)
    delete_user(db, kim, deleted_by=sysop)

    session = FakeSession(["b"])
    asyncio.run(_channel_restrictions_screen(session, lane, sysop, lobby))

    assert "(by kim (deleted))" in _shown(session)


def test_the_deletion_question_says_what_stays(db, lane, sysop, kim):
    session = FakeSession(["no"])

    assert asyncio.run(_delete_user_confirm(session, lane, sysop, kim, None)) is False

    text = _shown(session)
    assert "bans and mutes, memberships and moderator grants it placed on others stay in force" in text
    assert "blocklist entries tied to this account are removed" not in text


# -- an upgraded node ----------------------------------------------------------------


@pytest.fixture
def upgraded(tmp_path, monkeypatch):
    """A node with two SysOps' blocks, bans, members and grants, written on
    the schema before this one and then upgraded."""
    monkeypatch.setattr(database_module, "MIGRATIONS", MIGRATIONS[:_THIS_MIGRATION])
    old = Database(tmp_path / "node.db")
    users = {
        name: create_user(old, name, password="hunter2pw", user_level=level)
        for name, level in (("sysop", SYSOP_LEVEL), ("kim", SYSOP_LEVEL), ("alice", 10), ("bob", 10))
    }
    board = create_board(old, "general", creator=users["sysop"])
    lobby = create_channel(old, "lobby", creator=users["sysop"])
    community = create_community(old, "vintage", creator=users["sysop"])
    alice, bob, kim, sysop = (users[name].id for name in ("alice", "bob", "kim", "sysop"))
    at = "2026-01-01T00:00:00.000000Z"
    conn = old.connection
    conn.executemany(
        "INSERT INTO blocklist (id, fingerprint, local_user_id, reason, blocked_by_user_id, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        [(3, None, alice, "spam", kim, at), (5, None, bob, None, sysop, at), (8, "legacy", None, "old", kim, at)],
    )
    conn.executemany(
        "INSERT INTO channel_restrictions (id, channel_id, user_id, kind, expires_at, imposed_by_user_id, reason,"
        " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [(4, lobby.id, alice, "ban", None, kim, "flooding", at), (6, lobby.id, bob, "mute", None, sysop, None, at)],
    )
    conn.executemany(
        "INSERT INTO channel_members (channel_id, user_id, granted_by_user_id, created_at) VALUES (?, ?, ?, ?)",
        [(lobby.id, alice, kim, at), (lobby.id, bob, sysop, at)],
    )
    conn.executemany(
        "INSERT INTO moderator_grants (id, user_id, object_type, object_id, permissions, granted_by_user_id,"
        " created_at, community_id) VALUES (?, ?, 'board', ?, 16, ?, ?, ?)",
        [(2, alice, board.id, kim, at, None), (7, alice, None, kim, at, None), (9, alice, None, kim, at, community.id)],
    )
    conn.commit()
    before = _placed(old)
    old.close()
    monkeypatch.setattr(database_module, "MIGRATIONS", MIGRATIONS)
    db = Database(tmp_path / "node.db")
    yield db, users, before
    db.close()


def _placed(db):
    """Every row of the four tables, without the columns this adds."""
    return {
        table: [
            {key: row[key] for key in row.keys() if not key.endswith("_by_label")}
            for row in db.connection.execute(f"SELECT * FROM {table} ORDER BY rowid")
        ]
        for table in ("blocklist", "channel_restrictions", "channel_members", "moderator_grants")
    }


def test_the_upgrade_keeps_every_block_ban_member_and_grant(upgraded):
    db, _users, before = upgraded

    assert _placed(db) == before
    assert db.connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_a_blocked_person_stays_blocked_on_an_upgraded_node(upgraded):
    db, users, _before = upgraded

    delete_user(db, users["kim"], deleted_by=users["sysop"])

    lobby = get_channel_by_name(db, "lobby")
    assert is_blocked(db, users["alice"]) and is_blocked(db, users["bob"])
    assert [(entry.id, entry.blocked_by_label) for entry in list_blocklist(db)] == [(3, "kim"), (5, None), (8, "kim")]
    assert is_banned(db, lobby, users["alice"]).imposed_by_label == "kim"
    assert is_member(db, lobby, users["alice"])
    assert {grant.id for grant in list_grants_for_user(db, users["alice"])} == {2, 7, 9}


def test_the_upgrade_keeps_the_rule_of_one_grant_and_one_block_each(upgraded):
    db, users, _before = upgraded
    alice, sysop = users["alice"], users["sysop"]

    grant_permissions(
        db, alice, object_type="board", object_id=None, permissions=BoardPermission.DELETE, granted_by=sysop,
    )

    assert get_grant(db, alice, object_type="board", object_id=None).id == 7
    indexes = {
        row["name"] for row in db.connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL AND tbl_name IN"
            " ('blocklist', 'channel_restrictions', 'channel_members', 'moderator_grants')"
        )
    }
    assert indexes == {
        "idx_blocklist_fingerprint", "idx_blocklist_local_user_id", "idx_channel_restrictions_lookup",
        "idx_moderator_grants_per_object", "idx_moderator_grants_object", "idx_moderator_grants_blanket",
        "idx_moderator_grants_community_blanket",
    }
