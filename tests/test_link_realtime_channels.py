"""
Integration tests for `netbbs.link.realtime_channels` (design doc
§8.10.2, issue #148's first vertical) -- real loopback-socket Noise
sessions between two nodes, exercising the full path from a subscribe
request through to a locally-connected `ChatHub` participant actually
receiving a rendered live message/presence event.
"""

from __future__ import annotations

import asyncio

import pytest

from netbbs.auth.users import create_user
from netbbs.chat.channels import create_channel
from netbbs.chat.hub import ChatHub, ParticipantId
from netbbs.chat.presence import PresenceRegistry
from netbbs.chat.scrollback import record_message
from netbbs.link.channels import (
    link_channel,
    materialize_carried_channel,
    queue_channel_message_if_linked,
)
from netbbs.link.node_identity import bootstrap_node_identity
from netbbs.link.protocol import (
    LinkNode,
    LinkProtocolError,
    RealtimeFrame,
    build_error_frame,
    build_scrollback_snapshot_frame,
    build_subscribe_frame,
)
from netbbs.link.realtime_channels import (
    LiveChannelBridge,
    _MAX_SCROLLBACK_SNAPSHOT_ENTRIES,
    _snapshot_entries,
    ensure_live_subscription,
)
from netbbs.link.trust import (
    TrustDimension,
    TrustState,
    TrustSubject,
    register_subject,
    set_trust_override,
)
from netbbs.link.enforcement import ensure_node_subject
from netbbs.link.transport import (
    LINK_REALTIME_PROTOCOL_TAG,
    LinkRealtimeServer,
    LinkRealtimeSessionRegistry,
    dial_realtime_session,
)
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane
from netbbs.timeutil import utc_now_iso


class _Node:
    """One node's full test rig: db/lane, identity, chat hub, real-time
    session registry, and live-channel bridge -- everything `LiveChannel
    Bridge`/`ensure_live_subscription` need, bundled the way a running
    node would actually hold them."""

    def __init__(self, tmp_path, name: str) -> None:
        self.db = Database(tmp_path / f"{name}.db")
        self.lane = DatabaseLane(self.db.path)
        self.identity = bootstrap_node_identity(name)
        self.hub = ChatHub()
        self.presence = PresenceRegistry()
        self.registry = LinkRealtimeSessionRegistry(own_fingerprint=self.identity.fingerprint)
        self.bridge = LiveChannelBridge(hub=self.hub, lane=self.lane, presence=self.presence, registry=self.registry)
        self.link_node = LinkNode(identity=self.identity)

    async def teardown(self) -> None:
        await self.registry.close_all(reason="test_done")
        await self.bridge.close()
        self.lane.close()
        self.db.close()


async def _wait_until(predicate, *, timeout: float = 2.0, interval: float = 0.02) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return predicate()


def _establish_trust(db: Database, fingerprint: str) -> None:
    """A freshly-seen node subject defaults to `PROBATIONARY` (design
    doc §14/§4), which `LinkPolicyAction.REALTIME` never allows -- tests
    exercising the authorized happy path pre-establish trust the same
    way an operator's own vouching/reputation accrual would, mirroring
    `test_link_transport.py`'s existing quarantine-test setup exactly."""
    ensure_node_subject(db, fingerprint)
    subject = TrustSubject.node(fingerprint)
    for dimension in (TrustDimension.IDENTITY_INTEGRITY, TrustDimension.RESOURCE_BEHAVIOR):
        set_trust_override(
            db, subject, dimension, TrustState.ESTABLISHED,
            reason="pre-established for test", now_iso="2026-08-14T12:00:00+00:00",
        )


def _setup_linked_channel(origin: _Node, subscriber: _Node, *, name: str = "lobby"):
    """Create+Link a channel on `origin`, materialize the identical
    carried copy on `subscriber` -- the same relationship async catch-up
    already establishes, standing in for it here without a real
    HTTP hello/events round trip. Returns `(origin_channel,
    subscriber_channel)` -- same `channel_id`, independent local rows."""
    creator = create_user(origin.db, f"{name}-creator", password="hunter2", user_level=10)
    origin_channel = create_channel(origin.db, name, creator=creator)
    genesis = link_channel(origin.db, origin_channel, node_identity=origin.identity)
    subscriber_channel = materialize_carried_channel(subscriber.db, genesis)
    return origin_channel, subscriber_channel


def test_ensure_live_subscription_dials_the_origin_and_registers_the_subscription(tmp_path):
    async def scenario():
        origin = _Node(tmp_path, "origin-dial")
        subscriber = _Node(tmp_path, "subscriber-dial")
        origin_channel, subscriber_channel = _setup_linked_channel(origin, subscriber, name="dial-room")

        server = LinkRealtimeServer(
            host="127.0.0.1", port=0, identity=origin.identity, registry=origin.registry,
            on_frame=origin.bridge.on_frame, lane=origin.lane, enforce_trust_policy=True,
        )
        await server.start()
        try:
            _establish_trust(origin.db, subscriber.identity.fingerprint)
            _establish_trust(subscriber.db, origin.identity.fingerprint)
            # In-memory hello (LinkNode.handle_hello is transport-agnostic,
            # no socket needed) giving the subscriber a verified peer
            # record for origin advertising the real-time port just opened.
            origin_hello = origin.link_node.build_hello(
                addresses=[
                    {"protocol": LINK_REALTIME_PROTOCOL_TAG, "address": "127.0.0.1", "port": server.port}
                ],
                outgoing_only=False, created_at=utc_now_iso(),
            )
            subscriber.link_node.handle_hello(origin_hello)

            result = await ensure_live_subscription(
                channel=subscriber_channel, node_identity=subscriber.identity, link_node=subscriber.link_node,
                lane=subscriber.lane, registry=subscriber.registry, bridge=subscriber.bridge,
            )

            assert result is not None
            session, _request_id = result
            assert subscriber.registry.get(origin.identity.fingerprint) is session
            assert await _wait_until(lambda: origin_channel.channel_id in origin.bridge._subscribers)
        finally:
            await server.stop()
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_ensure_live_subscription_is_a_harmless_no_op_for_an_unlinked_channel(tmp_path):
    async def scenario():
        subscriber = _Node(tmp_path, "subscriber-unlinked")
        creator = create_user(subscriber.db, "unlinked-creator", password="hunter2", user_level=10)
        channel = create_channel(subscriber.db, "not-linked", creator=creator)
        try:
            session = await ensure_live_subscription(
                channel=channel, node_identity=subscriber.identity, link_node=subscriber.link_node,
                lane=subscriber.lane, registry=subscriber.registry, bridge=subscriber.bridge,
            )
            assert session is None
        finally:
            await subscriber.teardown()

    asyncio.run(scenario())


