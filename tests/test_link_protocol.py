"""
Tests for `netbbs.link.protocol` — the NetBBS Link handshake/gossip
protocol (design doc §11/§12). Driven entirely against
`tests/link_harness.py`'s `ScriptedTransport`, proving
the protocol logic is genuinely transport-agnostic: nothing here opens
a socket or makes an HTTP call.
"""

from __future__ import annotations

import base64
from dataclasses import replace

import pytest

from netbbs.link.events import (
    build_board_closure,
    build_board_genesis,
    build_board_origin_transfer_accepted,
    build_board_origin_transfer_offer,
    build_board_post,
    build_board_post_edit,
    build_board_post_moderator_edit,
    build_board_post_tombstone,
    build_channel_genesis,
    build_channel_message,
    build_endpoint_descriptor,
    build_file_area_genesis,
    build_file_descriptor,
    build_key_transition,
    build_link_message,
    build_link_message_accepted,
    build_link_message_bounced,
)
from netbbs.link.node_identity import bootstrap_node_identity, rotate_operational_key
from netbbs.link.protocol import (
    REALTIME_FRAME_TYPES,
    REALTIME_PROTOCOL_VERSION,
    HelloMessage,
    LinkNode,
    LinkProtocolError,
    PeerListMessage,
    RealtimeFrame,
    RealtimeIdentityPayload,
    RealtimeProtocolVersionError,
    RealtimeReplayWindow,
    build_channel_message_frame,
    build_close_frame,
    build_direct_message_frame,
    build_direct_chat_frame,
    build_relay_ready_frame,
    build_relay_reject_frame,
    build_relay_request_frame,
    build_relay_waiting_frame,
    build_error_frame,
    build_ping_frame,
    build_pong_frame,
    build_node_presence_delta_frame,
    build_node_presence_snapshot_frame,
    build_presence_delta_frame,
    build_presence_snapshot_frame,
    build_scrollback_snapshot_frame,
    build_subscribe_frame,
    build_unsubscribe_frame,
    validate_realtime_frame_payload,
)
from tests.link_harness import FakeClock, ScriptedTransport, spawn_node


