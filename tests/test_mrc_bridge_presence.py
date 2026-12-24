"""
Issue #304 at the bridge: away state mirrored to the hub (and repeated
on reconnect) in the documented `STATUS AFK` / `IAMHERE:AWAY|ACTIVE`
forms (issue #373), the periodic STATS reading, the hub's banner, an
open room's topic stored from ROOMTOPIC and asked for with NEWTOPIC,
and the caller's own nick color in the house-style body -- against
the loopback fake hub, reusing `tests/test_mrc_bridge.py`'s fixtures.
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from netbbs.chat.channels import create_channel, get_channel_by_name
from netbbs.chat.hub import ChatHub, ParticipantId
from netbbs.chat.presence import PresenceRegistry
from netbbs.chat.scrollback import record_message
from netbbs.mrc.bridge import MrcNotice, MrcState, MrcStatus
from netbbs.mrc.settings import OpenRoomSettings, save_open_room_settings, set_mrc_paused, set_mrc_room
from netbbs.net.directory_flow import _mrc_network_masthead
from netbbs.rendering.ansi import strip_ansi
from tests.mrc_fake_hub import FakeMrcHub
from tests.test_mrc_bridge import (  # noqa: F401 -- fixtures
    _connected_bridge,
    _enable,
    _wait_until,
    alice,
    db,
    lane,
    lobby,
    sysop,
)


def test_away_state_is_mirrored_and_repeated_on_reconnect(db, lane, lobby, alice):
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        hub.join(lobby.name, ParticipantId("alice", 1))
        presence = PresenceRegistry()
        presence.enter("alice")
        # A slow keepalive: at the fixtures' 0.2 s it alone fills the
        # node-wide send allowance, and this test is about the away
        # packets, not the heartbeat.
        bridge = await _connected_bridge(db, lane, hub, fake, presence=presence, keepalive_interval_seconds=2.0)
        try:
            await fake.wait_for(lambda p: p.body == "NEWROOM::lobby")
            # Not announced: nothing goes out for bob.
            assert await bridge.local_away("bob", "away") is False
            presence.set_away("alice", "gone fishing")
            assert await bridge.local_away("alice", "gone fishing") is False
            afk = await fake.wait_for(lambda p: p.body == "STATUS AFK gone fishing")
            assert (afk.from_user, afk.to_user, afk.to_room) == ("alice", "SERVER", "lobby")
            await fake.wait_for(lambda p: p.body == "IAMHERE:AWAY" and p.from_user == "alice")
            await _wait_until(lambda: fake.afk.get(("my_board", "alice")) == "gone fishing")
            assert ("my_board", "bob") not in fake.afk
            # A reconnect re-announces and repeats the away state -- read
            # from the presence registry, the one place it lives.
            await fake.drop_clients()
            await _wait_until(lambda: bridge.state is not MrcState.CONNECTED)
            await _wait_until(lambda: bridge.state is MrcState.CONNECTED, timeout=3.0)
            await _wait_until(lambda: len(fake.packets(body_prefix="STATUS AFK gone fishing")) >= 2, timeout=3.0)
            # Back: reported as activity (the spec names no verb that
            # clears AFK; the hub decides).
            presence.clear_away("alice")
            await bridge.local_away("alice", None)
            await fake.wait_for(lambda p: p.body == "IAMHERE:ACTIVE" and p.from_user == "alice")
            await _wait_until(lambda: fake.activity.get(("my_board", "alice")) == "ACTIVE")
            # Too long or decorated: bounded to the spec's 55 characters
            # and sanitized, and the caller is told it was cut.
            long_message = "|12busy " + "x" * 200
            presence.set_away("alice", long_message)
            assert await bridge.local_away("alice", long_message) is True
            sent = await fake.wait_for(lambda p: p.body.startswith("STATUS AFK busy"))
            assert len(sent.body) == len("STATUS AFK ") + 55 and "|12" not in sent.body
            # The account's final session leaving clears the registry's
            # away state; a later announcement sends no stale AFK.
            presence.leave("alice")
            assert not presence.is_away("alice")
            hub.leave(lobby.name, ParticipantId("alice", 1))
            await bridge.local_leave(lobby, "alice")
            await fake.wait_for(lambda p: p.body == "LOGOFF")
            count_before = len(fake.packets(body_prefix="STATUS AFK"))
            presence.enter("alice")
            hub.join(lobby.name, ParticipantId("alice", 2))
            await bridge.local_join(lobby, "alice")
            await _wait_until(lambda: len(fake.packets(body_prefix="NEWROOM::lobby")) >= 3, timeout=3.0)
            await asyncio.sleep(0.2)
            assert len(fake.packets(body_prefix="STATUS AFK")) == count_before
            # Nothing the spec does not define ever went out.
            assert fake.unknown_commands == []
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_stats_are_read_periodically_and_shown_only_when_asked(db, lane, lobby, alice):
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        fake.users[("other", "bob")] = "garden"
        hub = ChatHub()
        queue = hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            await fake.wait_for(lambda p: p.body == "STATS")
            await _wait_until(lambda: bridge.status().network_users == 2)
            status = bridge.status()
            assert (status.network_bbses, status.network_rooms, status.network_users) == (2, 2, 2)
            assert status.network_summary == "2 users on 2 boards"
            assert status.network_stats_age_seconds is not None and status.network_stats_age_seconds < 5
            # The bridge's own ask is parsed, not shown; the caller's is shown.
            await asyncio.sleep(0.05)
            while not queue.empty():
                item = queue.get_nowait()
                assert not (isinstance(item, MrcNotice) and item.text.startswith("STATS:")), item
            assert bridge.send_hub_command(lobby, "alice", "STATS") is None
            notice = await asyncio.wait_for(queue.get(), timeout=2)
            while not (isinstance(notice, MrcNotice) and notice.kind == "reply"):
                notice = await asyncio.wait_for(queue.get(), timeout=2)
            assert notice.text == "STATS:2 2 2 1"
            assert status.network_activity == 1 and status.network_activity_label == "low activity"
            # The banner the hub pushed on connect is remembered.
            assert bridge.banner_lines() == ["|14Welcome to the fake hub"]
            # An unparseable STATS keeps the raw line for the status screen.
            await fake.send_line("SERVER~~~alice~~~STATS:lots of people~")
            await _wait_until(lambda: bridge.status().network_users is None)
            assert bridge.status().network_stats_raw == "lots of people"
            assert bridge.status().network_summary is None
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_open_room_topics_come_from_the_hub_and_go_to_it(db, lane, lobby, alice, sysop):
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        save_open_room_settings(db, OpenRoomSettings(enabled=True))
        hub = ChatHub()
        hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            garden = (await bridge.open_room("garden", "alice")).channel
            hub.join(garden.name, ParticipantId("carol", 2))
            await bridge.local_join(garden, "carol")
            await fake.wait_for(lambda p: p.body == "NEWROOM::garden")
            # Inbound: stored on the open room, not on the mapped channel.
            await fake.send_line("SERVER~~~CLIENT~~~ROOMTOPIC:garden:|14be |15excellent~")
            await _wait_until(lambda: get_channel_by_name(db, "mrc:garden").topic == "be excellent")
            await fake.send_line("SERVER~~~CLIENT~~~ROOMTOPIC:lobby:not yours~")
            await asyncio.sleep(0.1)
            assert get_channel_by_name(db, lobby.name).topic is None
            # Outbound: NEWTOPIC as the caller, the hub decides.
            assert bridge.send_topic(garden, "carol", "hello there") is None
            sent = await fake.wait_for(lambda p: p.body == "NEWTOPIC:garden:hello there")
            assert sent.from_user == "carol"
            await _wait_until(lambda: get_channel_by_name(db, "mrc:garden").topic == "hello there")
            assert bridge.send_topic(lobby, "alice", "x" * 56) == "that topic is longer than MRC allows (55 characters)"
            assert bridge.send_topic(garden, "carol", "y" * 55) is None
            # Passwords: 20 for the identity commands, 32 for a room (issue #376).
            assert bridge.send_secret_command(lobby, "alice", "IDENTIFY", "p" * 21) == "that password is longer than MRC allows (20 characters)"
            assert bridge.send_secret_command(lobby, "alice", "ROOMPASS", "p" * 33) == "that password is longer than MRC allows (32 characters)"
            assert bridge.send_secret_command(lobby, "alice", "ROOMPASS", "p" * 32) is None
            assert bridge.send_topic(garden, "zed", "hi") == "you aren't announced to the hub yet"
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_the_callers_nick_color_is_read_once_and_worn_on_the_wire(db, lane, lobby, alice):
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        hub.join(lobby.name, ParticipantId("alice", 1))
        asked: list[str] = []

        def _color(db_, username):
            asked.append(username)
            return 12 if username == "alice" else 14

        bridge = await _connected_bridge(db, lane, hub, fake, load_nick_color=_color)
        try:
            await fake.wait_for(lambda p: p.body == "NEWROOM::lobby")
            recorded = record_message(db, lobby, kind="message", author_label="alice", author_fingerprint=None, body="hi")
            assert await bridge.local_message(lobby, recorded) == (True, False)
            chat = await fake.wait_for(lambda p: p.to_user == "" and p.body.endswith(" hi"))
            assert chat.body == "|08<|12alice|08>|16|07 hi"
            assert asked == ["alice"]
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("held_up", ["optin", "lastseen"])
def test_a_tick_while_a_caller_enters_keeps_what_was_read_for_them(db, lane, lobby, alice, held_up):
    """The keepalive tick drops the Profile choices of everyone announced
    nowhere, and a caller on their way in is not announced yet."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        reading, go_on = threading.Event(), threading.Event()

        def load(name, value):
            def read(db_, username):
                if name == held_up:
                    reading.set()
                    assert go_on.wait(30)
                return value
            return read

        bridge = await _connected_bridge(
            db, lane, hub, fake, keepalive_interval_seconds=3600, load_nick_color=load("color", 12),
            load_private_optin=load("optin", True), load_lastseen=load("lastseen", True),
        )
        try:
            hub.join(lobby.name, ParticipantId("alice", 1))
            entering = asyncio.create_task(bridge.local_join(lobby, "alice"))
            await asyncio.to_thread(reading.wait, 30)
            bridge._prune_caller_caches()
            go_on.set()
            await entering
            recorded = record_message(db, lobby, kind="message", author_label="alice", author_fingerprint=None, body="one")
            await bridge.local_message(lobby, recorded)
            assert (await fake.wait_for(lambda p: p.body.endswith(" one"))).body.startswith("|08<|12alice")
            assert bridge._private_optin["alice"] is True
            assert bridge._lastseen_recorded["alice"] is True
        finally:
            go_on.set()
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_a_caller_who_leaves_during_a_read_is_read_afresh_next_time(db, lane, lobby, alice):
    """A tick reads again what failed before. If the caller leaves meanwhile,
    what was known of them is not put back: they may change it before they
    return."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        profile, failing = {"color": 12, "optin": True}, [True]
        reading, go_on = threading.Event(), threading.Event()

        def optin(db_, username):
            value = profile["optin"]
            if failing:
                failing.pop()
                raise OSError("busy")
            reading.set()
            assert go_on.wait(30)
            return value

        bridge = await _connected_bridge(
            db, lane, hub, fake, keepalive_interval_seconds=3600, load_nick_color=lambda db_, username: profile["color"],
            load_private_optin=optin, load_lastseen=lambda db_, username: True,
        )
        try:
            hub.join(lobby.name, ParticipantId("alice", 1))
            await bridge.local_join(lobby, "alice")
            assert "alice" not in bridge._private_optin
            tick = asyncio.create_task(bridge._reconcile_announced(notify=True))
            await asyncio.to_thread(reading.wait, 30)
            hub.leave(lobby.name, ParticipantId("alice", 1))
            await bridge.local_leave(lobby, "alice")
            profile.update(color=9, optin=False)
            hub.join(lobby.name, ParticipantId("alice", 2))
            entering = asyncio.create_task(bridge.local_join(lobby, "alice"))
            await asyncio.sleep(0)
            go_on.set()
            await asyncio.gather(tick, entering)
            assert (bridge._nick_colors["alice"], bridge._private_optin["alice"]) == (9, False)
            assert bridge._profile_reads == {}
        finally:
            go_on.set()
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


class _HeldProfile:
    """alice's Profile, whose n-th read of one choice waits until let go."""

    def __init__(self, hold: str, nth: int, *, optin_fails_once: bool = False) -> None:
        self.now = {"color": 12, "optin": True, "lastseen": True}
        self._hold, self._fails, self._counts = (hold, nth), optin_fails_once, dict.fromkeys(self.now, 0)
        self.reading, self.go_on = threading.Event(), threading.Event()

    def _loader(self, choice: str):
        def read(db_, username):
            self._counts[choice] += 1
            value = self.now[choice]
            if choice == "optin" and self._fails and self._counts[choice] == 1:
                raise OSError("busy")
            if (choice, self._counts[choice]) == self._hold:
                self.reading.set()
                assert self.go_on.wait(30)
            return value
        return read

    def loaders(self) -> dict:
        return {
            "load_nick_color": self._loader("color"), "load_private_optin": self._loader("optin"),
            "load_lastseen": self._loader("lastseen"),
        }

    def change(self) -> None:
        self.now.update(color=9, optin=False, lastseen=False)