def test_live_channel_message_and_presence_reach_a_locally_connected_participant(tmp_path):
    async def scenario():
        origin = _Node(tmp_path, "origin-live")
        subscriber = _Node(tmp_path, "subscriber-live")
        origin_channel, subscriber_channel = _setup_linked_channel(origin, subscriber, name="townsquare")

        server = LinkRealtimeServer(
            host="127.0.0.1", port=0, identity=origin.identity, registry=origin.registry,
            on_frame=origin.bridge.on_frame, lane=origin.lane, enforce_trust_policy=True,
        )
        await server.start()
        try:
            _establish_trust(origin.db, subscriber.identity.fingerprint)
            # Subscriber's own `_handle_channel_message`/`_handle_presence_
            # delta` re-check authorization against *its own* db for the
            # sending peer (origin) on every delivered frame -- needs
            # origin trusted there too, not just origin trusting subscriber.
            _establish_trust(subscriber.db, origin.identity.fingerprint)
            session = await dial_realtime_session(
                "127.0.0.1", server.port, subscriber.identity, on_frame=subscriber.bridge.on_frame,
                registry=subscriber.registry,
            )
            await subscriber.bridge.track_session(session)
            await session.send(build_subscribe_frame(subscriber_channel.channel_id))
            assert await _wait_until(lambda: origin_channel.channel_id in origin.bridge._subscribers)

            # A local caller on the *subscriber* node is watching this
            # linked channel -- register it with the hub exactly like a
            # real chat session's join already does.
            participant = ParticipantId(username="localwatcher", session_key=1)
            queue = subscriber.hub.join(subscriber_channel.name, participant)

            # Origin's own local user posts a message -- pushed live to
            # subscribers, the same call a real chat send loop makes.
            origin_user = create_user(origin.db, "origin-speaker", password="hunter2", user_level=10)
            recorded = record_message(
                origin.db, origin_channel, kind="message", author_label=origin_user.username,
                author_fingerprint=origin_user.fingerprint, body="hello from origin",
            )
            await origin.bridge.broadcast_local_message_live(origin_channel, recorded)

            delivered = await asyncio.wait_for(queue.get(), timeout=2.0)
            assert delivered.kind == "message"
            assert delivered.body == "hello from origin"
            assert delivered.author_label == f"origin-speaker@{origin.identity.fingerprint}"
            # This is the authenticated sending *node*, retained only so the
            # UI can surface node-identity collisions; it is never treated as
            # a locally verified user identity.
            assert delivered.author_fingerprint == origin.identity.fingerprint

            await origin.bridge.broadcast_local_presence_live(
                origin_channel, change="join", username="origin-speaker"
            )
            presence_event = await asyncio.wait_for(queue.get(), timeout=2.0)
            assert presence_event.kind == "join"
            assert presence_event.author_label == f"origin-speaker@{origin.identity.fingerprint}"
            assert presence_event.author_fingerprint == origin.identity.fingerprint

            # Never persisted -- live delivery stays purely in-memory.
            assert origin.db.connection.execute(
                "SELECT COUNT(*) FROM channel_messages WHERE body = 'hello from origin'"
            ).fetchone()[0] == 1  # origin's own record_message call above, not a second copy
        finally:
            await server.stop()
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_subscribe_to_an_unlinked_channel_is_rejected_without_registering_a_subscription(tmp_path):
    async def scenario():
        origin = _Node(tmp_path, "origin-reject")
        subscriber = _Node(tmp_path, "subscriber-reject")
        creator = create_user(origin.db, "reject-creator", password="hunter2", user_level=10)
        create_channel(origin.db, "private-room", creator=creator)  # exists locally, never Linked

        received_errors: list[RealtimeFrame] = []

        async def on_frame_subscriber(session, frame):
            if frame.type == "error":
                received_errors.append(frame)

        server = LinkRealtimeServer(
            host="127.0.0.1", port=0, identity=origin.identity, registry=origin.registry,
            on_frame=origin.bridge.on_frame, lane=origin.lane, enforce_trust_policy=True,
        )
        await server.start()
        try:
            _establish_trust(origin.db, subscriber.identity.fingerprint)
            session = await dial_realtime_session(
                "127.0.0.1", server.port, subscriber.identity, on_frame=on_frame_subscriber,
                registry=subscriber.registry,
            )
            await session.send(build_subscribe_frame("nonexistent-channel-id"))
            assert await _wait_until(lambda: len(received_errors) == 1)
            assert origin.bridge._subscribers == {}
            assert session.closed.is_set() is False  # one rejection is a strike, not a hard close
        finally:
            await server.stop()
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_a_quarantined_subscriber_stops_receiving_further_live_messages(tmp_path):
    async def scenario():
        origin = _Node(tmp_path, "origin-quarantine")
        subscriber = _Node(tmp_path, "subscriber-quarantine")
        origin_channel, subscriber_channel = _setup_linked_channel(origin, subscriber, name="watched-room")

        server = LinkRealtimeServer(
            host="127.0.0.1", port=0, identity=origin.identity, registry=origin.registry,
            on_frame=origin.bridge.on_frame, lane=origin.lane, enforce_trust_policy=True,
        )
        await server.start()
        try:
            _establish_trust(origin.db, subscriber.identity.fingerprint)
            session = await dial_realtime_session(
                "127.0.0.1", server.port, subscriber.identity, on_frame=subscriber.bridge.on_frame,
                registry=subscriber.registry,
            )
            await session.send(build_subscribe_frame(subscriber_channel.channel_id))
            assert await _wait_until(lambda: origin_channel.channel_id in origin.bridge._subscribers)

            participant = ParticipantId(username="localwatcher", session_key=1)
            queue = subscriber.hub.join(subscriber_channel.name, participant)

            subject = TrustSubject.node(subscriber.identity.fingerprint)
            ensure_node_subject(origin.db, subscriber.identity.fingerprint)
            set_trust_override(
                origin.db, subject, TrustDimension.RESOURCE_BEHAVIOR, TrustState.QUARANTINED,
                reason="quarantined mid-session for test", now_iso="2026-08-14T12:01:00+00:00",
            )

            origin_user = create_user(origin.db, "origin-speaker-q", password="hunter2", user_level=10)
            recorded = record_message(
                origin.db, origin_channel, kind="message", author_label=origin_user.username,
                author_fingerprint=origin_user.fingerprint, body="should never arrive",
            )
            await origin.bridge.broadcast_local_message_live(origin_channel, recorded)

            assert queue.empty()
            assert origin_channel.channel_id not in origin.bridge._subscribers
        finally:
            await server.stop()
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_disconnect_without_unsubscribe_is_purged_by_the_watcher(tmp_path):
    async def scenario():
        origin = _Node(tmp_path, "origin-disconnect")
        subscriber = _Node(tmp_path, "subscriber-disconnect")
        origin_channel, subscriber_channel = _setup_linked_channel(origin, subscriber, name="fickle-room")

        server = LinkRealtimeServer(
            host="127.0.0.1", port=0, identity=origin.identity, registry=origin.registry,
            on_frame=origin.bridge.on_frame, lane=origin.lane, enforce_trust_policy=True,
        )
        await server.start()
        try:
            _establish_trust(origin.db, subscriber.identity.fingerprint)
            session = await dial_realtime_session(
                "127.0.0.1", server.port, subscriber.identity, on_frame=subscriber.bridge.on_frame,
                registry=subscriber.registry,
            )
            await session.send(build_subscribe_frame(subscriber_channel.channel_id))
            assert await _wait_until(lambda: origin_channel.channel_id in origin.bridge._subscribers)

            await session.close(reason="test_forced_disconnect")

            assert await _wait_until(lambda: origin_channel.channel_id not in origin.bridge._subscribers)
        finally:
            await server.stop()
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_local_interest_reference_counts_holders_per_channel():
    """Issue #159: `register_local_interest`/`release_local_interest`
    are the subscriber-side mirror of `_subscribers` above (which tracks
    the *origin*-side "who subscribes to my channels"). Plain in-memory
    bookkeeping, no I/O -- covered directly rather than only through the
    full `_chat_loop` integration test in `test_chat_flow_link.py`."""
    bridge = LiveChannelBridge(
        hub=ChatHub(), lane=None, presence=PresenceRegistry(),
        registry=LinkRealtimeSessionRegistry(own_fingerprint="test-node"),
    )
    alice_holder, bob_holder = 1, 2

    # First registration for a channel is reported as such; a second,
    # different holder for the *same* channel is not -- someone else
    # already established local interest.
    assert bridge.register_local_interest("channel-a", alice_holder) is True
    assert bridge.register_local_interest("channel-a", bob_holder) is False

    # Registering the same holder twice (e.g. a caller re-entering the
    # same channel view) is idempotent, not a second holder.
    assert bridge.register_local_interest("channel-a", alice_holder) is False

    # Releasing one of two holders is never "the last" -- the other is
    # still relying on the same feed.
    assert bridge.release_local_interest("channel-a", alice_holder) is False
    # Releasing an already-released (or never-registered) holder is a
    # safe no-op, not an error and not falsely "the last."
    assert bridge.release_local_interest("channel-a", alice_holder) is False
    assert bridge.release_local_interest("channel-a", 999) is False

    # The one remaining holder leaving is genuinely the last.
    assert bridge.release_local_interest("channel-a", bob_holder) is True
    # A channel with zero holders left releases its own bookkeeping
    # entirely, so the next registration is a fresh "first" again --
    # this and the two independent channels below both prove holder
    # state never leaks across different channel_ids.
    assert bridge.register_local_interest("channel-a", alice_holder) is True
    assert bridge.register_local_interest("channel-b", alice_holder) is True


# -- node-wide presence (issue #164) -----------------------------------------


def _capturing_on_frame(bridge: LiveChannelBridge):
    """Wraps `bridge.on_frame` to also capture the first (origin-side)
    session object it's ever invoked with. That object only becomes
    reachable once *some* frame flows through it -- a bare connection
    with no channel activity at all has no other way to hand the
    origin-side session back to test code, which needs it to call
    `track_session` directly the way `_handle_subscribe` normally
    would."""
    captured: dict[str, LinkRealtimeSession] = {}

    async def on_frame(session, frame):
        captured.setdefault("session", session)
        await bridge.on_frame(session, frame)

    return on_frame, captured


async def _connect_bare(origin: _Node, subscriber: _Node, server: LinkRealtimeServer, *, on_frame_subscriber):
    """Dial `origin` from `subscriber` with no channel subscription at
    all, then send one harmless `error` frame (silently ignored by
    `LiveChannelBridge.on_frame`'s dispatch -- design doc: nothing
    actionable locally from a peer-reported rejection) purely to trigger
    capture of the origin-side session object. Returns `(subscriber_
    session, origin_session)`."""
    capturing_on_frame, captured = _capturing_on_frame(origin.bridge)
    server._on_frame = capturing_on_frame  # reach into the private attribute _admit_inbound actually calls
    session = await dial_realtime_session(
        "127.0.0.1", server.port, subscriber.identity, on_frame=on_frame_subscriber, registry=subscriber.registry,
    )
    await session.send(build_error_frame("probe", "capture session"))
    assert await _wait_until(lambda: "session" in captured)
    return session, captured["session"]