def _snapshot_entry(**overrides):
    entry = {
        "kind": "message",
        "author_label": "Alice@origin",
        "author_node_fingerprint": "origin",
        "author_user_id": "Alice",
        "content_id": None,
        "body": "hi",
        "body_truncated": False,
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    entry.update(overrides)
    return entry


@pytest.mark.parametrize("frame_type", sorted(REALTIME_FRAME_TYPES))
def test_realtime_frame_round_trips_every_message_type(frame_type):
    frame = RealtimeFrame(type=frame_type, message_id="message_1", payload={"nested": [True, None, 7]})

    assert RealtimeFrame.from_json_bytes(frame.to_json_bytes()) == frame


def test_realtime_frame_rejects_the_pre_snapshot_identity_protocol_version():
    assert REALTIME_PROTOCOL_VERSION == 4
    with pytest.raises(LinkProtocolError, match="unsupported real-time protocol version"):
        RealtimeFrame.from_json_bytes(
            b'{"version":1,"type":"ping","message_id":"m1","payload":{}}'
        )


def _wire(fields: str = '"type":"ping","message_id":"m1","payload":{}') -> bytes:
    """A frame of the version in force, so that the version is not what is
    wrong with it."""
    return f'{{"version":{REALTIME_PROTOCOL_VERSION},{fields}}}'.encode()


@pytest.mark.parametrize(
    ("wire", "reason"),
    [
        (_wire('"version":1,"type":"ping","message_id":"m1","payload":{}'), "duplicate key 'version'"),
        (_wire('"type":"future","message_id":"m1","payload":{}'), "unsupported real-time frame type 'future'"),
        (_wire('"type":[],"message_id":"m1","payload":{}'), "unsupported real-time frame type"),
        (b'{"version":true,"type":"ping","message_id":"m1","payload":{}}', "unsupported real-time protocol version"),
        (_wire('"type":"ping","message_id":"m1","payload":{"n":1.5}'), "must not contain floating-point"),
        (_wire('"type":"ping","message_id":"m1","payload":{"n":9007199254740992}'), "exceeds the interoperable JSON"),
        (_wire('"type":"ping","message_id":"bad id","payload":{}'), "at most 64 ASCII letters"),
        (_wire('"type":"ping","message_id":"m1","payload":{},"extra":true'), "must contain exactly version, type"),
        (b"\xff", "malformed real-time JSON"),
    ],
)
def test_realtime_frame_rejects_ambiguous_or_invalid_wire_json(wire, reason):
    assert RealtimeFrame.from_json_bytes(_wire()).type == "ping"  # nothing else is wrong with these
    with pytest.raises(LinkProtocolError, match=reason):
        RealtimeFrame.from_json_bytes(wire)


def test_realtime_frame_enforces_plaintext_limit_on_encode_and_decode():
    frame = RealtimeFrame(type="channel_message", message_id="m1", payload={"body": "x" * 17000})

    with pytest.raises(LinkProtocolError, match="16 KiB"):
        frame.to_json_bytes()
    with pytest.raises(LinkProtocolError, match="16 KiB"):
        RealtimeFrame.from_json_bytes(b"x" * (16 * 1024 + 1))


def test_realtime_identity_payload_verifies_root_authorized_noise_static_key():
    identity = bootstrap_node_identity("alice")
    payload = RealtimeIdentityPayload.for_node(identity)
    parsed = RealtimeIdentityPayload.from_json_bytes(payload.to_json_bytes())

    root_key = parsed.verify_noise_static(base64.b64decode(parsed.noise_static_key))

    assert bytes(root_key) == bytes(identity.root.verify_key)
    assert all(item.payload["purpose"] == "transport" for item in parsed.transport_transitions)


def test_realtime_identity_payload_rejects_an_incompatible_application_version():
    identity = bootstrap_node_identity("legacy-realtime-peer")
    payload = replace(
        RealtimeIdentityPayload.for_node(identity), realtime_protocol_version=1
    )

    with pytest.raises(LinkProtocolError, match="application protocol version"):
        RealtimeIdentityPayload.from_json_bytes(payload.to_json_bytes())


def test_realtime_identity_payload_classifies_the_v1_wire_shape_as_incompatible():
    identity = bootstrap_node_identity("actual-v1-realtime-peer")
    payload = RealtimeIdentityPayload.for_node(identity).to_dict()
    del payload["realtime_protocol_version"]
    payload["version"] = 1

    with pytest.raises(RealtimeProtocolVersionError, match="unsupported real-time"):
        RealtimeIdentityPayload.from_dict(payload)


@pytest.mark.parametrize(("tamper", "reason"), [
    ("fingerprint", "root fingerprint does not match its public key"),
    ("static", "does not name the presented Noise static key"),
    ("transition", "contains a transition from another chain"),
])
def test_realtime_identity_payload_rejects_broken_root_transport_binding(tamper, reason):
    identity = bootstrap_node_identity("alice")
    payload = RealtimeIdentityPayload.for_node(identity).to_dict()
    presented = base64.b64decode(payload["noise_static_key"])
    if tamper == "fingerprint":
        payload["root_fingerprint"] = "0" * len(payload["root_fingerprint"])
    elif tamper == "static":
        payload["noise_static_key"] = base64.b64encode(b"x" * 32).decode("ascii")
    else:
        payload["transport_transitions"][0]["envelope"]["payload"]["purpose"] = "signing"

    with pytest.raises(LinkProtocolError, match=reason):
        RealtimeIdentityPayload.from_dict(payload).verify_noise_static(presented)


def test_build_frame_helpers_produce_payloads_that_pass_their_own_validator():
    from netbbs.link.protocol import build_bot_frame
    frames = [
        build_bot_frame("bot_request", {"channel_id": "channel-1", "bot": "Baud.bot", "caller": "alice", "text": "help"}),
        build_bot_frame("bot_result", {"request_id": "request-1", "error": ""}),
        build_bot_frame("bot_presence", {"channel_id": "channel-1", "author_node_fingerprint": "home", "labels": ["Baud.bot"]}),
        build_bot_frame("bot_readers", {"channel_id": "channel-1", "author_node_fingerprint": "home", "labels": ["Baud.bot"]}),
        build_subscribe_frame("channel-1"),
        build_unsubscribe_frame("channel-1"),
        build_presence_snapshot_frame("channel-1", [{"user_id": "u1", "display_label": "Alice"}]),
        build_presence_delta_frame("channel-1", "join", "u1", "Alice"),
        build_node_presence_snapshot_frame([{"user_id": "u1", "display_label": "Alice"}]),
        build_node_presence_delta_frame("join", "u1", "Alice"),
        build_channel_message_frame("channel-1", "u1", "Alice", "hello", "2026-01-01T00:00:00+00:00"),
        build_scrollback_snapshot_frame(
            "channel-1", "request-1", [_snapshot_entry()],
        ),
        build_ping_frame(),
        build_pong_frame(),
        build_error_frame("bad_thing", "detail"),
        build_close_frame("shutting down"),
        # Issue #168
        build_relay_request_frame(target_fingerprint="b", requester_fingerprint="a"),
        build_relay_waiting_frame(target_fingerprint="b"),
        build_relay_ready_frame(
            bridge_id="bridge", peer_fingerprint="b", role="initiator", attach_token="0" * 32,
            attach_address="203.0.113.5", attach_port=8862,
        ),
        build_relay_reject_frame(target_fingerprint="b", reason="declined", origin="party"),
        build_direct_message_frame(
            to_user_id="bob", from_user_id="alice", from_display_label="Alice", body="hi",
            created_at="2026-01-01T00:00:00+00:00",
        ),
        # Issue #1368
        build_direct_chat_frame("direct_chat_invite", {
            "chat_id": "c1", "to_user_id": "bob", "from_user_id": "alice", "from_display_label": "Alice",
            "created_at": "2026-01-01T00:00:00+00:00",
        }),
        build_direct_chat_frame("direct_chat_answer", {"chat_id": "c1", "outcome": "accepted"}),
        build_direct_chat_frame("direct_chat_line", {
            "chat_id": "c1", "body": "hi", "created_at": "2026-01-01T00:00:00+00:00",
        }),
        build_direct_chat_frame("direct_chat_end", {"chat_id": "c1", "reason": "left"}),
    ]

    assert {frame.type for frame in frames} == REALTIME_FRAME_TYPES
    for frame in frames:
        validate_realtime_frame_payload(frame)  # must not raise
        assert RealtimeFrame.from_json_bytes(frame.to_json_bytes()) == frame


_MESSAGE = {
    "channel_id": "c1", "user_id": "u1", "display_label": "A", "body": "hi", "created_at": "2026-01-01T00:00:00+00:00",
}
_DELTA = {"change": "join", "user_id": "u1", "display_label": "A"}


def _snapshot(entries) -> dict:
    return {"channel_id": "c1", "request_id": "r1", "entries": entries}


def _without(entry: dict, key: str) -> dict:
    return {name: value for name, value in entry.items() if name != key}


@pytest.mark.parametrize(
    "frame_type, payload, reason",
    [
        ("subscribe", {}, "must contain exactly channel_id"),
        ("subscribe", {"channel_id": "c1", "extra": True}, "must contain exactly channel_id"),
        ("subscribe", {"channel_id": ""}, "channel_id must be a non-empty string"),
        ("subscribe", {"channel_id": "x" * 129}, "channel_id exceeds 128 bytes"),
        ("unsubscribe", {"channel_id": 7}, "channel_id must be a non-empty string"),
        ("presence_snapshot", {"channel_id": "c1"}, "must contain exactly channel_id and entries"),
        ("presence_snapshot", {"channel_id": "c1", "entries": "not-a-list"}, "entries must be a list"),
        (
            "presence_snapshot", {"channel_id": "c1", "entries": [{"user_id": "u1"}]},
            r"entries\[0\] must contain exactly user_id and display_label",
        ),
        (
            "presence_snapshot",
            {"channel_id": "c1", "entries": [{"user_id": "u1", "display_label": "A", "extra": 1}]},
            r"entries\[0\] must contain exactly user_id and display_label",
        ),
        ("presence_delta", {"channel_id": "c1", **_DELTA, "change": "sideways"}, "change must be 'join' or 'leave'"),
        ("presence_delta", {"channel_id": "c1", **_without(_DELTA, "display_label")}, "must contain exactly"),
        # channel_id not allowed here
        ("node_presence_snapshot", {"channel_id": "c1", "entries": []}, "must contain exactly entries"),
        ("node_presence_snapshot", {"entries": "not-a-list"}, "entries must be a list"),
        ("node_presence_snapshot", {"entries": [{"user_id": "u1"}]}, r"entries\[0\] must contain exactly user_id"),
        ("node_presence_delta", {**_DELTA, "change": "sideways"}, "change must be 'join' or 'leave'"),
        ("node_presence_delta", _without(_DELTA, "display_label"), "must contain exactly change, user_id"),
        ("node_presence_delta", {"channel_id": "c1", **_DELTA}, "must contain exactly change, user_id"),
        ("channel_message", _without(_MESSAGE, "created_at"), "must contain exactly channel_id, user_id"),
        ("channel_message", {**_MESSAGE, "body": ""}, "body must be a non-empty string"),
        ("channel_message", {**_MESSAGE, "created_at": "not-a-timestamp"}, "created_at is not a valid ISO 8601"),
        ("channel_message", {**_MESSAGE, "body": "x" * 4001}, "body exceeds 4000 bytes"),
        ("scrollback_snapshot", {"channel_id": "c1", "entries": []}, "must contain exactly channel_id, request_id"),
        ("scrollback_snapshot", _snapshot("not-a-list"), "entries must be a list"),
        (
            "scrollback_snapshot", _snapshot([_without(_snapshot_entry(), "created_at")]),
            r"entries\[0\] has unexpected or missing fields",
        ),
        (
            "scrollback_snapshot", _snapshot([_snapshot_entry(kind="not-a-real-kind")]),
            "kind is not a recognized scrollback event kind",
        ),
        (
            "scrollback_snapshot", _snapshot([_snapshot_entry(created_at="not-a-timestamp")]),
            r"entries\[0\].created_at is not a valid ISO 8601",
        ),
        ("scrollback_snapshot", _snapshot([_snapshot_entry(body="x" * 401)]), "body exceeds 400 bytes"),
        ("scrollback_snapshot", _snapshot([_snapshot_entry()] * 21), "entries exceeds 20 entries"),
        ("ping", {"unexpected": True}, "must be an empty object"),
        ("pong", {"unexpected": True}, "must be an empty object"),
        ("error", {"code": "bad"}, "must contain exactly code and detail"),
        ("error", {"code": "bad", "detail": "x" * 501}, "detail exceeds 500 bytes"),
        ("close", {}, "must contain exactly reason"),
    ],
)
def test_realtime_frame_payload_validator_rejects_malformed_typed_payloads(frame_type, payload, reason):
    frame = RealtimeFrame(type=frame_type, message_id="m1", payload=payload)

    with pytest.raises(LinkProtocolError, match=f"^{frame_type} payload.*{reason}"):
        validate_realtime_frame_payload(frame)


def test_scrollback_snapshot_allows_a_daybreak_entry_with_no_author():
    """Issue #194: a "daybreak" event (design doc) has no author at all
    -- unlike every other kind, its entry's author identity carries no
    real meaning, while its announcement body is required."""
    frame = build_scrollback_snapshot_frame(
        "channel-1", "request-1",
        [_snapshot_entry(
            kind="daybreak", author_label="", author_node_fingerprint=None,
            author_user_id=None, body="A new day begins.",
        )],
    )
    validate_realtime_frame_payload(frame)  # must not raise
    assert RealtimeFrame.from_json_bytes(frame.to_json_bytes()) == frame


@pytest.mark.parametrize("kind", ["mute", "unmute", "ban", "unban", "kick"])
def test_scrollback_snapshot_treats_moderation_targets_as_authorless(kind):
    frame = build_scrollback_snapshot_frame(
        "channel-1", "request-1",
        [_snapshot_entry(
            kind=kind, author_label="target-user", author_node_fingerprint=None,
            author_user_id=None, body=None,
        )],
    )
    validate_realtime_frame_payload(frame)


def test_scrollback_snapshot_builder_rejects_complete_encoded_frame_over_the_limit():
    """Per-field bounds do not hide JSON escaping overhead. The builder
    validates the complete wire frame before it can enter a writer queue."""
    entries = [
        _snapshot_entry(author_label='"' * 256, body='"' * 400)
        for _ in range(20)
    ]
    with pytest.raises(LinkProtocolError, match="16 KiB"):
        build_scrollback_snapshot_frame("c" * 128, "request-1", entries)


@pytest.mark.parametrize("kind", [[], {}])
def test_scrollback_snapshot_rejects_unhashable_event_kinds_as_protocol_errors(kind):
    frame = RealtimeFrame(
        type="scrollback_snapshot", message_id="m1",
        payload={"channel_id": "c1", "request_id": "request-1", "entries": [_snapshot_entry(kind=kind)]},
    )
    with pytest.raises(LinkProtocolError, match="recognized scrollback event kind"):
        validate_realtime_frame_payload(frame)


@pytest.mark.parametrize("kind", ["message", "action", "nick", "daybreak"])
def test_scrollback_snapshot_requires_bodies_for_body_bearing_events(kind):
    author_fields = (
        {"author_label": "", "author_node_fingerprint": None, "author_user_id": None}
        if kind == "daybreak" else {}
    )
    frame = RealtimeFrame(
        type="scrollback_snapshot", message_id="m1",
        payload={
            "channel_id": "c1", "request_id": "request-1",
            "entries": [_snapshot_entry(kind=kind, body=None, **author_fields)],
        },
    )
    with pytest.raises(LinkProtocolError, match="body is required"):
        validate_realtime_frame_payload(frame)


def test_realtime_replay_window_detects_duplicates_and_evicts_oldest_once_full():
    window = RealtimeReplayWindow(max_entries=3)

    assert window.seen_before("a") is False
    assert window.seen_before("a") is True
    assert window.seen_before("b") is False
    assert window.seen_before("c") is False
    assert window.seen_before("d") is False  # evicts "a"
    assert window.seen_before("a") is False  # "a" forgotten, treated as new again


@pytest.fixture
def clock():
    return FakeClock()


def _hello_bytes(node: LinkNode, *, clock: FakeClock, outgoing_only: bool = True) -> HelloMessage:
    return node.build_hello(addresses=None, outgoing_only=outgoing_only, created_at=clock.now_iso())


# -- hello: build + verify -------------------------------------------------


def test_build_hello_includes_root_key_and_own_signing_transitions(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    node = LinkNode(identity=alice.identity)

    hello = _hello_bytes(node, clock=clock)

    assert hello.root_public_key == bytes(alice.identity.root.verify_key)
    assert len(hello.transitions) == 1  # the initial bootstrap "authorize" transition
    assert hello.transitions[0].payload["purpose"] == "signing"
    assert hello.descriptor.payload["subject_fingerprint"] == alice.fingerprint

    alice.close()


def test_build_hello_omits_relays_when_none_are_serving(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    node = LinkNode(identity=alice.identity)

    hello = _hello_bytes(node, clock=clock)

    assert "relays" not in hello.descriptor.payload

    alice.close()


def test_build_hello_includes_relays_serving_me(tmp_path, clock):
    # Issue #58: build_hello reads relays_serving_me directly rather
    # than taking it as a caller-supplied parameter -- see that
    # method's own docstring.
    alice = spawn_node(tmp_path, "alice")
    node = LinkNode(identity=alice.identity)
    node.relays_serving_me["bobs-fingerprint"] = "2026-01-01T00:00:00Z"

    hello = _hello_bytes(node, clock=clock)

    assert hello.descriptor.payload["relays"] == ["bobs-fingerprint"]

    alice.close()


def test_handle_hello_accepts_a_valid_bundle_and_records_the_peer(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    bob_node = LinkNode(identity=bob.identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    record = bob_node.handle_hello(alice_hello)

    assert record.fingerprint == alice.fingerprint
    assert bob_node.peers[alice.fingerprint] is record

    alice.close()
    bob.close()


def test_handle_hello_roundtrips_through_to_dict_from_dict(tmp_path, clock):
    # Proves the wire-serializable form (what a real transport would
    # actually send as JSON) carries everything handle_hello needs --
    # not just the in-memory dataclass.
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    bob_node = LinkNode(identity=bob.identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    wire_form = HelloMessage.from_dict(alice_hello.to_dict())
    record = bob_node.handle_hello(wire_form)

    assert record.fingerprint == alice.fingerprint

    alice.close()
    bob.close()


def test_handle_hello_rejects_a_descriptor_signed_by_the_wrong_key(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    mallory = spawn_node(tmp_path, "mallory")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    # Splice in a descriptor signed by a different node's signing key,
    # while still claiming to be alice -- must not verify.
    forged_descriptor = build_endpoint_descriptor(
        signing_identity=mallory.identity.signing_key,
        subject_fingerprint=alice.fingerprint,
        addresses=None,
        outgoing_only=True,
        created_at=clock.now_iso(),
    )
    forged_hello = HelloMessage(
        root_public_key=alice_hello.root_public_key,
        transitions=alice_hello.transitions,
        descriptor=forged_descriptor,
    )

    with pytest.raises(LinkProtocolError, match="descriptor does not verify against its current signing key"):
        bob_node.handle_hello(forged_hello)

    alice.close()
    mallory.close()


def test_handle_hello_rejects_a_descriptor_for_a_different_subject(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    mismatched_descriptor = build_endpoint_descriptor(
        signing_identity=alice.identity.signing_key,
        subject_fingerprint="some-other-fingerprint",
        addresses=None,
        outgoing_only=True,
        created_at=clock.now_iso(),
    )
    forged_hello = HelloMessage(
        root_public_key=alice_hello.root_public_key,
        transitions=alice_hello.transitions,
        descriptor=mismatched_descriptor,
    )

    with pytest.raises(LinkProtocolError, match="carries a descriptor for a different subject"):
        bob_node.handle_hello(forged_hello)

    alice.close()


def test_handle_hello_ignores_a_stale_repeat_hello(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    alice_node = LinkNode(identity=alice.identity)

    first = _hello_bytes(alice_node, clock=clock)
    bob_node.handle_hello(first)

    clock.advance(hours=1)
    second = _hello_bytes(alice_node, clock=clock)
    bob_node.handle_hello(second)
    assert bob_node.peers[alice.fingerprint].descriptor.payload["created_at"] == second.descriptor.payload["created_at"]

    # A stale, older-timestamped hello arriving after the fact (e.g. a
    # reordered/replayed message) must not regress the recorded state.
    bob_node.handle_hello(first)
    assert bob_node.peers[alice.fingerprint].descriptor.payload["created_at"] == second.descriptor.payload["created_at"]

    alice.close()


# -- events: gossiping a key_transition -------------------------------------


def test_handle_events_refuses_events_from_a_peer_with_no_completed_hello(tmp_path):
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    with pytest.raises(LinkProtocolError, match="received events from .* no completed hello"):
        bob_node.handle_events("some-stranger-fingerprint", [])


def test_two_nodes_complete_handshake_and_gossip_a_key_rotation(tmp_path, clock):
    """End to end: alice and bob say hello, alice then rotates her
    signing key, and the resulting key_transition gossips to bob and
    verifies against her *now-extended* chain -- all routed through
    ScriptedTransport, never a direct method call between the two
    LinkNodes, proving this works as genuinely separate parties
    exchanging serialized messages, not just shared Python objects."""
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    transport = ScriptedTransport()
    transport.register(alice)
    transport.register(bob)

    alice_node = LinkNode(identity=alice.identity)
    bob_node = LinkNode(identity=bob.identity)

    # -- handshake, both directions --
    import json

    alice_hello = _hello_bytes(alice_node, clock=clock)
    transport.send(alice, bob, json.dumps(alice_hello.to_dict()).encode())
    bob_hello = _hello_bytes(bob_node, clock=clock)
    transport.send(bob, alice, json.dumps(bob_hello.to_dict()).encode())
    transport.deliver_all()

    [to_bob] = transport.inbox(bob)
    bob_node.handle_hello(HelloMessage.from_dict(json.loads(to_bob.payload)))
    [to_alice] = transport.inbox(alice)
    alice_node.handle_hello(HelloMessage.from_dict(json.loads(to_alice.payload)))

    assert bob.fingerprint in alice_node.peers
    assert alice.fingerprint in bob_node.peers

    # -- alice rotates her signing key; the resulting key_transitions
    # gossip to bob. rotate_operational_key produces *two* new
    # transitions (revoke old, then authorize new) -- both must be
    # sent, in order: the new "authorize"'s own previous_transition_id
    # points at the "revoke", so bob can't connect it to what he
    # already has without that middle link too.
    rotated_identity = rotate_operational_key(alice.identity, purpose="signing")
    alice.identity = rotated_identity
    alice_node.identity = rotated_identity
    revoke_transition, authorize_transition = rotated_identity.transitions[-2:]
    assert revoke_transition.payload["action"] == "revoke"
    assert authorize_transition.payload["action"] == "authorize"

    transport.send(
        alice, bob,
        json.dumps([revoke_transition.to_dict(), authorize_transition.to_dict()]).encode(),
    )
    transport.deliver_all()
    [event_message] = [m for m in transport.inbox(bob) if m.payload != to_bob.payload]
    accepted = bob_node.handle_events(alice.fingerprint, json.loads(event_message.payload))

    assert accepted == [revoke_transition.content_id, authorize_transition.content_id]
    assert bob_node.peers[alice.fingerprint].transitions[-1].content_id == authorize_transition.content_id

    alice.close()
    bob.close()


def test_handle_events_rejects_an_event_claiming_the_wrong_subject(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    mallory = spawn_node(tmp_path, "mallory")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    # mallory's own valid transition, relayed as if it came from alice.
    rotated_mallory = rotate_operational_key(mallory.identity, purpose="signing")
    forged = rotated_mallory.transitions[-1]

    with pytest.raises(LinkProtocolError, match="sent a key_transition for a different subject"):
        bob_node.handle_events(alice.fingerprint, [forged.to_dict()])

    alice.close()
    mallory.close()


def test_handle_events_is_idempotent_for_an_already_seen_event(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    # Both halves of the rotation (see the end-to-end test's own note on
    # why revoke must precede authorize) sent, then the identical pair
    # resent -- the second delivery must be a pure no-op.
    rotated = rotate_operational_key(alice.identity, purpose="signing")
    revoke_transition, authorize_transition = rotated.transitions[-2:]
    pair = [revoke_transition.to_dict(), authorize_transition.to_dict()]

    first = bob_node.handle_events(alice.fingerprint, pair)
    second = bob_node.handle_events(alice.fingerprint, pair)

    assert first == [revoke_transition.content_id, authorize_transition.content_id]
    assert second == []  # already seen -- silently skipped, not re-applied or errored

    alice.close()


def test_handle_events_recovers_idempotency_from_the_chain_when_the_dedup_entry_is_gone(tmp_path, clock):
    """Simulates what a future purge of known_event_ids would look
    like today -- clear the dedup entry by hand (nothing currently
    purges it), but leave sender.transitions alone (that state is
    permanent, never purged). A resend of the
    exact same, already-integrated transition must still be recognized
    as a safe no-op via chain membership, not rejected as a forged
    fork, and must re-populate known_event_ids/events from the
    authoritative chain state."""
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    rotated = rotate_operational_key(alice.identity, purpose="signing")
    revoke_transition, authorize_transition = rotated.transitions[-2:]
    pair = [revoke_transition.to_dict(), authorize_transition.to_dict()]

    first = bob_node.handle_events(alice.fingerprint, pair)
    assert first == [revoke_transition.content_id, authorize_transition.content_id]

    # Simulate a purged dedup table: the entries are gone, but the
    # peer's own chain (permanent state) still has both transitions.
    bob_node.known_event_ids.discard(revoke_transition.content_id)
    bob_node.known_event_ids.discard(authorize_transition.content_id)
    del bob_node.events[revoke_transition.content_id]
    del bob_node.events[authorize_transition.content_id]

    second = bob_node.handle_events(alice.fingerprint, pair)
    assert second == []  # still a no-op, not a rejection

    # Self-healed: a third resend takes the known_event_ids fast path.
    assert revoke_transition.content_id in bob_node.known_event_ids
    assert authorize_transition.content_id in bob_node.known_event_ids
    assert bob_node.events[authorize_transition.content_id] == authorize_transition.to_dict()

    # The chain itself was never touched twice -- still exactly the
    # transitions from the one real acceptance above.
    assert bob_node.peers[alice.fingerprint].transitions[-1].content_id == authorize_transition.content_id

    alice.close()


def test_handle_events_still_rejects_a_genuine_fork_when_dedup_is_gone(tmp_path, clock):
    """The other half of the proof above: clearing known_event_ids
    must not turn a *real* fork attempt into a false no-op. A fork
    carries a different transition (different content_id) claiming the
    same previous_transition_id as one already applied -- must still
    be rejected."""
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    rotated = rotate_operational_key(alice.identity, purpose="signing")
    revoke_transition, authorize_transition = rotated.transitions[-2:]
    accepted = bob_node.handle_events(
        alice.fingerprint, [revoke_transition.to_dict(), authorize_transition.to_dict()]
    )
    assert accepted == [revoke_transition.content_id, authorize_transition.content_id]

    # A second, *different* transition extending the same revoke --
    # same previous_transition_id as authorize_transition, different
    # content_id. Even with known_event_ids cleared (as if purged), the
    # chain-membership check must not mistake this for the same event.
    bob_node.known_event_ids.discard(revoke_transition.content_id)
    bob_node.known_event_ids.discard(authorize_transition.content_id)

    forked = build_key_transition(
        root=alice.identity.root,
        purpose="signing",
        action="authorize",
        operational_key=rotate_operational_key(alice.identity, purpose="transport").transport_key.verify_key,
        previous_transition_id=revoke_transition.content_id,
        created_at=clock.now_iso(),
    )
    assert forked.content_id != authorize_transition.content_id

    with pytest.raises(LinkProtocolError, match="forked transition chain"):
        bob_node.handle_events(alice.fingerprint, [forked.to_dict()])

    alice.close()



# -- events: gossiping board_genesis/board_post (design doc §9.1/9.2) --


def test_handle_events_accepts_a_valid_board_genesis(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    genesis = build_board_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        board_id="existing-local-board-id",
        name="Vintage Computing",
        created_at=clock.now_iso(),
    )

    accepted = bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    assert accepted == [genesis.content_id]
    assert bob_node.boards["existing-local-board-id"].content_id == genesis.content_id

    alice.close()


def test_handle_events_rejects_board_genesis_with_mismatched_origin(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    mallory = spawn_node(tmp_path, "mallory")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    # mallory's own valid genesis, relayed as if it came from alice.
    forged = build_board_genesis(
        signing_identity=mallory.identity.signing_key,
        origin_fingerprint=mallory.fingerprint,
        board_id="existing-local-board-id",
        name="Mallory's Board",
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="received a board_genesis originated by .* no completed hello"):
        bob_node.handle_events(alice.fingerprint, [forged.to_dict()])

    alice.close()
    mallory.close()


# -- issue #85: multi-hop relay -- verified against the content's own claimed
# origin/author, not required to equal the wire-level sender_fingerprint ------


def test_handle_events_accepts_a_board_genesis_relayed_by_a_different_known_peer(tmp_path, clock):
    """The actual multi-hop proof at the protocol layer: charlie
    originates a board; bob_node has independently completed a hello
    with charlie at some point (so it can verify charlie's own signing
    key) *and* with alice (the relay) -- alice now relays charlie's
    genesis to bob_node (sender_fingerprint=alice, origin=charlie).
    Must be accepted: this is exactly the case a carrying node
    answering an inventory request produces."""
    alice = spawn_node(tmp_path, "alice")
    charlie = spawn_node(tmp_path, "charlie")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)

    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=charlie.identity), clock=clock))

    genesis = build_board_genesis(
        signing_identity=charlie.identity.signing_key,
        origin_fingerprint=charlie.fingerprint,
        board_id="charlies-board",
        name="Charlie's Board",
        created_at=clock.now_iso(),
    )

    # Relayed by alice, not charlie -- the whole point of this test.
    accepted = bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    assert accepted == [genesis.content_id]
    assert bob_node.boards["charlies-board"].content_id == genesis.content_id

    alice.close()
    charlie.close()


def test_handle_events_rejects_a_board_genesis_whose_origin_has_no_completed_hello(tmp_path, clock):
    """The safety property multi-hop must preserve: a relay being a
    known peer is not enough on its own -- the content's own claimed
    origin must *independently* have a completed hello too, or this
    would just be forgery-by-relay with extra steps."""
    alice = spawn_node(tmp_path, "alice")
    charlie = spawn_node(tmp_path, "charlie")  # never says hello to bob_node
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)

    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))

    genesis = build_board_genesis(
        signing_identity=charlie.identity.signing_key,
        origin_fingerprint=charlie.fingerprint,
        board_id="charlies-board",
        name="Charlie's Board",
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="received a board_genesis originated by .* no completed hello"):
        bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    alice.close()
    charlie.close()


def test_handle_events_accepts_a_board_post_relayed_by_a_different_known_peer(tmp_path, clock):
    """Same multi-hop proof, for `board_post` -- the actual volume
    content type this issue's inventory/pull mechanism exists for."""
    alice = spawn_node(tmp_path, "alice")
    charlie = spawn_node(tmp_path, "charlie")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)

    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=charlie.identity), clock=clock))

    genesis = build_board_genesis(
        signing_identity=charlie.identity.signing_key,
        origin_fingerprint=charlie.fingerprint,
        board_id="charlies-board",
        name="Charlie's Board",
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(charlie.fingerprint, [genesis.to_dict()])

    post = build_board_post(
        signing_identity=charlie.identity.signing_key,
        home_node_fingerprint=charlie.fingerprint,
        local_user_id="wanderer",
        board_id="charlies-board",
        subject="hello",
        body="first post",
        created_at=clock.now_iso(),
    )

    # Relayed by alice, not charlie.
    accepted = bob_node.handle_events(alice.fingerprint, [post.to_dict()])

    assert accepted == [post.content_id]

    alice.close()
    charlie.close()


# -- issue #87: channel_genesis/channel_message (design doc §9.6) -----------


def test_handle_events_accepts_a_valid_channel_genesis(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))

    genesis = build_channel_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        channel_id="existing-local-channel-id",
        name="Vintage Computing Chat",
        created_at=clock.now_iso(),
    )

    accepted = bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    assert accepted == [genesis.content_id]
    assert bob_node.channels["existing-local-channel-id"].content_id == genesis.content_id

    alice.close()


