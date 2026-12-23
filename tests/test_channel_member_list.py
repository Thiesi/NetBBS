"""A SysOp can fill a members-only channel (issue #1629).

`/grantaccess` works only from inside, and nobody could get inside: a
members-only channel admitted neither its SysOp nor the managers of its
members, and the console had no member list.
"""

from __future__ import annotations

import asyncio

import pytest

from netbbs.access_map import account_level_change
from netbbs.auth.users import SYSOP_LEVEL, create_user, delete_user
from netbbs.chat import (
    ChatHub,
    add_member,
    create_invitation,
    has_pending_invitation,
    is_member,
    list_members,
    membership_entries,
)
from netbbs.chat.channels import create_channel, delete_channel, get_channel_by_name, list_channels
from netbbs.moderation import ChannelPermission
from netbbs.moderation.roles import grant_permissions
from netbbs.net import admin_chat, admin_users, chat_flow
from netbbs.rendering import strip_ansi
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane
from tests.test_admin_flow import FakeSession as ConsoleSession
from tests.test_admin_flow import _announced_text
from tests.test_chat_channel_close import _enter
from tests.test_chat_flow_moderation import FakeSession as ChatSession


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
    return create_user(db, "sysop", password="hunter2", user_level=SYSOP_LEVEL)


@pytest.fixture
def alice(db):
    return create_user(db, "alice", password="hunter2", user_level=10)


@pytest.fixture
def bob(db):
    return create_user(db, "bob", password="hunter2", user_level=10)


def _console(lane, sysop, channel, inputs, *, hub=None):
    """The channel's console screen (or the one that creates it)."""
    session = ConsoleSession(inputs)
    asyncio.run(admin_chat._channel_screen(session, lane, sysop, existing=channel, chat_hub=hub))
    return session


def _text(session) -> str:
    return strip_ansi("".join(session.written))


# -- who may come in ----------------------------------------------------------


def test_a_sysop_enters_a_members_only_channel_without_joining_its_list(db, sysop, alice):
    channel = create_channel(db, "vip", creator=sysop, members_only=True)
    assert chat_flow._authorize_channel_entry(db, channel, sysop) == (True, None)
    assert chat_flow._authorize_channel_entry(db, channel, alice)[0] is False
    assert list_members(db, channel) == []


def test_a_manager_of_its_members_enters_but_another_moderator_does_not(db, sysop, alice, bob):
    channel = create_channel(db, "vip", creator=sysop, members_only=True)
    for user, permission in ((alice, ChannelPermission.MANAGE_MEMBERS), (bob, ChannelPermission.MODERATE)):
        grant_permissions(
            db, user, object_type="channel", object_id=channel.id, permissions=permission, granted_by=sysop,
        )
    assert chat_flow._authorize_channel_entry(db, channel, alice) == (True, None)
    assert chat_flow._authorize_channel_entry(db, channel, bob)[0] is False
    assert list_members(db, channel) == []


def test_a_manager_still_has_to_meet_the_other_gates(db, sysop, alice):
    channel = create_channel(db, "vip", creator=sysop, members_only=True, min_level=50)
    grant_permissions(
        db, alice, object_type="channel", object_id=channel.id,
        permissions=ChannelPermission.MANAGE_MEMBERS, granted_by=sysop,
    )
    assert chat_flow._authorize_channel_entry(db, channel, alice)[0] is False


def test_an_invited_manager_accepts_the_invitation_on_entering(db, sysop, alice):
    channel = create_channel(db, "vip", creator=sysop, members_only=True)
    grant_permissions(
        db, alice, object_type="channel", object_id=channel.id,
        permissions=ChannelPermission.MANAGE_MEMBERS, granted_by=sysop,
    )
    create_invitation(db, channel, alice, invited_by=sysop)
    assert chat_flow._authorize_channel_entry(db, channel, alice) == (True, None)
    assert is_member(db, channel, alice)