def _known_of(bridge, username):
    return tuple(cache.get(username) for cache in (bridge._nick_colors, bridge._private_optin, bridge._lastseen_recorded))


def test_a_read_begun_before_the_caller_was_announced_ends_with_their_visit(db, lane, lobby, alice):
    """A tick reads alice while she enters. She is announced, leaves, changes
    her Profile and returns, all before the tick's read ends."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub, profile = ChatHub(), _HeldProfile("lastseen", 2)
        bridge = await _connected_bridge(db, lane, hub, fake, keepalive_interval_seconds=3600, **profile.loaders())
        try:
            hub.join(lobby.name, ParticipantId("alice", 1))
            entering = asyncio.create_task(bridge.local_join(lobby, "alice"))
            await asyncio.sleep(0)
            tick = asyncio.create_task(bridge._reconcile_announced(notify=True))
            assert await asyncio.to_thread(profile.reading.wait, 30)
            await entering
            assert _known_of(bridge, "alice") == (12, True, True)
            hub.leave(lobby.name, ParticipantId("alice", 1))
            await bridge.local_leave(lobby, "alice")
            profile.change()
            hub.join(lobby.name, ParticipantId("alice", 2))
            returning = asyncio.create_task(bridge.local_join(lobby, "alice"))
            await asyncio.sleep(0)
            profile.go_on.set()
            await asyncio.gather(tick, returning)
            assert _known_of(bridge, "alice") == (9, False, False)
            assert bridge._profile_reads == {}
        finally:
            profile.go_on.set()
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_nothing_is_kept_of_a_caller_who_left_during_a_read(db, lane, lobby, alice):
    """The opt-in could not be read at the entry, so a private message reads
    it again, and the caller leaves meanwhile."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub, profile = ChatHub(), _HeldProfile("optin", 2, optin_fails_once=True)
        bridge = await _connected_bridge(db, lane, hub, fake, keepalive_interval_seconds=3600, **profile.loaders())
        try:
            hub.join(lobby.name, ParticipantId("alice", 1))
            await bridge.local_join(lobby, "alice")
            sending = asyncio.create_task(bridge.send_private(lobby, "alice", "bob", "hi"))
            assert await asyncio.to_thread(profile.reading.wait, 30)
            hub.leave(lobby.name, ParticipantId("alice", 1))
            await bridge.local_leave(lobby, "alice")
            profile.go_on.set()
            await sending
            assert _known_of(bridge, "alice") == (None, None, None)
            profile.change()
            hub.join(lobby.name, ParticipantId("alice", 2))
            await bridge.local_join(lobby, "alice")
            assert _known_of(bridge, "alice") == (9, False, False)
        finally:
            profile.go_on.set()
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_a_caller_who_leaves_before_being_announced_is_not_announced(db, lane, lobby, alice):
    """Otherwise the network would list someone who is gone."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub, profile = ChatHub(), _HeldProfile("optin", 1)
        bridge = await _connected_bridge(db, lane, hub, fake, keepalive_interval_seconds=3600, **profile.loaders())
        try:
            hub.join(lobby.name, ParticipantId("alice", 1))
            tick = asyncio.create_task(bridge._reconcile_announced(notify=True))
            assert await asyncio.to_thread(profile.reading.wait, 30)
            hub.leave(lobby.name, ParticipantId("alice", 1))
            await bridge.local_leave(lobby, "alice")
            profile.go_on.set()
            await tick
            await fake.caught_up()
            assert fake.packets(body_prefix="NEWROOM") == []
            assert _known_of(bridge, "alice") == (None, None, None)
        finally:
            profile.go_on.set()
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("ended", ["link", "mapping", "last other caller"])
def test_a_line_survives_what_ends_while_its_writer_is_read(db, lane, lobby, alice, ended):
    """alice writes in a channel she isn't announced in yet. Meanwhile the
    link or the mapping goes, or the only announced caller leaves."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub, profile = ChatHub(), _HeldProfile("optin", 2)
        bridge = await _connected_bridge(db, lane, hub, fake, keepalive_interval_seconds=3600, **profile.loaders())

        def rooms_of_alice():
            return [p for p in fake.packets(body_prefix="NEWROOM") if p.from_user == "alice"]

        try:
            hub.join(lobby.name, ParticipantId("bob", 1))
            await bridge.local_join(lobby, "bob")
            hub.join(lobby.name, ParticipantId("alice", 1))
            line = record_message(db, lobby, kind="message", author_label="alice", author_fingerprint=None, body="hi")
            writing = asyncio.create_task(bridge.local_message(lobby, line))
            assert await asyncio.to_thread(profile.reading.wait, 30)
            if ended == "link":
                await fake.drop_clients()
                await _wait_until(lambda: bridge.state is not MrcState.CONNECTED)
            elif ended == "mapping":
                bridge._forget_mapping(bridge.mapping_for(lobby))
            else:
                hub.leave(lobby.name, ParticipantId("bob", 1))
                await bridge.local_leave(lobby, "bob")
            profile.go_on.set()
            relayed = await writing
            if ended == "last other caller":
                assert relayed == (True, False)
                await fake.wait_for(lambda p: p.from_user == "alice" and p.body.endswith(" hi"))
            elif ended == "mapping":
                assert relayed == (False, False)
                await fake.caught_up()
                assert rooms_of_alice() == []
            else:
                # Announced on the next connection, not taken for announced already.
                await _wait_until(rooms_of_alice, timeout=10.0)
        finally:
            profile.go_on.set()
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("channels", [1, 2])
def test_a_new_mapping_is_told_even_if_the_link_drops_meanwhile(db, lane, lobby, alice, sysop, channels):
    """alice is inside when a channel is mapped, and the link drops while her
    Profile is read. The next connection owes her the notice."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        hub, profile = ChatHub(), _HeldProfile("optin", 1)
        bridge = await _connected_bridge(db, lane, hub, fake, keepalive_interval_seconds=3600, **profile.loaders())
        try:
            mapped = [lobby, create_channel(db, "other", creator=sysop)][:channels]
            queues = [hub.join(channel.name, ParticipantId("alice", at)) for at, channel in enumerate(mapped)]
            for channel in mapped:
                set_mrc_room(db, channel, channel.name)
            mapping = asyncio.create_task(bridge.refresh_channel_mappings())
            assert await asyncio.to_thread(profile.reading.wait, 30)
            await fake.drop_clients()
            await _wait_until(lambda: bridge.state is not MrcState.CONNECTED)
            profile.go_on.set()
            await mapping
            told = [strip_ansi(str(await asyncio.wait_for(queue.get(), timeout=10))) for queue in queues]
            await fake.wait_for(lambda p: p.body.startswith("NEWROOM:") and p.from_user == "alice")
            await fake.caught_up()
            assert sum("now bridged to MRC room" in text for text in told) == 1, told
            assert sum("Your MRC identity is already in" in text for text in told) == channels - 1, told
            assert all(queue.empty() for queue in queues)
        finally:
            profile.go_on.set()
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_only_those_still_owed_the_notice_get_it_after_a_dropped_link(db, lane, lobby, alice, sysop):
    """carol's channel was bridged all along. Two more are mapped, alice is
    told in the first, and the link drops while bob is read in the second."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        old, other = (create_channel(db, name, creator=sysop) for name in ("old", "other"))
        set_mrc_room(db, old, "old")
        hub, reading, go_on = ChatHub(), threading.Event(), threading.Event()

        def optin(db_, username):
            if username == "bob" and not reading.is_set():
                reading.set()
                assert go_on.wait(30)
            return True

        bridge = await _connected_bridge(db, lane, hub, fake, keepalive_interval_seconds=3600, load_private_optin=optin)
        try:
            inside = {name: hub.join(channel.name, ParticipantId(name, 1))
                      for name, channel in (("carol", old), ("alice", lobby), ("bob", other))}
            await bridge.local_join(old, "carol")
            for channel in (lobby, other):
                set_mrc_room(db, channel, channel.name)
            mapping = asyncio.create_task(bridge.refresh_channel_mappings())
            assert await asyncio.to_thread(reading.wait, 30)
            assert "now bridged" in str(await asyncio.wait_for(inside["alice"].get(), timeout=10))
            await fake.drop_clients()
            await _wait_until(lambda: bridge.state is not MrcState.CONNECTED)
            go_on.set()
            await mapping
            assert "now bridged" in str(await asyncio.wait_for(inside["bob"].get(), timeout=10))
            for name in inside:
                await _wait_until(lambda: any(name in nicks for nicks in bridge._announced.values()), timeout=10)
            await fake.caught_up()
            assert [name for name, queue in inside.items() if not queue.empty()] == []
            assert bridge._notice_owed == set()
        finally:
            go_on.set()
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("told_by", ["leaving", "the join banner", "the notice", "the notice, not a second session's banner"])
def test_the_notice_of_a_new_mapping_comes_once_and_names_the_room(db, lane, lobby, alice, sysop, told_by):
    """alice and bob are inside two channels when both are mapped. While bob
    is read, alice leaves for good, or leaves and comes back (the join banner
    tells her then), or stays while her channel gets another room, or stays
    while a second session of hers enters."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        other = create_channel(db, "other", creator=sysop)
        hub, reading, go_on = ChatHub(), threading.Event(), threading.Event()

        def optin(db_, username):
            if username == "bob" and not reading.is_set():
                reading.set()
                assert go_on.wait(30)
            return True

        bridge = await _connected_bridge(db, lane, hub, fake, keepalive_interval_seconds=3600, load_private_optin=optin)
        try:
            hub.join(lobby.name, ParticipantId("bob", 1))
            queue = hub.join(other.name, ParticipantId("alice", 1))
            for channel in (lobby, other):
                set_mrc_room(db, channel, channel.name)
            tasks = [asyncio.create_task(bridge.refresh_channel_mappings())]
            assert await asyncio.to_thread(reading.wait, 30)
            assert (other.id, "alice") in bridge._notice_owed
            if told_by == "the notice":
                set_mrc_room(db, other, "elsewhere")
                bridge._apply_mappings(bridge._load_mappings(db))
            elif told_by.startswith("the notice"):
                hub.join(other.name, ParticipantId("alice", 2))
                tasks.append(asyncio.create_task(bridge.local_join(other, "alice")))
                await asyncio.sleep(0)
            else:
                hub.leave(other.name, ParticipantId("alice", 1))
                await bridge.local_leave(other, "alice")
                assert (other.id, "alice") not in bridge._notice_owed
            if told_by == "the join banner":
                bridge._notice_owed.add((other.id, "alice"))  # a tick between her entry and the banner
                queue = hub.join(other.name, ParticipantId("alice", 2))
                tasks.append(asyncio.create_task(bridge.local_join(other, "alice")))
                await asyncio.sleep(0)
            go_on.set()
            await asyncio.gather(*tasks)
            await bridge.refresh_channel_mappings()
            told = []
            while not queue.empty():
                told.append(strip_ansi(str(queue.get_nowait())))
            assert len(told) == told_by.startswith("the notice"), told
            room = "elsewhere" if told_by == "the notice" else "other"
            assert all(f"now bridged to MRC room #{room}" in text for text in told), told
            assert bridge._notice_owed == set()
        finally:
            go_on.set()
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_a_paused_channel_does_not_keep_a_visit_going(db, lane, lobby, alice, sysop):
    """Nobody is announced from a paused channel, so what is read there would
    outlast the visit."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        paused = create_channel(db, "paused", creator=sysop)
        for channel in (lobby, paused):
            set_mrc_room(db, channel, channel.name)
        set_mrc_paused(db, paused, True)
        hub, profile = ChatHub(), _HeldProfile("optin", 1)
        bridge = await _connected_bridge(db, lane, hub, fake, keepalive_interval_seconds=3600, **profile.loaders())
        try:
            hub.join(paused.name, ParticipantId("alice", 1))
            hub.join(lobby.name, ParticipantId("alice", 2))
            tick = asyncio.create_task(bridge._reconcile_announced(notify=True))
            assert await asyncio.to_thread(profile.reading.wait, 30)
            hub.leave(lobby.name, ParticipantId("alice", 2))
            await bridge.local_leave(lobby, "alice")
            profile.go_on.set()
            await tick
            hub.leave(paused.name, ParticipantId("alice", 1))
            await bridge.local_leave(paused, "alice")
            assert _known_of(bridge, "alice") == (None, None, None)
        finally:
            profile.go_on.set()
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_nick_color_is_reread_after_the_caller_leaves(db, lane, lobby, alice):
    """Review of #306: "applies the next time you enter" means the next
    announcement after the account's last MRC room, not a bridge restart."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        colors = {"alice": 12}

        def _color(db_, username):
            return colors.get(username, 14)

        bridge = await _connected_bridge(db, lane, hub, fake, load_nick_color=_color)
        try:
            hub.join(lobby.name, ParticipantId("alice", 1))
            await bridge.local_join(lobby, "alice")
            await fake.wait_for(lambda p: p.body == "NEWROOM::lobby")
            colors["alice"] = 9  # changed on the Profile while inside
            recorded = record_message(db, lobby, kind="message", author_label="alice", author_fingerprint=None, body="one")
            await bridge.local_message(lobby, recorded)
            first = await fake.wait_for(lambda p: p.body.endswith(" one"))
            assert first.body.startswith("|08<|12alice")  # still the color read at entry
            hub.leave(lobby.name, ParticipantId("alice", 1))
            await bridge.local_leave(lobby, "alice")
            await fake.wait_for(lambda p: p.body == "LOGOFF")
            hub.join(lobby.name, ParticipantId("alice", 2))
            await bridge.local_join(lobby, "alice")
            recorded = record_message(db, lobby, kind="message", author_label="alice", author_fingerprint=None, body="two")
            await bridge.local_message(lobby, recorded)
            second = await fake.wait_for(lambda p: p.body.endswith(" two"))
            assert second.body.startswith("|08<|09alice")
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_banner_belongs_to_a_connection_and_stats_to_a_hub(db, lane, lobby, alice):
    """Review of #306: a reconnect must not stack banner lines, and a
    settings reload must not carry the previous hub's population."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            await _wait_until(lambda: bridge.banner_lines() == ["|14Welcome to the fake hub"])
            await _wait_until(lambda: bridge.status().network_users is not None)
            await fake.drop_clients()
            await _wait_until(lambda: bridge.state is not MrcState.CONNECTED)
            await _wait_until(lambda: bridge.state is MrcState.CONNECTED, timeout=3.0)
            await _wait_until(lambda: len(fake.packets(body_prefix="NEWROOM::lobby")) >= 2, timeout=3.0)
            await asyncio.sleep(0.1)
            assert bridge.banner_lines() == ["|14Welcome to the fake hub"]
            assert bridge.status().network_users is not None  # same hub: kept across the reconnect
            await bridge.reload_settings()
            assert bridge.status().network_users is None and bridge.status().network_summary is None
            await _wait_until(lambda: bridge.state is MrcState.CONNECTED, timeout=3.0)
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_who_online_masthead_reads_the_network_size():
    class _Bridge:
        def __init__(self, status):
            self._status = status

        def status(self):
            return self._status

    class _Controls:
        def __init__(self, bridge):
            self.mrc_bridge = bridge

    base = dict(
        state=MrcState.CONNECTED, enabled=True, host="h", port=1, tls=False, site_name="s",
        connected_since=None, last_error=None, attempts=1, bridged_channels=0, participants=0,
        dropped_outbound=0, dropped_inbound=0,
    )
    known = MrcStatus(**base, network_bbses=12, network_rooms=5, network_users=41, network_stats_age_seconds=200.0)
    assert strip_ansi(_mrc_network_masthead(_Controls(_Bridge(known)))) == "MRC: 41 users on 12 boards (as of 3 min ago)"
    fresh = MrcStatus(**base, network_bbses=1, network_rooms=1, network_users=1, network_stats_age_seconds=10.0)
    assert strip_ansi(_mrc_network_masthead(_Controls(_Bridge(fresh)))) == "MRC: 1 user on 1 board (just now)"
    assert _mrc_network_masthead(_Controls(_Bridge(MrcStatus(**base)))) == ""
    assert _mrc_network_masthead(_Controls(_Bridge(MrcStatus(**{**base, "enabled": False}, network_users=3, network_bbses=1)))) == ""
    assert _mrc_network_masthead(_Controls(None)) == ""