def test_handle_events_rejects_channel_genesis_from_an_origin_with_no_completed_hello(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    charlie = spawn_node(tmp_path, "charlie")  # never says hello to bob_node
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))

    # charlie's own valid genesis, relayed as if it came from alice.
    genesis = build_channel_genesis(
        signing_identity=charlie.identity.signing_key,
        origin_fingerprint=charlie.fingerprint,
        channel_id="existing-local-channel-id",
        name="Charlie's Chat",
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="received a channel_genesis originated by .* no completed hello"):
        bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    alice.close()
    charlie.close()


def test_handle_events_rejects_conflicting_channel_genesis_for_same_channel_id(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))

    first = build_channel_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        channel_id="existing-local-channel-id",
        name="Vintage Computing Chat",
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [first.to_dict()])

    clock.advance(hours=1)
    conflicting = build_channel_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        channel_id="existing-local-channel-id",
        name="A Different Name",
        created_at=clock.now_iso(),
    )
    assert conflicting.content_id != first.content_id

    with pytest.raises(LinkProtocolError, match="received a conflicting channel_genesis"):
        bob_node.handle_events(alice.fingerprint, [conflicting.to_dict()])

    alice.close()


def test_handle_events_channel_genesis_is_idempotent_for_already_seen(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))

    genesis = build_channel_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        channel_id="existing-local-channel-id",
        name="Vintage Computing Chat",
        created_at=clock.now_iso(),
    )

    first = bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])
    second = bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    assert first == [genesis.content_id]
    assert second == []

    alice.close()


def test_handle_events_accepts_a_valid_channel_message(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))

    genesis = build_channel_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        channel_id="existing-local-channel-id",
        name="Vintage Computing Chat",
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    message = build_channel_message(
        signing_identity=alice.identity.signing_key,
        home_node_fingerprint=alice.fingerprint,
        local_user_id="wanderer",
        channel_id="existing-local-channel-id",
        body="hello there",
        created_at=clock.now_iso(),
    )
    accepted = bob_node.handle_events(alice.fingerprint, [message.to_dict()])

    assert accepted == [message.content_id]

    alice.close()


def test_handle_events_rejects_a_channel_message_for_an_unknown_channel(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))

    message = build_channel_message(
        signing_identity=alice.identity.signing_key,
        home_node_fingerprint=alice.fingerprint,
        local_user_id="wanderer",
        channel_id="never-linked-channel-id",
        body="hello there",
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="received a channel_message .* no verified channel_genesis on file"):
        bob_node.handle_events(alice.fingerprint, [message.to_dict()])

    alice.close()


def test_handle_events_accepts_a_channel_genesis_relayed_by_a_different_known_peer(tmp_path, clock):
    """The multi-hop proof for channels, mirroring the board_genesis one
    above -- channels get issue #85's relaxation on day one, never had
    the older restriction to begin with."""
    alice = spawn_node(tmp_path, "alice")
    charlie = spawn_node(tmp_path, "charlie")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=charlie.identity), clock=clock))

    genesis = build_channel_genesis(
        signing_identity=charlie.identity.signing_key,
        origin_fingerprint=charlie.fingerprint,
        channel_id="charlies-channel",
        name="Charlie's Chat",
        created_at=clock.now_iso(),
    )

    # Relayed by alice, not charlie.
    accepted = bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    assert accepted == [genesis.content_id]
    assert bob_node.channels["charlies-channel"].content_id == genesis.content_id

    alice.close()
    charlie.close()


def test_handle_events_accepts_a_channel_message_relayed_by_a_different_known_peer(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    charlie = spawn_node(tmp_path, "charlie")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=charlie.identity), clock=clock))

    genesis = build_channel_genesis(
        signing_identity=charlie.identity.signing_key,
        origin_fingerprint=charlie.fingerprint,
        channel_id="charlies-channel",
        name="Charlie's Chat",
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(charlie.fingerprint, [genesis.to_dict()])

    message = build_channel_message(
        signing_identity=charlie.identity.signing_key,
        home_node_fingerprint=charlie.fingerprint,
        local_user_id="wanderer",
        channel_id="charlies-channel",
        body="hello there",
        created_at=clock.now_iso(),
    )

    # Relayed by alice, not charlie.
    accepted = bob_node.handle_events(alice.fingerprint, [message.to_dict()])

    assert accepted == [message.content_id]

    alice.close()
    charlie.close()


def test_handle_events_rejects_conflicting_board_genesis_for_same_board_id(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    first = build_board_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        board_id="existing-local-board-id",
        name="Vintage Computing",
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [first.to_dict()])

    # A different genesis (different name -> different content_id) for
    # the exact same board_id -- must be rejected, not silently replace
    # what's on file.
    clock.advance(hours=1)
    conflicting = build_board_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        board_id="existing-local-board-id",
        name="A Different Name",
        created_at=clock.now_iso(),
    )
    assert conflicting.content_id != first.content_id

    with pytest.raises(LinkProtocolError, match="received a conflicting board_genesis"):
        bob_node.handle_events(alice.fingerprint, [conflicting.to_dict()])

    alice.close()


def test_handle_events_board_genesis_is_idempotent_for_already_seen(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    genesis = build_board_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        board_id="existing-local-board-id",
        name="Vintage Computing",
        created_at=clock.now_iso(),
    )

    first = bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])
    second = bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    assert first == [genesis.content_id]
    assert second == []  # already seen -- silently skipped

    alice.close()