def test_connecting_sends_the_local_online_roster_as_a_node_presence_snapshot(tmp_path):
    async def scenario():
        origin = _Node(tmp_path, "origin-node-presence-snapshot")
        subscriber = _Node(tmp_path, "subscriber-node-presence-snapshot")
        origin.presence.enter("alice")
        origin.presence.enter("bob")

        received: list[RealtimeFrame] = []

        async def on_frame_subscriber(session, frame):
            received.append(frame)

        server = LinkRealtimeServer(
            host="127.0.0.1", port=0, identity=origin.identity, registry=origin.registry,
            on_frame=origin.bridge.on_frame, lane=origin.lane, enforce_trust_policy=True,
        )
        await server.start()
        try:
            _establish_trust(origin.db, subscriber.identity.fingerprint)
            _subscriber_session, origin_session = await _connect_bare(
                origin, subscriber, server, on_frame_subscriber=on_frame_subscriber
            )
            received.clear()  # discard the probe's own "error" round trip, if anything came back for it

            await origin.bridge.track_session(origin_session)  # mirrors what _handle_subscribe already does

            assert await _wait_until(lambda: len(received) == 1)
            assert received[0].type == "node_presence_snapshot"
            entries = {entry["user_id"]: entry["display_label"] for entry in received[0].payload["entries"]}
            assert entries == {"alice": "alice", "bob": "bob"}
        finally:
            await server.stop()
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_track_session_sends_the_initial_snapshot_only_once(tmp_path):
    async def scenario():
        origin = _Node(tmp_path, "origin-track-once")
        subscriber = _Node(tmp_path, "subscriber-track-once")
        origin.presence.enter("alice")

        received: list[RealtimeFrame] = []

        async def on_frame_subscriber(session, frame):
            received.append(frame)

        server = LinkRealtimeServer(
            host="127.0.0.1", port=0, identity=origin.identity, registry=origin.registry,
            on_frame=origin.bridge.on_frame, lane=origin.lane, enforce_trust_policy=True,
        )
        await server.start()
        try:
            _establish_trust(origin.db, subscriber.identity.fingerprint)
            _subscriber_session, origin_session = await _connect_bare(
                origin, subscriber, server, on_frame_subscriber=on_frame_subscriber
            )
            received.clear()

            await origin.bridge.track_session(origin_session)
            await origin.bridge.track_session(origin_session)  # same session again -- e.g. a second subscribe
            # The one real send is waited for (issue #999); then a short
            # settle gives a wrongly-duplicated send a chance to arrive.
            assert await _wait_until(lambda: len(received) >= 1, timeout=30.0)
            await asyncio.sleep(0.05)
            assert len(received) == 1
        finally:
            await server.stop()
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_broadcast_node_presence_live_reaches_a_peer_with_no_channel_subscription_at_all(tmp_path):
    async def scenario():
        origin = _Node(tmp_path, "origin-node-broadcast")
        subscriber = _Node(tmp_path, "subscriber-node-broadcast")

        received: list[RealtimeFrame] = []

        async def on_frame_subscriber(session, frame):
            received.append(frame)

        server = LinkRealtimeServer(
            host="127.0.0.1", port=0, identity=origin.identity, registry=origin.registry,
            on_frame=origin.bridge.on_frame, lane=origin.lane, enforce_trust_policy=True,
        )
        await server.start()
        try:
            _establish_trust(origin.db, subscriber.identity.fingerprint)
            # registry.admit() happens at the handshake, before any
            # application frame -- a bare dial with zero channel activity
            # is already enough for broadcast_node_presence_live (which
            # reads from `registry`, not `_subscribers`) to reach it.
            await dial_realtime_session(
                "127.0.0.1", server.port, subscriber.identity, on_frame=on_frame_subscriber,
                registry=subscriber.registry,
            )
            # The server admits the origin-side session in its own
            # background accept task -- give it a moment to actually land
            # in origin.registry before broadcasting, or this races.
            assert await _wait_until(lambda: len(origin.registry.all_sessions()) == 1)

            await origin.bridge.broadcast_node_presence_live(change="join", username="carol")

            assert await _wait_until(lambda: len(received) == 1)
            assert received[0].type == "node_presence_delta"
            assert received[0].payload == {"change": "join", "user_id": "carol", "display_label": "carol"}
        finally:
            await server.stop()
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_broadcast_node_presence_live_stops_reaching_a_peer_once_quarantined(tmp_path):
    async def scenario():
        origin = _Node(tmp_path, "origin-node-quarantine-broadcast")
        subscriber = _Node(tmp_path, "subscriber-node-quarantine-broadcast")

        received: list[RealtimeFrame] = []

        async def on_frame_subscriber(session, frame):
            received.append(frame)

        server = LinkRealtimeServer(
            host="127.0.0.1", port=0, identity=origin.identity, registry=origin.registry,
            on_frame=origin.bridge.on_frame, lane=origin.lane, enforce_trust_policy=True,
        )
        await server.start()
        try:
            # Connects while ESTABLISHED (enforce_trust_policy=True on the
            # server would otherwise refuse the handshake outright) --
            # then degrades, proving broadcast re-checks fresh rather than
            # trusting the still-open connection (design doc §8.10.2:
            # "checked again at message delivery").
            _establish_trust(origin.db, subscriber.identity.fingerprint)
            await dial_realtime_session(
                "127.0.0.1", server.port, subscriber.identity, on_frame=on_frame_subscriber,
                registry=subscriber.registry,
            )

            set_trust_override(
                origin.db, TrustSubject.node(subscriber.identity.fingerprint), TrustDimension.RESOURCE_BEHAVIOR,
                TrustState.QUARANTINED, reason="test quarantine", now_iso="2026-08-14T12:00:01Z",
            )

            await origin.bridge.broadcast_node_presence_live(change="join", username="carol")
            await asyncio.sleep(0.1)
            assert received == []
        finally:
            await server.stop()
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_remote_node_presence_is_populated_from_the_origins_initial_snapshot(tmp_path):
    """Full real round trip: the subscriber's own bridge (not a bare
    frame-collecting stub) processes what the origin sends on
    `_handle_subscribe`, populating `remote_node_presence()` -- the
    receiving half `test_connecting_sends_the_local_online_roster_...`
    above only proves the *sending* half of."""
    async def scenario():
        origin = _Node(tmp_path, "origin-remote-presence")
        subscriber = _Node(tmp_path, "subscriber-remote-presence")
        origin.presence.enter("dave")
        origin_channel, subscriber_channel = _setup_linked_channel(origin, subscriber, name="presence-room")

        server = LinkRealtimeServer(
            host="127.0.0.1", port=0, identity=origin.identity, registry=origin.registry,
            on_frame=origin.bridge.on_frame, lane=origin.lane, enforce_trust_policy=True,
        )
        await server.start()
        try:
            _establish_trust(origin.db, subscriber.identity.fingerprint)
            _establish_trust(subscriber.db, origin.identity.fingerprint)
            # In-memory hello giving the subscriber a verified peer record
            # for origin advertising the real-time port just opened --
            # ensure_live_subscription needs a dialable address on file,
            # same setup test_ensure_live_subscription_dials_the_origin_
            # and_registers_the_subscription above already establishes.
            origin_hello = origin.link_node.build_hello(
                addresses=[
                    {"protocol": LINK_REALTIME_PROTOCOL_TAG, "address": "127.0.0.1", "port": server.port}
                ],
                outgoing_only=False, created_at=utc_now_iso(),
            )
            subscriber.link_node.handle_hello(origin_hello)

            result = await ensure_live_subscription(
                channel=subscriber_channel, node_identity=subscriber.identity, link_node=subscriber.link_node,
                lane=subscriber.lane, registry=subscriber.registry, bridge=subscriber.bridge,
            )
            assert result is not None
            session, _request_id = result

            assert await _wait_until(
                lambda: origin.identity.fingerprint in subscriber.bridge.remote_node_presence()
            )
            assert subscriber.bridge.remote_node_presence()[origin.identity.fingerprint] == {"dave": "dave"}

            # A subsequent login on the origin (a delta, not a fresh
            # snapshot) updates the same entry incrementally.
            await origin.bridge.broadcast_node_presence_live(change="join", username="erin")
            assert await _wait_until(
                lambda: subscriber.bridge.remote_node_presence().get(origin.identity.fingerprint) ==
                {"dave": "dave", "erin": "erin"}
            )

            await origin.bridge.broadcast_node_presence_live(change="leave", username="dave")
            assert await _wait_until(
                lambda: subscriber.bridge.remote_node_presence().get(origin.identity.fingerprint) ==
                {"erin": "erin"}
            )

            # Closing the session clears that peer's remote presence --
            # stale data from a now-disconnected peer must not linger.
            await session.close(reason="test_done")
            assert await _wait_until(
                lambda: origin.identity.fingerprint not in subscriber.bridge.remote_node_presence()
            )
        finally:
            await server.stop()
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_remote_channel_presence_is_populated_from_the_origins_initial_snapshot(tmp_path):
    """Issue #195's merged live roster -- the channel-scoped counterpart
    to `test_remote_node_presence_is_populated_from_the_origins_initial_
    snapshot` above. `_handle_subscribe`'s presence_snapshot already
    carries the origin's own local hub participants for this exact
    channel (unlike node-wide presence, which comes from `PresenceRegistry`
    instead) -- this proves the *subscriber's* bridge actually stores
    that snapshot, then keeps it in sync through subsequent deltas, then
    clears it on disconnect, exactly the same three-part shape already
    proven for node-wide presence."""
    async def scenario():
        origin = _Node(tmp_path, "origin-channel-presence")
        subscriber = _Node(tmp_path, "subscriber-channel-presence")
        origin_channel, subscriber_channel = _setup_linked_channel(origin, subscriber, name="roster-room")
        origin.hub.join(origin_channel.name, ParticipantId(username="dave", session_key=1))

        server = LinkRealtimeServer(
            host="127.0.0.1", port=0, identity=origin.identity, registry=origin.registry,
            on_frame=origin.bridge.on_frame, lane=origin.lane, enforce_trust_policy=True,
        )
        await server.start()
        try:
            _establish_trust(origin.db, subscriber.identity.fingerprint)
            _establish_trust(subscriber.db, origin.identity.fingerprint)
            origin_hello = origin.link_node.build_hello(
                addresses=[
                    {"protocol": LINK_REALTIME_PROTOCOL_TAG, "address": "127.0.0.1", "port": server.port}
                ],
                outgoing_only=False, created_at=utc_now_iso(),
            )
            subscriber.link_node.handle_hello(origin_hello)

            result = await ensure_live_subscription(
                channel=subscriber_channel, node_identity=subscriber.identity, link_node=subscriber.link_node,
                lane=subscriber.lane, registry=subscriber.registry, bridge=subscriber.bridge,
            )
            assert result is not None
            session, _request_id = result

            assert await _wait_until(
                lambda: subscriber.bridge.remote_channel_presence(subscriber_channel.channel_id) == {"dave": "dave"}
            )
            assert (
                subscriber.bridge.remote_channel_origin_fingerprint(subscriber_channel.channel_id)
                == origin.identity.fingerprint
            )

            # A subsequent local join/leave on the origin (deltas, not a
            # fresh snapshot) keeps the same tracked roster in sync.
            await origin.bridge.broadcast_local_presence_live(origin_channel, change="join", username="erin")
            assert await _wait_until(
                lambda: subscriber.bridge.remote_channel_presence(subscriber_channel.channel_id) ==
                {"dave": "dave", "erin": "erin"}
            )

            # As chat does it: the caller leaves the hub, then the leave goes out
            # (a leave while another session of the account stays is no leave).
            origin.hub.leave(origin_channel.name, ParticipantId(username="dave", session_key=1))
            await origin.bridge.broadcast_local_presence_live(origin_channel, change="leave", username="dave")
            assert await _wait_until(
                lambda: subscriber.bridge.remote_channel_presence(subscriber_channel.channel_id) == {"erin": "erin"}
            )

            # Closing the session clears that channel's remote roster --
            # stale data from a now-disconnected origin must not linger.
            await session.close(reason="test_done")
            assert await _wait_until(
                lambda: subscriber.bridge.remote_channel_presence(subscriber_channel.channel_id) == {}
            )
            assert subscriber.bridge.remote_channel_origin_fingerprint(subscriber_channel.channel_id) is None
        finally:
            await server.stop()
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