def test_everyone_inside_sees_the_sysop_come_in(db, lane, sysop, alice):
    channel = create_channel(db, "vip", creator=sysop, members_only=True)
    add_member(db, channel, alice, granted_by=sysop)
    hub = ChatHub()
    inside = ChatSession([])

    async def scenario():
        member = await _enter(lane, hub, channel, alice, inside)
        assert await lane.run(chat_flow._authorize_channel_entry, channel, sysop) == (True, None)
        visitor = await _enter(lane, hub, channel, sysop, ChatSession([]))
        while "sysop has joined" not in _text(inside):
            await asyncio.sleep(0.01)
        for task in (visitor, member):
            task.cancel()
        await asyncio.gather(visitor, member, return_exceptions=True)

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))

    assert "sysop has joined the channel" in _text(inside)
    assert [m.username for m in list_members(db, channel)] == ["alice"]


def test_the_level_change_preview_knows_a_sysop_may_enter(db, sysop, alice):
    create_channel(db, "vip", creator=sysop, members_only=True, min_level=50)
    gained = account_level_change(db, alice, SYSOP_LEVEL).gained
    assert "vip" in {gate.name for gate in gained}


# -- the console's member list --------------------------------------------------


def test_creating_a_members_only_channel_opens_its_empty_list_and_admits_the_first_member(db, lane, sysop, alice):
    """The issue's own case: without ever switching the setting off."""
    fields = [spec.key for spec in admin_chat._channel_field_specs(actor=sysop)]
    number = f"{fields.index('members_only') + 1:02d}"
    session = _console(
        lane, sysop, None,
        # Name, Members-only: yes, [S]ave -> its member list: [A]dd, the
        # first account (alice), [B]ack.
        ["0", "1", "vip", *number, "y", "s", "a", "0", "1", "b"],
    )

    channel = get_channel_by_name(db, "vip")
    assert channel.members_only
    assert "nobody is on its list" in " ".join(_text(session).split())
    assert [m.username for m in list_members(db, channel)] == ["alice"]
    assert chat_flow._authorize_channel_entry(db, channel, alice) == (True, None)


def test_switching_to_members_only_with_nobody_listed_opens_the_list(db, lane, sysop):
    channel = create_channel(db, "vip", creator=sysop)
    number = f"{[s.key for s in admin_chat._channel_field_specs(actor=sysop)].index('members_only') + 1:02d}"
    session = _console(lane, sysop, channel, [*number, "y", "s", "b", "b"])
    assert "nobody is on its list" in " ".join(_text(session).split())
    assert list_channels(db)[0].members_only


def test_switching_to_members_only_with_members_listed_stays_on_the_channel(db, lane, sysop, alice):
    channel = create_channel(db, "vip", creator=sysop)
    add_member(db, channel, alice, granted_by=sysop)
    number = f"{[s.key for s in admin_chat._channel_field_specs(actor=sysop)].index('members_only') + 1:02d}"
    session = _console(lane, sysop, channel, [*number, "y", "s", "b"])
    assert "nobody is on its list" not in " ".join(_text(session).split())


def test_the_list_shows_members_and_open_invitations(db, lane, sysop, alice, bob):
    channel = create_channel(db, "vip", creator=sysop, members_only=True)
    add_member(db, channel, alice, granted_by=sysop)
    create_invitation(db, channel, bob, invited_by=sysop)
    text = _text(_console(lane, sysop, channel, ["e", "b", "b"]))
    assert "alice" in text and "member since" in text and "added by sysop" in text
    assert "bob" in text and "invited by sysop" in text


def test_a_member_added_by_an_account_since_deleted_is_still_listed(db, sysop, alice):
    second = create_user(db, "kim", password="hunter2", user_level=SYSOP_LEVEL)
    channel = create_channel(db, "ops", creator=sysop, members_only=True)
    add_member(db, channel, alice, granted_by=second)

    delete_user(db, second, deleted_by=sysop)

    [entry] = membership_entries(db, channel)
    assert (entry.username, entry.by_username) == ("alice", "kim (deleted)")