def test_handle_events_accepts_a_valid_board_post_after_genesis(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    genesis = build_board_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        board_id="existing-local-board-id",
        name="Vintage Computing",
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    post = build_board_post(
        signing_identity=alice.identity.signing_key,
        home_node_fingerprint=alice.fingerprint,
        local_user_id="wanderer",
        board_id="existing-local-board-id",
        subject="hello",
        body="first post",
        created_at=clock.now_iso(),
    )

    accepted = bob_node.handle_events(alice.fingerprint, [post.to_dict()])

    assert accepted == [post.content_id]
    assert bob_node.events[post.content_id] == post.to_dict()

    alice.close()


def test_handle_events_rejects_an_oversized_board_post_body(tmp_path, clock):
    # issue #79: the protocol layer's own size limit must actually be
    # enforced at receive time, and (via test_link_and_local_board_post_
    # size_limits_share_one_definition below) must be the same number
    # netbbs.boards.posts enforces locally, not a second copy that could
    # silently drift.
    from netbbs.boards.limits import MAX_BODY_BYTES

    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    genesis = build_board_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        board_id="existing-local-board-id",
        name="Vintage Computing",
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    oversized_post = build_board_post(
        signing_identity=alice.identity.signing_key,
        home_node_fingerprint=alice.fingerprint,
        local_user_id="wanderer",
        board_id="existing-local-board-id",
        subject="hello",
        body="x" * (MAX_BODY_BYTES + 1),
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="bytes this node accepts"):
        bob_node.handle_events(alice.fingerprint, [oversized_post.to_dict()])

    alice.close()


def test_link_and_local_board_post_size_limits_share_one_definition():
    # issue #79: netbbs.link.protocol used to hard-code its own copy of
    # netbbs.boards.posts' subject/body byte limits. Both now import
    # netbbs.boards.limits directly, so this can only ever fail if a
    # future change reintroduces a second hard-coded copy in one of them.
    import netbbs.link.protocol as protocol_module
    from netbbs.boards.limits import MAX_BODY_BYTES, MAX_SUBJECT_BYTES
    from netbbs.boards.posts import MAX_BODY_BYTES as posts_body
    from netbbs.boards.posts import MAX_SUBJECT_BYTES as posts_subject

    assert protocol_module._MAX_BOARD_POST_SUBJECT_BYTES == MAX_SUBJECT_BYTES == posts_subject
    assert protocol_module._MAX_BOARD_POST_BODY_BYTES == MAX_BODY_BYTES == posts_body


def test_handle_events_rejects_board_post_for_unknown_board_id(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    # No board_genesis for this board_id was ever received.
    post = build_board_post(
        signing_identity=alice.identity.signing_key,
        home_node_fingerprint=alice.fingerprint,
        local_user_id="wanderer",
        board_id="never-announced-board-id",
        subject="hello",
        body="first post",
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="received a board_post .* no verified board_genesis on file"):
        bob_node.handle_events(alice.fingerprint, [post.to_dict()])

    alice.close()


def test_handle_events_rejects_board_post_with_unsupported_author_kind(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    genesis = build_board_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        board_id="existing-local-board-id",
        name="Vintage Computing",
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    post = build_board_post(
        signing_identity=alice.identity.signing_key,
        home_node_fingerprint=alice.fingerprint,
        local_user_id="wanderer",
        board_id="existing-local-board-id",
        subject="hello",
        body="first post",
        created_at=clock.now_iso(),
    )
    # user_key/node authors aren't implemented (design doc §9.1) --
    # splice in an unsupported author kind and confirm it's refused
    # rather than silently accepted or crashing.
    raw = post.to_dict()
    raw["envelope"]["payload"]["author"] = {"kind": "user_key", "fingerprint": "some-user-fingerprint"}

    with pytest.raises(LinkProtocolError, match="board_post author kind 'user_key' is not yet supported"):
        bob_node.handle_events(alice.fingerprint, [raw])

    alice.close()


def test_handle_events_rejects_board_post_vouching_for_a_different_home_node(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    mallory = spawn_node(tmp_path, "mallory")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    genesis = build_board_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        board_id="existing-local-board-id",
        name="Vintage Computing",
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    # mallory's own valid post, relayed as if it came from alice --
    # mallory has no completed hello with bob at all, so this must be
    # refused even though alice (the actual sender) does.
    forged = build_board_post(
        signing_identity=mallory.identity.signing_key,
        home_node_fingerprint=mallory.fingerprint,
        local_user_id="wanderer",
        board_id="existing-local-board-id",
        subject="hello",
        body="first post",
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="received a board_post vouched for by .* no completed hello"):
        bob_node.handle_events(alice.fingerprint, [forged.to_dict()])

    alice.close()
    mallory.close()


def test_handle_events_board_post_is_idempotent_for_already_seen(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    genesis = build_board_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        board_id="existing-local-board-id",
        name="Vintage Computing",
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    post = build_board_post(
        signing_identity=alice.identity.signing_key,
        home_node_fingerprint=alice.fingerprint,
        local_user_id="wanderer",
        board_id="existing-local-board-id",
        subject="hello",
        body="first post",
        created_at=clock.now_iso(),
    )

    first = bob_node.handle_events(alice.fingerprint, [post.to_dict()])
    second = bob_node.handle_events(alice.fingerprint, [post.to_dict()])

    assert first == [post.content_id]
    assert second == []  # already seen -- silently skipped

    alice.close()



# -- events: gossiping board_post_edit (design doc §9.2) -----------


def _linked_board_with_post(alice, bob_node, clock, *, board_id="existing-local-board-id"):
    """Sets up bob_node with alice's board_genesis and one board_post
    already accepted -- the common setup every board_post_edit test
    needs."""
    genesis = build_board_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        board_id=board_id,
        name="Vintage Computing",
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    post = build_board_post(
        signing_identity=alice.identity.signing_key,
        home_node_fingerprint=alice.fingerprint,
        local_user_id="wanderer",
        board_id=board_id,
        subject="hello",
        body="first post",
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [post.to_dict()])
    return post


def test_handle_events_accepts_a_valid_board_post_edit(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)
    post = _linked_board_with_post(alice, bob_node, clock)

    edit = build_board_post_edit(
        signing_identity=alice.identity.signing_key,
        author=post.payload["author"],
        board_id="existing-local-board-id",
        root_post_id=post.content_id,
        previous_event_id=post.content_id,
        subject="hello (edited)",
        body="first post, edited",
        created_at=clock.now_iso(),
    )

    accepted = bob_node.handle_events(alice.fingerprint, [edit.to_dict()])

    assert accepted == [edit.content_id]
    assert bob_node.post_edits[post.content_id][-1].content_id == edit.content_id

    alice.close()


def test_handle_events_accepts_a_second_chained_board_post_edit(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)
    post = _linked_board_with_post(alice, bob_node, clock)

    first_edit = build_board_post_edit(
        signing_identity=alice.identity.signing_key,
        author=post.payload["author"],
        board_id="existing-local-board-id",
        root_post_id=post.content_id,
        previous_event_id=post.content_id,
        subject="hello (edited)",
        body="first post, edited",
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [first_edit.to_dict()])

    second_edit = build_board_post_edit(
        signing_identity=alice.identity.signing_key,
        author=post.payload["author"],
        board_id="existing-local-board-id",
        root_post_id=post.content_id,
        previous_event_id=first_edit.content_id,
        subject="hello (edited again)",
        body="first post, edited again",
        created_at=clock.now_iso(),
    )
    accepted = bob_node.handle_events(alice.fingerprint, [second_edit.to_dict()])

    assert accepted == [second_edit.content_id]
    assert [e.content_id for e in bob_node.post_edits[post.content_id]] == [
        first_edit.content_id,
        second_edit.content_id,
    ]

    alice.close()


def test_handle_events_rejects_board_post_edit_for_unknown_root_post(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    edit = build_board_post_edit(
        signing_identity=alice.identity.signing_key,
        author={"kind": "node_vouched_user", "home_node_fingerprint": alice.fingerprint, "local_user_id": "wanderer"},
        board_id="existing-local-board-id",
        root_post_id="never-accepted-root-content-id",
        previous_event_id="never-accepted-root-content-id",
        subject="hello (edited)",
        body="first post, edited",
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="received a board_post_edit for root post .* which is unknown"):
        bob_node.handle_events(alice.fingerprint, [edit.to_dict()])

    alice.close()


def test_handle_events_rejects_board_post_edit_with_mismatched_author(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    mallory = spawn_node(tmp_path, "mallory")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)
    post = _linked_board_with_post(alice, bob_node, clock)

    # Same node relaying the edit, but claiming a different author than
    # the root post's own -- the mechanical expression of "moderator
    # edits aren't supported" (design doc §9.2).
    edit = build_board_post_edit(
        signing_identity=alice.identity.signing_key,
        author={"kind": "node_vouched_user", "home_node_fingerprint": alice.fingerprint, "local_user_id": "someone-else"},
        board_id="existing-local-board-id",
        root_post_id=post.content_id,
        previous_event_id=post.content_id,
        subject="hello (edited)",
        body="first post, edited",
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="has an author that doesn't match the root post's own author"):
        bob_node.handle_events(alice.fingerprint, [edit.to_dict()])

    alice.close()
    mallory.close()


def test_handle_events_rejects_board_post_edit_vouching_for_a_different_home_node(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    mallory = spawn_node(tmp_path, "mallory")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)
    post = _linked_board_with_post(alice, bob_node, clock)

    # Mallory is a peer too, or everything it sends is refused for that
    # alone. Author matches the root post's *fingerprint* claim, but it is
    # mallory's key that signed.
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=mallory.identity), clock=clock))
    forged = build_board_post_edit(
        signing_identity=mallory.identity.signing_key,
        author=post.payload["author"],
        board_id="existing-local-board-id",
        root_post_id=post.content_id,
        previous_event_id=post.content_id,
        subject="hello (edited)",
        body="first post, edited",
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="board_post_edit from home node .* does not verify"):
        bob_node.handle_events(mallory.fingerprint, [forged.to_dict()])

    alice.close()
    mallory.close()


def test_handle_events_rejects_out_of_order_board_post_edit(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)
    post = _linked_board_with_post(alice, bob_node, clock)

    # previous_event_id points at a made-up content_id, not the actual
    # current head (post.content_id) -- refused outright, not queued
    # waiting for the "missing" predecessor to arrive later (same
    # push-and-retry model as key_transition).
    edit = build_board_post_edit(
        signing_identity=alice.identity.signing_key,
        author=post.payload["author"],
        board_id="existing-local-board-id",
        root_post_id=post.content_id,
        previous_event_id="some-other-edit-that-was-never-sent",
        subject="hello (edited)",
        body="first post, edited",
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="does not extend the current head"):
        bob_node.handle_events(alice.fingerprint, [edit.to_dict()])

    alice.close()


def test_handle_events_board_post_edit_is_idempotent_for_already_seen(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)
    post = _linked_board_with_post(alice, bob_node, clock)

    edit = build_board_post_edit(
        signing_identity=alice.identity.signing_key,
        author=post.payload["author"],
        board_id="existing-local-board-id",
        root_post_id=post.content_id,
        previous_event_id=post.content_id,
        subject="hello (edited)",
        body="first post, edited",
        created_at=clock.now_iso(),
    )

    first = bob_node.handle_events(alice.fingerprint, [edit.to_dict()])
    second = bob_node.handle_events(alice.fingerprint, [edit.to_dict()])

    assert first == [edit.content_id]
    assert second == []  # already seen -- silently skipped, not re-applied or errored

    alice.close()


def test_handle_events_keeps_an_unrecognized_object_type_opaquely(tmp_path, clock):
    """Issue #1022 (design doc §7.5): an unknown type used to refuse the whole
    batch. It is now accepted as opaque -- kept and relayed, never projected
    (tests/test_link_opaque_events.py covers the rest)."""
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    fake_event = {
        "envelope": {"netbbs_protocol": 1, "object_type": "not_a_real_object_type", "payload": {}},
        "signature": "",
    }
    accepted = bob_node.handle_events(alice.fingerprint, [fake_event])

    assert len(accepted) == 1 and accepted[0] in bob_node.known_event_ids

    alice.close()


# -- events: gossiping file_area_genesis/file_descriptor (design doc §11, issue #89) --


def test_handle_events_accepts_a_valid_file_area_genesis(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))

    genesis = build_file_area_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        area_id="existing-local-area-id",
        name="Vintage Software",
        created_at=clock.now_iso(),
    )

    accepted = bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    assert accepted == [genesis.content_id]
    assert bob_node.file_areas["existing-local-area-id"].content_id == genesis.content_id

    alice.close()


def test_handle_events_rejects_file_area_genesis_from_an_origin_with_no_completed_hello(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    charlie = spawn_node(tmp_path, "charlie")  # never says hello to bob_node
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))

    genesis = build_file_area_genesis(
        signing_identity=charlie.identity.signing_key,
        origin_fingerprint=charlie.fingerprint,
        area_id="existing-local-area-id",
        name="Charlie's Files",
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="received a file_area_genesis originated by .* no completed hello"):
        bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    alice.close()
    charlie.close()


def test_handle_events_rejects_conflicting_file_area_genesis_for_same_area_id(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))

    first = build_file_area_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        area_id="existing-local-area-id",
        name="Vintage Software",
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [first.to_dict()])

    clock.advance(hours=1)
    conflicting = build_file_area_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        area_id="existing-local-area-id",
        name="A Different Name",
        created_at=clock.now_iso(),
    )
    assert conflicting.content_id != first.content_id

    with pytest.raises(LinkProtocolError, match="received a conflicting file_area_genesis"):
        bob_node.handle_events(alice.fingerprint, [conflicting.to_dict()])

    alice.close()


def test_handle_events_file_area_genesis_is_idempotent_for_already_seen(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))

    genesis = build_file_area_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        area_id="existing-local-area-id",
        name="Vintage Software",
        created_at=clock.now_iso(),
    )

    first = bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])
    second = bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    assert first == [genesis.content_id]
    assert second == []

    alice.close()


def _linked_file_area(alice, bob_node, clock, *, area_id="existing-local-area-id"):
    genesis = build_file_area_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        area_id=area_id,
        name="Vintage Software",
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])
    return genesis


def test_handle_events_accepts_a_valid_file_descriptor(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    _linked_file_area(alice, bob_node, clock)

    descriptor = build_file_descriptor(
        signing_identity=alice.identity.signing_key,
        area_id="existing-local-area-id",
        file_id="some-file-content-id",
        filename="game.zip",
        size_bytes=12345,
        sha256="a" * 64,
        created_at=clock.now_iso(),
    )
    accepted = bob_node.handle_events(alice.fingerprint, [descriptor.to_dict()])

    assert accepted == [descriptor.content_id]

    alice.close()


def test_handle_events_rejects_a_file_descriptor_for_an_unknown_area(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))

    descriptor = build_file_descriptor(
        signing_identity=alice.identity.signing_key,
        area_id="never-linked-area-id",
        file_id="some-file-content-id",
        filename="game.zip",
        size_bytes=12345,
        sha256="a" * 64,
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="received a file_descriptor .* no verified file_area_genesis on file"):
        bob_node.handle_events(alice.fingerprint, [descriptor.to_dict()])

    alice.close()


def test_handle_events_rejects_a_file_descriptor_with_an_oversized_filename(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    _linked_file_area(alice, bob_node, clock)

    descriptor = build_file_descriptor(
        signing_identity=alice.identity.signing_key,
        area_id="existing-local-area-id",
        file_id="some-file-content-id",
        filename="x" * 300,
        size_bytes=12345,
        sha256="a" * 64,
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="sent a file_descriptor with a 300-byte filename"):
        bob_node.handle_events(alice.fingerprint, [descriptor.to_dict()])

    alice.close()


def test_handle_events_rejects_a_file_descriptor_claiming_an_absurd_size(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    _linked_file_area(alice, bob_node, clock)

    descriptor = build_file_descriptor(
        signing_identity=alice.identity.signing_key,
        area_id="existing-local-area-id",
        file_id="some-file-content-id",
        filename="huge.bin",
        size_bytes=10 * 1024 * 1024 * 1024 + 1,  # one byte over the accepted ceiling
        sha256="a" * 64,
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="sent a file_descriptor claiming 10737418241 bytes"):
        bob_node.handle_events(alice.fingerprint, [descriptor.to_dict()])

    alice.close()


def test_handle_events_file_descriptor_is_idempotent_for_already_seen(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    _linked_file_area(alice, bob_node, clock)

    descriptor = build_file_descriptor(
        signing_identity=alice.identity.signing_key,
        area_id="existing-local-area-id",
        file_id="some-file-content-id",
        filename="game.zip",
        size_bytes=12345,
        sha256="a" * 64,
        created_at=clock.now_iso(),
    )

    first = bob_node.handle_events(alice.fingerprint, [descriptor.to_dict()])
    second = bob_node.handle_events(alice.fingerprint, [descriptor.to_dict()])

    assert first == [descriptor.content_id]
    assert second == []

    alice.close()


def test_handle_events_accepts_a_file_area_genesis_relayed_by_a_different_known_peer(tmp_path, clock):
    """The multi-hop proof for file areas, mirroring the channel_genesis
    one above -- file areas get issue #85's relaxation on day one, never
    had the older restriction to begin with."""
    alice = spawn_node(tmp_path, "alice")
    charlie = spawn_node(tmp_path, "charlie")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=charlie.identity), clock=clock))

    genesis = build_file_area_genesis(
        signing_identity=charlie.identity.signing_key,
        origin_fingerprint=charlie.fingerprint,
        area_id="charlies-area",
        name="Charlie's Files",
        created_at=clock.now_iso(),
    )

    # Relayed by alice, not charlie.
    accepted = bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    assert accepted == [genesis.content_id]
    assert bob_node.file_areas["charlies-area"].content_id == genesis.content_id

    alice.close()
    charlie.close()