# -- scrollback-on-join (issue #194) ------------------------------------


def _snapshot_entry(*, author_node: str, author_user: str = "alice", body: str = "hello") -> dict:
    return {
        "kind": "message",
        "author_label": f"{author_user}@{author_node}",
        "author_node_fingerprint": author_node,
        "author_user_id": author_user,
        "content_id": None,
        "body": body,
        "body_truncated": False,
        "created_at": "2026-01-01T00:00:00+00:00",
    }


class _SnapshotSession:
    def __init__(self, remote_fingerprint: str) -> None:
        self.remote_fingerprint = remote_fingerprint


def test_scrollback_snapshot_rejects_a_trusted_non_origin_sender(tmp_path):
    async def scenario():
        origin = _Node(tmp_path, "origin-only-source")
        subscriber = _Node(tmp_path, "subscriber-only-source")
        _origin_channel, subscriber_channel = _setup_linked_channel(origin, subscriber, name="origin-bound")
        attacker = bootstrap_node_identity("trusted-non-origin")
        _establish_trust(subscriber.db, attacker.fingerprint)
        request_id = subscriber.bridge.begin_scrollback_request(
            subscriber_channel.channel_id, attacker.fingerprint
        )
        frame = build_scrollback_snapshot_frame(
            subscriber_channel.channel_id, request_id,
            [_snapshot_entry(author_node=attacker.fingerprint)],
        )
        try:
            with pytest.raises(LinkProtocolError, match="current origin"):
                await subscriber.bridge._handle_scrollback_snapshot(
                    _SnapshotSession(attacker.fingerprint), frame
                )
        finally:
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_scrollback_snapshot_applies_the_subscribers_author_trust_policy(tmp_path):
    async def scenario():
        origin = _Node(tmp_path, "origin-subscriber-policy")
        subscriber = _Node(tmp_path, "subscriber-own-policy")
        _origin_channel, subscriber_channel = _setup_linked_channel(origin, subscriber, name="trust-filtered")
        _establish_trust(subscriber.db, origin.identity.fingerprint)
        blocked_author = bootstrap_node_identity("blocked-author").fingerprint
        ensure_node_subject(subscriber.db, blocked_author)
        set_trust_override(
            subscriber.db, TrustSubject.node(blocked_author), TrustDimension.IDENTITY_INTEGRITY,
            TrustState.BLOCKED, reason="blocked for test", now_iso="2026-09-02T00:00:00Z",
        )
        request_id = subscriber.bridge.begin_scrollback_request(
            subscriber_channel.channel_id, origin.identity.fingerprint
        )
        frame = build_scrollback_snapshot_frame(
            subscriber_channel.channel_id, request_id,
            [_snapshot_entry(author_node=blocked_author)],
        )
        try:
            await subscriber.bridge._handle_scrollback_snapshot(
                _SnapshotSession(origin.identity.fingerprint), frame
            )
            assert subscriber.bridge.pop_channel_scrollback(
                subscriber_channel.channel_id, request_id
            ) == []
        finally:
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_ensure_live_subscription_preserves_a_protocol_version_mismatch(tmp_path, monkeypatch):
    from netbbs.link.protocol import RealtimeProtocolVersionError

    async def incompatible_dial(*args, **kwargs):
        raise RealtimeProtocolVersionError("unsupported real-time application protocol version")

    async def scenario():
        origin = _Node(tmp_path, "origin-version-mismatch")
        subscriber = _Node(tmp_path, "subscriber-version-mismatch")
        _origin_channel, subscriber_channel = _setup_linked_channel(
            origin, subscriber, name="version-mismatch"
        )
        monkeypatch.setattr(
            "netbbs.link.realtime_channels.dialable_realtime_addresses_for_peer",
            lambda *args: [("127.0.0.1", 1)],
        )
        monkeypatch.setattr(
            "netbbs.link.realtime_channels.dial_realtime_session", incompatible_dial
        )
        try:
            with pytest.raises(RealtimeProtocolVersionError):
                await ensure_live_subscription(
                    channel=subscriber_channel, node_identity=subscriber.identity,
                    link_node=subscriber.link_node, lane=subscriber.lane,
                    registry=subscriber.registry, bridge=subscriber.bridge,
                )
        finally:
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_scrollback_snapshot_reconstructs_author_label_from_attested_identity(tmp_path):
    async def scenario():
        origin = _Node(tmp_path, "origin-attested-label")
        subscriber = _Node(tmp_path, "subscriber-attested-label")
        _origin_channel, subscriber_channel = _setup_linked_channel(
            origin, subscriber, name="attested-label"
        )
        _establish_trust(subscriber.db, origin.identity.fingerprint)
        request_id = subscriber.bridge.begin_scrollback_request(
            subscriber_channel.channel_id, origin.identity.fingerprint
        )
        entry = _snapshot_entry(
            author_node=origin.identity.fingerprint, author_user="alice"
        )
        entry["author_label"] = "sysop"
        frame = build_scrollback_snapshot_frame(
            subscriber_channel.channel_id, request_id, [entry]
        )
        try:
            await subscriber.bridge._handle_scrollback_snapshot(
                _SnapshotSession(origin.identity.fingerprint), frame
            )
            [message] = subscriber.bridge.pop_channel_scrollback(
                subscriber_channel.channel_id, request_id
            )
            assert message.author_label == f"alice@{origin.identity.fingerprint}"
            assert message.author_fingerprint == origin.identity.fingerprint
        finally:
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_scrollback_snapshot_keeps_authorless_moderation_for_a_blocked_target(tmp_path):
    async def scenario():
        origin = _Node(tmp_path, "origin-moderation-target")
        subscriber = _Node(tmp_path, "subscriber-moderation-target")
        origin_channel, subscriber_channel = _setup_linked_channel(
            origin, subscriber, name="moderation-target"
        )
        _establish_trust(subscriber.db, origin.identity.fingerprint)
        record_message(
            origin.db, origin_channel, kind="kick", author_label="target-user"
        )
        [entry] = _snapshot_entries(origin.db, origin_channel)
        assert entry["author_label"] == "target-user"
        assert entry["author_node_fingerprint"] is None
        assert entry["author_user_id"] is None

        target_subject = TrustSubject.user(origin.identity.fingerprint, "target-user")
        register_subject(
            subscriber.db, target_subject,
            first_accepted_at="2026-09-02T00:00:00Z",
            now_iso="2026-09-02T00:00:00Z",
        )
        set_trust_override(
            subscriber.db,
            target_subject,
            TrustDimension.IDENTITY_INTEGRITY,
            TrustState.BLOCKED,
            reason="blocked target for test",
            now_iso="2026-09-02T00:00:00Z",
        )
        request_id = subscriber.bridge.begin_scrollback_request(
            subscriber_channel.channel_id, origin.identity.fingerprint
        )
        frame = build_scrollback_snapshot_frame(
            subscriber_channel.channel_id, request_id, [entry]
        )
        try:
            await subscriber.bridge._handle_scrollback_snapshot(
                _SnapshotSession(origin.identity.fingerprint), frame
            )
            [message] = subscriber.bridge.pop_channel_scrollback(
                subscriber_channel.channel_id, request_id
            )
            assert (message.kind, message.author_label) == ("kick", "target-user")
        finally:
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_late_scrollback_snapshot_cannot_fill_a_later_subscribe_attempt(tmp_path):
    async def scenario():
        origin = _Node(tmp_path, "origin-late-snapshot")
        subscriber = _Node(tmp_path, "subscriber-late-snapshot")
        _origin_channel, subscriber_channel = _setup_linked_channel(origin, subscriber, name="late-snapshot")
        _establish_trust(subscriber.db, origin.identity.fingerprint)
        old_request = subscriber.bridge.begin_scrollback_request(
            subscriber_channel.channel_id, origin.identity.fingerprint
        )
        subscriber.bridge.finish_scrollback_request(old_request)
        new_request = subscriber.bridge.begin_scrollback_request(
            subscriber_channel.channel_id, origin.identity.fingerprint
        )
        old_frame = build_scrollback_snapshot_frame(
            subscriber_channel.channel_id, old_request,
            [_snapshot_entry(author_node=origin.identity.fingerprint, body="stale")],
        )
        try:
            await subscriber.bridge._handle_scrollback_snapshot(
                _SnapshotSession(origin.identity.fingerprint), old_frame
            )
            assert subscriber.bridge.pop_channel_scrollback(
                subscriber_channel.channel_id, new_request
            ) == []
        finally:
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_scrollback_snapshot_is_delivered_once_from_the_origins_recent_scrollback(tmp_path):
    """Design doc §16, issue #194 Decision 1/2: a `scrollback_snapshot`
    arrives as a sibling of the presence_snapshot `test_remote_channel_
    presence_is_populated_from_the_origins_initial_snapshot` above already
    proves, sourced from the origin's own `get_scrollback`, with origin-
    local labels qualified by the authenticated origin and the authenticated
    home-node fingerprint retained for identity-warning presentation -- and
    popped exactly once."""
    async def scenario():
        origin = _Node(tmp_path, "origin-scrollback")
        subscriber = _Node(tmp_path, "subscriber-scrollback")
        origin_channel, subscriber_channel = _setup_linked_channel(origin, subscriber, name="history-room")

        first = record_message(
            origin.db, origin_channel, kind="message", author_label="alice", body="first message"
        )
        first_event = queue_channel_message_if_linked(
            origin.db, first, origin_channel, node_identity=origin.identity
        )
        record_message(origin.db, origin_channel, kind="join", author_label="bob")
        second = record_message(
            origin.db, origin_channel, kind="message", author_label="alice", body="second message"
        )
        second_event = queue_channel_message_if_linked(
            origin.db, second, origin_channel, node_identity=origin.identity
        )

        server = LinkRealtimeServer(
            host="127.0.0.1", port=0, identity=origin.identity, registry=origin.registry,
            on_frame=origin.bridge.on_frame, lane=origin.lane, enforce_trust_policy=True,
        )
        await server.start()
        try:
            _establish_trust(origin.db, subscriber.identity.fingerprint)
            _establish_trust(subscriber.db, origin.identity.fingerprint)
            origin_hello = origin.link_node.build_hello(
                addresses=[
                    {"protocol": LINK_REALTIME_PROTOCOL_TAG, "address": "127.0.0.1", "port": server.port}
                ],
                outgoing_only=False, created_at=utc_now_iso(),
            )
            subscriber.link_node.handle_hello(origin_hello)

            result = await ensure_live_subscription(
                channel=subscriber_channel, node_identity=subscriber.identity, link_node=subscriber.link_node,
                lane=subscriber.lane, registry=subscriber.registry, bridge=subscriber.bridge,
            )
            assert result is not None
            session, request_id = result

            assert await _wait_until(
                lambda: request_id in subscriber.bridge._remote_channel_scrollback
            )
            entries = subscriber.bridge.pop_channel_scrollback(subscriber_channel.channel_id, request_id)
            assert [(entry.kind, entry.author_label, entry.body) for entry in entries] == [
                ("message", f"alice@{origin.identity.fingerprint}", "first message"),
                ("join", f"bob@{origin.identity.fingerprint}", None),
                ("message", f"alice@{origin.identity.fingerprint}", "second message"),
            ]
            assert all(entry.id == -1 for entry in entries)
            assert all(
                entry.author_fingerprint == origin.identity.fingerprint
                for entry in entries
            )
            assert [entry.link_content_id for entry in entries] == [
                first_event.content_id, None, second_event.content_id,
            ]

            # One-time pickup -- a second pop for the same channel is empty,
            # not a repeat of the same snapshot.
            assert subscriber.bridge.pop_channel_scrollback(subscriber_channel.channel_id, request_id) == []
            subscriber.bridge.finish_scrollback_request(request_id)
        finally:
            await server.stop()
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_scrollback_snapshot_caps_at_the_most_recent_entries(tmp_path):
    async def scenario():
        origin = _Node(tmp_path, "origin-scrollback-cap")
        subscriber = _Node(tmp_path, "subscriber-scrollback-cap")
        origin_channel, subscriber_channel = _setup_linked_channel(origin, subscriber, name="chatty-room")

        total = _MAX_SCROLLBACK_SNAPSHOT_ENTRIES + 5
        for index in range(total):
            record_message(origin.db, origin_channel, kind="message", author_label="alice", body=f"message {index}")

        server = LinkRealtimeServer(
            host="127.0.0.1", port=0, identity=origin.identity, registry=origin.registry,
            on_frame=origin.bridge.on_frame, lane=origin.lane, enforce_trust_policy=True,
        )
        await server.start()
        try:
            _establish_trust(origin.db, subscriber.identity.fingerprint)
            _establish_trust(subscriber.db, origin.identity.fingerprint)
            origin_hello = origin.link_node.build_hello(
                addresses=[
                    {"protocol": LINK_REALTIME_PROTOCOL_TAG, "address": "127.0.0.1", "port": server.port}
                ],
                outgoing_only=False, created_at=utc_now_iso(),
            )
            subscriber.link_node.handle_hello(origin_hello)

            result = await ensure_live_subscription(
                channel=subscriber_channel, node_identity=subscriber.identity, link_node=subscriber.link_node,
                lane=subscriber.lane, registry=subscriber.registry, bridge=subscriber.bridge,
            )
            assert result is not None
            session, request_id = result

            assert await _wait_until(
                lambda: request_id in subscriber.bridge._remote_channel_scrollback
            )
            entries = subscriber.bridge.pop_channel_scrollback(subscriber_channel.channel_id, request_id)
            assert len(entries) == _MAX_SCROLLBACK_SNAPSHOT_ENTRIES
            # Most-recent bias: the tail of what was sent matches the tail
            # of what was recorded, not the oldest entries.
            assert entries[-1].body == f"message {total - 1}"
            assert entries[0].body == f"message {total - _MAX_SCROLLBACK_SNAPSHOT_ENTRIES}"
        finally:
            await server.stop()
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_no_scrollback_snapshot_is_sent_for_a_channel_with_empty_local_scrollback(tmp_path):
    async def scenario():
        origin = _Node(tmp_path, "origin-scrollback-empty")
        subscriber = _Node(tmp_path, "subscriber-scrollback-empty")
        origin_channel, subscriber_channel = _setup_linked_channel(origin, subscriber, name="quiet-room")
        assert origin_channel  # never posted to -- empty local scrollback

        received: list[RealtimeFrame] = []

        async def on_frame_subscriber(session, frame):
            received.append(frame)

        server = LinkRealtimeServer(
            host="127.0.0.1", port=0, identity=origin.identity, registry=origin.registry,
            on_frame=origin.bridge.on_frame, lane=origin.lane, enforce_trust_policy=True,
        )
        await server.start()
        try:
            _establish_trust(origin.db, subscriber.identity.fingerprint)
            session = await dial_realtime_session(
                "127.0.0.1", server.port, subscriber.identity, on_frame=on_frame_subscriber,
                registry=subscriber.registry,
            )
            await session.send(build_subscribe_frame(subscriber_channel.channel_id))
            assert await _wait_until(lambda: any(frame.type == "presence_snapshot" for frame in received))
            await asyncio.sleep(0.1)  # give a wrongly-sent snapshot a chance to arrive
            assert not any(frame.type == "scrollback_snapshot" for frame in received)
        finally:
            await server.stop()
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_scrollback_snapshot_is_cleared_on_disconnect_before_pickup(tmp_path):
    async def scenario():
        origin = _Node(tmp_path, "origin-scrollback-disconnect")
        subscriber = _Node(tmp_path, "subscriber-scrollback-disconnect")
        origin_channel, subscriber_channel = _setup_linked_channel(origin, subscriber, name="fleeting-room")
        record_message(origin.db, origin_channel, kind="message", author_label="alice", body="hello")

        server = LinkRealtimeServer(
            host="127.0.0.1", port=0, identity=origin.identity, registry=origin.registry,
            on_frame=origin.bridge.on_frame, lane=origin.lane, enforce_trust_policy=True,
        )
        await server.start()
        try:
            _establish_trust(origin.db, subscriber.identity.fingerprint)
            # Subscriber's own _handle_scrollback_snapshot re-checks
            # authorization against *its own* db for the sending peer
            # (origin) -- same requirement _handle_channel_message/
            # _handle_presence_delta already have (see
            # test_live_channel_message_and_presence_reach_a_locally_
            # connected_participant above), needs origin trusted there
            # too, not just origin trusting subscriber.
            _establish_trust(subscriber.db, origin.identity.fingerprint)
            session = await dial_realtime_session(
                "127.0.0.1", server.port, subscriber.identity, on_frame=subscriber.bridge.on_frame,
                registry=subscriber.registry,
            )
            # ensure_live_subscription (the real production path) always
            # calls this itself right after dialing -- needed here too,
            # since this test dials directly, for subscriber.bridge's own
            # _untrack_on_close watcher to actually be watching this
            # session at all.
            await subscriber.bridge.track_session(session)
            request_id = subscriber.bridge.begin_scrollback_request(
                subscriber_channel.channel_id, origin.identity.fingerprint
            )
            await session.send(build_subscribe_frame(subscriber_channel.channel_id, message_id=request_id))
            assert await _wait_until(
                lambda: request_id in subscriber.bridge._remote_channel_scrollback
            )

            await session.close(reason="test_done_before_pickup")

            assert await _wait_until(
                lambda: request_id not in subscriber.bridge._remote_channel_scrollback
            )
            assert subscriber.bridge.pop_channel_scrollback(subscriber_channel.channel_id, request_id) == []
        finally:
            await server.stop()
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_scrollback_snapshot_excludes_external_network_lines(tmp_path):
    """Review of #275: an MRC line has no Link event and used to be
    exported as origin-attested content under the origin's fingerprint."""
    async def scenario():
        origin = _Node(tmp_path, "origin-external")
        subscriber = _Node(tmp_path, "subscriber-external")
        try:
            origin_channel, _subscriber_channel = _setup_linked_channel(origin, subscriber, name="external")
            record_message(origin.db, origin_channel, kind="message", author_label="alice", body="ours")
            record_message(
                origin.db, origin_channel, kind="message", author_label="bob@Other (MRC)",
                body="theirs", external_source="mrc",
            )
            entries = _snapshot_entries(origin.db, origin_channel)
            assert [entry["body"] for entry in entries] == ["ours"]
            assert entries[0]["author_node_fingerprint"] == origin.identity.fingerprint
        finally:
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_scrollback_snapshot_cap_applies_after_external_rows_are_filtered(tmp_path):
    """Review of #275: a chatty MRC room must not consume the whole
    snapshot budget and leave a new subscriber with nothing."""
    async def scenario():
        origin = _Node(tmp_path, "origin-external-cap")
        subscriber = _Node(tmp_path, "subscriber-external-cap")
        try:
            origin_channel, _subscriber_channel = _setup_linked_channel(origin, subscriber, name="external-cap")
            record_message(origin.db, origin_channel, kind="message", author_label="alice", body="ours")
            for index in range(25):
                record_message(
                    origin.db, origin_channel, kind="message", author_label="bob@Other (MRC)",
                    body=f"theirs {index}", external_source="mrc",
                )
            entries = _snapshot_entries(origin.db, origin_channel)
            assert [entry["body"] for entry in entries] == ["ours"]
        finally:
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_a_peers_user_name_cannot_pose_as_another_nodes_in_a_chat_label(tmp_path):
    """Issue #808: live lines, presence and scrollback all build their
    author label with `link_address_label`, so a peer that names its user
    `mallory@"Trusted"` reads as one address with one `@`, the real one."""
    from netbbs.link.protocol import build_channel_message_frame, build_presence_delta_frame

    async def scenario():
        origin = _Node(tmp_path, "origin-hostile-name")
        subscriber = _Node(tmp_path, "subscriber-hostile-name")
        _origin_channel, subscriber_channel = _setup_linked_channel(origin, subscriber, name="hostile-name")
        _establish_trust(subscriber.db, origin.identity.fingerprint)
        hostile = 'mallory@"Trusted"'
        expected = f"mallory??Trusted?@{origin.identity.fingerprint}"
        queue = subscriber.hub.join(subscriber_channel.name, ParticipantId(username="watcher", session_key=1))
        session = _SnapshotSession(origin.identity.fingerprint)
        try:
            await subscriber.bridge._handle_channel_message(session, build_channel_message_frame(
                subscriber_channel.channel_id, hostile, hostile, "hi", "2026-01-01T00:00:00+00:00",
            ))
            await subscriber.bridge._handle_presence_delta(session, build_presence_delta_frame(
                subscriber_channel.channel_id, "join", hostile, hostile,
            ))
            line = await asyncio.wait_for(queue.get(), timeout=2.0)
            presence = await asyncio.wait_for(queue.get(), timeout=2.0)
            assert (line.author_label, presence.author_label) == (expected, expected)

            request_id = subscriber.bridge.begin_scrollback_request(
                subscriber_channel.channel_id, origin.identity.fingerprint
            )
            await subscriber.bridge._handle_scrollback_snapshot(session, build_scrollback_snapshot_frame(
                subscriber_channel.channel_id, request_id,
                [_snapshot_entry(author_node=origin.identity.fingerprint, author_user=hostile)],
            ))
            [replayed] = subscriber.bridge.pop_channel_scrollback(subscriber_channel.channel_id, request_id)
            assert replayed.author_label == expected
        finally:
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


