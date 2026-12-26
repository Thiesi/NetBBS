"""
Socket-level tests for `netbbs.mrc.bridge.MrcBridge` (issue #275)
against `tests.mrc_fake_hub.FakeMrcHub` -- a real loopback TCP hub
speaking the real tilde protocol, a real SQLite database behind a
`DatabaseLane`, and a real `ChatHub` participant queue on the
receiving end, so every assertion covers the full path from hub socket
to what a locally-connected caller would actually see.
"""

from __future__ import annotations

import asyncio
import random
import time

import pytest

from netbbs.auth.users import create_user
from netbbs.chat.channels import create_channel
from netbbs.chat.hub import ChatHub, ParticipantId
from netbbs.chat.presence import PresenceRegistry
from netbbs.chat.scrollback import ChannelMessage, get_scrollback, record_message
from netbbs.mrc.bridge import MrcBridge, MrcNotice, MrcState
from netbbs.mrc.protocol import MrcPacket
from netbbs.mrc.settings import (
    MrcSettings,
    clear_mrc_room,
    load_mrc_settings,
    save_mrc_settings,
    set_mrc_paused,
    set_mrc_room,
)
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane
from tests.mrc_fake_hub import FakeMrcHub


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
    return create_user(db, "sysop", password="hunter2", user_level=255)


@pytest.fixture
def alice(db):
    return create_user(db, "alice", password="hunter2", user_level=10)


@pytest.fixture
def lobby(db, sysop):
    return create_channel(db, "lobby", creator=sysop)


def _enable(db, hub_port: int, *, site_name: str = "My Board", tls: bool = False) -> MrcSettings:
    return save_mrc_settings(db, MrcSettings(
        enabled=True, host="127.0.0.1", port=hub_port, tls=tls, site_name=site_name, info_sysop="Thiesi",
    ))


def _bridge(hub: ChatHub, lane: DatabaseLane, **overrides) -> MrcBridge:
    kwargs = dict(
        hub=hub, lane=lane, version="5.7.0", rng=random.Random(1),
        min_backoff_seconds=0.05, max_backoff_seconds=0.2, stable_after_seconds=0.0,
        connect_timeout_seconds=2.0, keepalive_interval_seconds=0.2, per_user_interval_seconds=0.0,
    )
    kwargs.update(overrides)
    return MrcBridge(**kwargs)