# -- events: gossiping board_origin_transfer_offer/accepted (design doc §9.4/#53) --


def _linked_board(alice, bob_node, clock, *, board_id="existing-local-board-id"):
    """Sets up bob_node with alice's board_genesis already accepted --
    the common setup every origin-transfer test needs, alice starting
    as the board's own origin."""
    genesis = build_board_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        board_id=board_id,
        name="Vintage Computing",
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])
    return genesis


def test_handle_events_accepts_a_valid_origin_transfer_offer(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    carol = spawn_node(tmp_path, "carol")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    genesis = _linked_board(alice, bob_node, clock)

    offer = build_board_origin_transfer_offer(
        signing_identity=alice.identity.signing_key,
        board_id="existing-local-board-id",
        previous_event_id=genesis.content_id,
        old_origin_fingerprint=alice.fingerprint,
        new_origin_fingerprint=carol.fingerprint,
        created_at=clock.now_iso(),
    )
    accepted = bob_node.handle_events(alice.fingerprint, [offer.to_dict()])

    assert accepted == [offer.content_id]
    # The offer alone changes nothing -- the old origin is still trusted.
    assert bob_node.current_board_origin("existing-local-board-id") == alice.fingerprint
    assert bob_node.pending_origin_transfers["existing-local-board-id"].content_id == offer.content_id

    alice.close()
    carol.close()


def test_handle_events_accepts_a_valid_origin_transfer_completing_the_handoff(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    carol = spawn_node(tmp_path, "carol")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=carol.identity), clock=clock))
    genesis = _linked_board(alice, bob_node, clock)

    offer = build_board_origin_transfer_offer(
        signing_identity=alice.identity.signing_key,
        board_id="existing-local-board-id",
        previous_event_id=genesis.content_id,
        old_origin_fingerprint=alice.fingerprint,
        new_origin_fingerprint=carol.fingerprint,
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [offer.to_dict()])

    accepted_event = build_board_origin_transfer_accepted(
        signing_identity=carol.identity.signing_key,
        board_id="existing-local-board-id",
        previous_event_id=offer.content_id,
        new_origin_fingerprint=carol.fingerprint,
        created_at=clock.now_iso(),
    )
    accepted = bob_node.handle_events(carol.fingerprint, [accepted_event.to_dict()])

    assert accepted == [accepted_event.content_id]
    assert bob_node.current_board_origin("existing-local-board-id") == carol.fingerprint
    assert "existing-local-board-id" not in bob_node.pending_origin_transfers

    alice.close()
    carol.close()


@pytest.mark.parametrize(("claims_to_be", "reason"), [
    ("mallory", "claims an old_origin_fingerprint .* doesn't match its actual current origin"),
    ("alice", "board_origin_transfer_offer from current origin .* does not verify"),
])
def test_handle_events_rejects_an_offer_not_from_the_current_origin(tmp_path, clock, claims_to_be, reason):
    alice = spawn_node(tmp_path, "alice")
    mallory = spawn_node(tmp_path, "mallory")
    carol = spawn_node(tmp_path, "carol")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=mallory.identity), clock=clock))
    genesis = _linked_board(alice, bob_node, clock)

    # mallory (not the origin) tries to offer alice's board to carol, in its
    # own name or in alice's.
    forged_offer = build_board_origin_transfer_offer(
        signing_identity=mallory.identity.signing_key,
        board_id="existing-local-board-id",
        previous_event_id=genesis.content_id,
        old_origin_fingerprint={"mallory": mallory, "alice": alice}[claims_to_be].fingerprint,
        new_origin_fingerprint=carol.fingerprint,
        created_at=clock.now_iso(),
    )
    with pytest.raises(LinkProtocolError, match=reason):
        bob_node.handle_events(mallory.fingerprint, [forged_offer.to_dict()])

    assert bob_node.current_board_origin("existing-local-board-id") == alice.fingerprint

    alice.close()
    mallory.close()
    carol.close()


def test_handle_events_rejects_an_offer_with_a_mismatched_old_origin_claim(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    carol = spawn_node(tmp_path, "carol")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    genesis = _linked_board(alice, bob_node, clock)

    offer = build_board_origin_transfer_offer(
        signing_identity=alice.identity.signing_key,
        board_id="existing-local-board-id",
        previous_event_id=genesis.content_id,
        old_origin_fingerprint="not-actually-the-current-origin",
        new_origin_fingerprint=carol.fingerprint,
        created_at=clock.now_iso(),
    )
    with pytest.raises(LinkProtocolError, match="claims an old_origin_fingerprint .* actual current origin"):
        bob_node.handle_events(alice.fingerprint, [offer.to_dict()])

    alice.close()
    carol.close()


def test_handle_events_rejects_a_second_offer_while_one_is_outstanding(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    carol = spawn_node(tmp_path, "carol")
    dave = spawn_node(tmp_path, "dave")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    genesis = _linked_board(alice, bob_node, clock)

    first_offer = build_board_origin_transfer_offer(
        signing_identity=alice.identity.signing_key,
        board_id="existing-local-board-id",
        previous_event_id=genesis.content_id,
        old_origin_fingerprint=alice.fingerprint,
        new_origin_fingerprint=carol.fingerprint,
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [first_offer.to_dict()])

    second_offer = build_board_origin_transfer_offer(
        signing_identity=alice.identity.signing_key,
        board_id="existing-local-board-id",
        previous_event_id=genesis.content_id,
        old_origin_fingerprint=alice.fingerprint,
        new_origin_fingerprint=dave.fingerprint,
        created_at=clock.now_iso(),
    )
    with pytest.raises(LinkProtocolError, match="already has an outstanding, unaccepted origin-transfer offer"):
        bob_node.handle_events(alice.fingerprint, [second_offer.to_dict()])

    alice.close()
    carol.close()
    dave.close()


def test_handle_events_rejects_an_offer_for_an_unknown_board(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    carol = spawn_node(tmp_path, "carol")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))

    offer = build_board_origin_transfer_offer(
        signing_identity=alice.identity.signing_key,
        board_id="never-linked-board-id",
        previous_event_id="some-content-id",
        old_origin_fingerprint=alice.fingerprint,
        new_origin_fingerprint=carol.fingerprint,
        created_at=clock.now_iso(),
    )
    with pytest.raises(LinkProtocolError, match="board_origin_transfer_offer .* no verified board_genesis"):
        bob_node.handle_events(alice.fingerprint, [offer.to_dict()])

    alice.close()
    carol.close()


def test_handle_events_rejects_an_acceptance_with_no_outstanding_offer(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    carol = spawn_node(tmp_path, "carol")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=carol.identity), clock=clock))
    _linked_board(alice, bob_node, clock)

    accepted_event = build_board_origin_transfer_accepted(
        signing_identity=carol.identity.signing_key,
        board_id="existing-local-board-id",
        previous_event_id="some-offer-that-was-never-made",
        new_origin_fingerprint=carol.fingerprint,
        created_at=clock.now_iso(),
    )
    with pytest.raises(LinkProtocolError, match="board_origin_transfer_accepted .* no outstanding offer"):
        bob_node.handle_events(carol.fingerprint, [accepted_event.to_dict()])

    alice.close()
    carol.close()


def test_handle_events_rejects_an_acceptance_not_from_the_offers_named_new_origin(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    carol = spawn_node(tmp_path, "carol")
    mallory = spawn_node(tmp_path, "mallory")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=mallory.identity), clock=clock))
    genesis = _linked_board(alice, bob_node, clock)

    offer = build_board_origin_transfer_offer(
        signing_identity=alice.identity.signing_key,
        board_id="existing-local-board-id",
        previous_event_id=genesis.content_id,
        old_origin_fingerprint=alice.fingerprint,
        new_origin_fingerprint=carol.fingerprint,
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [offer.to_dict()])

    # mallory (not the named new origin) tries to accept carol's offer.
    forged_accept = build_board_origin_transfer_accepted(
        signing_identity=mallory.identity.signing_key,
        board_id="existing-local-board-id",
        previous_event_id=offer.content_id,
        new_origin_fingerprint=mallory.fingerprint,
        created_at=clock.now_iso(),
    )
    with pytest.raises(LinkProtocolError, match="names a new_origin_fingerprint that doesn't match the offer"):
        bob_node.handle_events(mallory.fingerprint, [forged_accept.to_dict()])

    assert bob_node.current_board_origin("existing-local-board-id") == alice.fingerprint

    alice.close()
    carol.close()
    mallory.close()


def test_handle_events_is_idempotent_for_a_resent_origin_transfer_offer(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    carol = spawn_node(tmp_path, "carol")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    genesis = _linked_board(alice, bob_node, clock)

    offer = build_board_origin_transfer_offer(
        signing_identity=alice.identity.signing_key,
        board_id="existing-local-board-id",
        previous_event_id=genesis.content_id,
        old_origin_fingerprint=alice.fingerprint,
        new_origin_fingerprint=carol.fingerprint,
        created_at=clock.now_iso(),
    )
    first = bob_node.handle_events(alice.fingerprint, [offer.to_dict()])
    second = bob_node.handle_events(alice.fingerprint, [offer.to_dict()])

    assert first == [offer.content_id]
    assert second == []  # already seen -- silently skipped, not re-applied or errored

    alice.close()
    carol.close()


# -- issue #86: chain-idempotency survives a purged known_event_ids entry ---
# (the gap netbbs.link.store's own module docstring names as blocking any
# future retention/purge policy -- these prove it's now closed for the two
# object types that previously depended solely on the fast dedup cache).


def test_handle_events_self_heals_a_resent_still_pending_offer_after_its_dedup_entry_is_purged(tmp_path, clock):
    """Simulates what a future retention pass purging `known_event_ids`
    would do -- the offer is still genuinely pending (never accepted),
    so a resend (an ordinary "push everything every pass" resend, not a
    fork attempt) must self-heal from `pending_origin_transfers`
    (authoritative, never purged) rather than being misread as a second,
    conflicting offer just because the fast cache forgot about the
    first one."""
    alice = spawn_node(tmp_path, "alice")
    carol = spawn_node(tmp_path, "carol")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    genesis = _linked_board(alice, bob_node, clock)

    offer = build_board_origin_transfer_offer(
        signing_identity=alice.identity.signing_key,
        board_id="existing-local-board-id",
        previous_event_id=genesis.content_id,
        old_origin_fingerprint=alice.fingerprint,
        new_origin_fingerprint=carol.fingerprint,
        created_at=clock.now_iso(),
    )
    accepted = bob_node.handle_events(alice.fingerprint, [offer.to_dict()])
    assert accepted == [offer.content_id]

    # Simulate a retention pass having purged this content_id from the
    # fast dedup cache -- the offer itself is still genuinely pending.
    bob_node.known_event_ids.discard(offer.content_id)

    resent = bob_node.handle_events(alice.fingerprint, [offer.to_dict()])

    assert resent == []  # self-healed, not re-applied, not raised as a conflict
    assert bob_node.pending_origin_transfers["existing-local-board-id"].content_id == offer.content_id
    assert offer.content_id in bob_node.known_event_ids  # cache repaired

    alice.close()
    carol.close()


def test_handle_events_self_heals_a_resent_already_accepted_transfer_after_its_dedup_entry_is_purged(
    tmp_path, clock
):
    """Same gap, for the acceptance side: once accepted,
    `pending_origin_transfers` no longer holds the offer at all (`record_
    acceptance` deletes it), so the *only* pre-issue-#86 signal that this
    was already correctly applied was the fast dedup cache -- purge that
    and a resend would have hit the 'no outstanding offer on file' branch
    and been rejected as if it were a stranger's forgery, not recognized
    as an already-integrated fact recorded in `board_lifecycle_head`."""
    alice = spawn_node(tmp_path, "alice")
    carol = spawn_node(tmp_path, "carol")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=carol.identity), clock=clock))
    genesis = _linked_board(alice, bob_node, clock)

    offer = build_board_origin_transfer_offer(
        signing_identity=alice.identity.signing_key,
        board_id="existing-local-board-id",
        previous_event_id=genesis.content_id,
        old_origin_fingerprint=alice.fingerprint,
        new_origin_fingerprint=carol.fingerprint,
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [offer.to_dict()])

    accepted_event = build_board_origin_transfer_accepted(
        signing_identity=carol.identity.signing_key,
        board_id="existing-local-board-id",
        previous_event_id=offer.content_id,
        new_origin_fingerprint=carol.fingerprint,
        created_at=clock.now_iso(),
    )
    accepted = bob_node.handle_events(carol.fingerprint, [accepted_event.to_dict()])
    assert accepted == [accepted_event.content_id]
    assert bob_node.current_board_origin("existing-local-board-id") == carol.fingerprint

    # Simulate a retention pass having purged this content_id.
    bob_node.known_event_ids.discard(accepted_event.content_id)

    resent = bob_node.handle_events(carol.fingerprint, [accepted_event.to_dict()])

    assert resent == []  # self-healed, not re-applied, not raised
    assert bob_node.current_board_origin("existing-local-board-id") == carol.fingerprint
    assert "existing-local-board-id" not in bob_node.pending_origin_transfers
    assert accepted_event.content_id in bob_node.known_event_ids  # cache repaired

    alice.close()
    carol.close()


# -- events: gossiping board_post_moderator_edit/board_post_tombstone/
# board_closure (design doc §9.5, issue #88) --------------------------