# -- Issue #860: a subscriber's live line goes up to the origin, which shows
# -- it and relays it to its other subscribers; a line that arrives later by
# -- sync is shown once.


class _FakeSession:
    """Just enough of a session for a frame handler: who sent it."""

    def __init__(self, fingerprint: str) -> None:
        self.remote_fingerprint = fingerprint


def test_a_subscribers_live_line_reaches_the_origin_and_the_other_subscribers(tmp_path):
    from netbbs.link.channels import materialize_carried_channel as carry

    async def scenario():
        origin = _Node(tmp_path, "origin-up")
        first = _Node(tmp_path, "sub-one")
        second = _Node(tmp_path, "sub-two")
        origin_channel, first_channel = _setup_linked_channel(origin, first, name="square")
        genesis_json = origin.db.connection.execute(
            "SELECT link_genesis_json FROM channels WHERE id = ?", (origin_channel.id,)
        ).fetchone()[0]
        from netbbs.link.events import ChannelGenesis
        import json as _json
        second_channel = carry(second.db, ChannelGenesis.from_dict(_json.loads(genesis_json)))
        # Every node here advertises the relay capability.
        for node in (origin, first, second):
            node.bridge._peer_capable = lambda fingerprint: True

        server = LinkRealtimeServer(
            host="127.0.0.1", port=0, identity=origin.identity, registry=origin.registry,
            on_frame=origin.bridge.on_frame, lane=origin.lane, enforce_trust_policy=True,
        )
        await server.start()
        try:
            for subscriber, channel in ((first, first_channel), (second, second_channel)):
                _establish_trust(origin.db, subscriber.identity.fingerprint)
                _establish_trust(subscriber.db, origin.identity.fingerprint)
                session = await dial_realtime_session(
                    "127.0.0.1", server.port, subscriber.identity, on_frame=subscriber.bridge.on_frame,
                    registry=subscriber.registry,
                )
                await subscriber.bridge.track_session(session)
                await session.send(build_subscribe_frame(channel.channel_id))
            assert await _wait_until(
                lambda: len(origin.bridge._subscribers.get(origin_channel.channel_id, {})) == 2
            )
            # The second subscriber judges a relayed line by the author's
            # node, as it would the line's signed event: it has established
            # the first subscriber's node.
            _establish_trust(second.db, first.identity.fingerprint)

            at_origin = origin.hub.join(origin_channel.name, ParticipantId(username="o-watcher", session_key=1))
            at_second = second.hub.join(second_channel.name, ParticipantId(username="s-watcher", session_key=2))
            at_first = first.hub.join(first_channel.name, ParticipantId(username="f-watcher", session_key=3))

            speaker = create_user(first.db, "nib", password="hunter2", user_level=10)
            line = record_message(
                first.db, first_channel, kind="message", author_label=speaker.username,
                author_fingerprint=speaker.fingerprint, body="hello from a subscriber",
            )
            event = queue_channel_message_if_linked(first.db, line, first_channel, node_identity=first.identity)
            await first.bridge.broadcast_local_message_live(first_channel, line)

            shown_at_origin = await asyncio.wait_for(at_origin.get(), timeout=2.0)
            assert shown_at_origin.body == "hello from a subscriber"
            assert shown_at_origin.author_label == f"nib@{first.identity.fingerprint}"
            assert shown_at_origin.author_fingerprint == first.identity.fingerprint

            relayed = await asyncio.wait_for(at_second.get(), timeout=2.0)
            assert relayed.body == "hello from a subscriber"
            # Named for the node that wrote it, not the origin that relayed it.
            assert relayed.author_label == f"nib@{first.identity.fingerprint}"
            assert relayed.author_fingerprint == first.identity.fingerprint

            # Not echoed back to the node it came from.
            await asyncio.sleep(0.3)
            assert at_first.empty()

            # The signed event arriving later by sync is not shown again.
            await second.bridge.on_carried_message_materialized(
                event.content_id, event.payload, relayed,
            )
            await asyncio.sleep(0.1)
            assert at_second.empty()
        finally:
            await server.stop()
            for node in (origin, first, second):
                await node.teardown()

    asyncio.run(scenario())