async def _wait_until(predicate, *, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


async def _connected_bridge(db, lane, hub, fake, **overrides) -> MrcBridge:
    bridge = _bridge(hub, lane, **overrides)
    await bridge.start()
    await _wait_until(lambda: bridge.state is MrcState.CONNECTED)
    return bridge


async def _drop_link(bridge: MrcBridge, fake: FakeMrcHub) -> None:
    """Drop the hub's clients and return once `bridge` is seen in BACKOFF.

    The first backoff can be shorter than one `_wait_until` poll, so the
    bridge is held in it until the state has been seen, then reconnects
    as usual."""
    seen = asyncio.Event()
    backoff_sleep = bridge._backoff_sleep

    async def _held_sleep(backoff: float) -> None:
        await seen.wait()
        await backoff_sleep(backoff)

    bridge._backoff_sleep = _held_sleep
    await fake.drop_clients()
    await _wait_until(lambda: bridge.state is MrcState.BACKOFF, timeout=30.0)
    seen.set()


class _FreezableClock:
    """`time.monotonic`, until a test freezes it (issue #536).

    `MrcBridge` already takes a `clock`, but handing it a fully fake one
    from construction would stall the connection-stability timing it
    also uses that clock for. This runs real until `freeze()`, which is
    all the reply-allowance assertion needs: a token bucket that cannot
    refill while the burst is being measured.

    Without it the test depended on the steps between spending two
    tokens and sending the burst taking under 0.2 s -- `REPLY_RATE_PER_
    SECOND` is 10.0, so those two were back by then on any host slower
    than the one it was written on, the burst got its full allowance,
    and the assertion about which line carried the notice failed. It
    got *worse* when other sleeps in the suite were lengthened, which is
    how it was identified.
    """

    def __init__(self) -> None:
        self._frozen: float | None = None

    def __call__(self) -> float:
        return time.monotonic() if self._frozen is None else self._frozen

    def freeze(self) -> None:
        self._frozen = time.monotonic()

    def thaw(self) -> None:
        self._frozen = None


def test_connects_handshakes_and_announces_site_info(db, lane, lobby):
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            await fake.wait_for(lambda p: p.body.startswith("CAPABILITIES:"))
            assert fake.handshakes == ["My Board~NETBBS/" + fake.handshakes[0].split("/", 1)[1]]
            assert fake.handshakes[0].endswith("/5.7.0")  # the client's version, not the protocol's
            info = fake.packets(body_prefix="INFOSYS:")[0]
            assert (info.from_user, info.from_site, info.to_user) == ("CLIENT", "My_Board", "SERVER")
            assert info.body == "INFOSYS:Thiesi"
            alive = fake.packets(body_prefix="IMALIVE:")[0]
            assert alive.body == "IMALIVE:My Board"
            # Issue #377: pid and a timestamp the hub echoes; the real
            # capability list with the module's hash in the spec's field.
            assert alive.from_room.isdigit() and float(alive.msg_ext) > 0
            caps = fake.packets(body_prefix="CAPABILITIES:")[0]
            assert caps.body == "CAPABILITIES:MCI CTCP USERROOM GOODBYE" and len(caps.from_room) == 64
            await _wait_until(lambda: bridge.status().hub_latency_seconds is not None, timeout=5.0)
            assert 0.0 <= bridge.status().hub_latency_seconds < 5.0
            status = bridge.status()
            assert status.connected and status.attempts == 1 and status.last_error is None
            assert status.bridged_channels == 1 and status.site_name == "My Board"
            await bridge.close()
            await fake.wait_for(lambda p: p.body.startswith("SHUTDOWN"))
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_local_join_message_and_leave_reach_the_room(db, lane, lobby, alice):
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        participant = ParticipantId("alice", 1)
        hub.join(lobby.name, participant)
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            # start() reconciles against the ChatHub roster, so a caller
            # already inside the channel is announced at connect time.
            newroom = await fake.wait_for(lambda p: p.body.startswith("NEWROOM:"))
            assert (newroom.from_user, newroom.from_site, newroom.body) == ("alice", "My_Board", "NEWROOM::lobby")
            await fake.wait_for(lambda p: p.body == "USERLIST")
            await bridge.local_join(lobby, "alice")  # idempotent
            assert len(fake.packets(body_prefix="NEWROOM:")) == 1

            recorded = record_message(db, lobby, kind="message", author_label="alice", author_fingerprint=None, body="hello ~ world")
            assert await bridge.local_message(lobby, recorded) == (True, False)
            # Issue #298: the body wears the caller's handle in the network's
            # own convention, so other boards show a name, not bare text.
            chat = await fake.wait_for(lambda p: p.to_user == "" and "hello" in p.body)
            assert (chat.from_user, chat.from_site, chat.from_room, chat.to_room, chat.body) == (
                "alice", "My_Board", "lobby", "lobby", "|08<|14alice|08>|16|07 hello world",
            )
            # The hub echoed that line back; it must not be recorded twice.
            await asyncio.sleep(0.05)
            assert [m.body for m in get_scrollback(db, lobby) if m.kind == "message"] == ["hello ~ world"]

            action = record_message(db, lobby, kind="action", author_label="alice", author_fingerprint=None, body="waves")
            assert await bridge.local_message(lobby, action) == (True, False)
            await fake.wait_for(lambda p: p.body == "|15* |13alice waves")

            long_line = record_message(db, lobby, kind="message", author_label="alice", author_fingerprint=None, body=" ".join(["word"] * 200))
            # alice's per-user bucket has one token left of a burst of 3
            # -- a pasted wall of text is bounded, and the caller is told.
            relayed, truncated = await bridge.local_message(lobby, long_line)
            assert truncated is True

            # Second session of the same account: still one MRC user.
            hub.join(lobby.name, ParticipantId("alice", 2))
            hub.leave(lobby.name, participant)
            await bridge.local_leave(lobby, "alice")
            await asyncio.sleep(0.05)
            assert not fake.packets(body_prefix="LOGOFF")
            hub.leave(lobby.name, ParticipantId("alice", 2))
            await bridge.local_leave(lobby, "alice")
            logoff = await fake.wait_for(lambda p: p.body == "LOGOFF")
            assert (logoff.from_user, logoff.from_room, logoff.to_room) == ("alice", "lobby", "lobby")
            assert bridge.status().participants == 0
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_inbound_room_message_is_recorded_as_external_author(db, lane, lobby, alice):
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        queue = hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            await fake.wait_for(lambda p: p.body.startswith("NEWROOM:"))
            await fake.send_line("bob~Other~lobby~~~lobby~|07hi \x1b[31mfrom |12MRC~")
            delivered = await asyncio.wait_for(queue.get(), timeout=2)
            assert isinstance(delivered, ChannelMessage)
            assert delivered.kind == "message"
            assert delivered.author_label == "bob@Other (MRC)"
            assert delivered.author_fingerprint is None
            # Color codes survive (issue #298); the escape sequence does not.
            assert delivered.body == "|07hi from |12MRC"
            assert [m.body for m in get_scrollback(db, lobby) if m.kind == "message"] == ["|07hi from |12MRC"]

            # Unmapped room: ignored entirely.
            await fake.send_line("bob~Other~elsewhere~~~elsewhere~secret~")
            # Presence chatter and NOTME lines: ephemeral notice, not recorded.
            await fake.send_line("bob~Other~lobby~NOTME~~lobby~|07- |12bob |04has joined|08.~")
            notice = await asyncio.wait_for(queue.get(), timeout=2)
            assert isinstance(notice, MrcNotice) and notice.text == "|07- |12bob |04has joined|08."
            await fake.send_line("SERVER~~~~~lobby~*** Joining lobby: carol@Third~")
            notice = await asyncio.wait_for(queue.get(), timeout=2)
            assert notice.text == "*** Joining lobby: carol@Third" and notice.kind == "notice"
            await fake.send_line("SERVER~~~CLIENT~~~ROOMTOPIC:lobby:|15Be excellent~")
            notice = await asyncio.wait_for(queue.get(), timeout=2)
            assert notice.text == "room topic: |15Be excellent"
            assert queue.empty()
            assert len([m for m in get_scrollback(db, lobby) if m.kind == "message"]) == 1
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_paused_mapping_neither_sends_nor_records(db, lane, lobby, alice):
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        queue = hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            await fake.wait_for(lambda p: p.body.startswith("NEWROOM:"))
            set_mrc_paused(db, lobby, True)
            await bridge.refresh_channel_mappings()
            await fake.wait_for(lambda p: p.body == "LOGOFF")
            assert not bridge.is_bridged(lobby)
            assert bridge.mapping_for(lobby) is not None

            recorded = record_message(db, lobby, kind="message", author_label="alice", author_fingerprint=None, body="local only")
            assert await bridge.local_message(lobby, recorded) == (False, False)
            await fake.send_line("bob~Other~lobby~~~lobby~not for you~")
            await asyncio.sleep(0.1)
            assert queue.empty()
            assert [m.body for m in get_scrollback(db, lobby) if m.kind == "message"] == ["local only"]

            set_mrc_paused(db, lobby, False)
            await bridge.refresh_channel_mappings()
            await _wait_until(lambda: len(fake.packets(body_prefix="NEWROOM:")) == 2)
            assert bridge.is_bridged(lobby)
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_private_message_is_not_delivered_but_noticed_once(db, lane, lobby, alice):
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        queue = hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            await fake.wait_for(lambda p: p.body.startswith("NEWROOM:"))
            await fake.send_line("bob~Other~lobby~Alice~~lobby~psst secret~")
            notice = await asyncio.wait_for(queue.get(), timeout=2)
            assert isinstance(notice, str)
            assert "bob@Other tried to message you privately" in notice
            assert "secret" not in notice
            await fake.send_line("bob~Other~lobby~alice~~lobby~again~")
            await fake.send_line("bob~Other~lobby~someoneelse~~lobby~not here~")
            await asyncio.sleep(0.1)
            assert queue.empty()
            assert [m for m in get_scrollback(db, lobby) if m.kind == "message"] == []
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_malformed_and_oversized_lines_are_dropped_without_disconnecting(db, lane, lobby, alice):
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        queue = hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            await fake.wait_for(lambda p: p.body.startswith("NEWROOM:"))
            await fake.send_line("garbage without tildes")
            await fake.send_line("x" * 5000)
            await fake.send_line("bob~Other~lobby~~~lobby~" + "y" * 3000 + "~")
            await fake.send_line("bob~Other~lobby~~~lobby~still alive~")
            delivered = await asyncio.wait_for(queue.get(), timeout=2)
            assert isinstance(delivered, ChannelMessage) and delivered.body == "still alive"
            assert bridge.state is MrcState.CONNECTED
            assert bridge.status().dropped_inbound >= 2
            assert fake.connections == 1
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_ping_gets_imalive_and_keepalive_sends_iamhere(db, lane, lobby, alice):
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = await _connected_bridge(db, lane, hub, fake, keepalive_interval_seconds=0.1)
        try:
            # The connect-time IMALIVE (site info) may still be in flight
            # behind the other connect packets: let it land before counting.
            await fake.wait_for(lambda p: p.body.startswith("IMALIVE:"))
            before = len(fake.packets(body_prefix="IMALIVE:"))
            await fake.ping()
            await _wait_until(lambda: len(fake.packets(body_prefix="IMALIVE:")) >= before + 1)
            here = await fake.wait_for(lambda p: p.body == "IAMHERE")
            assert (here.from_user, here.from_room, here.to_room) == ("alice", "lobby", "lobby")
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_userlist_reply_feeds_remote_roster_minus_own_callers(db, lane, lobby, alice):
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            await fake.wait_for(lambda p: p.body == "USERLIST")
            fake.users[("other", "bob")] = "lobby"
            fake.users[("third", "carol")] = "lobby"
            fake.users[("third", "dave")] = "elsewhere"
            await fake.send_line("SERVER~~~alice~~lobby~USERLIST:alice@My_Board,Carol@third,bob@other~")
            await _wait_until(lambda: bridge.remote_roster(lobby) == ["bob@other", "Carol@third"])
            assert bridge.status().rooms == {"lobby": ("alice@My_Board", "Carol@third", "bob@other")}
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_reconnects_after_hub_drop_and_reannounces_callers(db, lane, lobby, alice):
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            await fake.wait_for(lambda p: p.body.startswith("NEWROOM:"))
            await _drop_link(bridge, fake)
            await fake.wait_for_connections(2)
            await _wait_until(lambda: bridge.state is MrcState.CONNECTED)
            await _wait_until(lambda: len(fake.packets(body_prefix="NEWROOM:")) == 2)
            assert len(fake.handshakes) == 2
            assert bridge.status().attempts == 2
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_unreachable_hub_backs_off_and_reports_the_error(db, lane, lobby):
    async def scenario():
        # Bind-then-close so the port is known to refuse connections.
        probe = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = probe.sockets[0].getsockname()[1]
        probe.close()
        await probe.wait_closed()
        _enable(db, port)
        set_mrc_room(db, lobby, "lobby")
        bridge = _bridge(ChatHub(), lane)
        await bridge.start()
        try:
            await _wait_until(lambda: bridge.status().attempts >= 2, timeout=3.0)
            status = bridge.status()
            assert status.state in (MrcState.BACKOFF, MrcState.CONNECTING)
            assert status.last_error
        finally:
            await bridge.close()
        assert bridge.state is MrcState.DISABLED
    asyncio.run(scenario())


def test_oldversion_rejection_is_fatal_until_settings_change(db, lane, lobby):
    async def scenario():
        fake = FakeMrcHub(reject_version="9.9.9")
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        bridge = _bridge(ChatHub(), lane)
        await bridge.start()
        try:
            await _wait_until(lambda: bridge.state is MrcState.ERROR)
            await asyncio.sleep(0.3)
            assert fake.connections == 1
            assert "newer MRC client version" in bridge.status().last_error
            # A SysOp "applies" settings again: one more attempt is made.
            await bridge.reload_settings()
            await fake.wait_for_connections(2)
            await _wait_until(lambda: bridge.state is MrcState.ERROR)
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_disabled_bridge_starts_nothing_and_reload_enables_it(db, lane, lobby, alice):
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        bridge = _bridge(hub, lane)
        await bridge.start()
        try:
            assert bridge.state is MrcState.DISABLED
            assert not bridge.is_bridged(lobby)
            recorded = record_message(db, lobby, kind="message", author_label="alice", author_fingerprint=None, body="x")
            assert await bridge.local_message(lobby, recorded) == (False, False)
            await asyncio.sleep(0.1)
            assert fake.connections == 0

            _enable(db, fake.port)
            await bridge.reload_settings()
            await _wait_until(lambda: bridge.state is MrcState.CONNECTED)
            assert bridge.is_bridged(lobby)

            save_mrc_settings(db, MrcSettings(**{**load_mrc_settings(db).__dict__, "enabled": False}))
            await bridge.reload_settings()
            assert bridge.state is MrcState.DISABLED
            await fake.wait_for(lambda p: p.body.startswith("SHUTDOWN"))
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_mapping_changes_announce_and_logoff_without_reconnecting(db, lane, lobby, alice, sysop):
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        hub = ChatHub()
        hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            await asyncio.sleep(0.05)
            assert not fake.packets(body_prefix="NEWROOM:")
            set_mrc_room(db, lobby, "lobby")
            await bridge.refresh_channel_mappings()
            await fake.wait_for(lambda p: p.body == "NEWROOM::lobby")
            clear_mrc_room(db, lobby)
            await bridge.refresh_channel_mappings()
            await fake.wait_for(lambda p: p.body == "LOGOFF")
            assert fake.connections == 1
            assert bridge.mapping_for(lobby) is None
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_outbound_queue_is_bounded(db, lane, lobby):
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        # The bound is `_outbound_cap()`: never below what one connection
        # and its announced callers need, so announcements are never the
        # thing evicted -- a flood from one caller beyond that is.
        bridge = await _connected_bridge(db, lane, hub, fake, outbound_queue_size=2, per_user_interval_seconds=60.0)
        try:
            for name in ("u1", "u2", "u3", "u4", "u5"):
                hub.join(lobby.name, ParticipantId(name, 1))
                await bridge.local_join(lobby, name)
            await _wait_until(lambda: len(fake.packets(body_prefix="NEWROOM::lobby")) == 5, timeout=5.0)
            assert bridge.status().dropped_outbound == 0
            cap = bridge._outbound_cap()
            assert cap == 16 + 8 * 5
            for i in range(cap):
                await bridge.local_away("u1", f"away {i}")  # two unbucketed lines each
            await asyncio.sleep(0.1)
            assert bridge.status().dropped_outbound > 0
            assert bridge._outbound.qsize() + bridge._held_total <= cap
            assert bridge.state is MrcState.CONNECTED
            # The cap follows the announced set down: after four callers
            # leave, the next line brings the queue under the smaller cap.
            for name in ("u2", "u3", "u4", "u5"):
                hub.leave(lobby.name, ParticipantId(name, 1))
                await bridge.local_leave(lobby, name)
            # The cap keeps this connection's peak: the packets queued for
            # the four callers still drain, and no live caller's line is
            # evicted to make room for the newest.
            assert bridge._outbound_cap() == cap
            await bridge.local_away("u1", "one more")
            assert bridge._outbound.qsize() + bridge._held_total <= cap
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_tls_setting_requests_a_verified_context(db, lane, lobby):
    seen: list[dict] = []

    async def fake_open_connection(host, port, **kwargs):
        seen.append({"host": host, "port": port, **kwargs})
        raise ConnectionRefusedError("nope")

    async def scenario():
        _enable(db, 5001, tls=True)
        set_mrc_room(db, lobby, "lobby")
        bridge = _bridge(ChatHub(), lane, open_connection=fake_open_connection)
        await bridge.start()
        try:
            await _wait_until(lambda: len(seen) >= 1)
        finally:
            await bridge.close()
        call = seen[0]
        assert call["host"] == "127.0.0.1" and call["port"] == 5001
        assert call["server_hostname"] == "127.0.0.1"
        context = call["ssl"]
        assert context.verify_mode.name == "CERT_REQUIRED" and context.check_hostname is True
    asyncio.run(scenario())


def test_status_snapshot_shape_when_never_started(lane):
    bridge = _bridge(ChatHub(), lane)
    status = bridge.status()
    assert status.state is MrcState.DISABLED and not status.enabled
    assert status.host == "" and status.rooms == {}


def test_pre_hello_room_packets_pass_the_same_inbound_bound(db, lane, lobby, alice):
    """Review of #275: everything a hub sends before HELLO used to skip
    the inbound size cap and token bucket, so a hub could write
    unbounded scrollback during every handshake window."""
    from netbbs.mrc.bridge import INBOUND_BURST
    from netbbs.mrc.protocol import build_line

    flood = INBOUND_BURST + 20
    clock = _FreezableClock()

    class FloodingHub(FakeMrcHub):
        async def _serve(self, reader, writer):
            self.connections += 1
            self._writers.append(writer)
            try:
                await reader.readline()
                clock.freeze()  # a slow host must not refill the allowance
                for index in range(flood):
                    writer.write(f"bob~Other~lobby~~~lobby~flood {index}~\n".encode("ascii"))
                await writer.drain()
                writer.write(build_line(MrcPacket("SERVER", "", "", "CLIENT", "", "", "HELLO")).encode("ascii"))
                await writer.drain()
                while await reader.readline():
                    pass
            except (ConnectionError, asyncio.IncompleteReadError):
                pass

    async def scenario():
        fake = FloodingHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        # No participant: nobody would drain a delivery queue while the
        # pre-HELLO flood is being recorded, and the bound under test is
        # the one ahead of the database write, not delivery.
        hub = ChatHub()
        bridge = await _connected_bridge(db, lane, hub, fake, clock=clock)
        try:
            recorded = [m for m in get_scrollback(db, lobby) if m.kind == "message"]
            assert len(recorded) == INBOUND_BURST
            assert bridge.status().dropped_inbound == flood - INBOUND_BURST
        finally:
            clock.thaw()
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_mapping_an_occupied_channel_tells_the_occupants_first(db, lane, lobby, alice):
    """Review of #275: a caller already inside a channel when the SysOp
    maps it never saw the join-time disclosure -- they are told before
    anything they say leaves the node. A reconnect re-announces without
    repeating the notice."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        hub = ChatHub()
        queue = hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            set_mrc_room(db, lobby, "lobby")
            await bridge.refresh_channel_mappings()
            notice = await asyncio.wait_for(queue.get(), timeout=2)
            assert isinstance(notice, str)
            assert "now bridged to MRC room #lobby" in notice and "'alice'" in notice
            await fake.wait_for(lambda p: p.body == "NEWROOM::lobby")

            await fake.drop_clients()
            await fake.wait_for_connections(2)
            await _wait_until(lambda: bridge.state is MrcState.CONNECTED)
            await fake.wait_for(lambda p: len(fake.packets(body_prefix="NEWROOM:")) >= 2)
            await asyncio.sleep(0.1)
            assert queue.empty()
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_remapping_an_occupied_channel_moves_its_callers(db, lane, lobby, alice):
    """Review of #275: pointing an occupied channel at a different room
    left the hub roster in the old room while messages went to the new."""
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
            set_mrc_room(db, lobby, "gaming")
            await bridge.refresh_channel_mappings()
            moved = await fake.wait_for(lambda p: p.body == "NEWROOM:lobby:gaming")
            assert moved.from_user == "alice"
            assert fake.users[("my_board", "alice")] == "gaming"
            # A tick during the first announcement tells them "now bridged"
            # as well; what counts is that they are told of the move.
            notice = await asyncio.wait_for(queue.get(), timeout=2)
            if "now bridged to MRC room #lobby" in notice:
                notice = await asyncio.wait_for(queue.get(), timeout=2)
            assert "MRC room changed from #lobby to #gaming" in notice
            assert not fake.packets(body_prefix="LOGOFF")
            assert fake.connections == 1
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_multi_chunk_message_is_all_or_nothing_under_the_per_caller_bucket(db, lane, lobby, alice):
    """Review of #275: with fewer tokens than chunks, the prefix used to
    reach MRC while the caller was told nothing was relayed."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            await fake.wait_for(lambda p: p.body == "NEWROOM::lobby")

            def _msg(body):
                return ChannelMessage(
                    id=0, channel_id=lobby.id, kind="message", author_label="alice",
                    author_fingerprint=None, body=body, created_at="2026-09-04T12:00:00+00:00",
                )

            assert await bridge.local_message(lobby, _msg("one")) == (True, False)
            assert await bridge.local_message(lobby, _msg("two")) == (True, False)
            long_body = " ".join(["word"] * 60)  # three wire chunks, one token left
            assert await bridge.local_message(lobby, _msg(long_body)) == (False, False)
            await fake.wait_for(lambda p: p.body.endswith(" two"))
            await asyncio.sleep(0.1)
            assert not [p for p in fake.received if "word word" in p.body]
            assert bridge.status().dropped_outbound == 1
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_remote_roster_keeps_a_same_named_user_from_another_site(db, lane, lobby, alice):
    """Review of #275: an MRC identity is nick *and* site -- a remote
    `alice@Other` is not this node's `alice` and must stay listed."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            await fake.wait_for(lambda p: p.body == "USERLIST")
            await fake.send_line("SERVER~~~alice~~lobby~USERLIST:alice@My_Board,alice@Other,Alice,bob@other~")
            await _wait_until(lambda: bridge.remote_roster(lobby) == ["alice@Other", "bob@other"])
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_inbound_line_for_a_deleted_channel_drops_the_mapping_not_the_connection(db, lane, lobby, alice, sysop):
    """Review of #275: a channel deleted underneath a cached mapping
    (the standalone admin CLI cannot tell the running node) made the
    next inbound line raise inside the reader and reconnect forever."""
    from netbbs.chat.channels import delete_channel

    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        hub.join(lobby.name, ParticipantId("alice", 1))
        # No tick: it re-reads the mappings, and would notice before the line does.
        bridge = await _connected_bridge(db, lane, hub, fake, keepalive_interval_seconds=3600)
        try:
            await fake.wait_for(lambda p: p.body == "NEWROOM::lobby")
            delete_channel(db, lobby, deleted_by=sysop)
            await fake.send_line("bob~Other~lobby~~~lobby~still there?~")
            await _wait_until(lambda: bridge.mapping_for(lobby) is None)
            await fake.caught_up()
            assert bridge.state is MrcState.CONNECTED
            assert fake.connections == 1
            assert bridge.status().dropped_inbound == 1
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_oldversion_on_a_live_session_stops_relaying_immediately(db, lane, lobby, alice):
    """Review of #275: a version rejection after HELLO on a socket the
    hub leaves open used to be noted and otherwise ignored."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            await fake.wait_for(lambda p: p.body == "NEWROOM::lobby")
            await fake.send_line("SERVER~~~CLIENT~~~OLDVERSION:9.9.9~")
            await _wait_until(lambda: bridge.state is MrcState.ERROR)
            await asyncio.sleep(0.3)
            assert fake.connections == 1
            assert "newer MRC client version" in bridge.status().last_error
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_backoff_resets_after_a_connection_that_stayed_up(db, lane, lobby):
    """Review of #275: `_connect_and_serve` always exits by raising, so
    the documented stable-connection reset never happened and one bad
    spell made every later hub restart wait the full maximum backoff."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        now = [1000.0]
        backoffs: list[float] = []
        attempts = [0]

        async def _refuse_then_connect(host, port, **kwargs):
            attempts[0] += 1
            if attempts[0] <= 3:
                raise ConnectionRefusedError("nobody home yet")
            return await asyncio.open_connection(host, port, **kwargs)

        bridge = _bridge(
            ChatHub(), lane, clock=lambda: now[0], stable_after_seconds=1.0,
            min_backoff_seconds=0.05, max_backoff_seconds=0.2, open_connection=_refuse_then_connect,
        )

        async def _observed_sleep(backoff: float) -> None:
            backoffs.append(backoff)
            await asyncio.sleep(0.02)

        bridge._backoff_sleep = _observed_sleep
        await bridge.start()
        try:
            await _wait_until(lambda: bridge.state is MrcState.CONNECTED)
            assert backoffs == [0.05, 0.1, 0.2]
            now[0] += 5.0  # well past stable_after
            await fake.drop_clients()
            await _wait_until(lambda: len(backoffs) > 3)
            assert backoffs[3] == 0.05
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_roster_is_requested_again_after_a_quick_reconnect(db, lane, lobby, alice):
    """Review of #275: teardown cleared the roster but kept the request
    timestamp, so a reconnect inside the five-second guard showed an
    empty MRC room for five minutes."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            await fake.wait_for(lambda p: p.body == "USERLIST")
            await fake.drop_clients()
            await fake.wait_for_connections(2)
            await fake.wait_for(lambda p: len(fake.packets(body_prefix="USERLIST")) >= 2)
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_userlist_for_an_unmapped_room_is_not_retained(db, lane, lobby, alice):
    """Review of #275: the hub names the room in USERLIST, so roster
    state is kept only for rooms this node actually mapped."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            await fake.wait_for(lambda p: p.body == "USERLIST")
            await fake.send_line("SERVER~~~alice~~elsewhere~USERLIST:carol@third~")
            await fake.send_line("SERVER~~~alice~~lobby~USERLIST:bob@other~")
            await _wait_until(lambda: bridge.remote_roster(lobby) == ["bob@other"])
            assert "elsewhere" not in bridge._rosters
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_enabling_mrc_tells_occupants_of_already_mapped_channels(db, lane, lobby, alice):
    """Review of #275: mapping first and switching MRC on afterwards is the
    natural SysOp order, and the callers already inside never saw a
    join-time notice because the channel was not bridged then."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        queue = hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = _bridge(hub, lane)
        await bridge.start()
        try:
            assert bridge.state is MrcState.DISABLED
            _enable(db, fake.port)
            await bridge.reload_settings()
            await _wait_until(lambda: bridge.state is MrcState.CONNECTED)
            notice = await asyncio.wait_for(queue.get(), timeout=2)
            assert isinstance(notice, str)
            assert "now bridged to MRC room #lobby" in notice and "'alice'" in notice
            await fake.wait_for(lambda p: p.body == "NEWROOM::lobby")
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_standalone_pause_reaches_the_running_bridge_within_a_tick(db, lane, lobby, alice):
    """Review of #275: the standalone admin CLI edits mappings in SQLite
    with no way to tell the running node; the bridge re-reads them once
    per keepalive tick."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            await fake.wait_for(lambda p: p.body == "NEWROOM::lobby")
            set_mrc_paused(db, lobby, True)  # no refresh call: the standalone CLI cannot make one
            await fake.wait_for(lambda p: p.body == "LOGOFF")
            assert not bridge.is_bridged(lobby)
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_malformed_lines_are_charged_to_the_inbound_bucket(db, lane, lobby, alice):
    """Review of #275: garbage lines were counted but never charged, so a
    hub streaming them was unbounded by the inbound bucket."""
    from netbbs.mrc.bridge import INBOUND_BURST

    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        hub.join(lobby.name, ParticipantId("alice", 1))
        now = [1000.0]  # frozen: no refill during the burst
        bridge = await _connected_bridge(db, lane, hub, fake, clock=lambda: now[0])
        try:
            await fake.wait_for(lambda p: p.body == "NEWROOM::lobby")
            garbage = "x\n" * (INBOUND_BURST + 5)
            await fake.send_line(garbage + "bob~Other~lobby~~~lobby~did this get through?~")
            await _wait_until(lambda: bridge.status().dropped_inbound >= INBOUND_BURST + 5)
            await asyncio.sleep(0.1)
            assert not [m for m in get_scrollback(db, lobby) if m.kind == "message"]
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_bridging_disclosure_survives_a_full_participant_queue(db, lane, lobby, alice):
    """Review of #275: the disclosure is mandatory, so on a full bounded
    queue it must take a slot from chat rather than be replaced by an
    overflow notice."""
    from netbbs.chat.hub import QueueOverflowNotice

    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        hub = ChatHub(queue_maxsize=1)
        queue = hub.join(lobby.name, ParticipantId("alice", 1))
        await hub.broadcast(lobby.name, "older chat line")
        assert queue.full()
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            set_mrc_room(db, lobby, "lobby")
            await bridge.refresh_channel_mappings()
            delivered = queue.get_nowait()
            assert not isinstance(delivered, QueueOverflowNotice)
            assert "now bridged to MRC room #lobby" in delivered
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_private_message_notices_are_per_sender_site(db, lane, lobby, alice):
    """Review of #275: two remote users sharing a nickname on different
    sites are two senders; each gets the one promised notice."""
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
            await fake.send_line("bob~Other~lobby~alice~~lobby~psst~")
            await fake.send_line("bob~Third~lobby~alice~~lobby~psst~")
            await fake.send_line("bob~Other~lobby~alice~~lobby~psst again~")
            first = await asyncio.wait_for(queue.get(), timeout=2)
            second = await asyncio.wait_for(queue.get(), timeout=2)
            assert "bob@Other tried to message you" in first
            assert "bob@Third tried to message you" in second
            await asyncio.sleep(0.1)
            assert queue.empty()
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_packets_from_one_nick_are_spaced_to_the_hubs_rate(db, lane, lobby, alice):
    """Issue #375: the hub allows one message per 0.5 s per user, so a
    three-chunk line from one nick leaves spaced, while another nick's
    line and the node's own CLIENT packets go out in between."""
    from netbbs.chat.scrollback import record_message
    from netbbs.auth.users import create_user

    create_user(db, "carol", password="hunter2", user_level=10)

    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        hub.join(lobby.name, ParticipantId("alice", 1))
        hub.join(lobby.name, ParticipantId("carol", 2))
        bridge = await _connected_bridge(db, lane, hub, fake, per_user_interval_seconds=0.5, keepalive_interval_seconds=5.0)
        try:
            await _wait_until(lambda: len(fake.packets(body_prefix="NEWROOM::lobby")) == 2)
            await asyncio.sleep(1.2)  # the announcement traffic has left
            start = asyncio.get_running_loop().time()
            long_line = record_message(db, lobby, kind="message", author_label="alice", author_fingerprint=None, body="x " * 150)
            assert (await bridge.local_message(lobby, long_line))[0] is True
            short = record_message(db, lobby, kind="message", author_label="carol", author_fingerprint=None, body="quick one")
            assert (await bridge.local_message(lobby, short))[0] is True
            def chat_from(nick, marker):
                return [
                    t for (p, t) in fake.arrivals
                    if p.from_user == nick and p.to_user == "" and marker in p.body and t >= start
                ]

            await _wait_until(lambda: len(chat_from("alice", "x x")) >= 3 and chat_from("carol", "quick one"), timeout=4.0)
            # Timestamps: alice's three chunks are 0.5 s apart; carol's
            # line (a chat body, not her earlier NEWROOM) did not wait.
            alice_chunks = chat_from("alice", "x x")
            assert len(alice_chunks) == 3
            assert all(b - a >= 0.45 for a, b in zip(alice_chunks, alice_chunks[1:])), alice_chunks
            carol_line = chat_from("carol", "quick one")[0]
            assert carol_line - start < 0.45
            assert carol_line < alice_chunks[1]
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_a_rename_retargets_held_and_queued_packets(db, lane, lobby, alice):
    """Review of #383: a USERNICK rename rewrites what is already
    serialized under the old nick, held or queued, and carries the
    pacing stamp, so nothing goes out under a name the hub dropped."""
    from netbbs.chat.scrollback import record_message

    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        hub.join(lobby.name, ParticipantId("alice", 1))
        bridge = await _connected_bridge(db, lane, hub, fake, per_user_interval_seconds=0.5, keepalive_interval_seconds=5.0)
        try:
            await fake.wait_for(lambda p: p.body == "NEWROOM::lobby")
            await asyncio.sleep(1.2)
            first = record_message(db, lobby, kind="message", author_label="alice", author_fingerprint=None, body="one")
            second = record_message(db, lobby, kind="message", author_label="alice", author_fingerprint=None, body="two")
            assert (await bridge.local_message(lobby, first))[0] is True
            assert (await bridge.local_message(lobby, second))[0] is True
            await fake.wait_for(lambda p: p.from_user == "alice" and p.body.endswith(" one"))
            # "two" is held for the interval; the hub renames alice meanwhile.
            await fake.send_line("SERVER~~~alice~~~USERNICK:alice2~")
            renamed = await fake.wait_for(lambda p: p.body.endswith(" two"), timeout=3.0)
            assert renamed.from_user == "alice2"
            assert not [p for p in fake.received if p.from_user == "alice" and p.body.endswith(" two")]
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_held_lines_count_against_the_outbound_cap(db, lane, lobby, alice):
    """Review of #383: lines held for spacing share the queue's cap, so
    a caller flooding one nick sees drops instead of unbounded growth."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        hub.join(lobby.name, ParticipantId("alice", 1))
        presence = PresenceRegistry()
        presence.enter("alice")
        bridge = await _connected_bridge(
            db, lane, hub, fake, presence=presence, per_user_interval_seconds=60.0,
            keepalive_interval_seconds=60.0, outbound_queue_size=6,
        )
        try:
            await fake.wait_for(lambda p: p.body == "NEWROOM::lobby")
            before = bridge.status().dropped_outbound
            for i in range(10):
                presence.set_away("alice", f"away {i}")
                await bridge.local_away("alice", f"away {i}")  # two unbucketed packets each
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.2)
            cap = bridge._outbound_cap()  # the connection prefix plus 8 per announced caller
            assert cap == 16 + 8
            assert bridge._held_total + bridge._outbound.qsize() <= cap
            assert bridge.status().dropped_outbound - before >= 20 - cap
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_platform_label_uses_the_hubs_convention(monkeypatch):
    """Issue #376: `{Os}.{arch}` as the spec's table spells it."""
    import platform as platform_module
    import sys as sys_module

    from netbbs.mrc import bridge as bridge_module

    for reported, expected in (
        (("Windows", "AMD64"), "Windows.x86_64"),
        (("Linux", "x86_64"), "Linux.x86_64"),
        (("Linux", "aarch64"), "Linux.aarch64"),
        (("Darwin", "arm64"), "OSX.aarch64"),
        (("NetBSD", "amd64"), "NetBSD.x86_64"),
        (("FreeBSD", "i386"), "FreeBSD.i386"),
    ):
        monkeypatch.setattr(platform_module, "system", lambda value=reported[0]: value)
        monkeypatch.setattr(platform_module, "machine", lambda value=reported[1]: value)
        assert bridge_module._platform_label() == expected
    assert sys_module  # the label no longer reads sys.platform


def test_an_overlength_room_name_resolves_to_no_mapping(db, lane, lobby, alice):
    """Review of #387: `mapping_for_room` must not cut a 25-character
    request down to the 20-character room sharing its prefix."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "a" * 20)
        hub = ChatHub()
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            assert bridge.mapping_for_room("a" * 20) is not None
            assert bridge.mapping_for_room("#" + "A" * 20) is not None
            assert bridge.mapping_for_room("a" * 25) is None
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())



def test_caller_facts_follow_the_sysops_switches(db, lane, lobby, alice):
    """Issue #377: TERMSIZE always; USERIP and BBSMETA only when switched
    on; repeated on reconnect; an address the wire cannot carry stays."""
    from netbbs.mrc.settings import MrcSettings, load_mrc_settings, save_mrc_settings

    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            # As chat_flow does: the facts first, then the announcement.
            hub.join(lobby.name, ParticipantId("alice", 1))
            bridge.note_caller("alice", address="203.0.113.5", width=132, height=50, level=10)
            await bridge.local_join(lobby, "alice")
            await fake.wait_for(lambda p: p.body == "TERMSIZE:132x50" and p.from_user == "alice")
            await asyncio.sleep(0.2)
            assert not fake.packets(body_prefix="USERIP") and not fake.packets(body_prefix="BBSMETA")
            # Both switches on: the next connection announces with them.
            current = load_mrc_settings(db)
            save_mrc_settings(db, MrcSettings(
                enabled=True, host=current.host, port=current.port, tls=False, site_name=current.site_name,
                info_sysop="Thiesi", send_caller_ip=True, send_caller_meta=True,
            ))
            await bridge.reload_settings()
            await _wait_until(lambda: bridge.state is MrcState.CONNECTED, timeout=3.0)
            await fake.wait_for(lambda p: p.body == "USERIP:203.0.113.5" and p.from_user == "alice", timeout=3.0)
            await fake.wait_for(lambda p: p.body == "BBSMETA: SecLevel(10) Sysop(Thiesi)" and p.from_user == "alice", timeout=3.0)
            await _wait_until(lambda: fake.facts.get(("my_board", "alice"), {}).get("USERIP") == "203.0.113.5")
            # An address the wire cannot carry is simply not sent.
            hub.leave(lobby.name, ParticipantId("alice", 1))
            await bridge.local_leave(lobby, "alice")
            await fake.wait_for(lambda p: p.body == "LOGOFF")
            count = len(fake.packets(body_prefix="USERIP"))
            bridge.note_caller("alice", address="unix:/run/netbbs.sock", width=80, height=24, level=10)
            hub.join(lobby.name, ParticipantId("alice", 2))
            await bridge.local_join(lobby, "alice")
            await fake.wait_for(lambda p: p.body == "TERMSIZE:80x24" and p.from_user == "alice", timeout=3.0)
            await asyncio.sleep(0.2)
            assert len(fake.packets(body_prefix="USERIP")) == count
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_a_reconnect_announces_everyone_without_evicting_anyone(db, lane, lobby, alice):
    """Review of #388: with more callers than the configured queue can
    announce at once, the cap grows with the announced set."""
    from netbbs.auth.users import create_user

    names = [f"user{i:02d}" for i in range(12)]
    for name in names:
        create_user(db, name, password="hunter2", user_level=10)

    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        set_mrc_room(db, lobby, "lobby")
        hub = ChatHub()
        for i, name in enumerate(names):
            hub.join(lobby.name, ParticipantId(name, i + 1))
        bridge = await _connected_bridge(db, lane, hub, fake, outbound_queue_size=10, keepalive_interval_seconds=5.0)
        try:
            for name in names:
                bridge.note_caller(name, address=None, width=80, height=24, level=10)
            await _wait_until(lambda: len(fake.packets(body_prefix="NEWROOM::lobby")) == 12, timeout=8.0)
            assert {p.from_user for p in fake.packets(body_prefix="NEWROOM::lobby")} == set(names)
            assert bridge.status().dropped_outbound == 0
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_facts_reach_a_mapping_added_while_callers_are_inside(db, lane, lobby, alice):
    """Review of #388: a channel mapped while a caller is in it announces
    them with the facts noted at entry."""
    async def scenario():
        fake = FakeMrcHub()
        await fake.start()
        _enable(db, fake.port)
        hub = ChatHub()
        bridge = await _connected_bridge(db, lane, hub, fake)
        try:
            hub.join(lobby.name, ParticipantId("alice", 1))
            bridge.note_caller("alice", address=None, width=100, height=40, level=10)
            set_mrc_room(db, lobby, "lobby")
            await bridge.refresh_channel_mappings()
            await fake.wait_for(lambda p: p.body == "NEWROOM::lobby" and p.from_user == "alice")
            await fake.wait_for(lambda p: p.body == "TERMSIZE:100x40" and p.from_user == "alice", timeout=3.0)
            # And a reload forgets the old hub's round trip at once.
            await _wait_until(lambda: bridge.status().hub_latency_seconds is not None, timeout=5.0)
            await bridge.reload_settings()
            assert bridge.status().hub_latency_seconds is None
            await _wait_until(lambda: bridge.state is MrcState.CONNECTED, timeout=3.0)
        finally:
            await bridge.close()
            await fake.close()
    asyncio.run(scenario())


def test_imalive_is_stamped_at_the_socket_and_the_audit_names_the_switches(db, lane, lobby, alice):
    """Review of #388: a queued IMALIVE carries the time it is written,
    so local queueing never inflates the round trip."""
    from netbbs.mrc.bridge import _stamp_imalive

    stale = "CLIENT~My_Board~4242~SERVER~1000000000.000000~~IMALIVE:My Board\n"
    fresh = _stamp_imalive(stale)
    assert fresh.startswith("CLIENT~My_Board~4242~SERVER~") and fresh.endswith("~~IMALIVE:My Board\n")
    assert float(fresh.split("~")[4]) > 1_700_000_000.0
    assert _stamp_imalive("alice~S~lobby~SERVER~~lobby~IAMHERE\n") == "alice~S~lobby~SERVER~~lobby~IAMHERE\n"