def test_handle_events_accepts_a_valid_board_post_moderator_edit(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    post = _linked_board_with_post(alice, bob_node, clock)

    mod_edit = build_board_post_moderator_edit(
        signing_identity=alice.identity.signing_key,
        board_id="existing-local-board-id",
        root_post_id=post.content_id,
        previous_event_id=post.content_id,
        subject="hello (moderator edit)",
        body="redacted by a moderator",
        created_at=clock.now_iso(),
    )

    accepted = bob_node.handle_events(alice.fingerprint, [mod_edit.to_dict()])

    assert accepted == [mod_edit.content_id]
    assert bob_node.post_edits[post.content_id][-1].content_id == mod_edit.content_id

    alice.close()


def test_handle_events_rejects_board_post_moderator_edit_from_a_non_origin_node(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    mallory = spawn_node(tmp_path, "mallory")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=mallory.identity), clock=clock))
    post = _linked_board_with_post(alice, bob_node, clock)

    # mallory is a known peer but not this board's origin -- a
    # moderator edit is only ever recognized from the current origin.
    forged = build_board_post_moderator_edit(
        signing_identity=mallory.identity.signing_key,
        board_id="existing-local-board-id",
        root_post_id=post.content_id,
        previous_event_id=post.content_id,
        subject="hello (moderator edit)",
        body="redacted by a moderator",
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="board_post_moderator_edit from current origin .* does not verify"):
        bob_node.handle_events(mallory.fingerprint, [forged.to_dict()])

    alice.close()
    mallory.close()