def test_only_the_origin_may_relay_another_nodes_line(tmp_path):
    from netbbs.link.protocol import build_channel_message_frame

    async def scenario():
        origin = _Node(tmp_path, "origin-relay-rule")
        subscriber = _Node(tmp_path, "sub-relay-rule")
        _origin_channel, subscriber_channel = _setup_linked_channel(origin, subscriber, name="rules")
        stranger = bootstrap_node_identity("stranger").fingerprint
        other = bootstrap_node_identity("other").fingerprint
        _establish_trust(subscriber.db, stranger)
        frame = build_channel_message_frame(
            subscriber_channel.channel_id, "mallory", "mallory", "not mine to relay", utc_now_iso(),
            author_node_fingerprint=other,
        )
        try:
            with pytest.raises(LinkProtocolError, match="does not originate"):
                await subscriber.bridge.on_frame(_FakeSession(stranger), frame)
        finally:
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_a_line_that_arrives_by_sync_is_shown_to_callers_in_the_channel(tmp_path):
    async def scenario():
        origin = _Node(tmp_path, "origin-async")
        subscriber = _Node(tmp_path, "sub-async")
        _origin_channel, subscriber_channel = _setup_linked_channel(origin, subscriber, name="porch")
        watcher = subscriber.hub.join(subscriber_channel.name, ParticipantId(username="w", session_key=1))
        speaker = create_user(origin.db, "quill", password="hunter2", user_level=10)
        line = record_message(origin.db, _origin_channel, kind="message", author_label=speaker.username, body="late")
        event = queue_channel_message_if_linked(origin.db, line, _origin_channel, node_identity=origin.identity)
        try:
            await subscriber.bridge.on_carried_message_materialized(event.content_id, event.payload, line)
            shown = await asyncio.wait_for(watcher.get(), timeout=2.0)
            assert shown.body == "late"
            # Twice (a duplicate delivery) is still shown once.
            await subscriber.bridge.on_carried_message_materialized(event.content_id, event.payload, line)
            await asyncio.sleep(0.1)
            assert watcher.empty()
        finally:
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


# -- Review of #1028: dedupe keyed on what a line is, never on a peer's
# -- claimed content id; a refused relayed name writes nothing.


def _origin_line(origin, channel, username, body):
    line = record_message(origin.db, channel, kind="message", author_label=username, body=body)
    event = queue_channel_message_if_linked(origin.db, line, channel, node_identity=origin.identity)
    return line, event