def test_the_keepalive_carries_the_activity_extension(db, lane, lobby, alice):
    """Issue #373: the per-minute IAMHERE reports AWAY or ACTIVE from the
    presence registry, the documented form (MRCDoc rev 1.26)."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        hub.join(lobby.name, ParticipantId("alice", 1))
        presence = PresenceRegistry()
        presence.enter("alice")
        bridge = await _connected_bridge(db, lane, hub, fake, presence=presence, keepalive_interval_seconds=0.3)
        try:
            await fake.wait_for(lambda p: p.body == "IAMHERE:ACTIVE" and p.from_user == "alice")
            presence.set_away("alice", "tea")
            await fake.wait_for(lambda p: p.body == "IAMHERE:AWAY" and p.from_user == "alice")
            await _wait_until(lambda: fake.activity.get(("my_board", "alice")) == "AWAY")
            presence.clear_away("alice")
            await _wait_until(lambda: fake.activity.get(("my_board", "alice")) == "ACTIVE", timeout=3.0)
            assert not [p for p in fake.received if p.body == "IAMHERE"] and fake.unknown_commands == []
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_notify_reaches_every_bridged_channel_and_handles_show_spaces(db, lane, lobby, alice):
    """Issue #378: a hub NOTIFY is shown like a banner but not kept; an
    inbound handle is displayed with underscores as spaces."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        queue = hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            await fake.wait_for(lambda p: p.body == "NEWROOM::lobby")
            await fake.send_line("SERVER~~~CLIENT~~~NOTIFY:Maintenance at |12midnight~")
            item = await asyncio.wait_for(queue.get(), timeout=2)
            while not isinstance(item, MrcNotice) or "Maintenance" not in item.text:
                item = await asyncio.wait_for(queue.get(), timeout=2)
            assert item.text == "Maintenance at |12midnight"
            assert bridge.banner_lines() == ["|14Welcome to the fake hub"]  # not remembered as a banner
            await fake.send_line("Some_User~Other~lobby~~~lobby~|03<|11Some_User|03>|16|07 hello~")
            from netbbs.chat.scrollback import get_scrollback
            await _wait_until(lambda: any("hello" in m.body for m in get_scrollback(db, lobby)))
            recorded = [m for m in get_scrollback(db, lobby) if "hello" in m.body][0]
            assert recorded.author_label == "Some User@Other (MRC)"
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_the_lastseen_opt_out_is_sent_on_announcement(db, lane, lobby, alice):
    """Issue #378: `STATUS LASTSEEN OFF` for a caller who turned the
    Profile switch off; nothing for the default."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        recorded: dict = {"alice": None}
        # A slow keepalive: its reconciliation would race the scripted
        # leave/re-enter below; the test is about the announcement packets.
        bridge = await _connected_bridge(
            db, lane, hub, fake, load_lastseen=lambda db_, u: recorded.get(u), keepalive_interval_seconds=5.0,
        )
        try:
            hub.join(lobby.name, ParticipantId("alice", 1))
            await bridge.local_join(lobby, "alice")
            await fake.wait_for(lambda p: p.body == "NEWROOM::lobby")
            await asyncio.sleep(0.2)
            assert not fake.packets(body_prefix="STATUS LASTSEEN")
            hub.leave(lobby.name, ParticipantId("alice", 1))
            await bridge.local_leave(lobby, "alice")
            await fake.wait_for(lambda p: p.body == "LOGOFF")
            recorded["alice"] = False
            hub.join(lobby.name, ParticipantId("alice", 2))
            await bridge.local_join(lobby, "alice")
            await fake.wait_for(lambda p: p.body == "STATUS LASTSEEN OFF" and p.from_user == "alice", timeout=3.0)
            await _wait_until(lambda: fake.lastseen.get(("my_board", "alice")) == "OFF")
            # Re-enabled: an explicit ON reaches the hub (review of #390).
            hub.leave(lobby.name, ParticipantId("alice", 2))
            await bridge.local_leave(lobby, "alice")
            await _wait_until(lambda: len(fake.packets(body_prefix="LOGOFF")) == 2, timeout=3.0)
            recorded["alice"] = True
            hub.join(lobby.name, ParticipantId("alice", 3))
            await bridge.local_join(lobby, "alice")
            await fake.wait_for(lambda p: p.body == "STATUS LASTSEEN ON" and p.from_user == "alice", timeout=3.0)
            await _wait_until(lambda: fake.lastseen.get(("my_board", "alice")) == "ON")
            assert fake.unknown_commands == []
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_a_lastseen_choice_read_late_is_applied_at_once(db, lane, lobby, alice):
    """Review of #390: the first read failed at announcement; the retry
    (here, a mapping refresh) sends the choice without a re-entry."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        failing = {"on": True}

        def _load(db_, username):
            if failing["on"]:
                raise RuntimeError("database is away")
            return False

        bridge = await _connected_bridge(db, lane, hub, fake, load_lastseen=_load)
        try:
            hub.join(lobby.name, ParticipantId("alice", 1))
            await bridge.local_join(lobby, "alice")
            await fake.wait_for(lambda p: p.body == "NEWROOM::lobby")
            await asyncio.sleep(0.2)
            assert not fake.packets(body_prefix="STATUS LASTSEEN")
            failing["on"] = False
            await bridge.refresh_channel_mappings()
            await fake.wait_for(lambda p: p.body == "STATUS LASTSEEN OFF" and p.from_user == "alice", timeout=3.0)
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())