def test_handle_events_board_post_moderator_edit_is_idempotent_for_already_seen(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    post = _linked_board_with_post(alice, bob_node, clock)

    mod_edit = build_board_post_moderator_edit(
        signing_identity=alice.identity.signing_key,
        board_id="existing-local-board-id",
        root_post_id=post.content_id,
        previous_event_id=post.content_id,
        subject="hello (moderator edit)",
        body="redacted by a moderator",
        created_at=clock.now_iso(),
    )

    first = bob_node.handle_events(alice.fingerprint, [mod_edit.to_dict()])
    second = bob_node.handle_events(alice.fingerprint, [mod_edit.to_dict()])

    assert first == [mod_edit.content_id]
    assert second == []  # already seen -- silently skipped

    alice.close()


def test_handle_events_accepts_a_valid_board_post_tombstone(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    post = _linked_board_with_post(alice, bob_node, clock)

    tombstone = build_board_post_tombstone(
        signing_identity=alice.identity.signing_key,
        board_id="existing-local-board-id",
        root_post_id=post.content_id,
        previous_event_id=post.content_id,
        subject="[removed by moderator]",
        body="[removed by moderator]",
        reason="off-topic",
        created_at=clock.now_iso(),
    )

    accepted = bob_node.handle_events(alice.fingerprint, [tombstone.to_dict()])

    assert accepted == [tombstone.content_id]
    assert bob_node.post_edits[post.content_id][-1].content_id == tombstone.content_id

    alice.close()


def test_handle_events_rejects_a_second_tombstone_for_the_same_post(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    post = _linked_board_with_post(alice, bob_node, clock)

    tombstone = build_board_post_tombstone(
        signing_identity=alice.identity.signing_key,
        board_id="existing-local-board-id",
        root_post_id=post.content_id,
        previous_event_id=post.content_id,
        subject="[removed by moderator]",
        body="[removed by moderator]",
        reason=None,
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [tombstone.to_dict()])

    second_tombstone = build_board_post_tombstone(
        signing_identity=alice.identity.signing_key,
        board_id="existing-local-board-id",
        root_post_id=post.content_id,
        previous_event_id=tombstone.content_id,
        subject="[removed by moderator]",
        body="[removed by moderator]",
        reason=None,
        created_at=clock.now_iso(),
    )
    with pytest.raises(LinkProtocolError, match="is already tombstoned -- refusing a second board_post_tombstone"):
        bob_node.handle_events(alice.fingerprint, [second_tombstone.to_dict()])

    alice.close()


def test_handle_events_rejects_a_board_post_edit_extending_past_a_tombstone(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    post = _linked_board_with_post(alice, bob_node, clock)

    tombstone = build_board_post_tombstone(
        signing_identity=alice.identity.signing_key,
        board_id="existing-local-board-id",
        root_post_id=post.content_id,
        previous_event_id=post.content_id,
        subject="[removed by moderator]",
        body="[removed by moderator]",
        reason=None,
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [tombstone.to_dict()])

    # A tombstone is terminal -- not even a self-authored board_post_edit
    # extends past it.
    edit = build_board_post_edit(
        signing_identity=alice.identity.signing_key,
        author=post.payload["author"],
        board_id="existing-local-board-id",
        root_post_id=post.content_id,
        previous_event_id=tombstone.content_id,
        subject="hello (edited)",
        body="first post, edited",
        created_at=clock.now_iso(),
    )
    with pytest.raises(LinkProtocolError, match="has been tombstoned -- refusing a further board_post_edit"):
        bob_node.handle_events(alice.fingerprint, [edit.to_dict()])

    alice.close()


def test_handle_events_accepts_a_valid_board_closure(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    genesis = _linked_board(alice, bob_node, clock)

    closure = build_board_closure(
        signing_identity=alice.identity.signing_key,
        board_id="existing-local-board-id",
        previous_event_id=genesis.content_id,
        reason="archived",
        created_at=clock.now_iso(),
    )

    accepted = bob_node.handle_events(alice.fingerprint, [closure.to_dict()])

    assert accepted == [closure.content_id]
    assert bob_node.board_closures["existing-local-board-id"].content_id == closure.content_id

    alice.close()


def test_handle_events_rejects_board_closure_from_a_non_origin_node(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    mallory = spawn_node(tmp_path, "mallory")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=mallory.identity), clock=clock))
    genesis = _linked_board(alice, bob_node, clock)

    forged = build_board_closure(
        signing_identity=mallory.identity.signing_key,
        board_id="existing-local-board-id",
        previous_event_id=genesis.content_id,
        reason=None,
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="board_closure from current origin .* does not verify"):
        bob_node.handle_events(mallory.fingerprint, [forged.to_dict()])

    alice.close()
    mallory.close()


def test_handle_events_rejects_a_fresh_transfer_offer_for_an_already_closed_board(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    carol = spawn_node(tmp_path, "carol")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    genesis = _linked_board(alice, bob_node, clock)

    closure = build_board_closure(
        signing_identity=alice.identity.signing_key,
        board_id="existing-local-board-id",
        previous_event_id=genesis.content_id,
        reason=None,
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [closure.to_dict()])

    # Closure is terminal -- no further lifecycle event, including a
    # fresh origin-transfer offer, is accepted for this board_id.
    offer = build_board_origin_transfer_offer(
        signing_identity=alice.identity.signing_key,
        board_id="existing-local-board-id",
        previous_event_id=closure.content_id,
        old_origin_fingerprint=alice.fingerprint,
        new_origin_fingerprint=carol.fingerprint,
        created_at=clock.now_iso(),
    )
    with pytest.raises(LinkProtocolError, match="is closed -- refusing a further lifecycle event"):
        bob_node.handle_events(alice.fingerprint, [offer.to_dict()])

    alice.close()
    carol.close()


def test_handle_events_board_closure_is_idempotent_for_already_seen(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    genesis = _linked_board(alice, bob_node, clock)

    closure = build_board_closure(
        signing_identity=alice.identity.signing_key,
        board_id="existing-local-board-id",
        previous_event_id=genesis.content_id,
        reason=None,
        created_at=clock.now_iso(),
    )

    first = bob_node.handle_events(alice.fingerprint, [closure.to_dict()])
    second = bob_node.handle_events(alice.fingerprint, [closure.to_dict()])

    assert first == [closure.content_id]
    assert second == []  # already seen -- silently skipped

    alice.close()


# -- events: gossiping link_message (design doc §10) -------------------


def _link_message(alice, bob, clock, *, tier="tier1_home_node_key"):
    return build_link_message(
        signing_identity=alice.identity.signing_key,
        home_node_fingerprint=alice.fingerprint,
        local_user_id="wanderer",
        recipient_home_node_fingerprint=bob.fingerprint,
        recipient_local_user_id="bob",
        confidentiality_tier=tier,
        ciphertext=b"opaque sealed bytes",
        created_at=clock.now_iso(),
    )


def test_handle_events_accepts_a_valid_link_message_addressed_to_this_node(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    bob_node = LinkNode(identity=bob.identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    message = _link_message(alice, bob, clock)
    accepted = bob_node.handle_events(alice.fingerprint, [message.to_dict()])

    assert accepted == [message.content_id]
    assert bob_node.events[message.content_id] == message.to_dict()

    alice.close()
    bob.close()


def test_handle_events_rejects_link_message_addressed_to_a_different_node(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    carol = spawn_node(tmp_path, "carol")
    bob_node = LinkNode(identity=bob.identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    # addressed to carol, delivered to bob -- bob is not the recipient
    # and must refuse it outright, not store it on carol's behalf.
    message = _link_message(alice, carol, clock)

    with pytest.raises(LinkProtocolError, match="received a link_message addressed to .* not this node"):
        bob_node.handle_events(alice.fingerprint, [message.to_dict()])

    alice.close()
    bob.close()
    carol.close()


def test_handle_events_rejects_link_message_with_unsupported_sender_kind(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    bob_node = LinkNode(identity=bob.identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    message = _link_message(alice, bob, clock)
    raw = message.to_dict()
    raw["envelope"]["payload"]["sender"] = {"kind": "user_key", "fingerprint": "some-user-fingerprint"}

    with pytest.raises(LinkProtocolError, match="link_message sender kind 'user_key' is not yet supported"):
        bob_node.handle_events(alice.fingerprint, [raw])

    alice.close()
    bob.close()


@pytest.mark.parametrize("claimed_home", ["a peer", "a stranger"])
def test_handle_events_rejects_link_message_vouching_for_a_different_home_node(tmp_path, clock, claimed_home):
    """A letter is vouched for by the node that sends it. Alice signs with her
    own key, which is the one bob checks, so nothing but this refusal stands
    between bob and a letter from a user of somebody else's node."""
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    carol = spawn_node(tmp_path, "carol")
    bob_node = LinkNode(identity=bob.identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))
    if claimed_home == "a peer":
        bob_node.handle_hello(_hello_bytes(LinkNode(identity=carol.identity), clock=clock))

    forged = build_link_message(
        signing_identity=alice.identity.signing_key,
        home_node_fingerprint=carol.fingerprint,
        local_user_id="wanderer",
        recipient_home_node_fingerprint=bob.fingerprint,
        recipient_local_user_id="bob",
        confidentiality_tier="tier1_home_node_key",
        ciphertext=b"opaque sealed bytes",
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="sent a link_message vouching for a different home node"):
        bob_node.handle_events(alice.fingerprint, [forged.to_dict()])
    assert forged.content_id not in bob_node.events

    alice.close()
    bob.close()
    carol.close()


def test_handle_events_rejects_link_message_signed_by_another_node(tmp_path, clock):
    """The other half: alice is named, but it is not her key that signed."""
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    mallory = spawn_node(tmp_path, "mallory")
    bob_node = LinkNode(identity=bob.identity)
    bob_node.handle_hello(_hello_bytes(LinkNode(identity=alice.identity), clock=clock))

    forged = build_link_message(
        signing_identity=mallory.identity.signing_key,
        home_node_fingerprint=alice.fingerprint,
        local_user_id="wanderer",
        recipient_home_node_fingerprint=bob.fingerprint,
        recipient_local_user_id="bob",
        confidentiality_tier="tier1_home_node_key",
        ciphertext=b"opaque sealed bytes",
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="link_message from .* does not verify"):
        bob_node.handle_events(alice.fingerprint, [forged.to_dict()])

    alice.close()
    bob.close()
    mallory.close()


def test_handle_events_link_message_is_idempotent_for_already_seen(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    bob_node = LinkNode(identity=bob.identity)

    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    message = _link_message(alice, bob, clock)
    first = bob_node.handle_events(alice.fingerprint, [message.to_dict()])
    second = bob_node.handle_events(alice.fingerprint, [message.to_dict()])

    assert first == [message.content_id]
    assert second == []  # already seen -- silently skipped

    alice.close()
    bob.close()


# -- events: gossiping link_message_accepted/link_message_bounced (design doc §10) --


def _seed_own_link_message(alice_node, alice, bob, clock):
    """A message alice_node itself originated and already knows about --
    self-originated events never pass through handle_events (same as
    board_genesis/board_post local origination), so a test exercising
    the *acknowledgement* path seeds this directly rather than
    round-tripping it through some other node's handle_events first."""
    message = _link_message(alice, bob, clock)
    alice_node.known_event_ids.add(message.content_id)
    alice_node.events[message.content_id] = message.to_dict()
    return message


def test_handle_events_accepts_a_valid_link_message_accepted(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    alice_node = LinkNode(identity=alice.identity)

    bob_hello = _hello_bytes(LinkNode(identity=bob.identity), clock=clock)
    alice_node.handle_hello(bob_hello)
    message = _seed_own_link_message(alice_node, alice, bob, clock)

    ack = build_link_message_accepted(
        signing_identity=bob.identity.signing_key,
        recipient_node_fingerprint=bob.fingerprint,
        message_content_id=message.content_id,
        created_at=clock.now_iso(),
    )
    accepted = alice_node.handle_events(bob.fingerprint, [ack.to_dict()])

    assert accepted == [ack.content_id]
    assert alice_node.events[ack.content_id] == ack.to_dict()

    alice.close()
    bob.close()


def test_handle_events_rejects_link_message_accepted_for_unknown_message(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    alice_node = LinkNode(identity=alice.identity)

    bob_hello = _hello_bytes(LinkNode(identity=bob.identity), clock=clock)
    alice_node.handle_hello(bob_hello)

    # No link_message with this content_id was ever originated by alice_node.
    ack = build_link_message_accepted(
        signing_identity=bob.identity.signing_key,
        recipient_node_fingerprint=bob.fingerprint,
        message_content_id="never-sent-content-id",
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="is not a link_message this node knows about"):
        alice_node.handle_events(bob.fingerprint, [ack.to_dict()])

    alice.close()
    bob.close()


def test_handle_events_rejects_link_message_accepted_for_a_message_this_node_did_not_send(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    carol = spawn_node(tmp_path, "carol")
    alice_node = LinkNode(identity=alice.identity)

    bob_hello = _hello_bytes(LinkNode(identity=bob.identity), clock=clock)
    alice_node.handle_hello(bob_hello)

    # A message carol sent (not alice) happens to be known to alice_node
    # (e.g. it observed it some other way) -- alice_node must refuse an
    # acknowledgement about a message it didn't itself originate.
    carols_message = build_link_message(
        signing_identity=carol.identity.signing_key,
        home_node_fingerprint=carol.fingerprint,
        local_user_id="carol",
        recipient_home_node_fingerprint=bob.fingerprint,
        recipient_local_user_id="bob",
        confidentiality_tier="tier1_home_node_key",
        ciphertext=b"opaque sealed bytes",
        created_at=clock.now_iso(),
    )
    alice_node.known_event_ids.add(carols_message.content_id)
    alice_node.events[carols_message.content_id] = carols_message.to_dict()

    ack = build_link_message_accepted(
        signing_identity=bob.identity.signing_key,
        recipient_node_fingerprint=bob.fingerprint,
        message_content_id=carols_message.content_id,
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="which this node did not originate"):
        alice_node.handle_events(bob.fingerprint, [ack.to_dict()])

    alice.close()
    bob.close()
    carol.close()


def test_handle_events_rejects_link_message_accepted_vouching_for_a_different_recipient_node(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    alice_node = LinkNode(identity=alice.identity)

    bob_hello = _hello_bytes(LinkNode(identity=bob.identity), clock=clock)
    alice_node.handle_hello(bob_hello)
    message = _seed_own_link_message(alice_node, alice, bob, clock)

    # bob signs an ack claiming a different recipient_node_fingerprint
    # than himself -- the field-level vouching check must catch this
    # even though bob is genuinely the one who sent it.
    ack = build_link_message_accepted(
        signing_identity=bob.identity.signing_key,
        recipient_node_fingerprint="some-other-node-fingerprint",
        message_content_id=message.content_id,
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="sent a link_message_accepted vouching for a different recipient node"):
        alice_node.handle_events(bob.fingerprint, [ack.to_dict()])

    alice.close()
    bob.close()


def test_handle_events_rejects_link_message_accepted_from_a_node_the_message_was_not_addressed_to(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    mallory = spawn_node(tmp_path, "mallory")
    alice_node = LinkNode(identity=alice.identity)

    mallory_hello = _hello_bytes(LinkNode(identity=mallory.identity), clock=clock)
    alice_node.handle_hello(mallory_hello)
    # the message was addressed to bob, not mallory
    message = _seed_own_link_message(alice_node, alice, bob, clock)

    # mallory legitimately signs this herself, honestly naming herself
    # as the (wrong) recipient -- still refused, since the original
    # message was never addressed to her.
    ack = build_link_message_accepted(
        signing_identity=mallory.identity.signing_key,
        recipient_node_fingerprint=mallory.fingerprint,
        message_content_id=message.content_id,
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="that message was addressed to a different recipient"):
        alice_node.handle_events(mallory.fingerprint, [ack.to_dict()])

    alice.close()
    bob.close()
    mallory.close()


def test_handle_events_link_message_accepted_is_idempotent_for_already_seen(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    alice_node = LinkNode(identity=alice.identity)

    bob_hello = _hello_bytes(LinkNode(identity=bob.identity), clock=clock)
    alice_node.handle_hello(bob_hello)
    message = _seed_own_link_message(alice_node, alice, bob, clock)

    ack = build_link_message_accepted(
        signing_identity=bob.identity.signing_key,
        recipient_node_fingerprint=bob.fingerprint,
        message_content_id=message.content_id,
        created_at=clock.now_iso(),
    )
    first = alice_node.handle_events(bob.fingerprint, [ack.to_dict()])
    second = alice_node.handle_events(bob.fingerprint, [ack.to_dict()])

    assert first == [ack.content_id]
    assert second == []  # already seen -- silently skipped

    alice.close()
    bob.close()


def test_handle_events_accepts_a_valid_link_message_bounced(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    alice_node = LinkNode(identity=alice.identity)

    bob_hello = _hello_bytes(LinkNode(identity=bob.identity), clock=clock)
    alice_node.handle_hello(bob_hello)
    message = _seed_own_link_message(alice_node, alice, bob, clock)

    bounced = build_link_message_bounced(
        signing_identity=bob.identity.signing_key,
        recipient_node_fingerprint=bob.fingerprint,
        message_content_id=message.content_id,
        reason="mailbox_full",
        created_at=clock.now_iso(),
    )
    accepted = alice_node.handle_events(bob.fingerprint, [bounced.to_dict()])

    assert accepted == [bounced.content_id]
    assert alice_node.events[bounced.content_id] == bounced.to_dict()

    alice.close()
    bob.close()


def test_handle_events_rejects_link_message_bounced_for_unknown_message(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    alice_node = LinkNode(identity=alice.identity)

    bob_hello = _hello_bytes(LinkNode(identity=bob.identity), clock=clock)
    alice_node.handle_hello(bob_hello)

    bounced = build_link_message_bounced(
        signing_identity=bob.identity.signing_key,
        recipient_node_fingerprint=bob.fingerprint,
        message_content_id="never-sent-content-id",
        reason="unknown_recipient",
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="is not a link_message this node knows about"):
        alice_node.handle_events(bob.fingerprint, [bounced.to_dict()])

    alice.close()
    bob.close()


def test_handle_events_link_message_bounced_is_idempotent_for_already_seen(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    alice_node = LinkNode(identity=alice.identity)

    bob_hello = _hello_bytes(LinkNode(identity=bob.identity), clock=clock)
    alice_node.handle_hello(bob_hello)
    message = _seed_own_link_message(alice_node, alice, bob, clock)

    bounced = build_link_message_bounced(
        signing_identity=bob.identity.signing_key,
        recipient_node_fingerprint=bob.fingerprint,
        message_content_id=message.content_id,
        reason="blocked_sender",
        created_at=clock.now_iso(),
    )
    first = alice_node.handle_events(bob.fingerprint, [bounced.to_dict()])
    second = alice_node.handle_events(bob.fingerprint, [bounced.to_dict()])

    assert first == [bounced.content_id]
    assert second == []  # already seen -- silently skipped

    alice.close()
    bob.close()


# -- peer-list exchange (design doc §8.3) --------------------------------


def _descriptor_for(node, clock, *, created_at=None, outgoing_only=False):
    return build_endpoint_descriptor(
        signing_identity=node.identity.signing_key,
        subject_fingerprint=node.fingerprint,
        addresses=None if outgoing_only else [{"protocol": "http", "address": "203.0.113.1", "port": 7862}],
        outgoing_only=outgoing_only,
        created_at=created_at or clock.now_iso(),
    )


def test_build_peer_list_returns_own_verified_peers_descriptors(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    alice_node = LinkNode(identity=alice.identity)

    bob_hello = _hello_bytes(LinkNode(identity=bob.identity), clock=clock)
    alice_node.handle_hello(bob_hello)

    peer_list = alice_node.build_peer_list()

    assert [d.payload["subject_fingerprint"] for d in peer_list.descriptors] == [bob.fingerprint]

    alice.close()
    bob.close()


def test_build_peer_list_never_exceeds_what_a_receiver_accepts(tmp_path, clock, monkeypatch):
    """Issue #703: a node that had met more peers than a receiver accepts in
    one list sent every requester a list it refused -- and the refusal ended
    the requester's whole sync task. The list is capped, freshest first."""
    import netbbs.link.protocol as protocol

    monkeypatch.setattr(protocol, "_MAX_PEER_LIST_ENTRIES_PER_REQUEST", 2)
    alice = spawn_node(tmp_path, "alice")
    alice_node = LinkNode(identity=alice.identity)
    peers = [spawn_node(tmp_path, f"peer-{i}") for i in range(3)]
    for peer in peers:
        clock.advance(seconds=60)
        alice_node.handle_hello(_hello_bytes(LinkNode(identity=peer.identity), clock=clock))

    peer_list = alice_node.build_peer_list()

    assert [d.payload["subject_fingerprint"] for d in peer_list.descriptors] == [
        peers[2].fingerprint, peers[1].fingerprint,
    ]
    receiver = LinkNode(identity=spawn_node(tmp_path, "receiver").identity)
    receiver.handle_hello(_hello_bytes(alice_node, clock=clock))
    receiver.handle_peer_list(alice.fingerprint, peer_list)  # accepted, not refused


def test_handle_peer_list_records_new_candidates(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    carol = spawn_node(tmp_path, "carol")
    alice_node = LinkNode(identity=alice.identity)

    bob_hello = _hello_bytes(LinkNode(identity=bob.identity), clock=clock)
    alice_node.handle_hello(bob_hello)

    carol_descriptor = _descriptor_for(carol, clock)
    message = PeerListMessage(descriptors=(carol_descriptor,))

    recorded = alice_node.handle_peer_list(bob.fingerprint, message)

    assert recorded == [carol.fingerprint]
    assert alice_node.candidate_descriptors[carol.fingerprint].content_id == carol_descriptor.content_id
    # not promoted to a real peer just from a secondhand claim
    assert carol.fingerprint not in alice_node.peers

    alice.close()
    bob.close()
    carol.close()


def test_handle_peer_list_rejects_from_a_peer_with_no_completed_hello(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    carol = spawn_node(tmp_path, "carol")
    alice_node = LinkNode(identity=alice.identity)

    message = PeerListMessage(descriptors=(_descriptor_for(carol, clock),))

    with pytest.raises(LinkProtocolError, match="received a peer list from .* no completed hello"):
        alice_node.handle_peer_list(bob.fingerprint, message)

    alice.close()
    bob.close()
    carol.close()


def test_handle_peer_list_skips_this_nodes_own_fingerprint(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    alice_node = LinkNode(identity=alice.identity)

    bob_hello = _hello_bytes(LinkNode(identity=bob.identity), clock=clock)
    alice_node.handle_hello(bob_hello)

    # bob (harmlessly, or maliciously) hands alice's own descriptor back to her
    own_descriptor = _descriptor_for(alice, clock)
    recorded = alice_node.handle_peer_list(bob.fingerprint, PeerListMessage(descriptors=(own_descriptor,)))

    assert recorded == []
    assert alice_node.candidate_descriptors == {}

    alice.close()
    bob.close()


def test_handle_peer_list_skips_a_fingerprint_already_a_verified_peer(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    carol = spawn_node(tmp_path, "carol")
    alice_node = LinkNode(identity=alice.identity)

    bob_hello = _hello_bytes(LinkNode(identity=bob.identity), clock=clock)
    alice_node.handle_hello(bob_hello)
    carol_hello = _hello_bytes(LinkNode(identity=carol.identity), clock=clock)
    alice_node.handle_hello(carol_hello)

    # bob shares a descriptor for carol, whom alice already directly knows
    recorded = alice_node.handle_peer_list(bob.fingerprint, PeerListMessage(descriptors=(_descriptor_for(carol, clock),)))

    assert recorded == []
    assert carol.fingerprint not in alice_node.candidate_descriptors

    alice.close()
    bob.close()
    carol.close()


def test_handle_hello_clears_a_matching_candidate_entry(tmp_path, clock):
    """Once a real hello with a fingerprint completes, an earlier
    secondhand candidate entry for it is superseded, not left sitting
    alongside the real thing."""
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    carol = spawn_node(tmp_path, "carol")
    alice_node = LinkNode(identity=alice.identity)

    bob_hello = _hello_bytes(LinkNode(identity=bob.identity), clock=clock)
    alice_node.handle_hello(bob_hello)
    alice_node.handle_peer_list(bob.fingerprint, PeerListMessage(descriptors=(_descriptor_for(carol, clock),)))
    assert carol.fingerprint in alice_node.candidate_descriptors

    carol_hello = _hello_bytes(LinkNode(identity=carol.identity), clock=clock)
    alice_node.handle_hello(carol_hello)

    assert carol.fingerprint not in alice_node.candidate_descriptors
    assert carol.fingerprint in alice_node.peers

    alice.close()
    bob.close()
    carol.close()


def test_handle_peer_list_skips_a_stale_descriptor_for_an_existing_candidate(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    carol = spawn_node(tmp_path, "carol")
    alice_node = LinkNode(identity=alice.identity)

    bob_hello = _hello_bytes(LinkNode(identity=bob.identity), clock=clock)
    alice_node.handle_hello(bob_hello)

    newer = _descriptor_for(carol, clock, created_at="2026-01-02T00:00:00+00:00")
    alice_node.handle_peer_list(bob.fingerprint, PeerListMessage(descriptors=(newer,)))

    older = _descriptor_for(carol, clock, created_at="2026-01-01T00:00:00+00:00")
    recorded = alice_node.handle_peer_list(bob.fingerprint, PeerListMessage(descriptors=(older,)))

    assert recorded == []
    assert alice_node.candidate_descriptors[carol.fingerprint].content_id == newer.content_id

    alice.close()
    bob.close()
    carol.close()


def test_handle_peer_list_refreshes_a_candidate_with_a_newer_descriptor(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    carol = spawn_node(tmp_path, "carol")
    alice_node = LinkNode(identity=alice.identity)

    bob_hello = _hello_bytes(LinkNode(identity=bob.identity), clock=clock)
    alice_node.handle_hello(bob_hello)

    older = _descriptor_for(carol, clock, created_at="2026-01-01T00:00:00+00:00")
    alice_node.handle_peer_list(bob.fingerprint, PeerListMessage(descriptors=(older,)))

    newer = _descriptor_for(carol, clock, created_at="2026-01-02T00:00:00+00:00")
    recorded = alice_node.handle_peer_list(bob.fingerprint, PeerListMessage(descriptors=(newer,)))

    assert recorded == [carol.fingerprint]
    assert alice_node.candidate_descriptors[carol.fingerprint].content_id == newer.content_id

    alice.close()
    bob.close()
    carol.close()


def test_handle_peer_list_rejects_an_oversized_request(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    alice_node = LinkNode(identity=alice.identity)

    bob_hello = _hello_bytes(LinkNode(identity=bob.identity), clock=clock)
    alice_node.handle_hello(bob_hello)

    too_many = [_descriptor_for(spawn_node(tmp_path, f"stranger-{i}"), clock) for i in range(101)]

    with pytest.raises(LinkProtocolError, match="carries 101 descriptors, more than the 100"):
        alice_node.handle_peer_list(bob.fingerprint, PeerListMessage(descriptors=tuple(too_many)))

    alice.close()
    bob.close()


def test_handle_peer_list_stops_accepting_brand_new_candidates_once_at_cap(tmp_path, clock, monkeypatch):
    import netbbs.link.protocol as protocol_module

    monkeypatch.setattr(protocol_module, "_MAX_CANDIDATE_DESCRIPTORS", 1)

    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    carol = spawn_node(tmp_path, "carol")
    dave = spawn_node(tmp_path, "dave")
    alice_node = LinkNode(identity=alice.identity)

    bob_hello = _hello_bytes(LinkNode(identity=bob.identity), clock=clock)
    alice_node.handle_hello(bob_hello)

    first = alice_node.handle_peer_list(bob.fingerprint, PeerListMessage(descriptors=(_descriptor_for(carol, clock),)))
    assert first == [carol.fingerprint]

    # at cap now -- a brand new fingerprint (dave) is refused...
    second = alice_node.handle_peer_list(bob.fingerprint, PeerListMessage(descriptors=(_descriptor_for(dave, clock),)))
    assert second == []
    assert dave.fingerprint not in alice_node.candidate_descriptors

    # ...but refreshing the existing candidate (carol) still works.
    refreshed = _descriptor_for(carol, clock, created_at="2026-01-02T00:00:00+00:00")
    third = alice_node.handle_peer_list(bob.fingerprint, PeerListMessage(descriptors=(refreshed,)))
    assert third == [carol.fingerprint]

    alice.close()
    bob.close()
    carol.close()
    dave.close()


# -- quotas (design doc §13.9, issue #60's third operational slice) --------


def test_handle_hello_rejects_a_new_peer_once_at_max_peers_cap(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    carol = spawn_node(tmp_path, "carol")
    alice_node = LinkNode(identity=alice.identity)

    bob_hello = _hello_bytes(LinkNode(identity=bob.identity), clock=clock)
    alice_node.handle_hello(bob_hello, max_peers=1)  # under cap -- allowed

    carol_hello = _hello_bytes(LinkNode(identity=carol.identity), clock=clock)
    with pytest.raises(LinkProtocolError, match=r"already at this node's own max_peers limit \(1\)"):
        alice_node.handle_hello(carol_hello, max_peers=1)  # a brand new peer, at cap -- refused
    assert carol.fingerprint not in alice_node.peers

    # ...but a repeat/refresh hello from an already-known peer (bob) is
    # still accepted despite being at the cap.
    refreshed_bob_hello = _hello_bytes(LinkNode(identity=bob.identity), clock=clock)
    alice_node.handle_hello(refreshed_bob_hello, max_peers=1)
    assert bob.fingerprint in alice_node.peers

    alice.close()
    bob.close()
    carol.close()


def test_handle_hello_is_unbounded_by_default(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob = spawn_node(tmp_path, "bob")
    alice_node = LinkNode(identity=alice.identity)

    bob_hello = _hello_bytes(LinkNode(identity=bob.identity), clock=clock)
    alice_node.handle_hello(bob_hello)  # no max_peers given -- unbounded, matches every caller predating this

    assert bob.fingerprint in alice_node.peers

    alice.close()
    bob.close()


def test_handle_events_rejects_an_oversized_event_batch(tmp_path, clock, monkeypatch):
    import netbbs.link.protocol as protocol_module

    monkeypatch.setattr(protocol_module, "_MAX_EVENTS_PER_REQUEST", 1)

    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    genesis = build_board_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        board_id="board-a",
        name="Board A",
        created_at=clock.now_iso(),
    )
    other_genesis = build_board_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        board_id="board-b",
        name="Board B",
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="sent 2 events in one request, more than the 1"):
        bob_node.handle_events(alice.fingerprint, [genesis.to_dict(), other_genesis.to_dict()])

    alice.close()


def test_handle_events_rejects_a_board_post_with_an_oversized_subject(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    genesis = build_board_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        board_id="existing-local-board-id",
        name="Vintage Computing",
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    post = build_board_post(
        signing_identity=alice.identity.signing_key,
        home_node_fingerprint=alice.fingerprint,
        local_user_id="wanderer",
        board_id="existing-local-board-id",
        subject="x" * 301,
        body="first post",
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="sent a board_post with a 301-byte subject"):
        bob_node.handle_events(alice.fingerprint, [post.to_dict()])

    alice.close()


def test_handle_events_rejects_a_board_post_with_an_oversized_body(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    genesis = build_board_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        board_id="existing-local-board-id",
        name="Vintage Computing",
        created_at=clock.now_iso(),
    )
    bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    post = build_board_post(
        signing_identity=alice.identity.signing_key,
        home_node_fingerprint=alice.fingerprint,
        local_user_id="wanderer",
        board_id="existing-local-board-id",
        subject="hello",
        body="x" * 200_001,
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="sent a board_post with a 200001-byte body"):
        bob_node.handle_events(alice.fingerprint, [post.to_dict()])

    alice.close()


def test_handle_events_rejects_a_board_post_edit_with_an_oversized_body(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)
    post = _linked_board_with_post(alice, bob_node, clock)

    edit = build_board_post_edit(
        signing_identity=alice.identity.signing_key,
        author=post.payload["author"],
        board_id="existing-local-board-id",
        root_post_id=post.content_id,
        previous_event_id=post.content_id,
        subject="hello (edited)",
        body="x" * 200_001,
        created_at=clock.now_iso(),
    )

    with pytest.raises(LinkProtocolError, match="sent a board_post_edit with a 200001-byte body"):
        bob_node.handle_events(alice.fingerprint, [edit.to_dict()])

    alice.close()


# -- netbbs_protocol version compatibility (design doc §13.11, issue #60) --


def test_handle_events_rejects_an_event_with_a_mismatched_protocol_version(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    genesis = build_board_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        board_id="existing-local-board-id",
        name="Vintage Computing",
        created_at=clock.now_iso(),
    )
    raw = genesis.to_dict()
    raw["envelope"]["netbbs_protocol"] = 999

    with pytest.raises(LinkProtocolError, match="netbbs_protocol"):
        bob_node.handle_events(alice.fingerprint, [raw])

    # A board that never got past the version check should never have
    # been recorded as accepted.
    assert "existing-local-board-id" not in bob_node.boards

    alice.close()


def test_handle_events_still_accepts_a_matching_protocol_version(tmp_path, clock):
    # Regression guard: the version check must not itself break the
    # ordinary accepted path every other test in this file relies on.
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)
    bob_node.handle_hello(alice_hello)

    genesis = build_board_genesis(
        signing_identity=alice.identity.signing_key,
        origin_fingerprint=alice.fingerprint,
        board_id="existing-local-board-id",
        name="Vintage Computing",
        created_at=clock.now_iso(),
    )

    accepted = bob_node.handle_events(alice.fingerprint, [genesis.to_dict()])

    assert accepted == [genesis.content_id]

    alice.close()


def test_handle_hello_rejects_a_transition_with_a_mismatched_protocol_version(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)

    tampered_transition = replace(
        alice_hello.transitions[0],
        envelope={**alice_hello.transitions[0].envelope, "netbbs_protocol": 999},
    )
    tampered_hello = replace(alice_hello, transitions=(tampered_transition,))

    with pytest.raises(LinkProtocolError, match="netbbs_protocol"):
        bob_node.handle_hello(tampered_hello)

    alice.close()


def test_handle_hello_rejects_a_descriptor_with_a_mismatched_protocol_version(tmp_path, clock):
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)

    tampered_descriptor = replace(
        alice_hello.descriptor,
        envelope={**alice_hello.descriptor.envelope, "netbbs_protocol": 999},
    )
    tampered_hello = replace(alice_hello, descriptor=tampered_descriptor)

    with pytest.raises(LinkProtocolError, match="netbbs_protocol"):
        bob_node.handle_hello(tampered_hello)

    alice.close()


def test_handle_hello_still_accepts_a_matching_protocol_version(tmp_path, clock):
    # Regression guard, mirroring test_handle_events_still_accepts_a_
    # matching_protocol_version above.
    alice = spawn_node(tmp_path, "alice")
    bob_node = LinkNode(identity=spawn_node(tmp_path, "bob").identity)
    alice_hello = _hello_bytes(LinkNode(identity=alice.identity), clock=clock)

    record = bob_node.handle_hello(alice_hello)

    assert record.fingerprint == alice.fingerprint

    alice.close()


def test_relay_request_and_ready_optional_fields_are_bounded(tmp_path):
    """Issue #270: via_relay/hops on relay_request and for_fingerprint on
    relay_ready are optional; hops is capped at the one-forward bound."""
    from netbbs.link.protocol import REALTIME_RELAY_MAX_HOPS

    frame = build_relay_request_frame(target_fingerprint="b", requester_fingerprint="a", via_relay="r2", hops=1)
    assert frame.payload == {"target_fingerprint": "b", "requester_fingerprint": "a", "via_relay": "r2", "hops": 1}
    plain = build_relay_request_frame(target_fingerprint="b", requester_fingerprint="a")
    assert set(plain.payload) == {"target_fingerprint", "requester_fingerprint"}
    with pytest.raises(LinkProtocolError, match="payload.hops must be an integer between 0 and"):
        validate_realtime_frame_payload(RealtimeFrame(
            type="relay_request", message_id="m",
            payload={"target_fingerprint": "b", "requester_fingerprint": "a", "hops": REALTIME_RELAY_MAX_HOPS + 1},
        ))
    with pytest.raises(LinkProtocolError, match="payload must contain target_fingerprint and requester_fingerprint"):
        validate_realtime_frame_payload(RealtimeFrame(
            type="relay_request", message_id="m",
            payload={"target_fingerprint": "b", "requester_fingerprint": "a", "extra": 1},
        ))
    ready = build_relay_ready_frame(
        bridge_id="x", peer_fingerprint="b", role="initiator", attach_token="0" * 32, attach_address="h",
        attach_port=1, for_fingerprint="a",
    )
    assert ready.payload["for_fingerprint"] == "a"
    validate_realtime_frame_payload(ready)


def test_handle_peer_list_refreshes_a_known_peers_newer_verified_descriptor(tmp_path, clock):
    """Code review (PR #271): an outgoing-only peer never re-hellos this node
    directly, so its advertised live relays must be refreshable secondhand
    -- but only when the newer descriptor verifies against the signing key
    already on file for that peer."""
    from netbbs.link.protocol import LinkNode, PeerListMessage
    from netbbs.link.node_identity import bootstrap_node_identity

    me = LinkNode(identity=bootstrap_node_identity("me"))
    bob = LinkNode(identity=bootstrap_node_identity("bob"))
    carol = LinkNode(identity=bootstrap_node_identity("carol"))
    me.handle_hello(bob.build_hello(addresses=None, outgoing_only=True, created_at="2026-09-03T10:00:00+00:00"))
    me.handle_hello(carol.build_hello(
        addresses=[{"protocol": "http", "address": "127.0.0.1", "port": 7862}], outgoing_only=False,
        created_at="2026-09-03T10:00:00+00:00",
    ))
    newer = bob.build_hello(
        addresses=None, outgoing_only=True, created_at="2026-09-03T11:00:00+00:00", live_relays=["relay-fp"],
    ).descriptor
    recorded = me.handle_peer_list(carol.identity.fingerprint, PeerListMessage(descriptors=[newer]))
    assert recorded == [bob.identity.fingerprint]
    assert me.peers[bob.identity.fingerprint].descriptor.payload["live_relays"] == ["relay-fp"]
    # Older: ignored. Forged (signed by someone else): ignored.
    older = bob.build_hello(addresses=None, outgoing_only=True, created_at="2026-09-03T09:00:00+00:00").descriptor
    assert me.handle_peer_list(carol.identity.fingerprint, PeerListMessage(descriptors=[older])) == []
    from netbbs.link.events import build_endpoint_descriptor
    forged = build_endpoint_descriptor(
        signing_identity=carol.identity.signing_key, subject_fingerprint=bob.identity.fingerprint, addresses=None,
        outgoing_only=True, created_at="2026-09-03T12:00:00+00:00", live_relays=["evil"],
    )
    assert me.handle_peer_list(carol.identity.fingerprint, PeerListMessage(descriptors=[forged])) == []
    invalid_profile = bob.build_hello(
        addresses=None, outgoing_only=True, created_at="2026-09-03T13:00:00+00:00",
        friendly_name="Trusted · honest.example.org",
    ).descriptor
    assert me.handle_peer_list(
        carol.identity.fingerprint, PeerListMessage(descriptors=[invalid_profile])
    ) == []
    assert me.peers[bob.identity.fingerprint].descriptor.payload["live_relays"] == ["relay-fp"]


def test_secondhand_descriptor_refresh_is_gated_on_protocol_version(tmp_path, clock):
    from netbbs.link.events import EndpointDescriptor, canonical_bytes
    from netbbs.link.protocol import LinkNode, PeerListMessage
    from netbbs.link.node_identity import bootstrap_node_identity

    me = LinkNode(identity=bootstrap_node_identity("me-v"))
    bob = LinkNode(identity=bootstrap_node_identity("bob-v"))
    carol = LinkNode(identity=bootstrap_node_identity("carol-v"))
    me.handle_hello(bob.build_hello(addresses=None, outgoing_only=True, created_at="2026-09-03T10:00:00+00:00"))
    me.handle_hello(carol.build_hello(
        addresses=[{"protocol": "http", "address": "127.0.0.1", "port": 7862}], outgoing_only=False,
        created_at="2026-09-03T10:00:00+00:00",
    ))
    newer = bob.build_hello(addresses=None, outgoing_only=True, created_at="2026-09-03T11:00:00+00:00").descriptor
    envelope = dict(newer.envelope); envelope["netbbs_protocol"] = 99
    future = EndpointDescriptor(envelope=envelope, signature=bob.identity.signing_key.sign(canonical_bytes(envelope)))
    assert me.handle_peer_list(carol.identity.fingerprint, PeerListMessage(descriptors=[future])) == []
    assert me.peers[bob.identity.fingerprint].descriptor.payload["created_at"] == "2026-09-03T10:00:00+00:00"


def test_parse_aware_timestamp_refuses_an_unrepresentable_instant():
    """Codex review of #500: `fromisoformat` accepts
    `0001-01-01T00:00:00+23:59` quite happily -- it is converting it to
    UTC that runs off the end of the representable range, so the failure
    arrives from `astimezone` as `OverflowError`, not from parsing.

    Every remotely-supplied timestamp in `netbbs.link.protocol` goes
    through this helper, including on the unauthenticated-reachable
    inventory and trust-pull paths, so anything it can raise other than
    `LinkProtocolError` escapes a handler written for that one type."""
    from netbbs.link.protocol import LinkProtocolError, _parse_aware_timestamp

    for value in ("0001-01-01T00:00:00+23:59", "9999-12-31T23:59:59-23:59"):
        with pytest.raises(LinkProtocolError, match="representable"):
            _parse_aware_timestamp(value, field_name="test.created_at")