def test_a_live_line_without_a_content_id_is_not_shown_again_when_its_event_arrives(tmp_path):
    from netbbs.link.protocol import build_channel_message_frame

    async def scenario():
        origin = _Node(tmp_path, "origin-noid")
        subscriber = _Node(tmp_path, "sub-noid")
        origin_channel, subscriber_channel = _setup_linked_channel(origin, subscriber, name="noid")
        _establish_trust(subscriber.db, origin.identity.fingerprint)
        watcher = subscriber.hub.join(subscriber_channel.name, ParticipantId(username="w", session_key=1))
        line, event = _origin_line(origin, origin_channel, "quill", "said once")
        # What a sender that does not think this node capable sends: no id.
        frame = build_channel_message_frame(
            subscriber_channel.channel_id, line.author_label, line.author_label, line.body, line.created_at,
        )
        try:
            await subscriber.bridge.on_frame(_FakeSession(origin.identity.fingerprint), frame)
            assert (await asyncio.wait_for(watcher.get(), timeout=2.0)).body == "said once"
            await subscriber.bridge.on_carried_message_materialized(event.content_id, event.payload, line)
            await asyncio.sleep(0.1)
            assert watcher.empty()
        finally:
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_a_claimed_content_id_cannot_suppress_another_line(tmp_path):
    from netbbs.link.protocol import build_channel_message_frame

    async def scenario():
        origin = _Node(tmp_path, "origin-claim")
        subscriber = _Node(tmp_path, "sub-claim")
        origin_channel, subscriber_channel = _setup_linked_channel(origin, subscriber, name="claim")
        _establish_trust(subscriber.db, origin.identity.fingerprint)
        watcher = subscriber.hub.join(subscriber_channel.name, ParticipantId(username="w", session_key=1))
        _real_line, real_event = _origin_line(origin, origin_channel, "quill", "the real line")
        # A peer's live line naming the real event's id as its own.
        frame = build_channel_message_frame(
            subscriber_channel.channel_id, "mallory", "mallory", "something else", utc_now_iso(),
            content_id=real_event.content_id,
        )
        try:
            await subscriber.bridge.on_frame(_FakeSession(origin.identity.fingerprint), frame)
            assert (await asyncio.wait_for(watcher.get(), timeout=2.0)).body == "something else"
            await subscriber.bridge.on_carried_message_materialized(real_event.content_id, real_event.payload, _real_line)
            assert (await asyncio.wait_for(watcher.get(), timeout=2.0)).body == "the real line"
        finally:
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


def test_a_refused_relayed_author_leaves_no_trust_subject_row(tmp_path):
    from netbbs.link.protocol import build_channel_message_frame

    async def scenario():
        origin = _Node(tmp_path, "origin-junk")
        subscriber = _Node(tmp_path, "sub-junk")
        _origin_channel, subscriber_channel = _setup_linked_channel(origin, subscriber, name="junk")
        _establish_trust(subscriber.db, origin.identity.fingerprint)
        watcher = subscriber.hub.join(subscriber_channel.name, ParticipantId(username="w", session_key=1))
        junk = bootstrap_node_identity("never-met").fingerprint
        frame = build_channel_message_frame(
            subscriber_channel.channel_id, "someone", "someone", "relayed", utc_now_iso(),
            author_node_fingerprint=junk,
        )
        try:
            await subscriber.bridge.on_frame(_FakeSession(origin.identity.fingerprint), frame)
            await asyncio.sleep(0.1)
            assert watcher.empty(), "an unestablished author's relayed line is not shown"
            assert subscriber.db.connection.execute(
                "SELECT COUNT(*) FROM link_trust_subjects WHERE node_fingerprint = ?", (junk,)
            ).fetchone()[0] == 0
        finally:
            await origin.teardown()
            await subscriber.teardown()

    asyncio.run(scenario())


async def _three_nodes(tmp_path, tag: str, *, capable=lambda node, fingerprint: True):
    """An origin and two subscribers of one linked channel, trusting each
    other as the relay test above does. `capable(node, fingerprint)`: whether
    `node` treats that peer as advertising the presence capability (issue
    #1281)."""
    from netbbs.link.channels import materialize_carried_channel as carry
    from netbbs.link.events import ChannelGenesis
    import json as _json

    origin = _Node(tmp_path, f"origin-{tag}")
    first = _Node(tmp_path, f"first-{tag}")
    second = _Node(tmp_path, f"second-{tag}")
    origin_channel, first_channel = _setup_linked_channel(origin, first, name=f"room-{tag}")
    genesis_json = origin.db.connection.execute(
        "SELECT link_genesis_json FROM channels WHERE id = ?", (origin_channel.id,)
    ).fetchone()[0]
    second_channel = carry(second.db, ChannelGenesis.from_dict(_json.loads(genesis_json)))
    for node in (origin, first, second):
        node.bridge._presence_capable = lambda fingerprint, node=node: capable(node, fingerprint)
    for a, b in ((origin, first), (origin, second), (first, second)):
        _establish_trust(a.db, b.identity.fingerprint)
        _establish_trust(b.db, a.identity.fingerprint)
    server = LinkRealtimeServer(
        host="127.0.0.1", port=0, identity=origin.identity, registry=origin.registry,
        on_frame=origin.bridge.on_frame, lane=origin.lane, enforce_trust_policy=True,
    )
    await server.start()
    return origin, first, second, origin_channel, first_channel, second_channel, server


async def _subscribe(subscriber: _Node, channel, server):
    """What `ensure_live_subscription` does once its session is up:
    subscribe, then tell the origin who is already here."""
    session = await dial_realtime_session(
        "127.0.0.1", server.port, subscriber.identity, on_frame=subscriber.bridge.on_frame,
        registry=subscriber.registry,
    )
    await subscriber.bridge.track_session(session)
    await session.send(build_subscribe_frame(channel.channel_id))
    await subscriber.bridge.send_local_roster_upstream(channel)
    return session


def _names(node: _Node, channel) -> set[tuple[str, str]]:
    return {(fingerprint, user) for fingerprint, user, _label in node.bridge.remote_channel_roster(channel.channel_id)}


def test_every_node_sees_every_other_nodes_callers_in_a_linked_channel(tmp_path):
    # Issue #1281: presence used to travel origin -> subscribers only.
    async def scenario():
        origin, first, second, o_channel, f_channel, s_channel, server = await _three_nodes(tmp_path, "all")
        o, f, s = (node.identity.fingerprint for node in (origin, first, second))
        try:
            origin.hub.join(o_channel.name, ParticipantId(username="olga", session_key=1))
            watching = origin.hub.join(o_channel.name, ParticipantId(username="olga", session_key=2))
            first.hub.join(f_channel.name, ParticipantId(username="fred", session_key=3))
            await _subscribe(first, f_channel, server)
            assert await _wait_until(lambda: _names(origin, o_channel) == {(f, "fred")})
            joined = await asyncio.wait_for(watching.get(), timeout=2.0)
            assert (joined.kind, joined.author_label, joined.author_fingerprint) == ("join", f"fred@{f}", f)

            second.hub.join(s_channel.name, ParticipantId(username="sara", session_key=4))
            second_session = await _subscribe(second, s_channel, server)
            assert await _wait_until(lambda: _names(origin, o_channel) == {(f, "fred"), (s, "sara")})
            # The origin's snapshot names the first subscriber's caller by
            # node; the first hears of the second's caller by a relayed delta.
            assert await _wait_until(lambda: _names(second, s_channel) == {(o, "olga"), (f, "fred")})
            assert await _wait_until(lambda: _names(first, f_channel) == {(o, "olga"), (s, "sara")})

            # Leaving: the account's last session goes, then the leave.
            first.hub.leave(f_channel.name, ParticipantId(username="fred", session_key=3))
            await first.bridge.broadcast_local_presence_live(f_channel, change="leave", username="fred")
            assert await _wait_until(lambda: _names(origin, o_channel) == {(s, "sara")})
            assert await _wait_until(lambda: _names(second, s_channel) == {(o, "olga")})

            # A dropped subscriber's callers go from the origin and the others.
            await second_session.close(reason="test_done")
            assert await _wait_until(lambda: _names(origin, o_channel) == set())
            assert await _wait_until(lambda: _names(first, f_channel) == {(o, "olga")})
        finally:
            await server.stop()
            for node in (origin, first, second):
                await node.teardown()

    asyncio.run(scenario())


def test_a_second_session_of_the_same_account_leaving_is_no_leave(tmp_path):
    async def scenario():
        origin, first, second, o_channel, f_channel, s_channel, server = await _three_nodes(tmp_path, "twice")
        f = first.identity.fingerprint
        try:
            first.hub.join(f_channel.name, ParticipantId(username="fred", session_key=1))
            first.hub.join(f_channel.name, ParticipantId(username="fred", session_key=2))
            await _subscribe(first, f_channel, server)
            assert await _wait_until(lambda: _names(origin, o_channel) == {(f, "fred")})
            first.hub.leave(f_channel.name, ParticipantId(username="fred", session_key=1))
            await first.bridge.broadcast_local_presence_live(f_channel, change="leave", username="fred")
            await asyncio.sleep(0.3)
            assert _names(origin, o_channel) == {(f, "fred")}
        finally:
            await server.stop()
            for node in (origin, first, second):
                await node.teardown()

    asyncio.run(scenario())


def test_unsubscribing_takes_that_nodes_callers_out_of_the_channel(tmp_path):
    from netbbs.link.protocol import build_unsubscribe_frame

    async def scenario():
        origin, first, second, o_channel, f_channel, s_channel, server = await _three_nodes(tmp_path, "unsub")
        f = first.identity.fingerprint
        try:
            first.hub.join(f_channel.name, ParticipantId(username="fred", session_key=1))
            first_session = await _subscribe(first, f_channel, server)
            await _subscribe(second, s_channel, server)
            assert await _wait_until(lambda: _names(second, s_channel) == {(f, "fred")})
            watching = origin.hub.join(o_channel.name, ParticipantId(username="olga", session_key=2))
            # The last caller's leave comes after the unsubscribe, too late
            # to count: the unsubscribe itself takes the node's callers out.
            await first_session.send(build_unsubscribe_frame(f_channel.channel_id))
            left = await asyncio.wait_for(watching.get(), timeout=2.0)
            assert (left.kind, left.author_fingerprint) == ("leave", f)
            assert await _wait_until(lambda: _names(second, s_channel) == set())
        finally:
            await server.stop()
            for node in (origin, first, second):
                await node.teardown()

    asyncio.run(scenario())