def test_an_invitation_to_someone_who_is_a_member_is_not_listed(db, sysop, alice):
    channel = create_channel(db, "vip", creator=sysop, members_only=True)
    create_invitation(db, channel, alice, invited_by=sysop)
    add_member(db, channel, alice, granted_by=sysop)
    assert [(e.username, e.invited) for e in membership_entries(db, channel)] == [("alice", False)]


def test_an_invitation_is_withdrawn_from_the_list(db, lane, sysop, bob):
    channel = create_channel(db, "vip", creator=sysop, members_only=True)
    create_invitation(db, channel, bob, invited_by=sysop)
    session = _console(lane, sysop, channel, ["e", "0", "1", "y", "b", "b"])
    assert "Withdrew bob's invitation." in _text(session)
    assert not has_pending_invitation(db, channel, bob)


@pytest.mark.parametrize("answer, listed", [("y", False), ("n", True)])
def test_a_member_is_taken_off_the_list_after_a_yes(db, lane, sysop, alice, answer, listed):
    channel = create_channel(db, "vip", creator=sysop, members_only=True)
    add_member(db, channel, alice, granted_by=sysop)
    _console(lane, sysop, channel, ["e", "0", "1", answer, "b", "b"])
    assert is_member(db, channel, alice) is listed


def test_a_member_taken_off_the_list_while_inside_is_put_out_at_once(db, lane, sysop, alice):
    channel = create_channel(db, "vip", creator=sysop, members_only=True)
    add_member(db, channel, alice, granted_by=sysop)
    hub = ChatHub()
    inside = ChatSession([])

    async def scenario():
        member = await _enter(lane, hub, channel, alice, inside)
        await admin_chat._channel_members_screen(
            ConsoleSession(["0", "1", "y", "b"]), lane, sysop, channel, chat_hub=hub,
        )
        await asyncio.wait_for(member, timeout=5)

    asyncio.run(scenario())
    assert hub.participant_count("vip") == 0
    assert "removed" in _text(inside)


@pytest.mark.parametrize("adding", [True, False])
def test_a_channel_deleted_while_its_list_is_open_is_said_to_be_gone(db, lane, sysop, alice, monkeypatch, adding):
    channel = create_channel(db, "ops", creator=sysop, members_only=True)
    add_member(db, channel, sysop if adding else alice, granted_by=sysop)

    async def _deleted_meanwhile(*args, **kwargs):
        delete_channel(db, channel, deleted_by=sysop)
        return alice if adding else True

    monkeypatch.setattr(*(
        (admin_users, "_pick_target_user") if adding else (admin_chat, "prompt_yes_no")
    ), _deleted_meanwhile)
    session = ConsoleSession(["a", "b"] if adding else ["0", "1"])
    asyncio.run(admin_chat._channel_members_screen(session, lane, sysop, channel, chat_hub=None))

    shown = _text(session) + _announced_text(session)
    assert ("Not added" if adding else "Not removed") in shown and "no longer exists" in shown


def test_a_manager_taken_off_the_list_may_stay(db, lane, sysop, alice):
    channel = create_channel(db, "vip", creator=sysop, members_only=True)
    grant_permissions(
        db, alice, object_type="channel", object_id=channel.id,
        permissions=ChannelPermission.MANAGE_MEMBERS, granted_by=sysop,
    )
    hub = ChatHub()

    async def scenario():
        manager = await _enter(lane, hub, channel, alice, ChatSession([]))
        await chat_flow.put_out_former_member(lane, hub, channel, alice)
        await asyncio.sleep(0.05)
        still_inside = not manager.done()
        manager.cancel()
        await asyncio.gather(manager, return_exceptions=True)
        return still_inside

    assert asyncio.run(scenario())