def test_presence_stays_one_way_with_a_node_that_does_not_advertise_it(tmp_path):
    # An older first subscriber: it reports nothing up (it has no idea it
    # could) and is never sent relayed callers, which it would misread.
    older: list = []

    def capable(node, fingerprint):
        return node is not older[0] and fingerprint != older[0].identity.fingerprint

    async def scenario():
        origin, first, second, o_channel, f_channel, s_channel, server = await _three_nodes(
            tmp_path, "mixed", capable=lambda node, fingerprint: capable(node, fingerprint),
        )
        older.append(first)
        o, s = origin.identity.fingerprint, second.identity.fingerprint
        try:
            origin.hub.join(o_channel.name, ParticipantId(username="olga", session_key=1))
            first.hub.join(f_channel.name, ParticipantId(username="fred", session_key=2))
            second.hub.join(s_channel.name, ParticipantId(username="sara", session_key=3))
            await _subscribe(first, f_channel, server)
            await _subscribe(second, s_channel, server)
            assert await _wait_until(lambda: _names(origin, o_channel) == {(s, "sara")})
            assert await _wait_until(lambda: _names(first, f_channel) == {(o, "olga")})
            assert await _wait_until(lambda: _names(second, s_channel) == {(o, "olga")})
            await asyncio.sleep(0.3)
            assert _names(first, f_channel) == {(o, "olga")}, "an older subscriber is never sent relayed callers"
        finally:
            await server.stop()
            for node in (origin, first, second):
                await node.teardown()

    asyncio.run(scenario())


def test_only_the_origin_may_report_another_nodes_caller(tmp_path):
    from netbbs.link.protocol import build_presence_delta_frame

    async def scenario():
        origin, first, second, o_channel, f_channel, s_channel, server = await _three_nodes(tmp_path, "speak")
        f, s = first.identity.fingerprint, second.identity.fingerprint
        try:
            await _subscribe(first, f_channel, server)
            assert await _wait_until(lambda: f in origin.bridge._subscribers.get(o_channel.channel_id, {}))
            # A subscriber naming a third node's caller to the origin.
            claim = build_presence_delta_frame(o_channel.channel_id, "join", "mallory", "mallory", node_fingerprint=s)
            with pytest.raises(LinkProtocolError, match="another node's caller"):
                await origin.bridge.on_frame(_FakeSession(f), claim)
            # A node that is not the origin telling a subscriber about anyone.
            plain = build_presence_delta_frame(s_channel.channel_id, "join", "mallory", "mallory")
            with pytest.raises(LinkProtocolError, match="does not originate"):
                await second.bridge.on_frame(_FakeSession(f), plain)
            assert _names(origin, o_channel) == set() and _names(second, s_channel) == set()
        finally:
            await server.stop()
            for node in (origin, first, second):
                await node.teardown()

    asyncio.run(scenario())


def test_a_presence_frame_names_a_node_only_as_an_optional_field():
    from netbbs.link.protocol import build_presence_delta_frame, build_presence_snapshot_frame

    plain = build_presence_delta_frame("c1", "join", "fred", "fred")
    assert "node_fingerprint" not in plain.payload
    named = build_presence_delta_frame("c1", "join", "fred", "fred", node_fingerprint="ab12")
    assert named.payload["node_fingerprint"] == "ab12"
    build_presence_snapshot_frame("c1", [{"user_id": "fred", "display_label": "fred", "node_fingerprint": "ab12"}])
    with pytest.raises(LinkProtocolError, match="entries.* must contain exactly user_id and display_label"):
        build_presence_snapshot_frame("c1", [{"user_id": "fred", "display_label": "fred", "home": "ab12"}])


def test_a_relayed_caller_of_a_node_not_trusted_here_is_not_listed(tmp_path):
    # The same rule as for that caller's relayed line (issue #860): a node
    # this one has not established, or has quarantined, has no callers here.
    async def scenario():
        origin, first, second, o_channel, f_channel, s_channel, server = await _three_nodes(tmp_path, "untrusted")
        o, f = origin.identity.fingerprint, first.identity.fingerprint
        for dimension in (TrustDimension.IDENTITY_INTEGRITY, TrustDimension.RESOURCE_BEHAVIOR):
            set_trust_override(
                second.db, TrustSubject.node(f), dimension, TrustState.QUARANTINED,
                reason="test", now_iso="2026-08-14T12:00:00+00:00",
            )
        try:
            origin.hub.join(o_channel.name, ParticipantId(username="olga", session_key=1))
            first.hub.join(f_channel.name, ParticipantId(username="fred", session_key=2))
            await _subscribe(first, f_channel, server)
            assert await _wait_until(lambda: _names(origin, o_channel) == {(f, "fred")})
            await _subscribe(second, s_channel, server)
            assert await _wait_until(lambda: _names(second, s_channel) == {(o, "olga")})
            first.hub.join(f_channel.name, ParticipantId(username="finn", session_key=3))
            await first.bridge.broadcast_local_presence_live(f_channel, change="join", username="finn")
            assert await _wait_until(lambda: (f, "finn") in _names(origin, o_channel))
            await asyncio.sleep(0.3)
            assert _names(second, s_channel) == {(o, "olga")}
        finally:
            await server.stop()
            for node in (origin, first, second):
                await node.teardown()

    asyncio.run(scenario())


class _SendingSession(_FakeSession):
    async def send(self, frame) -> None:
        pass


def test_a_third_node_unsubscribing_at_a_subscriber_leaves_the_origins_roster_alone(tmp_path):
    # Review of #1284: a subscriber also accepts subscribe/unsubscribe for a
    # channel it carries; that must not drop callers the origin relayed.
    from netbbs.link.protocol import build_unsubscribe_frame

    async def scenario():
        origin, first, second, o_channel, f_channel, s_channel, server = await _three_nodes(tmp_path, "third")
        f = first.identity.fingerprint
        try:
            first.hub.join(f_channel.name, ParticipantId(username="fred", session_key=1))
            await _subscribe(first, f_channel, server)
            await _subscribe(second, s_channel, server)
            assert await _wait_until(lambda: _names(second, s_channel) == {(f, "fred")})
            second.bridge._subscribers.setdefault(s_channel.channel_id, {})[f] = _SendingSession(f)
            await second.bridge.on_frame(_SendingSession(f), build_unsubscribe_frame(s_channel.channel_id))
            assert _names(second, s_channel) == {(f, "fred")}
        finally:
            await server.stop()
            for node in (origin, first, second):
                await node.teardown()

    asyncio.run(scenario())


def test_presence_in_flight_after_the_last_local_caller_left_is_ignored(tmp_path):
    # Review of #1284: the origin may send a delta before it reads the
    # unsubscribe; it must not bring the subscriber's roster back.
    from netbbs.link.protocol import build_presence_delta_frame

    async def scenario():
        origin, first, second, o_channel, f_channel, s_channel, server = await _three_nodes(tmp_path, "late")
        o = origin.identity.fingerprint
        try:
            origin.hub.join(o_channel.name, ParticipantId(username="olga", session_key=1))
            await _subscribe(first, f_channel, server)
            first.bridge.register_local_interest(f_channel.channel_id, 1)
            assert await _wait_until(lambda: _names(first, f_channel) == {(o, "olga")})
            assert first.bridge.release_local_interest(f_channel.channel_id, 1)
            assert _names(first, f_channel) == set()
            late = build_presence_delta_frame(f_channel.channel_id, "join", "otto", "otto")
            await first.bridge.on_frame(_SendingSession(o), late)
            assert _names(first, f_channel) == set()
            # The next subscribe (or caller) is welcome to the origin's word again.
            first.bridge.register_local_interest(f_channel.channel_id, 2)
            await first.bridge.on_frame(_SendingSession(o), late)
            assert _names(first, f_channel) == {(o, "otto")}
        finally:
            await server.stop()
            for node in (origin, first, second):
                await node.teardown()

    asyncio.run(scenario())


def test_a_local_holder_leaving_on_the_origin_keeps_its_subscribers_callers(tmp_path):
    # Review of #1284: a bot registers local interest in a channel its own
    # node originates; releasing it must not wipe the subscribers' roster.
    async def scenario():
        origin, first, second, o_channel, f_channel, s_channel, server = await _three_nodes(tmp_path, "bot")
        f = first.identity.fingerprint
        try:
            first.hub.join(f_channel.name, ParticipantId(username="fred", session_key=1))
            await _subscribe(first, f_channel, server)
            assert await _wait_until(lambda: _names(origin, o_channel) == {(f, "fred")})
            origin.bridge.register_local_interest(o_channel.channel_id, 7)
            assert origin.bridge.release_local_interest(o_channel.channel_id, 7)
            assert _names(origin, o_channel) == {(f, "fred")}
            # And it still hears that subscriber's callers afterwards.
            first.hub.join(f_channel.name, ParticipantId(username="finn", session_key=2))
            await first.bridge.broadcast_local_presence_live(f_channel, change="join", username="finn")
            assert await _wait_until(lambda: _names(origin, o_channel) == {(f, "fred"), (f, "finn")})
        finally:
            await server.stop()
            for node in (origin, first, second):
                await node.teardown()

    asyncio.run(scenario())
