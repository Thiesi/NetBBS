"""
Transport-agnostic NetBBS Link handshake and gossip protocol (design doc
§11/§12/§13) — bootstrap first contact between two nodes (mutual
endpoint-descriptor exchange, §12) plus event gossip across
`key_transition`, `board_genesis`/`board_post`/`board_post_edit`/`board_
post_moderator_edit`/`board_post_tombstone`/`board_closure` (design doc
§9.5, issue #88), `channel_genesis`/`channel_message` (design doc §9.6,
issue #87), `file_area_genesis`/`file_descriptor` (design doc §11, issue
#89 — catalogue metadata only; chunk transfer itself is a direct
point-to-point pull, never gossiped through this dispatch, see `netbbs.
link.file_transfer`), and `link_message`/`link_message_accepted` event
types, all through the same `handle_events` dispatch. Reuses the
key-lifecycle and event-envelope machinery (`netbbs.link.node_identity`/
`netbbs.link.events`) for verification rather than inventing a parallel
path.

Deliberately has no idea how a message actually reaches its peer —
`LinkNode.build_hello()`/`handle_hello()`/`handle_events()` operate on
plain in-memory messages, never sockets or HTTP requests, so this
module is fully testable against `tests/link_harness.py`'s
`ScriptedTransport` with no real network call anywhere. The real
`aiohttp`-based client/server (`netbbs.link.transport`) sits *outside*
this module, translating "send this message to this peer" into an
actual HTTP POST.

**Message-passing, not request/response.** Every interaction here is "I
received a message, here is what I now want to send in reply" rather
than a blocking call that must return its answer inline. This is
required, not just stylistic: §7's store-and-forward promise ("a node
offline for days/weeks... a returning node just resumes gossip and
catches up") is incompatible with a model where a reply must arrive on
the same call, and it maps directly onto `ScriptedTransport`'s existing
fire-and-forget `send()`/`deliver()` shape with no adaptation needed. A
real HTTP transport adapter can still implement "send" as a POST whose
response body happens to carry the reply promptly when the peer is
online — that's an implementation detail this layer does not need to
know about.

**This protocol does not accept events from a genuine stranger**
(`handle_events` requires the wire-level sender to already be a
completed peer, and — issue #85 — the content's own claimed
origin/author to *independently* also already be one, not necessarily
the same peer). Board-scoped content can therefore be genuinely
relayed through an already-known intermediary: a `board_genesis` is
accepted once its claimed `origin_fingerprint` is a completed peer,
verified against *that* peer's own signing key, regardless of who
relayed the bytes; a `board_post` is accepted once its claimed
author's home node is a completed peer, the same way. None of this
speculatively stores anything waiting for a genesis or hello that
might arrive later — the origin/author must already be known at
acceptance time, not backfilled afterward. `LinkNode` itself keeps its
live peer table and seen-event set in memory only; on-disk persistence
and restart reconstruction are `netbbs.link.store`'s responsibility,
not this module's — see that module for how a restarted node rebuilds
this same in-memory state.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import re
import secrets
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from string import hexdigits
from typing import Any, Awaitable, Callable, Iterable, NamedTuple

import nacl.signing

from netbbs.boards.limits import MAX_BODY_BYTES as _MAX_BOARD_POST_BODY_BYTES
from netbbs.boards.limits import MAX_SUBJECT_BYTES as _MAX_BOARD_POST_SUBJECT_BYTES
from netbbs.identity.keys import fingerprint_from_verify_key, verify_signature
from netbbs.identity.encryption import derive_encryption_public_key
from netbbs.link.events import (
    canonical_bytes,
    event_content_id,
    BOARD_CLOSURE_OBJECT_TYPE,
    BOARD_POSTING_MODES,
    BOARD_POSTING_OBJECT_TYPE,
    BOARD_POLL_VOTE_OBJECT_TYPE,
    BOARD_GENESIS_OBJECT_TYPE,
    BOARD_ORIGIN_TRANSFER_ACCEPTED_OBJECT_TYPE,
    BOARD_ORIGIN_TRANSFER_OFFER_OBJECT_TYPE,
    BOARD_POST_EDIT_OBJECT_TYPE,
    BOARD_POST_MODERATOR_EDIT_OBJECT_TYPE,
    BOARD_POST_OBJECT_TYPE,
    BOARD_POST_TOMBSTONE_OBJECT_TYPE,
    CHANNEL_GENESIS_OBJECT_TYPE,
    CHANNEL_MESSAGE_OBJECT_TYPE,
    COMMUNITY_CLOSURE_OBJECT_TYPE,
    COMMUNITY_GENESIS_OBJECT_TYPE,
    COMMUNITY_MEMBERS_OBJECT_TYPE,
    FILE_AREA_GENESIS_OBJECT_TYPE,
    FILE_DESCRIPTOR_OBJECT_TYPE,
    KEY_TRANSITION_OBJECT_TYPE,
    LINK_MODERATORS_OBJECT_TYPE,
    LinkModerators,
    CHANNEL_RESTRICTION_OBJECT_TYPE,
    ChannelRestriction,
    CHANNEL_TOPIC_OBJECT_TYPE,
    ChannelTopic,
    CHANNEL_ORIGIN_TRANSFER_ACCEPTED_OBJECT_TYPE,
    CHANNEL_ORIGIN_TRANSFER_OFFER_OBJECT_TYPE,
    ChannelOriginTransferAccepted,
    ChannelOriginTransferOffer,
    verify_channel_origin_transfer,
    channel_topic_problem,
    verify_channel_topic,
    channel_restriction_problem,
    verify_channel_restriction,
    link_moderators_problem,
    verify_link_moderators,
    LINK_MESSAGE_ACCEPTED_OBJECT_TYPE,
    LINK_MESSAGE_BOUNCED_OBJECT_TYPE,
    LINK_MESSAGE_OBJECT_TYPE,
    NETBBS_PROTOCOL_VERSION,
    BoardClosure,
    BoardPosting,
    BoardPollVote,
    BoardGenesis,
    BoardOriginTransferAccepted,
    BoardOriginTransferOffer,
    BoardPost,
    BoardPostEdit,
    BoardPostModeratorEdit,
    BoardPostTombstone,
    ChannelGenesis,
    ChannelMessage,
    CommunityClosure,
    CommunityGenesis,
    CommunityMembers,
    EndpointDescriptor,
    FileAreaGenesis,
    FileDescriptor,
    KeyTransition,
    LinkMessage,
    LinkMessageAccepted,
    LinkMessageBounced,
    RelayConsentRequest,
    RelayConsentResponse,
    build_endpoint_descriptor,
    community_link_id,
    community_members_problem,
    verify_board_closure,
    verify_board_posting,
    verify_board_poll_vote,
    verify_board_genesis,
    verify_board_origin_transfer_accepted,
    verify_board_origin_transfer_offer,
    verify_board_post,
    verify_board_post_edit,
    verify_board_post_moderator_edit,
    verify_board_post_tombstone,
    verify_channel_genesis,
    verify_channel_message,
    verify_community_event,
    verify_endpoint_descriptor,
    verify_file_area_genesis,
    verify_file_descriptor,
    verify_inventory_request,
    verify_link_message,
    verify_link_message_accepted,
    verify_link_message_bounced,
    verify_relay_consent_request,
    verify_relay_consent_response,
    strict_json_loads,
)
from netbbs.link.node_identity import (
    NodeIdentity,
    NodeIdentityError,
    resolve_current_operational_key,
    superseded_operational_keys,
    verifying_operational_keys,
    operational_key_history,
)
from netbbs.link.introduction import IdentityRequest, referenced_identities
from netbbs.link.equivocation import (
    build_equivocation_evidence,
    equivocation_slot,
    reproduce_equivocation,
    subject_keys_from_record,
)
from netbbs.link.trust_wire import TrustPullRequest
from netbbs.timeutil import parse_utc_iso, utc_now_iso
from netbbs.link.moderators import delegated_permissions as _delegated_permissions, effective_time

# Bounds on remotely-influenced peer-list state (design doc's own
# "every remotely influenced ... collection needs an explicit
# bound" principle). A single request carrying an absurd number of
# descriptors is refused outright, matching other malformed/abusive-
# input rejection in this module; the total candidate set this node
# will ever remember is separately capped so a peer can't grow it
# without limit across many requests either.
_MAX_PEER_LIST_ENTRIES_PER_REQUEST = 100
_MAX_CANDIDATE_DESCRIPTORS = 500

# Design doc §13.9 (issue #60's third operational slice): `handle_events`
# had no per-request cap at all, unlike `handle_peer_list` above -- a
# single push could carry an unbounded event list. Same "reject the
# whole batch" idiom as `_MAX_PEER_LIST_ENTRIES_PER_REQUEST`.
MAX_EVENTS_PER_REQUEST = 200
"""Public because a sender has to respect it too (Codex review of issue
#464): `netbbs.link.sync` slices its own originated events into
requests of this size, since a peer refuses an oversized one outright
and a node that keeps resending the same too-large list never pushes
anything again."""
_MAX_EVENTS_PER_REQUEST = MAX_EVENTS_PER_REQUEST

# Identities learned from a carrier rather than from a hello (issue #630).
# Bounded like every other remotely influenced collection here. Generous beside
# any real network this project expects, and cheap to exceed: an identity
# displaced at the cap is asked for again the next time it is needed.
MAX_INTRODUCED_IDENTITIES = 1024
_MAX_INTRODUCED_IDENTITIES = MAX_INTRODUCED_IDENTITIES

# Issue #124: inventory is a potentially expensive enumeration route,
# so a captured signed request must not remain reusable. Five minutes
# allows ordinary clock skew without turning freshness into durable
# authority; the bounded nonce cache closes exact replay within that
# window without letting a remote peer grow in-memory state forever.
_INVENTORY_REQUEST_FRESHNESS_SECONDS = 5 * 60
_MAX_SEEN_INVENTORY_REQUEST_NONCES = 4096
_TRUST_PULL_FRESHNESS_SECONDS = 5 * 60
_MAX_SEEN_TRUST_PULL_NONCES = 4096

# Version 2 changes the scrollback-snapshot contract. Version 1 already
# carried `request_id` and separate author node/user identity fields; the
# incompatible v2 changes are that authored display labels are reconstructed
# from those attested identity fields instead of trusting `author_label`, and
# moderation target rows carry null author identity as authorless system
# events. Version 1 peers would misinterpret those rows, so mixed versions
# fail at the version boundary rather than accumulating protocol strikes for
# payloads both sides believe belong to the same version.
#
# Version 3 (issue #168) adds the relay rendezvous and direct-message frame
# types. A version-2 peer does not merely reject an unknown type with a
# bounded strike: `RealtimeFrame.from_json_bytes` raises before the strike
# path, so the whole session -- possibly a shared channel subscription or
# an outgoing-only node's relay anchor -- would drop every time one of the
# new frames arrived. Bumping the version instead makes a mixed pair fail
# once, at the authenticated handshake, with the caller-visible "upgrade
# one of the nodes" message issue #263 established.
# Version 4 makes relay-attempt correlation part of the wire contract:
# relay_request agreements and party declines echo the invitation id. A v3
# relay rejects that new optional field, so claiming v3 compatibility would
# turn the required upgrade into an opaque rendezvous timeout.
REALTIME_PROTOCOL_VERSION = 4
_REALTIME_IDENTITY_PAYLOAD_VERSION = 2
REALTIME_MAX_PLAINTEXT_BYTES = 16 * 1024
REALTIME_MAX_IDENTITY_PAYLOAD_BYTES = 48 * 1024
# Issue #168 (design doc §16 Decision 4): the live-relay rendezvous
# frames and the direct-message frame join the existing family; see the
# REALTIME_PROTOCOL_VERSION comment below for why that still needed a
# version bump.
REALTIME_FRAME_TYPES = frozenset(
    {"subscribe", "unsubscribe", "presence_snapshot", "presence_delta",
     "node_presence_snapshot", "node_presence_delta",
     "channel_message", "scrollback_snapshot", "ping", "pong", "error", "close",
     "relay_request", "relay_waiting", "relay_ready", "relay_reject", "direct_message",
     "bot_request", "bot_result", "bot_presence", "bot_readers",
     # Issue #1368: a direct chat between callers of two nodes, sent only to
     # a peer advertising `DIRECT_CHAT_CAPABILITY`.
     "direct_chat_invite", "direct_chat_answer", "direct_chat_line", "direct_chat_end"}
)
_REALTIME_MAX_MESSAGE_ID_BYTES = 64
_JSON_SAFE_INTEGER = (1 << 53) - 1

# Per-field bounds for the first-vertical frame payloads (design doc
# §8.10.2). These are well inside REALTIME_MAX_PLAINTEXT_BYTES already --
# the point is a caller-facing malformed/oversized-field rejection with a
# specific reason, not merely relying on the frame-wide ceiling.
_REALTIME_MAX_ID_BYTES = 128
_REALTIME_MAX_DISPLAY_LABEL_BYTES = 256
_REALTIME_MAX_CHANNEL_MESSAGE_BODY_BYTES = 4000
_REALTIME_MAX_ERROR_DETAIL_BYTES = 500
_REALTIME_MAX_CLOSE_REASON_BYTES = 200
_REALTIME_MAX_PRESENCE_ENTRIES = 500
_REALTIME_PRESENCE_CHANGES = frozenset({"join", "leave"})
# Issue #168: a direct message is one private line, bounded exactly like
# a channel message; relay rendezvous frames carry only fingerprints,
# short reason codes, a bridge/attach token, and a role.
_REALTIME_MAX_DIRECT_MESSAGE_BODY_BYTES = _REALTIME_MAX_CHANNEL_MESSAGE_BODY_BYTES
_REALTIME_RELAY_ROLES = frozenset({"initiator", "responder"})
# Who a relay_reject comes from: the relay answering a request it was
# asked to serve, or the invited party answering an invitation. The two
# travel over the same session shape in both directions, so without this
# discriminator a node that is both a relay and a party could misroute one.
_REALTIME_RELAY_REJECT_ORIGINS = frozenset({"relay", "party"})
_REALTIME_RELAY_REJECT_REASONS = frozenset(
    {"not_serving", "invalid_target", "target_unreachable", "at_capacity", "pending_full",
     "declined", "timeout", "attach_failed", "policy_refused"}
)

# Issue #194: a scrollback_snapshot bundles up to this many entries in one
# frame (unlike channel_message, which is always exactly one message), so
# its per-entry bounds must be much tighter than channel_message's own --
# chosen so _REALTIME_MAX_SCROLLBACK_SNAPSHOT_ENTRIES entries at their
# worst-case size still land comfortably under REALTIME_MAX_PLAINTEXT_BYTES.
# This is a bounded "catch-up" glance. Durable message events also arrive
# through the existing async materialization path (design doc §16, issue
# #194 Decision 2), while transient actions and moderation notices do not;
# consumers must therefore describe truncation without promising later sync.
_REALTIME_MAX_SCROLLBACK_SNAPSHOT_ENTRIES = 20
_REALTIME_MAX_SCROLLBACK_ENTRY_BODY_BYTES = 400
# Must stay in sync with netbbs.chat.scrollback.MessageKind's Literal
# values -- duplicated here rather than imported since this module stays
# decoupled from netbbs.chat's domain layer (see module docstring).
_REALTIME_SCROLLBACK_ENTRY_KINDS = frozenset(
    {"message", "join", "leave", "mute", "unmute", "ban", "unban", "kick", "action", "nick", "daybreak"}
)
_REALTIME_AUTHORLESS_SCROLLBACK_ENTRY_KINDS = frozenset(
    {"mute", "unmute", "ban", "unban", "kick", "daybreak"}
)

# design doc §8.10.1: "IDs are bounded strings and deduplicated within a
# bounded per-session replay window."
_REALTIME_REPLAY_WINDOW_SIZE = 512


def _parse_aware_timestamp(value: str, *, field_name: str) -> datetime:
    """Every remotely-supplied timestamp in this module goes through here,
    so every way a string can fail to be a usable instant has to come back
    as `LinkProtocolError` -- the one exception type each caller is written
    to handle.

    `OverflowError` is the non-obvious one (Codex review of #500).
    `fromisoformat` happily accepts `0001-01-01T00:00:00+23:59`; converting
    it to UTC is what runs off the end of the representable range, so the
    failure arrives from `astimezone`, not from parsing, and an
    unauthenticated peer could otherwise raise it straight through an
    inventory or trust-pull handler.
    """
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError) as exc:
        raise LinkProtocolError(f"{field_name} is not a valid ISO 8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise LinkProtocolError(f"{field_name} must include a timezone")
    try:
        return parsed.astimezone(timezone.utc)
    except (OverflowError, OSError, ValueError) as exc:
        raise LinkProtocolError(
            f"{field_name} is outside the range of representable timestamps"
        ) from exc

# Design doc §13.9: `board_post`/`board_post_edit` had no size
# validation at all on receive, unlike a locally created post. Imported
# from `netbbs.boards.limits` (issue #79) rather than hard-coded here a
# second time -- that module is just two integers with no other
# imports, so this stays free of `netbbs.boards.posts`' actual
# database/business-logic dependencies while still sharing one
# definition instead of two that could silently drift apart.

# Design doc §11.2, issue #89: `file_descriptor` has no existing local
# precedent to import bounds from at all (unlike board_post above) --
# local file uploads (`netbbs.files.entries`) have never had an
# enforced max size or filename length. Defined fresh here, at the
# protocol layer, for the same "a peer could otherwise push an
# arbitrarily large/malformed claim and this node would accept it"
# reasoning §13.9 already applies to board_post/board_post_edit.
MAX_FILE_DESCRIPTOR_FILENAME_BYTES = 255
"""Public because a sender must not build what a receiver refuses
(Codex review of issue #464) -- see `netbbs.link.files.
_peer_acceptable`."""
_MAX_FILE_DESCRIPTOR_FILENAME_BYTES = MAX_FILE_DESCRIPTOR_FILENAME_BYTES
_MAX_FILE_DESCRIPTOR_DESCRIPTION_BYTES = 4096
# A single catalogued file's claimed size, in bytes -- 10 GiB. Generous
# enough for any real file-area use case, small enough that a forged
# claim can't be used to make this node commit to an absurd multi-chunk
# fetch before ever seeing a single byte.
MAX_CATALOGUED_FILE_SIZE_BYTES = 10 * 1024 * 1024 * 1024
"""Public for the same reason as `MAX_FILE_DESCRIPTOR_FILENAME_BYTES`."""
_MAX_CATALOGUED_FILE_SIZE_BYTES = MAX_CATALOGUED_FILE_SIZE_BYTES


class LinkProtocolError(Exception):
    """Raised for a hello or event message that fails verification: an
    inconsistent/forked/unverifiable key_transition chain, a descriptor
    signed by a key the chain doesn't currently authorize, a descriptor
    or event whose claimed subject doesn't match who actually sent it,
    an event from a peer with no completed hello on file, a board_post
    for a board_id with no verified board_genesis on file, a board_post
    author kind this node doesn't yet know how to verify (only
    node_vouched_user is built), a board_genesis conflicting with a
    different one already on file for the same board_id, a
    board_post_edit for an unknown root post, a board_post_edit whose
    author doesn't match the root post's own author (moderator edits
    aren't supported yet), or a board_post_edit whose previous_event_id
    doesn't match the current head of its chain (reordering is refused
    outright, the same push-and-retry recovery model already
    established for key_transition); a link_message not addressed to
    this node (design doc §13: strictly point-to-point, never
    speculatively stored on behalf of a different intended recipient),
    a link_message whose sender doesn't match who actually sent it, or
    a link_message_accepted/link_message_bounced referencing a message
    this node never actually sent, or vouching for a recipient node
    other than whoever actually sent the acknowledgement."""


class RealtimeProtocolVersionError(LinkProtocolError):
    """The authenticated peer cannot speak this live application version."""


def _validate_realtime_json_value(value: object, *, path: str = "payload") -> None:
    """Reject values whose meaning is not portable across strict JSON peers."""
    if value is None or isinstance(value, (str, bool)):
        return
    if isinstance(value, int):
        if not -_JSON_SAFE_INTEGER <= value <= _JSON_SAFE_INTEGER:
            raise LinkProtocolError(f"{path} integer exceeds the interoperable JSON range")
        return
    if isinstance(value, float):
        raise LinkProtocolError(f"{path} must not contain floating-point values")
    if isinstance(value, list):
        for index, item in enumerate(value):
            _validate_realtime_json_value(item, path=f"{path}[{index}]")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise LinkProtocolError(f"{path} object keys must be strings")
            _validate_realtime_json_value(item, path=f"{path}.{key}")
        return
    raise LinkProtocolError(f"{path} contains a non-JSON value")


@dataclass(frozen=True)
class RealtimeFrame:
    """Transport-independent application envelope for a live Link session."""

    type: str
    message_id: str
    payload: dict
    version: int = REALTIME_PROTOCOL_VERSION

    def __post_init__(self) -> None:
        if type(self.version) is not int or self.version != REALTIME_PROTOCOL_VERSION:
            raise RealtimeProtocolVersionError("unsupported real-time protocol version")
        if not isinstance(self.type, str) or self.type not in REALTIME_FRAME_TYPES:
            raise LinkProtocolError(f"unsupported real-time frame type {self.type!r}")
        if not isinstance(self.message_id, str) or not self.message_id:
            raise LinkProtocolError("real-time message_id must be a non-empty string")
        try:
            message_id_bytes = self.message_id.encode("ascii")
        except UnicodeEncodeError as exc:
            raise LinkProtocolError("real-time message_id must be ASCII") from exc
        if len(message_id_bytes) > _REALTIME_MAX_MESSAGE_ID_BYTES or any(
            not (character.isalnum() or character in "-_") for character in self.message_id
        ):
            raise LinkProtocolError("real-time message_id must be at most 64 ASCII letters, digits, '-' or '_'")
        if not isinstance(self.payload, dict):
            raise LinkProtocolError("real-time payload must be an object")
        _validate_realtime_json_value(self.payload)

    def to_dict(self) -> dict:
        return {"version": self.version, "type": self.type,
                "message_id": self.message_id, "payload": self.payload}

    def to_json_bytes(self) -> bytes:
        try:
            encoded = json.dumps(
                self.to_dict(), ensure_ascii=False, separators=(",", ":"),
                sort_keys=True, allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError, UnicodeEncodeError) as exc:
            raise LinkProtocolError(f"real-time frame cannot be encoded as UTF-8 JSON: {exc}") from exc
        if len(encoded) > REALTIME_MAX_PLAINTEXT_BYTES:
            raise LinkProtocolError("real-time frame exceeds the 16 KiB plaintext limit")
        return encoded

    @classmethod
    def from_dict(cls, value: dict) -> "RealtimeFrame":
        if not isinstance(value, dict):
            raise LinkProtocolError("real-time frame must be an object")
        if set(value) != {"version", "type", "message_id", "payload"}:
            raise LinkProtocolError(
                "real-time frame must contain exactly version, type, message_id, and payload"
            )
        return cls(version=value["version"], type=value["type"],
                   message_id=value["message_id"], payload=value["payload"])

    @classmethod
    def from_json_bytes(cls, data: bytes) -> "RealtimeFrame":
        if not isinstance(data, bytes):
            raise LinkProtocolError("real-time frame must be bytes")
        if not data or len(data) > REALTIME_MAX_PLAINTEXT_BYTES:
            raise LinkProtocolError("real-time frame must be between 1 byte and 16 KiB")
        try:
            value = strict_json_loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise LinkProtocolError(f"malformed real-time JSON: {exc}") from exc
        return cls.from_dict(value)


@dataclass(frozen=True)
class RealtimeIdentityPayload:
    """Root-verifiable Noise binding plus application-version admission."""

    root_fingerprint: str
    root_public_key: str
    transport_transitions: tuple[KeyTransition, ...]
    noise_static_key: str
    realtime_protocol_version: int = REALTIME_PROTOCOL_VERSION
    version: int = _REALTIME_IDENTITY_PAYLOAD_VERSION

    @classmethod
    def for_node(cls, identity: NodeIdentity) -> "RealtimeIdentityPayload":
        transitions = tuple(
            transition for transition in identity.transitions
            if transition.payload.get("purpose") == "transport"
        )
        static_key = derive_encryption_public_key(identity.transport_key.verify_key)
        return cls(
            root_fingerprint=identity.fingerprint,
            root_public_key=base64.b64encode(bytes(identity.root.verify_key)).decode("ascii"),
            transport_transitions=transitions,
            noise_static_key=base64.b64encode(bytes(static_key)).decode("ascii"),
        )

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "root_fingerprint": self.root_fingerprint,
            "root_public_key": self.root_public_key,
            "transport_transitions": [transition.to_dict() for transition in self.transport_transitions],
            "noise_static_key": self.noise_static_key,
            "realtime_protocol_version": self.realtime_protocol_version,
        }

    def to_json_bytes(self) -> bytes:
        encoded = json.dumps(
            self.to_dict(), ensure_ascii=True, separators=(",", ":"), sort_keys=True,
            allow_nan=False,
        ).encode("ascii")
        if len(encoded) > REALTIME_MAX_IDENTITY_PAYLOAD_BYTES:
            raise LinkProtocolError("real-time identity payload exceeds 48 KiB")
        return encoded

    @classmethod
    def from_dict(
        cls, value: dict, *, defer_version_check: bool = False
    ) -> "RealtimeIdentityPayload":
        if not isinstance(value, dict):
            raise LinkProtocolError("real-time identity payload must be an object")
        expected = {
            "version", "root_fingerprint", "root_public_key",
            "transport_transitions", "noise_static_key", "realtime_protocol_version",
        }
        legacy_expected = expected - {"realtime_protocol_version"}
        legacy_shape = set(value) == legacy_expected and value.get("version") == 1
        if set(value) != expected and not legacy_shape:
            raise LinkProtocolError("real-time identity payload has unexpected or missing fields")
        realtime_protocol_version = value.get("realtime_protocol_version", 1)
        if not isinstance(value["transport_transitions"], list):
            raise LinkProtocolError("transport_transitions must be a list")
        try:
            transitions = tuple(KeyTransition.from_dict(item) for item in value["transport_transitions"])
        except (KeyError, TypeError, ValueError) as exc:
            raise LinkProtocolError(f"malformed transport transition: {exc}") from exc
        result = cls(
            version=value["version"],
            root_fingerprint=value["root_fingerprint"],
            root_public_key=value["root_public_key"],
            transport_transitions=transitions,
            noise_static_key=value["noise_static_key"],
            realtime_protocol_version=realtime_protocol_version,
        )
        if not defer_version_check:
            result.require_supported_version()
        return result

    def require_supported_version(self) -> None:
        if type(self.version) is not int or self.version != _REALTIME_IDENTITY_PAYLOAD_VERSION:
            raise RealtimeProtocolVersionError("unsupported real-time identity payload version")
        if (
            type(self.realtime_protocol_version) is not int
            or self.realtime_protocol_version != REALTIME_PROTOCOL_VERSION
        ):
            raise RealtimeProtocolVersionError("unsupported real-time application protocol version")

    @classmethod
    def from_json_bytes(
        cls, data: bytes, *, defer_version_check: bool = False
    ) -> "RealtimeIdentityPayload":
        if not isinstance(data, bytes) or not 1 <= len(data) <= REALTIME_MAX_IDENTITY_PAYLOAD_BYTES:
            raise LinkProtocolError("real-time identity payload must be between 1 byte and 48 KiB")
        try:
            value = strict_json_loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise LinkProtocolError(f"malformed real-time identity JSON: {exc}") from exc
        return cls.from_dict(value, defer_version_check=defer_version_check)

    def verify_noise_static(self, presented_static_key: bytes) -> nacl.signing.VerifyKey:
        """Verify the full root -> transport transition -> X25519 binding."""
        if not isinstance(self.root_fingerprint, str):
            raise LinkProtocolError("root_fingerprint must be a string")
        try:
            root_bytes = base64.b64decode(self.root_public_key, validate=True)
            declared_static = base64.b64decode(self.noise_static_key, validate=True)
            root_key = nacl.signing.VerifyKey(root_bytes)
        except (TypeError, ValueError) as exc:
            raise LinkProtocolError(f"malformed real-time identity key: {exc}") from exc
        if fingerprint_from_verify_key(root_key) != self.root_fingerprint:
            raise LinkProtocolError("real-time identity root fingerprint does not match its public key")
        if not isinstance(presented_static_key, bytes) or len(presented_static_key) != 32:
            raise LinkProtocolError("presented Noise static key must be 32 bytes")
        if declared_static != presented_static_key:
            raise LinkProtocolError("identity payload does not name the presented Noise static key")
        for transition in self.transport_transitions:
            payload = transition.payload
            if payload.get("subject_fingerprint") != self.root_fingerprint or payload.get("purpose") != "transport":
                raise LinkProtocolError("identity payload contains a transition from another chain")
        try:
            current_transport = resolve_current_operational_key(
                self.transport_transitions,
                root_verify_key=root_key,
                subject_fingerprint=self.root_fingerprint,
                purpose="transport",
            )
            if current_transport is None:
                raise LinkProtocolError("real-time identity has no authorized transport key")
            transport_verify_key = nacl.signing.VerifyKey(base64.b64decode(current_transport, validate=True))
        except (NodeIdentityError, TypeError, ValueError) as exc:
            raise LinkProtocolError(f"invalid transport transition chain: {exc}") from exc
        expected_static = bytes(derive_encryption_public_key(transport_verify_key))
        if expected_static != presented_static_key:
            raise LinkProtocolError("Noise static key is not derived from the authorized transport key")
        return root_key


def _validate_bounded_id(value: object, *, path: str) -> None:
    if not isinstance(value, str) or not value:
        raise LinkProtocolError(f"{path} must be a non-empty string")
    if len(value.encode("utf-8")) > _REALTIME_MAX_ID_BYTES:
        raise LinkProtocolError(f"{path} exceeds {_REALTIME_MAX_ID_BYTES} bytes")


def _validate_bounded_text(value: object, *, path: str, max_bytes: int) -> None:
    if not isinstance(value, str):
        raise LinkProtocolError(f"{path} must be a string")
    if len(value.encode("utf-8")) > max_bytes:
        raise LinkProtocolError(f"{path} exceeds {max_bytes} bytes")


def _validate_channel_id_only_payload(payload: dict, *, path: str) -> None:
    if set(payload) != {"channel_id"}:
        raise LinkProtocolError(f"{path} must contain exactly channel_id")
    _validate_bounded_id(payload["channel_id"], path=f"{path}.channel_id")


def _validate_presence_entry(entry: object, *, path: str, node_optional: bool = False) -> None:
    keys = set(entry) if isinstance(entry, dict) else set()
    extra = keys - {"user_id", "display_label"}
    if not isinstance(entry, dict) or not {"user_id", "display_label"} <= keys or (
        extra and not (node_optional and extra == {"node_fingerprint"})
    ):
        raise LinkProtocolError(
            f"{path} must contain exactly user_id and display_label"
            + (", optionally with node_fingerprint" if node_optional else "")
        )
    _validate_bounded_id(entry["user_id"], path=f"{path}.user_id")
    _validate_bounded_text(
        entry["display_label"], path=f"{path}.display_label", max_bytes=_REALTIME_MAX_DISPLAY_LABEL_BYTES
    )
    if "node_fingerprint" in entry:
        _validate_bounded_id(entry["node_fingerprint"], path=f"{path}.node_fingerprint")


# Issue #1281: channel presence may name the caller's node, sent only to a peer
# advertising `PRESENCE_RELAY_CAPABILITY`. Absent, the caller is the sender's own.
def _validate_presence_snapshot_payload(payload: dict, *, path: str) -> None:
    if set(payload) != {"channel_id", "entries"}:
        raise LinkProtocolError(f"{path} must contain exactly channel_id and entries")
    _validate_bounded_id(payload["channel_id"], path=f"{path}.channel_id")
    entries = payload["entries"]
    if not isinstance(entries, list):
        raise LinkProtocolError(f"{path}.entries must be a list")
    if len(entries) > _REALTIME_MAX_PRESENCE_ENTRIES:
        raise LinkProtocolError(f"{path}.entries exceeds {_REALTIME_MAX_PRESENCE_ENTRIES} entries")
    for index, entry in enumerate(entries):
        _validate_presence_entry(entry, path=f"{path}.entries[{index}]", node_optional=True)


def _validate_presence_delta_payload(payload: dict, *, path: str) -> None:
    keys = set(payload)
    required = {"channel_id", "change", "user_id", "display_label"}
    if not required <= keys or keys - required - {"node_fingerprint"}:
        raise LinkProtocolError(
            f"{path} must contain exactly channel_id, change, user_id, and display_label, "
            "optionally with node_fingerprint"
        )
    if "node_fingerprint" in payload:
        _validate_bounded_id(payload["node_fingerprint"], path=f"{path}.node_fingerprint")
    _validate_bounded_id(payload["channel_id"], path=f"{path}.channel_id")
    if payload["change"] not in _REALTIME_PRESENCE_CHANGES:
        raise LinkProtocolError(f"{path}.change must be 'join' or 'leave'")
    _validate_bounded_id(payload["user_id"], path=f"{path}.user_id")
    _validate_bounded_text(
        payload["display_label"], path=f"{path}.display_label", max_bytes=_REALTIME_MAX_DISPLAY_LABEL_BYTES
    )


def _validate_node_presence_snapshot_payload(payload: dict, *, path: str) -> None:
    """Issue #164: node-wide presence, deliberately not channel-scoped
    -- unlike `presence_snapshot`, this payload has no `channel_id` at
    all, since it answers "who's online on this node, period," the same
    question the local Who's Online screen already answers, extended
    across every linked node a live session exists with."""
    if set(payload) != {"entries"}:
        raise LinkProtocolError(f"{path} must contain exactly entries")
    entries = payload["entries"]
    if not isinstance(entries, list):
        raise LinkProtocolError(f"{path}.entries must be a list")
    if len(entries) > _REALTIME_MAX_PRESENCE_ENTRIES:
        raise LinkProtocolError(f"{path}.entries exceeds {_REALTIME_MAX_PRESENCE_ENTRIES} entries")
    for index, entry in enumerate(entries):
        _validate_presence_entry(entry, path=f"{path}.entries[{index}]")


def _validate_node_presence_delta_payload(payload: dict, *, path: str) -> None:
    if set(payload) != {"change", "user_id", "display_label"}:
        raise LinkProtocolError(f"{path} must contain exactly change, user_id, and display_label")
    if payload["change"] not in _REALTIME_PRESENCE_CHANGES:
        raise LinkProtocolError(f"{path}.change must be 'join' or 'leave'")
    _validate_bounded_id(payload["user_id"], path=f"{path}.user_id")
    _validate_bounded_text(
        payload["display_label"], path=f"{path}.display_label", max_bytes=_REALTIME_MAX_DISPLAY_LABEL_BYTES
    )


#: Issue #1373: the most a bot's titled block may take, as compact UTF-8
#: JSON -- in the signed `channel_message` event and on the live frames that
#: carry it. Twelve rows of a 24-character label and a 200-character text,
#: four bytes a character, and a 40-character title fit; the block's shape
#: is judged where it is shown (`netbbs.chat.blocks`), and a malformed one
#: is shown as its fallback line.
BOT_BLOCK_MAX_BYTES = 12 * 1024


def bot_block_bytes(value: object) -> int:
    """The size `BOT_BLOCK_MAX_BYTES` bounds; an unencodable value is too big."""
    try:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except (TypeError, ValueError, RecursionError):
        return BOT_BLOCK_MAX_BYTES + 1


def _validate_bot_block_field(value: object, *, path: str) -> None:
    if not isinstance(value, dict):
        raise LinkProtocolError(f"{path} must be an object")
    if bot_block_bytes(value) > BOT_BLOCK_MAX_BYTES:
        raise LinkProtocolError(f"{path} exceeds {BOT_BLOCK_MAX_BYTES} bytes")


_CHANNEL_MESSAGE_FRAME_KEYS = frozenset({"channel_id", "user_id", "display_label", "body", "created_at"})
# Issue #860, sent only to a peer advertising `CHANNEL_RELAY_CAPABILITY`.
_CHANNEL_MESSAGE_FRAME_OPTIONAL_KEYS = frozenset({"author_node_fingerprint", "content_id"})
# Issue #1373, sent only to a peer advertising `CHAT_BOT_BLOCKS_CAPABILITY`.
_CHANNEL_MESSAGE_FRAME_BLOCK_KEY = "block"
# Issue #1380, sent only to a peer advertising `CHAT_ANNOUNCEMENTS_CAPABILITY`:
# the line is a SysOp's scheduled announcement. Always `true` when present.
_CHANNEL_MESSAGE_FRAME_FLAG_KEYS = frozenset({"announcement"})


def _validate_channel_message_payload(payload: dict, *, path: str) -> None:
    keys = set(payload)
    optional = (_CHANNEL_MESSAGE_FRAME_OPTIONAL_KEYS | _CHANNEL_MESSAGE_FRAME_FLAG_KEYS
                | {_CHANNEL_MESSAGE_FRAME_BLOCK_KEY})
    if not _CHANNEL_MESSAGE_FRAME_KEYS <= keys or keys - _CHANNEL_MESSAGE_FRAME_KEYS - optional:
        raise LinkProtocolError(
            f"{path} must contain exactly channel_id, user_id, display_label, body, and created_at, "
            "optionally with author_node_fingerprint, content_id, announcement and block"
        )
    for key in _CHANNEL_MESSAGE_FRAME_FLAG_KEYS & keys:
        if payload[key] is not True:
            raise LinkProtocolError(f"{path}.{key} must be true when present")
    _validate_bounded_id(payload["channel_id"], path=f"{path}.channel_id")
    for key in _CHANNEL_MESSAGE_FRAME_OPTIONAL_KEYS & keys:
        _validate_bounded_id(payload[key], path=f"{path}.{key}")
    if _CHANNEL_MESSAGE_FRAME_BLOCK_KEY in keys:
        # A bot's block (issue #1373) and a SysOp's announcement marker
        # (issue #1380) are never one line.
        if "announcement" in keys:
            raise LinkProtocolError(f"{path} carries an announcement or a block, not both")
        _validate_bot_block_field(payload["block"], path=f"{path}.block")
    _validate_bounded_id(payload["user_id"], path=f"{path}.user_id")
    _validate_bounded_text(
        payload["display_label"], path=f"{path}.display_label", max_bytes=_REALTIME_MAX_DISPLAY_LABEL_BYTES
    )
    if not isinstance(payload["body"], str) or not payload["body"]:
        raise LinkProtocolError(f"{path}.body must be a non-empty string")
    _validate_bounded_text(payload["body"], path=f"{path}.body", max_bytes=_REALTIME_MAX_CHANNEL_MESSAGE_BODY_BYTES)
    if not isinstance(payload["created_at"], str):
        raise LinkProtocolError(f"{path}.created_at must be a string")
    _parse_aware_timestamp(payload["created_at"], field_name=f"{path}.created_at")


def _validate_scrollback_entry(entry: object, *, path: str) -> None:
    expected = {
        "kind", "author_label", "author_node_fingerprint", "author_user_id",
        "content_id", "body", "body_truncated", "created_at",
    }
    # Issue #1380: `announcement`, only to a peer advertising
    # `CHAT_ANNOUNCEMENTS_CAPABILITY`, on an authored message entry. Issue
    # #1373: a bot's `block`, only to a peer advertising
    # `CHAT_BOT_BLOCKS_CAPABILITY`. Never both: one is a SysOp's line, the
    # other a bot's.
    if (not isinstance(entry, dict) or not expected <= set(entry)
            or set(entry) - expected - {"announcement", "block"}):
        raise LinkProtocolError(f"{path} has unexpected or missing fields")
    if "announcement" in entry and (entry["announcement"] is not True or entry["kind"] != "message"):
        raise LinkProtocolError(f"{path}.announcement must be true, on a message entry")
    if "block" in entry:
        if entry["kind"] != "message":
            raise LinkProtocolError(f"{path}.block belongs on a message")
        if "announcement" in entry:
            raise LinkProtocolError(f"{path} carries an announcement or a block, not both")
        _validate_bot_block_field(entry["block"], path=f"{path}.block")
    if not isinstance(entry["kind"], str) or entry["kind"] not in _REALTIME_SCROLLBACK_ENTRY_KINDS:
        raise LinkProtocolError(f"{path}.kind is not a recognized scrollback event kind")
    # author_label is display-only. The separate node/user identity fields
    # are what the subscriber uses for trust enforcement. Moderation entries
    # name their target in author_label, not their actor, so they are system
    # events for attribution purposes alongside daybreak.
    _validate_bounded_text(
        entry["author_label"], path=f"{path}.author_label", max_bytes=_REALTIME_MAX_DISPLAY_LABEL_BYTES
    )
    if entry["kind"] in _REALTIME_AUTHORLESS_SCROLLBACK_ENTRY_KINDS:
        if entry["author_node_fingerprint"] is not None or entry["author_user_id"] is not None:
            raise LinkProtocolError(f"{path} authorless entries must not name an author")
    else:
        _validate_bounded_id(entry["author_node_fingerprint"], path=f"{path}.author_node_fingerprint")
        _validate_bounded_id(entry["author_user_id"], path=f"{path}.author_user_id")
    if entry["content_id"] is not None:
        _validate_bounded_id(entry["content_id"], path=f"{path}.content_id")
    body_required = entry["kind"] in {"message", "action", "nick", "daybreak"}
    if body_required and entry["body"] is None:
        raise LinkProtocolError(f"{path}.body is required for kind {entry['kind']!r}")
    if entry["body"] is not None:
        _validate_bounded_text(
            entry["body"], path=f"{path}.body", max_bytes=_REALTIME_MAX_SCROLLBACK_ENTRY_BODY_BYTES
        )
    if not isinstance(entry["body_truncated"], bool):
        raise LinkProtocolError(f"{path}.body_truncated must be a boolean")
    if entry["body_truncated"] and entry["body"] is None:
        raise LinkProtocolError(f"{path}.body_truncated requires a body")
    if not isinstance(entry["created_at"], str):
        raise LinkProtocolError(f"{path}.created_at must be a string")
    _parse_aware_timestamp(entry["created_at"], field_name=f"{path}.created_at")


def _validate_scrollback_snapshot_payload(payload: dict, *, path: str) -> None:
    if set(payload) != {"channel_id", "request_id", "entries"}:
        raise LinkProtocolError(f"{path} must contain exactly channel_id, request_id, and entries")
    _validate_bounded_id(payload["channel_id"], path=f"{path}.channel_id")
    _validate_bounded_id(payload["request_id"], path=f"{path}.request_id")
    entries = payload["entries"]
    if not isinstance(entries, list):
        raise LinkProtocolError(f"{path}.entries must be a list")
    if len(entries) > _REALTIME_MAX_SCROLLBACK_SNAPSHOT_ENTRIES:
        raise LinkProtocolError(f"{path}.entries exceeds {_REALTIME_MAX_SCROLLBACK_SNAPSHOT_ENTRIES} entries")
    for index, entry in enumerate(entries):
        _validate_scrollback_entry(entry, path=f"{path}.entries[{index}]")


def _validate_empty_payload(payload: dict, *, path: str) -> None:
    if payload != {}:
        raise LinkProtocolError(f"{path} must be an empty object")


def _validate_error_payload(payload: dict, *, path: str) -> None:
    if set(payload) != {"code", "detail"}:
        raise LinkProtocolError(f"{path} must contain exactly code and detail")
    _validate_bounded_id(payload["code"], path=f"{path}.code")
    _validate_bounded_text(payload["detail"], path=f"{path}.detail", max_bytes=_REALTIME_MAX_ERROR_DETAIL_BYTES)


def _validate_close_payload(payload: dict, *, path: str) -> None:
    if set(payload) != {"reason"}:
        raise LinkProtocolError(f"{path} must contain exactly reason")
    _validate_bounded_text(payload["reason"], path=f"{path}.reason", max_bytes=_REALTIME_MAX_CLOSE_REASON_BYTES)


# Issue #270: a chained bridge is at most two relays deep. `hops` counts
# how many relays have already forwarded a request; a relay forwards only
# a request with hops == 0 and never forwards one with hops == 1.
REALTIME_RELAY_MAX_HOPS = 1


def _validate_relay_request_payload(payload: dict, *, path: str) -> None:
    required = {"target_fingerprint", "requester_fingerprint"}
    optional = {"via_relay", "hops", "request_id"}
    keys = set(payload)
    if not required <= keys or not keys <= required | optional:
        raise LinkProtocolError(
            f"{path} must contain target_fingerprint and requester_fingerprint (optionally via_relay, hops, request_id)"
        )
    # `request_id` on a relay_request is the invited party's *agreement*
    # echoing the invitation's message id, so a stale agreement can never
    # complete a fresh attempt for the same pair.
    _validate_optional_request_id(payload, path=path)
    _validate_bounded_id(payload["target_fingerprint"], path=f"{path}.target_fingerprint")
    _validate_bounded_id(payload["requester_fingerprint"], path=f"{path}.requester_fingerprint")
    if payload["target_fingerprint"] == payload["requester_fingerprint"]:
        raise LinkProtocolError(f"{path} target and requester must differ")
    if "via_relay" in payload:
        _validate_bounded_id(payload["via_relay"], path=f"{path}.via_relay")
    if "hops" in payload:
        hops = payload["hops"]
        if type(hops) is not int or not 0 <= hops <= REALTIME_RELAY_MAX_HOPS:
            raise LinkProtocolError(f"{path}.hops must be an integer between 0 and {REALTIME_RELAY_MAX_HOPS}")


def _validate_optional_request_id(payload: dict, *, path: str) -> None:
    # A relay echoes the requester's own relay_request message_id back on
    # every answer, so a late answer to an earlier, already timed-out
    # attempt can never be mistaken for the answer to a fresh one.
    if "request_id" in payload:
        _validate_bounded_id(payload["request_id"], path=f"{path}.request_id")


def _validate_relay_waiting_payload(payload: dict, *, path: str) -> None:
    keys = set(payload)
    if "target_fingerprint" not in keys or not keys <= {"target_fingerprint", "request_id"}:
        raise LinkProtocolError(f"{path} must contain exactly target_fingerprint (optionally request_id)")
    _validate_bounded_id(payload["target_fingerprint"], path=f"{path}.target_fingerprint")
    _validate_optional_request_id(payload, path=path)


def _validate_relay_ready_payload(payload: dict, *, path: str) -> None:
    expected = {"bridge_id", "peer_fingerprint", "role", "attach_token", "attach_address", "attach_port"}
    keys = set(payload)
    if not expected <= keys or not keys <= expected | {"request_id", "for_fingerprint"}:
        raise LinkProtocolError(
            f"{path} must contain exactly {', '.join(sorted(expected))} (optionally request_id, for_fingerprint)"
        )
    _validate_optional_request_id(payload, path=path)
    if "for_fingerprint" in payload:
        # Issue #270: a ready handed to a *forwarding relay* names whom
        # the leg is on behalf of, so that relay can correlate it.
        _validate_bounded_id(payload["for_fingerprint"], path=f"{path}.for_fingerprint")
    _validate_bounded_id(payload["bridge_id"], path=f"{path}.bridge_id")
    _validate_bounded_id(payload["peer_fingerprint"], path=f"{path}.peer_fingerprint")
    _validate_bounded_id(payload["attach_token"], path=f"{path}.attach_token")
    _validate_bounded_id(payload["attach_address"], path=f"{path}.attach_address")
    if payload["role"] not in _REALTIME_RELAY_ROLES:
        raise LinkProtocolError(f"{path}.role must be initiator or responder")
    port = payload["attach_port"]
    if type(port) is not int or not 1 <= port <= 65535:
        raise LinkProtocolError(f"{path}.attach_port must be a TCP port")


def _validate_relay_reject_payload(payload: dict, *, path: str) -> None:
    required = {"target_fingerprint", "reason", "origin"}
    keys = set(payload)
    if not required <= keys or not keys <= required | {"requester_fingerprint", "request_id"}:
        raise LinkProtocolError(
            f"{path} must contain exactly target_fingerprint, reason, and origin "
            "(optionally requester_fingerprint, request_id)"
        )
    _validate_optional_request_id(payload, path=path)
    if "requester_fingerprint" in payload:
        # Issue #270: a reject sent to a *forwarding relay* names whose
        # request it answers, so two requests through the same upstream
        # toward the same target are never confused.
        _validate_bounded_id(payload["requester_fingerprint"], path=f"{path}.requester_fingerprint")
    _validate_bounded_id(payload["target_fingerprint"], path=f"{path}.target_fingerprint")
    if payload["reason"] not in _REALTIME_RELAY_REJECT_REASONS:
        raise LinkProtocolError(f"{path}.reason is not a known relay rejection reason")
    if payload["origin"] not in _REALTIME_RELAY_REJECT_ORIGINS:
        raise LinkProtocolError(f"{path}.origin must be relay or party")


def _validate_direct_message_payload(payload: dict, *, path: str) -> None:
    expected = {"to_user_id", "from_user_id", "from_display_label", "body", "created_at"}
    if set(payload) != expected:
        raise LinkProtocolError(f"{path} must contain exactly {', '.join(sorted(expected))}")
    _validate_bounded_id(payload["to_user_id"], path=f"{path}.to_user_id")
    _validate_bounded_id(payload["from_user_id"], path=f"{path}.from_user_id")
    _validate_bounded_text(
        payload["from_display_label"], path=f"{path}.from_display_label",
        max_bytes=_REALTIME_MAX_DISPLAY_LABEL_BYTES,
    )
    _validate_bounded_text(payload["body"], path=f"{path}.body", max_bytes=_REALTIME_MAX_DIRECT_MESSAGE_BODY_BYTES)
    if not payload["body"].strip():
        raise LinkProtocolError(f"{path}.body must not be blank")
    if not isinstance(payload["created_at"], str):
        raise LinkProtocolError(f"{path}.created_at must be a string")
    _parse_aware_timestamp(payload["created_at"], field_name=f"{path}.created_at")


DIRECT_CHAT_ANSWERS = ("accepted", "declined", "busy", "unavailable")
DIRECT_CHAT_END_REASONS = ("left", "cancelled", "timed_out")


def _validate_direct_chat_invite_payload(payload: dict, *, path: str) -> None:
    expected = {"chat_id", "to_user_id", "from_user_id", "from_display_label", "created_at"}
    if set(payload) != expected:
        raise LinkProtocolError(f"{path} must contain exactly {', '.join(sorted(expected))}")
    for name in ("chat_id", "to_user_id", "from_user_id"):
        _validate_bounded_id(payload[name], path=f"{path}.{name}")
    _validate_bounded_text(
        payload["from_display_label"], path=f"{path}.from_display_label",
        max_bytes=_REALTIME_MAX_DISPLAY_LABEL_BYTES,
    )
    if not isinstance(payload["created_at"], str):
        raise LinkProtocolError(f"{path}.created_at must be a string")
    _parse_aware_timestamp(payload["created_at"], field_name=f"{path}.created_at")


def _validate_direct_chat_answer_payload(payload: dict, *, path: str) -> None:
    if set(payload) != {"chat_id", "outcome"}:
        raise LinkProtocolError(f"{path} must contain exactly chat_id and outcome")
    _validate_bounded_id(payload["chat_id"], path=f"{path}.chat_id")
    if payload["outcome"] not in DIRECT_CHAT_ANSWERS:
        raise LinkProtocolError(f"{path}.outcome is not a known answer")


def _validate_direct_chat_line_payload(payload: dict, *, path: str) -> None:
    if set(payload) != {"chat_id", "body", "created_at"}:
        raise LinkProtocolError(f"{path} must contain exactly chat_id, body and created_at")
    _validate_bounded_id(payload["chat_id"], path=f"{path}.chat_id")
    _validate_bounded_text(payload["body"], path=f"{path}.body", max_bytes=_REALTIME_MAX_DIRECT_MESSAGE_BODY_BYTES)
    if not payload["body"].strip():
        raise LinkProtocolError(f"{path}.body must not be blank")
    if not isinstance(payload["created_at"], str):
        raise LinkProtocolError(f"{path}.created_at must be a string")
    _parse_aware_timestamp(payload["created_at"], field_name=f"{path}.created_at")


def _validate_direct_chat_end_payload(payload: dict, *, path: str) -> None:
    if set(payload) != {"chat_id", "reason"}:
        raise LinkProtocolError(f"{path} must contain exactly chat_id and reason")
    _validate_bounded_id(payload["chat_id"], path=f"{path}.chat_id")
    if payload["reason"] not in DIRECT_CHAT_END_REASONS:
        raise LinkProtocolError(f"{path}.reason is not a known reason")


def _validate_bot_request_payload(payload: dict, *, path: str) -> None:
    required = {"channel_id", "bot", "caller", "text"}
    # Optional: `access` (chat_bot_callers_v1), `private` (chat_bot_private_v1).
    if not required <= set(payload) or not set(payload) - required <= {"access", "private"}:
        raise LinkProtocolError(f"{path} needs channel_id, bot, caller and text")
    if "private" in payload and payload["private"] is not True:
        raise LinkProtocolError(f"{path}.private must be true when present")
    if "access" in payload:
        access = payload["access"]
        if (not isinstance(access, dict) or set(access) != {"level", "authenticated"} or
                type(access["level"]) is not int or not 0 <= access["level"] <= 255 or
                type(access["authenticated"]) is not bool):
            raise LinkProtocolError(f"{path}.access needs level 0-255 and authenticated boolean")
    for field in ("channel_id", "bot", "caller"):
        _validate_bounded_id(payload[field], path=f"{path}.{field}")
    _validate_bounded_text(payload["text"], path=f"{path}.text", max_bytes=4000)
    _validate_bot_label(payload["bot"], path=path)


def _validate_bot_label(value: object, *, path: str) -> None:
    import re
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,23}\.bot", value, re.IGNORECASE):
        raise LinkProtocolError(f"{path} needs a canonical bot label")


#: A private answer is bounded like a reply (issue #1372): 500 characters.
BOT_PRIVATE_ANSWER_MAX_CHARS = 500


def _validate_bot_result_payload(payload: dict, *, path: str) -> None:
    if set(payload) not in ({"request_id", "error"}, {"request_id", "error", "private"}):
        raise LinkProtocolError(f"{path} needs request_id and error")
    _validate_bounded_id(payload["request_id"], path=f"{path}.request_id")
    _validate_bounded_text(payload["error"], path=f"{path}.error", max_bytes=500)
    if "private" in payload:
        answer = payload["private"]
        # Issue #1373: `block`, a private titled block beside its fallback
        # text, only to a peer advertising `CHAT_BOT_BLOCKS_CAPABILITY`.
        if not isinstance(answer, dict) or set(answer) not in ({"text"}, {"text", "block"}):
            raise LinkProtocolError(f"{path}.private must contain exactly text, optionally with block")
        if "block" in answer:
            _validate_bot_block_field(answer["block"], path=f"{path}.private.block")
        _validate_bounded_text(answer["text"], path=f"{path}.private.text", max_bytes=4 * BOT_PRIVATE_ANSWER_MAX_CHARS)
        if not answer["text"].strip() or len(answer["text"]) > BOT_PRIVATE_ANSWER_MAX_CHARS:
            raise LinkProtocolError(f"{path}.private.text must contain 1-{BOT_PRIVATE_ANSWER_MAX_CHARS} characters")
        if payload["error"]:
            raise LinkProtocolError(f"{path} carries a private answer or an error, not both")


def _validate_bot_presence_payload(payload: dict, *, path: str) -> None:
    if set(payload) != {"channel_id", "author_node_fingerprint", "labels"}:
        raise LinkProtocolError(f"{path} needs channel_id, author_node_fingerprint and labels")
    _validate_bounded_id(payload["channel_id"], path=f"{path}.channel_id")
    _validate_bounded_id(payload["author_node_fingerprint"], path=f"{path}.author_node_fingerprint")
    if not isinstance(payload["labels"], list) or len(payload["labels"]) > 16:
        raise LinkProtocolError(f"{path}.labels must be a list of at most 16 bot labels")
    for label in payload["labels"]:
        _validate_bot_label(label, path=path)


_REALTIME_PAYLOAD_VALIDATORS = {
    "bot_request": _validate_bot_request_payload,
    "bot_result": _validate_bot_result_payload,
    "bot_presence": _validate_bot_presence_payload,
    "bot_readers": _validate_bot_presence_payload,
    "relay_request": _validate_relay_request_payload,
    "relay_waiting": _validate_relay_waiting_payload,
    "relay_ready": _validate_relay_ready_payload,
    "relay_reject": _validate_relay_reject_payload,
    "direct_message": _validate_direct_message_payload,
    "direct_chat_invite": _validate_direct_chat_invite_payload,
    "direct_chat_answer": _validate_direct_chat_answer_payload,
    "direct_chat_line": _validate_direct_chat_line_payload,
    "direct_chat_end": _validate_direct_chat_end_payload,
    "subscribe": _validate_channel_id_only_payload,
    "unsubscribe": _validate_channel_id_only_payload,
    "presence_snapshot": _validate_presence_snapshot_payload,
    "presence_delta": _validate_presence_delta_payload,
    "node_presence_snapshot": _validate_node_presence_snapshot_payload,
    "node_presence_delta": _validate_node_presence_delta_payload,
    "channel_message": _validate_channel_message_payload,
    "scrollback_snapshot": _validate_scrollback_snapshot_payload,
    "ping": _validate_empty_payload,
    "pong": _validate_empty_payload,
    "error": _validate_error_payload,
    "close": _validate_close_payload,
}
assert set(_REALTIME_PAYLOAD_VALIDATORS) == REALTIME_FRAME_TYPES


def validate_realtime_frame_payload(frame: RealtimeFrame) -> None:
    """Enforce the per-type required-field payload schema (design doc
    §8.10.1) beyond what `RealtimeFrame.__post_init__` already checks
    generically (type membership, JSON-portability, size). `frame.type`
    is already guaranteed to be a key of `_REALTIME_PAYLOAD_VALIDATORS`
    by that same generic check."""
    _REALTIME_PAYLOAD_VALIDATORS[frame.type](frame.payload, path=f"{frame.type} payload")


def new_realtime_message_id() -> str:
    return secrets.token_hex(16)


def build_bot_frame(kind: str, payload: dict, *, message_id: str | None = None) -> RealtimeFrame:
    """Optional bot frames; bot_readers additionally needs chat_bot_readers_v1."""
    if kind not in {"bot_request", "bot_result", "bot_presence", "bot_readers"}:
        raise LinkProtocolError("Unknown bot frame")
    frame = RealtimeFrame(type=kind, message_id=message_id or new_realtime_message_id(), payload=payload)
    validate_realtime_frame_payload(frame)
    frame.to_json_bytes()
    return frame


def build_subscribe_frame(channel_id: str, *, message_id: str | None = None) -> RealtimeFrame:
    frame = RealtimeFrame(
        type="subscribe", message_id=message_id or new_realtime_message_id(), payload={"channel_id": channel_id}
    )
    validate_realtime_frame_payload(frame)
    return frame


def build_unsubscribe_frame(channel_id: str, *, message_id: str | None = None) -> RealtimeFrame:
    frame = RealtimeFrame(
        type="unsubscribe", message_id=message_id or new_realtime_message_id(), payload={"channel_id": channel_id}
    )
    validate_realtime_frame_payload(frame)
    return frame


def build_presence_snapshot_frame(
    channel_id: str, entries: list[dict], *, message_id: str | None = None
) -> RealtimeFrame:
    frame = RealtimeFrame(
        type="presence_snapshot",
        message_id=message_id or new_realtime_message_id(),
        payload={"channel_id": channel_id, "entries": list(entries)},
    )
    validate_realtime_frame_payload(frame)
    return frame


def build_presence_delta_frame(
    channel_id: str, change: str, user_id: str, display_label: str, *, message_id: str | None = None,
    node_fingerprint: str | None = None,
) -> RealtimeFrame:
    """`node_fingerprint` (issue #1281) only for a peer advertising
    `PRESENCE_RELAY_CAPABILITY`: an origin relaying another node's caller."""
    payload = {"channel_id": channel_id, "change": change, "user_id": user_id, "display_label": display_label}
    if node_fingerprint is not None:
        payload["node_fingerprint"] = node_fingerprint
    frame = RealtimeFrame(
        type="presence_delta",
        message_id=message_id or new_realtime_message_id(),
        payload=payload,
    )
    validate_realtime_frame_payload(frame)
    return frame


def build_node_presence_snapshot_frame(
    entries: list[dict], *, message_id: str | None = None
) -> RealtimeFrame:
    frame = RealtimeFrame(
        type="node_presence_snapshot",
        message_id=message_id or new_realtime_message_id(),
        payload={"entries": list(entries)},
    )
    validate_realtime_frame_payload(frame)
    return frame


def build_node_presence_delta_frame(
    change: str, user_id: str, display_label: str, *, message_id: str | None = None
) -> RealtimeFrame:
    frame = RealtimeFrame(
        type="node_presence_delta",
        message_id=message_id or new_realtime_message_id(),
        payload={"change": change, "user_id": user_id, "display_label": display_label},
    )
    validate_realtime_frame_payload(frame)
    return frame


def build_channel_message_frame(
    channel_id: str, user_id: str, display_label: str, body: str, created_at: str,
    *, message_id: str | None = None, content_id: str | None = None,
    author_node_fingerprint: str | None = None, announcement: bool = False, block: dict | None = None,
) -> RealtimeFrame:
    """`content_id` and `author_node_fingerprint` (issue #860) only for a
    peer advertising `CHANNEL_RELAY_CAPABILITY`, `announcement` (issue
    #1380) only for one advertising `CHAT_ANNOUNCEMENTS_CAPABILITY`, and
    `block` (issue #1373) only for one advertising
    `CHAT_BOT_BLOCKS_CAPABILITY`; see their docstrings."""
    payload = {
        "channel_id": channel_id, "user_id": user_id, "display_label": display_label,
        "body": body, "created_at": created_at,
    }
    if content_id is not None:
        payload["content_id"] = content_id
    if author_node_fingerprint is not None:
        payload["author_node_fingerprint"] = author_node_fingerprint
    if announcement:
        payload["announcement"] = True
    if block is not None:
        payload["block"] = block
    frame = RealtimeFrame(
        type="channel_message",
        message_id=message_id or new_realtime_message_id(),
        payload=payload,
    )
    validate_realtime_frame_payload(frame)
    if block is not None or announcement:
        # An optional key beside a body's JSON escaping can outgrow the
        # frame ceiling, which the per-field bounds do not see; refused
        # here, before the transport's writer would close the session on it.
        frame.to_json_bytes()
    return frame


def build_scrollback_snapshot_frame(
    channel_id: str, request_id: str, entries: list[dict], *, message_id: str | None = None
) -> RealtimeFrame:
    """Build one request-correlated, identity-bearing catch-up snapshot.

    The sender shapes entries because it owns the accepted signed-event
    metadata needed to distinguish carried authors from origin-local ones.
    Validation here keeps display labels separate from identity authority
    and verifies the complete encoded size before transport enqueueing."""
    frame = RealtimeFrame(
        type="scrollback_snapshot",
        message_id=message_id or new_realtime_message_id(),
        payload={"channel_id": channel_id, "request_id": request_id, "entries": list(entries)},
    )
    validate_realtime_frame_payload(frame)
    # Validate the complete encoded frame here, before the transport
    # accepts it into its writer queue. Per-field UTF-8 bounds alone do
    # not account for JSON escaping overhead (notably quotes/backslashes).
    frame.to_json_bytes()
    return frame


def build_relay_request_frame(
    *, target_fingerprint: str, requester_fingerprint: str, via_relay: str | None = None,
    hops: int | None = None, request_id: str | None = None, message_id: str | None = None,
) -> RealtimeFrame:
    payload: dict = {"target_fingerprint": target_fingerprint, "requester_fingerprint": requester_fingerprint}
    if via_relay is not None:
        payload["via_relay"] = via_relay
    if hops:
        payload["hops"] = hops
    if request_id is not None:
        payload["request_id"] = request_id
    frame = RealtimeFrame(
        type="relay_request", message_id=message_id or new_realtime_message_id(), payload=payload,
    )
    validate_realtime_frame_payload(frame)
    return frame


def build_relay_waiting_frame(
    *, target_fingerprint: str, request_id: str | None = None, message_id: str | None = None,
) -> RealtimeFrame:
    payload: dict = {"target_fingerprint": target_fingerprint}
    if request_id is not None:
        payload["request_id"] = request_id
    frame = RealtimeFrame(
        type="relay_waiting", message_id=message_id or new_realtime_message_id(), payload=payload,
    )
    validate_realtime_frame_payload(frame)
    return frame


def build_relay_ready_frame(
    *, bridge_id: str, peer_fingerprint: str, role: str, attach_token: str,
    attach_address: str, attach_port: int, request_id: str | None = None,
    for_fingerprint: str | None = None, message_id: str | None = None,
) -> RealtimeFrame:
    payload: dict = {
        "bridge_id": bridge_id, "peer_fingerprint": peer_fingerprint, "role": role,
        "attach_token": attach_token, "attach_address": attach_address, "attach_port": attach_port,
    }
    if request_id is not None:
        payload["request_id"] = request_id
    if for_fingerprint is not None:
        payload["for_fingerprint"] = for_fingerprint
    frame = RealtimeFrame(
        type="relay_ready", message_id=message_id or new_realtime_message_id(), payload=payload,
    )
    validate_realtime_frame_payload(frame)
    return frame


def build_relay_reject_frame(
    *, target_fingerprint: str, reason: str, origin: str, requester_fingerprint: str | None = None,
    request_id: str | None = None, message_id: str | None = None,
) -> RealtimeFrame:
    payload: dict = {"target_fingerprint": target_fingerprint, "reason": reason, "origin": origin}
    if requester_fingerprint is not None:
        payload["requester_fingerprint"] = requester_fingerprint
    if request_id is not None:
        payload["request_id"] = request_id
    frame = RealtimeFrame(
        type="relay_reject", message_id=message_id or new_realtime_message_id(), payload=payload,
    )
    validate_realtime_frame_payload(frame)
    return frame


def build_direct_chat_frame(type_: str, payload: dict, *, message_id: str | None = None) -> RealtimeFrame:
    """One of issue #1368's four direct-chat frames, validated."""
    if not type_.startswith("direct_chat_"):
        raise LinkProtocolError(f"{type_!r} is not a direct-chat frame")
    frame = RealtimeFrame(type=type_, message_id=message_id or new_realtime_message_id(), payload=payload)
    validate_realtime_frame_payload(frame)
    return frame


def build_direct_message_frame(
    *, to_user_id: str, from_user_id: str, from_display_label: str, body: str, created_at: str,
    message_id: str | None = None,
) -> RealtimeFrame:
    frame = RealtimeFrame(
        type="direct_message", message_id=message_id or new_realtime_message_id(),
        payload={
            "to_user_id": to_user_id, "from_user_id": from_user_id, "from_display_label": from_display_label,
            "body": body, "created_at": created_at,
        },
    )
    validate_realtime_frame_payload(frame)
    return frame


def build_ping_frame(*, message_id: str | None = None) -> RealtimeFrame:
    frame = RealtimeFrame(type="ping", message_id=message_id or new_realtime_message_id(), payload={})
    validate_realtime_frame_payload(frame)
    return frame


def build_pong_frame(*, message_id: str | None = None) -> RealtimeFrame:
    frame = RealtimeFrame(type="pong", message_id=message_id or new_realtime_message_id(), payload={})
    validate_realtime_frame_payload(frame)
    return frame


def build_error_frame(code: str, detail: str, *, message_id: str | None = None) -> RealtimeFrame:
    frame = RealtimeFrame(
        type="error", message_id=message_id or new_realtime_message_id(), payload={"code": code, "detail": detail}
    )
    validate_realtime_frame_payload(frame)
    return frame


def build_close_frame(reason: str, *, message_id: str | None = None) -> RealtimeFrame:
    frame = RealtimeFrame(
        type="close", message_id=message_id or new_realtime_message_id(), payload={"reason": reason}
    )
    validate_realtime_frame_payload(frame)
    return frame


class RealtimeReplayWindow:
    """Bounded per-session `message_id` de-dup window (design doc
    §8.10.1). FIFO eviction keeps memory bounded regardless of how many
    frames the peer sends -- a duplicate outside the window is simply
    treated as new again, which only matters for a peer that is already
    far outside sane heartbeat/traffic bounds elsewhere."""

    def __init__(self, *, max_entries: int = _REALTIME_REPLAY_WINDOW_SIZE) -> None:
        self._max_entries = max_entries
        self._seen: set[str] = set()
        self._order: deque[str] = deque()

    def seen_before(self, message_id: str) -> bool:
        """Record `message_id` as seen; return whether it was already present."""
        if message_id in self._seen:
            return True
        self._seen.add(message_id)
        self._order.append(message_id)
        if len(self._order) > self._max_entries:
            oldest = self._order.popleft()
            self._seen.discard(oldest)
        return False


def _signing_transitions(transitions: tuple[KeyTransition, ...], fingerprint: str) -> tuple[KeyTransition, ...]:
    """This node's own `"signing"`-purpose transition history — what a
    hello bundle includes (the `"transport"`-purpose chain is Noise's
    own concern, §11, not this handshake's)."""
    return tuple(
        t
        for t in transitions
        if t.payload.get("subject_fingerprint") == fingerprint and t.payload.get("purpose") == "signing"
    )


def merge_key_chain(
    existing: "PeerRecord", transitions: tuple[KeyTransition, ...]
) -> tuple[KeyTransition, ...] | None:
    """`existing`'s transitions with whichever of `transitions` it lacks
    appended, or `None` if the result does not verify against its root key
    (issue #914). Transitions are append-only history: what is on file stays,
    which is why an older chain can never make a compromised key current
    again. Only the identity's own signing transitions are taken."""
    known = {t.content_id for t in existing.transitions}
    new = tuple(
        t for t in transitions
        if t.content_id not in known
        and t.payload.get("subject_fingerprint") == existing.fingerprint
        and t.payload.get("purpose") == "signing"
    )
    if not new:
        return existing.transitions
    merged = existing.transitions + new
    try:
        current = resolve_current_operational_key(
            merged, root_verify_key=existing.root_verify_key,
            subject_fingerprint=existing.fingerprint, purpose="signing",
        )
    except NodeIdentityError:
        return None
    return merged if current is not None else None


def descriptor_verifies_under_chain(
    descriptor: EndpointDescriptor, existing: "PeerRecord", transitions: tuple[KeyTransition, ...]
) -> bool:
    """Whether `descriptor` is signed by the current signing key of `transitions`."""
    try:
        current = resolve_current_operational_key(
            transitions, root_verify_key=existing.root_verify_key,
            subject_fingerprint=existing.fingerprint, purpose="signing",
        )
    except NodeIdentityError:
        return False
    return current is not None and verify_endpoint_descriptor(
        descriptor, nacl.signing.VerifyKey(base64.b64decode(current))
    )


#: Issue #1039: the longest key-transition chain a hello or introduction
#: bundle may carry. Walking a chain costs one signature check per transition
#: and happens on every hello, introduction and compromise sweep, so a peer must
#: not choose its length. Each rotation adds two transitions; 256 is over a
#: hundred rotations, far past any real history.
MAX_HELLO_CHAIN_TRANSITIONS = 256


@dataclass(frozen=True)
class HelloMessage:
    """
    First-contact bundle (design doc §12): everything a receiver
    needs to independently verify who's saying hello, with zero prior
    state required — the sender's root public key, its complete
    `"signing"`-purpose transition history (enough to resolve which
    operational key is currently authorized), and a descriptor signed
    by that current key.

    Self-authenticating by construction, the same property §12 already
    claims for endpoint advertisement generally: a peer that didn't
    actually hold the claimed root's private key could not have
    produced a transitions chain that both verifies against that root
    *and* whose resolved current signing key's signature matches the
    descriptor — there is nothing else in this bundle to forge.
    """

    root_public_key: bytes
    transitions: tuple[KeyTransition, ...]
    descriptor: EndpointDescriptor

    def to_dict(self) -> dict:
        return {
            "root_public_key": base64.b64encode(self.root_public_key).decode("ascii"),
            "transitions": [t.to_dict() for t in self.transitions],
            "descriptor": self.descriptor.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "HelloMessage":
        transitions = data["transitions"]
        if not isinstance(transitions, list):
            raise ValueError("hello transitions must be a list")
        if len(transitions) > MAX_HELLO_CHAIN_TRANSITIONS:
            raise ValueError(
                f"hello carries {len(transitions)} key transitions, more than the "
                f"{MAX_HELLO_CHAIN_TRANSITIONS} accepted"
            )
        return cls(
            root_public_key=base64.b64decode(data["root_public_key"]),
            transitions=tuple(KeyTransition.from_dict(t) for t in transitions),
            descriptor=EndpointDescriptor.from_dict(data["descriptor"]),
        )


@dataclass
class PeerListMessage:
    """
    A bundle of `EndpointDescriptor`s shared between two already-
    completed peers (design doc §12's "signed peer-list exchange") —
    deliberately not a canonical `netbbs.link.events` envelope of its
    own: this is ephemeral discovery data ("addresses worth trying"),
    not durable state that needs content-addressing, dedup, or
    gossip-replay semantics the way a `board_post` does.

    Each individual descriptor inside is already self-signed by its own
    claimed subject — nothing here adds an outer signature
    over the bundle, since a stale or malicious bundle only ever costs
    a failed connection attempt on the receiving end (the same "connecting
    to the wrong address just fails the handshake" property §12 already
    claims for endpoint advertisement generally), never a safety issue.
    """

    descriptors: tuple[EndpointDescriptor, ...]

    def to_dict(self) -> dict:
        return {"descriptors": [d.to_dict() for d in self.descriptors]}

    @classmethod
    def from_dict(cls, data: dict) -> "PeerListMessage":
        return cls(descriptors=tuple(EndpointDescriptor.from_dict(d) for d in data["descriptors"]))


@dataclass
class InventoryRequest:
    """
    "What do you have for these boards that I don't already?" (design
    doc §8.8, issue #85) -- the same kind of decision `PeerListMessage`
    already made: deliberately **not** a canonical `netbbs.link.events`
    envelope of its own. This is a bookkeeping request about what the
    requester already has, not durable authored content that needs
    content-addressing or gossip-replay semantics -- there is still no
    chain and no `content_id`.

    **Issue #106: signed, unlike when this docstring originally argued
    a signature was unnecessary here.** That reasoning held only while
    the responder still required the requester to already know every
    resource ID it was asking about. Issue #94 correctly made the
    responder additionally return anything it carries that's simply
    *absent* from the request too (so a requester starting from zero can
    discover its first board/channel/file area) -- but that turned an
    all-empty request into "list everything you have," which an
    unauthenticated caller could otherwise send to enumerate this node's
    carried content without ever needing to guess a single ID. This
    class carries `requester_fingerprint` and `signature` (`sign_
    inventory_request`/`verify_inventory_request`, `netbbs.link.events` --
    same "always signed by the requester's own current operational key"
    shape `RelayConsentRequest` already established) so `LinkNode.
    handle_inventory_request` can require the caller to already be a
    completed, cryptographically verified peer before answering an
    empty-or-partial request with anything it wouldn't already have had
    to be told an ID for. The invariant: a completed peer may still send
    an empty inventory and discover everything this node carries; an
    arbitrary unauthenticated HTTP client may not.

    Issue #124 binds that same signature to `responder_fingerprint`,
    `created_at`, and a 128-bit random `nonce`. The intended responder
    rejects another destination, timestamps outside a five-minute skew
    window, and recently seen nonces from its bounded replay cache. These
    fields are required pre-freeze Link v1 wire shape, not optional
    compatibility extensions.

    `boards` is keyed by every `board_id` the requester currently
    carries (bounded by its own `max_carried_boards` quota, §13.9),
    mapped to that board's known-`content_id` list. `channels` (design
    doc §9.6, issue #87) is the identical shape, bounded by `max_carried_channels`, for linked channels. `file_areas`
    (design doc §11, issue #93) is the identical shape again, bounded by
    `max_carried_file_areas`, for linked file-area catalogues -- chunk
    bytes themselves are never part of this: only `file_area_genesis`/
    `file_descriptor` metadata is in scope, the same "catalogue, not
    content" boundary issue #89 already drew for direct push. The
    response is not a new message type either -- it reuses `push_events`'s
    existing raw-event-list wire shape, verified and applied through the
    exact same `LinkNode.handle_events` path a push response already
    uses (see `netbbs.link.transport`'s `/inventory` route and
    `request_inventory`).

    The quotas bound the keys, not the history under them: issue #685
    found a node past about 30,000 held events sending a body over the
    responder's 2 MiB limit, refused with 413 on every pass. So a
    declaration too large for one request is split into `page = (index,
    count)` by `inventory_page`: every key is still present, each list
    holds only the IDs on page `index`, and the responder answers for that
    page alone (see `netbbs.link.store.build_inventory_request` and
    `_resource_event_diff`). The split is salted with `nonce`, so it is a
    different one every request.
    """

    requester_fingerprint: str
    responder_fingerprint: str
    created_at: str
    nonce: str
    signature: bytes
    boards: dict[str, tuple[str, ...]]
    channels: dict[str, tuple[str, ...]] = field(default_factory=dict)
    file_areas: dict[str, tuple[str, ...]] = field(default_factory=dict)
    not_carried: dict[str, tuple[str, ...]] = field(default_factory=dict)
    page: tuple[int, int] | None = None
    # Issue #1308: the Link Communities this requester holds, each mapped to
    # the community events it has for it -- `None` from a requester that does
    # not understand them (or sends to a responder that does not), which is
    # how the responder knows not to answer with any.
    communities: dict[str, tuple[str, ...]] | None = None

    def to_dict(self) -> dict:
        data = {
            "requester_fingerprint": self.requester_fingerprint,
            "responder_fingerprint": self.responder_fingerprint,
            "created_at": self.created_at,
            "nonce": self.nonce,
            "signature": base64.b64encode(self.signature).decode("ascii"),
            "boards": {board_id: list(ids) for board_id, ids in self.boards.items()},
            "channels": {channel_id: list(ids) for channel_id, ids in self.channels.items()},
            "file_areas": {area_id: list(ids) for area_id, ids in self.file_areas.items()},
        }
        # Issue #669: omitted when empty, exactly as the signed payload omits
        # it, so a request that names nothing is byte-for-byte the old shape.
        if any(self.not_carried.values()):
            data["not_carried"] = {kind: list(ids) for kind, ids in self.not_carried.items() if ids}
        # Issue #685: likewise omitted for a whole (one-page) declaration.
        if self.page is not None:
            data["page"] = {"index": self.page[0], "count": self.page[1]}
        if self.communities is not None:
            data["communities"] = {community_id: list(ids) for community_id, ids in self.communities.items()}
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "InventoryRequest":
        return cls(
            requester_fingerprint=data["requester_fingerprint"],
            responder_fingerprint=data["responder_fingerprint"],
            created_at=data["created_at"],
            nonce=data["nonce"],
            signature=base64.b64decode(data["signature"]),
            boards={board_id: tuple(ids) for board_id, ids in data["boards"].items()},
            # Omitted optional resource dictionaries normalize to empty;
            # current senders still emit both. The issue-#124 security
            # fields above are deliberately required: accepting their
            # absence would retain the replay.
            channels={channel_id: tuple(ids) for channel_id, ids in data.get("channels", {}).items()},
            file_areas={area_id: tuple(ids) for area_id, ids in data.get("file_areas", {}).items()},
            not_carried=_parse_not_carried(data.get("not_carried", {})),
            page=_parse_page(data.get("page")),
            communities=_parse_communities(data.get("communities")),
        )


INVENTORY_RESOURCE_KINDS = ("boards", "channels", "file_areas", "communities")
"""The kinds a `not_carried` declaration may name. `communities` (issue
#1308) is only ever sent to a responder advertising
`LINK_COMMUNITIES_CAPABILITY`."""


def _parse_communities(raw: object) -> dict[str, tuple[str, ...]] | None:
    """Issue #1308: `{community_id: [content_id, ...]}`, or `None` when
    absent. Strict, as `not_carried` is: it steers what the responder sends."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("communities must be an object")
    parsed: dict[str, tuple[str, ...]] = {}
    for community_id, ids in raw.items():
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise ValueError(f"communities[{community_id!r}] must be a list of content IDs")
        parsed[community_id] = tuple(ids)
    return parsed


def _parse_not_carried(raw: object) -> dict[str, tuple[str, ...]]:
    """Issue #669: the resources a requester holds a genesis for and does not
    carry, by kind. Strict, since it steers what the responder leaves out: an
    unknown kind or a non-string ID is a malformed request, not something to
    skip over."""
    if not isinstance(raw, dict):
        raise ValueError("not_carried must be an object")
    parsed: dict[str, tuple[str, ...]] = {}
    for kind, ids in raw.items():
        if kind not in INVENTORY_RESOURCE_KINDS:
            raise ValueError(f"not_carried names an unknown resource kind {kind!r}")
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise ValueError(f"not_carried[{kind!r}] must be a list of resource IDs")
        parsed[kind] = tuple(ids)
    return parsed


MAX_INVENTORY_PAGES = 4096
"""Issue #685: the most pages one declaration is split into. At the requester's
1 MiB budget per page that is about 60 million declared IDs, far past any node
this project is built for; it bounds the modulus a peer can make a responder
compute with, not anything a real node reaches."""


def inventory_page(identifier: str, count: int, salt: str) -> int:
    """Issue #685: which of `count` pages a content or resource ID falls on in
    the request whose nonce is `salt`.

    A hash, so the split does not depend on what an ID looks like. Salted with
    the request's nonce, which is random, signed and fresh, so the split is a
    new one every request: a peer that authors events could otherwise vary
    them until their IDs shared one page, push that page past the body limit,
    and have it refused on every pass (Codex review of #718)."""
    digest = hashlib.sha256(f"{salt}\0{identifier}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % count


def _parse_page(raw: object) -> tuple[int, int] | None:
    """Issue #685: `{"index": i, "count": n}`, `0 <= i < n`, `2 <= n <=
    MAX_INVENTORY_PAGES`. Strict for the same reason as `not_carried`: it
    steers what the responder leaves out. A one-page request omits it."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"index", "count"}:
        raise ValueError("page must be an object with exactly index and count")
    index, count = raw["index"], raw["count"]
    if any(isinstance(v, bool) or not isinstance(v, int) for v in (index, count)):
        raise ValueError("page index and count must be integers")
    if not 2 <= count <= MAX_INVENTORY_PAGES or not 0 <= index < count:
        raise ValueError(f"page {index} of {count} is out of range")
    return index, count


@dataclass
class FileChunkRequest:
    """
    "Send me chunk N of this file" (design doc §11.3, issue #89) --
    deliberately **not** a canonical `netbbs.link.events` envelope, the
    same kind of decision `InventoryRequest` also makes: a bookkeeping
    request about what the requester wants next, not durable authored
    content, so it needs no content-addressing or chain semantics of its
    own. Phase-4 enforcement attaches a fresh signed, empty
    `InventoryRequest` as authorization. Reusing that request's
    current-key, responder-binding, freshness, and replay checks means
    the path fingerprint cannot be spoofed to borrow another peer's
    policy. The field remains optional in the wire model only for
    legacy non-enforcing harnesses; production servers require it.

    `transfer_id` is deterministic (a content hash of `(file_id,
    requester_fingerprint)`, computed once by the requester) so a
    resumed or retried fetch naturally reuses the same id rather than
    minting a new one -- the responder uses it to bound concurrent
    transfers per requester (§13.5's bounded-remote-influence
    principle), never to authorize anything by itself.
    """

    transfer_id: str
    file_id: str
    chunk_index: int
    max_chunk_size: int
    authorization: InventoryRequest | None = None

    def to_dict(self) -> dict:
        result = {
            "transfer_id": self.transfer_id,
            "file_id": self.file_id,
            "chunk_index": self.chunk_index,
            "max_chunk_size": self.max_chunk_size,
        }
        if self.authorization is not None:
            result["authorization"] = self.authorization.to_dict()
        return result

    @classmethod
    def from_dict(cls, data: dict) -> "FileChunkRequest":
        return cls(
            transfer_id=data["transfer_id"],
            file_id=data["file_id"],
            chunk_index=int(data["chunk_index"]),
            max_chunk_size=int(data["max_chunk_size"]),
            authorization=(
                InventoryRequest.from_dict(data["authorization"])
                if data.get("authorization") is not None else None
            ),
        )


# How long an event this node could not use is kept out of its inventory
# requests before it is asked for again (issue #630). Learning the identity an
# event was waiting for ends the wait at once; this is the bound for everything
# else, most of all an event refused by trust policy, which becomes acceptable
# when the SysOp establishes its author and gives no signal when that happens.
DEFERRED_EVENT_RETRY_SECONDS = 3600

# Remotely influenced, so bounded. At the cap the oldest entry goes, which only
# means that event is offered, and set aside, once more. Each entry adds one
# content ID to every inventory request, whose body fits about 30,000 of them
# (`transport._LINK_CLIENT_MAX_SIZE_BYTES`); past that the declaration is split
# into pages (issue #685), so this is a third of it, to keep them few. Past it the oldest are
# offered again and, a page being 200 events, can crowd out the rest: the
# remedy then is the SysOp's, establishing or blocking the nodes concerned.
_MAX_DEFERRED_EVENTS = 10_000

# A carrier answers an identity request only for nodes named by content it
# recently served (see `LinkNode.note_served_signers`). Bounded; at the cap the
# least recently served goes, and is back the next time its content is served.
_MAX_SERVED_SIGNERS = 4096

#: Issue #914: the most signers' key chains one inventory response carries,
#: and the longest chain carried. A chain longer than this is left to the
#: stale-bundle refresh (design doc §8.11), which asks for it whole.
MAX_CARRIED_KEY_CHAINS = 32
MAX_CARRIED_CHAIN_TRANSITIONS = 64


@dataclass
class DeferredEvents:
    """Events a carrier offered that this node cannot use yet (issue #630).

    The inventory is a diff: a node declares what it holds and is sent the
    rest. An event it could not accept was therefore sent again on every pass,
    and a pass reads one page, so two hundred such events were the last thing a
    node ever received from that carrier. Declaring a set-aside event as seen
    stops both. It is not a claim to hold the event, and costs nothing if it is
    read as one: a responder that lacks it would ask for it back, and a node
    only ever pushes what it originated.

    In memory on purpose. After a restart each entry is offered once more and
    set aside again, which is cheaper than persisting state whose only job is
    to suppress a retry.
    """

    # content_id -> (resource kind, resource id, waiting-for fingerprint or
    # None, retry-at, held-from node fingerprint or None, genesis name or None)
    entries: dict[str, tuple[str, str, str | None, float, str | None, str | None]] = field(
        default_factory=dict
    )

    def defer(
        self, raw: dict, *, waiting_for: str | None, now: float, held_from: str | None = None
    ) -> None:
        """Set `raw` aside. `held_from` names the node whose trust state here
        refused it, when that is why (issue #844): its SysOp is shown what
        that node offers while it waits."""
        resource = _event_resource(raw)
        if resource is None:
            return
        try:
            content_id = event_content_id(raw["envelope"])
        except Exception:  # noqa: BLE001 -- unvalidated input; canonicalization refuses e.g. a float
            # Not set aside, so offered again: the cost of one malformed event,
            # where an escape from here would end the whole sync task.
            return
        self.entries.pop(content_id, None)
        while len(self.entries) >= _MAX_DEFERRED_EVENTS:
            self.entries.pop(next(iter(self.entries)))
        self.entries[content_id] = (
            resource[0], resource[1], waiting_for, now + DEFERRED_EVENT_RETRY_SECONDS,
            held_from, _genesis_name(raw) if held_from is not None else None,
        )

    def release_identity(self, fingerprint: str) -> None:
        """An identity became known: retry what waited for it, and whatever
        waited for nothing nameable, since that is usually an event built on
        one of those."""
        for content_id, (_kind, _resource, waiting_for, _retry, held_from, _name) in list(self.entries.items()):
            if waiting_for == fingerprint or waiting_for is None or held_from == fingerprint:
                del self.entries[content_id]

    def release_all(self) -> int:
        """Retry everything on the next pass (issue #700: the SysOp's
        `[R]etry now`, or a trust change made where the running node could
        not be told which node it concerned). Returns how many were waiting."""
        count = len(self.entries)
        self.entries.clear()
        return count

    def waiting(self) -> dict[tuple[str, str | None], tuple[int, float]]:
        """For Link status (issue #700): how many events are set aside and
        when the soonest is next tried, keyed by why -- `("held", node)` for
        content held back by that node's trust state here, `("unknown",
        node)` for content signed by a node this one has yet to learn of, and
        `("waiting", None)` for content waiting on something else, usually an
        earlier event."""
        result: dict[tuple[str, str | None], tuple[int, float]] = {}
        for _kind, _resource, waiting_for, retry_at, held_from, _name in self.entries.values():
            if held_from is not None:
                key = ("held", held_from)
            elif waiting_for is not None:
                key = ("unknown", waiting_for)
            else:
                key = ("waiting", None)
            count, soonest = result.get(key, (0, retry_at))
            result[key] = (count + 1, min(soonest, retry_at))
        return result

    def expire(self, now: float) -> None:
        for content_id, (_kind, _resource, _waiting, retry_at, _held, _name) in list(self.entries.items()):
            if retry_at <= now:
                del self.entries[content_id]

    def declared(self, now: float) -> dict[str, dict[str, set[str]]]:
        """What to add to an inventory request: `{kind: {resource_id: {content_id}}}`."""
        self.expire(now)
        result: dict[str, dict[str, set[str]]] = {}
        for content_id, (kind, resource, _waiting, _retry, _held, _name) in self.entries.items():
            result.setdefault(kind, {}).setdefault(resource, set()).add(content_id)
        return result

    def held_from(self, fingerprint: str) -> "HeldBack":
        """What this node is holding back from node `fingerprint` because of
        its trust state here (issue #844): how many events, and the names of
        the boards, channels and file areas among them, by kind."""
        count = 0
        names: dict[str, list[str]] = {}
        for kind, _resource, _waiting, _retry, held, name in self.entries.values():
            if held != fingerprint:
                continue
            count += 1
            if name is not None and name not in names.setdefault(kind, []):
                names[kind].append(name)
        return HeldBack(count, {kind: tuple(sorted(found, key=str.casefold)) for kind, found in names.items()})


#: In place of a carrier's fingerprint in `LinkNode.unanswered_identities`: the
#: hourly refresh of a reporter known only by introduction (issue #627; named
#: here for Link status, issue #700).
REPORTER_REFRESH = "reporter-refresh"


@dataclass(frozen=True)
class ReleasedWaits:
    """What `LinkNode.release_waits` let go of, for the SysOp's result line."""

    set_aside: int
    refused_at_peers: int
    introductions: int


@dataclass(frozen=True)
class HeldBack:
    """`DeferredEvents.held_from`'s answer. `names` maps an inventory kind
    (`boards`, `channels`, `file_areas`) to the names of the resources whose
    genesis is among the held events."""

    count: int
    names: dict[str, tuple[str, ...]]


def _genesis_name(raw: dict) -> str | None:
    """The name a held genesis event gives its resource, if it is one.

    Unvalidated input: only a short string is kept, and the screens that
    show it sanitize it like any other remote text."""
    envelope = raw.get("envelope") if isinstance(raw, dict) else None
    if not isinstance(envelope, dict) or envelope.get("object_type") not in _GENESIS_OBJECT_TYPES:
        return None
    payload = envelope.get("payload")
    name = payload.get("name") if isinstance(payload, dict) else None
    return name[:80] if isinstance(name, str) and name.strip() else None


@dataclass
class PeerExchange:
    """What this node last learned about one peer it dials taking this node's
    own content (issue #844). In memory, like the rest of a sync run's state:
    a restart learns it again on the next pass.

    `holds` is the genesis content IDs of this node's own linked boards,
    channels and file areas that the peer is known to hold: it accepted
    them from a push, or an inventory exchange that declared them did not
    ask for them. `refused_reason` is the peer's trust-policy reason code
    when it refused the last push (`link_policy_node_probationary_read_only`
    for a peer that has this node on probation), else None.

    `set_aside` is the own events the peer refused one by one (issue #897),
    by content ID: the reason code and when to offer the event again. A
    refused event stays in the peer's `wanted` list, so without this it was
    sent every pass, and refused events could fill a whole request.
    Bounded by `MAX_SET_ASIDE_PER_PEER`."""

    at: float = 0.0
    holds: set[str] = field(default_factory=set)
    refused_reason: str | None = None
    set_aside: dict[str, tuple[str, float]] = field(default_factory=dict)


#: The most refused events one `PeerExchange` remembers (issue #897). Past it
#: the soonest-due are forgotten, which only means offering them again early.
MAX_SET_ASIDE_PER_PEER = 1024


_GENESIS_OBJECT_TYPES = frozenset({"board_genesis", "channel_genesis", "file_area_genesis", "community_genesis"})


def _event_resource(raw: dict) -> tuple[str, str] | None:
    """Which carried resource an event belongs to, as the inventory names it."""
    envelope = raw.get("envelope") if isinstance(raw, dict) else None
    payload = envelope.get("payload") if isinstance(envelope, dict) else None
    if not isinstance(payload, dict):
        return None
    for kind, key in (
        ("boards", "board_id"), ("channels", "channel_id"), ("file_areas", "area_id"),
        ("communities", "community_id"),
    ):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return kind, value
    return None


# Issue #1022 (design doc §7.5): every event type `LinkNode.handle_events`
# understands. Anything else is accepted *opaquely*: kept and relayed, never
# projected, and judged properly once this node understands it
# (`netbbs.link.transport.rejudge_opaque_events`). Kept in step with
# `handle_events`' own branches by `tests/test_link_opaque_events.py`.
KNOWN_EVENT_OBJECT_TYPES = frozenset({
    KEY_TRANSITION_OBJECT_TYPE,
    BOARD_GENESIS_OBJECT_TYPE,
    BOARD_POST_OBJECT_TYPE,
    BOARD_POST_EDIT_OBJECT_TYPE,
    BOARD_POST_MODERATOR_EDIT_OBJECT_TYPE,
    BOARD_POST_TOMBSTONE_OBJECT_TYPE,
    BOARD_ORIGIN_TRANSFER_OFFER_OBJECT_TYPE,
    BOARD_ORIGIN_TRANSFER_ACCEPTED_OBJECT_TYPE,
    BOARD_CLOSURE_OBJECT_TYPE,
    BOARD_POSTING_OBJECT_TYPE,
    BOARD_POLL_VOTE_OBJECT_TYPE,
    CHANNEL_GENESIS_OBJECT_TYPE,
    CHANNEL_MESSAGE_OBJECT_TYPE,
    FILE_AREA_GENESIS_OBJECT_TYPE,
    FILE_DESCRIPTOR_OBJECT_TYPE,
    LINK_MESSAGE_OBJECT_TYPE,
    LINK_MESSAGE_ACCEPTED_OBJECT_TYPE,
    LINK_MESSAGE_BOUNCED_OBJECT_TYPE,
    COMMUNITY_GENESIS_OBJECT_TYPE,
    COMMUNITY_MEMBERS_OBJECT_TYPE,
    COMMUNITY_CLOSURE_OBJECT_TYPE,
    LINK_MODERATORS_OBJECT_TYPE,
    CHANNEL_RESTRICTION_OBJECT_TYPE,
    CHANNEL_TOPIC_OBJECT_TYPE,
    CHANNEL_ORIGIN_TRANSFER_OFFER_OBJECT_TYPE,
    CHANNEL_ORIGIN_TRANSFER_ACCEPTED_OBJECT_TYPE,
})
# Issue #1299: the most a `board_post`'s or an edit's `"poll"` field may
# take, as JSON. Ten answers of at most 200 bytes and the settings fit with
# room to spare; the field's contents are judged where the poll is stored.
_MAX_BOARD_POLL_FIELD_BYTES = 8 * 1024
# A vote names at most this many answers: a poll has at most ten.
_MAX_BOARD_POLL_VOTE_CHOICES = 10
# The largest opaque event kept, as canonical-ish JSON.
OPAQUE_EVENT_MAX_BYTES = 64 * 1024

#: The event types inventory carries (design doc §8.8), and so the only ones a
#: copy signed by a compromised key can be fetched again for (issue #672).
#: Mail, its acknowledgements and key transitions travel outside inventory.
def _verify_keys(keys_b64) -> list[nacl.signing.VerifyKey]:
    """The keys among `keys_b64` that decode; a chain's key is root-signed but
    never checked to be a key at all."""
    keys = []
    for key in keys_b64:
        try:
            keys.append(nacl.signing.VerifyKey(base64.b64decode(key)))
        except Exception:  # noqa: BLE001 -- unvalidated input
            continue
    return keys


REFETCHABLE_OBJECT_TYPES = KNOWN_EVENT_OBJECT_TYPES - frozenset({
    KEY_TRANSITION_OBJECT_TYPE,
    LINK_MESSAGE_OBJECT_TYPE,
    LINK_MESSAGE_ACCEPTED_OBJECT_TYPE,
    LINK_MESSAGE_BOUNCED_OBJECT_TYPE,
})
_OPAQUE_TYPE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")


class MissingDependency(LinkProtocolError):
    """An event this node cannot use *yet*: it has not learned who signed it, or
    has not received what it builds on (issue #630).

    A `LinkProtocolError`, so every caller that refuses on one still refuses.
    Its own type because the difference matters to exactly one caller: an
    inventory response is a batch from a carrier, and one event by a node this
    one has never met used to cost the whole batch, on every pass, since the
    inventory is a diff and offers the same event again. Nothing about such an
    event is wrong. `missing_identity` names the node whose keys are needed,
    where that is the reason.
    """

    def __init__(self, message: str, *, missing_identity: str | None = None) -> None:
        super().__init__(message)
        self.missing_identity = missing_identity


class UnreadableDate(LinkProtocolError):
    """A post, edit, file entry or vote whose `created_at` is not a date
    (issue #1631). A node from before this check still serves it, so
    `handle_events_tolerantly` leaves it out, with what builds on it, instead
    of ending the response. Raised only once its chain and its signature have
    been checked, or a bad date would hide a fork (design doc §12.5)."""


class TolerantOutcome(NamedTuple):
    """What `LinkNode.handle_events_tolerantly` made of one carrier's response."""

    accepted: list[str]
    deferred: list[tuple[dict, MissingDependency]]
    # The refusal that ended the response early, if one did. Everything in
    # `accepted` was accepted before it and still has to be persisted.
    refusal: LinkProtocolError | None
    # Content IDs dropped for good because their signer marked the key that
    # signed them compromised (issue #624): a carrier's copy from before the
    # signer re-signed it. Or because their date cannot be read, or that of
    # the event they build on (issue #1631).
    # Skipped rather than refused, or one such event would end every response
    # it appears in.
    skipped: tuple[str, ...] = ()


@dataclass
class PeerRecord:
    """What this node has learned about one peer via a completed hello
    exchange — enough to independently verify any further signed
    message (events, a refreshed descriptor) that peer sends, without
    re-deriving it from scratch each time. `transitions` grows as
    `handle_events` accepts further `key_transition`s from this peer,
    so later messages are checked against its *current* known state,
    not just what the original hello contained."""

    fingerprint: str
    root_public_key: bytes
    transitions: tuple[KeyTransition, ...]
    descriptor: EndpointDescriptor

    @property
    def root_verify_key(self) -> nacl.signing.VerifyKey:
        return nacl.signing.VerifyKey(self.root_public_key)


@dataclass
class PeerDirectory:
    """Peer/discovery state (issue #78): verified peers from a completed
    hello, and unverified endpoint-descriptor candidates learned
    secondhand via peer-list exchange. Kept together because a
    fingerprint's presence in one changes what the other means for it
    (see `admit`) -- but each dict is still exactly the shape it was
    directly on `LinkNode` before this split; nothing about the wire
    protocol or persisted shape changes."""

    # fingerprint -> a completed, cryptographically verified hello.
    peers: dict[str, "PeerRecord"] = field(default_factory=dict)
    # fingerprint -> an unverified endpoint descriptor learned
    # secondhand via peer-list exchange -- "worth trying," never
    # promoted to `peers` until a real hello with that fingerprint
    # actually completes. See `handle_peer_list`'s own docstring for why
    # nothing here is ever cryptographically checked at receipt time.
    candidate_descriptors: dict[str, EndpointDescriptor] = field(default_factory=dict)
    # fingerprint -> an identity learned from a carrier rather than from a
    # hello (issue #630). Cryptographically as good as a peer's record -- a
    # hello bundle authenticates itself -- and deliberately kept apart from
    # `peers`, because membership of `peers` is what every route checks to
    # decide who may push, pull, relay or be mailed. An introduced identity
    # may only ever be used to *verify* what it signed.
    introduced: dict[str, "PeerRecord"] = field(default_factory=dict)

    def admit(self, record: "PeerRecord") -> None:
        """Record a newly (or freshly re-)verified peer. Clears any
        unverified candidate entry for the same fingerprint -- now
        superseded by the real thing, never left sitting alongside it --
        and any introduced record, for the same reason."""
        self.peers[record.fingerprint] = record
        self.candidate_descriptors.pop(record.fingerprint, None)
        self.introduced.pop(record.fingerprint, None)

    def introduce(self, record: "PeerRecord", *, max_introduced: int) -> bool:
        """Record an identity learned from a carrier. Returns whether it was kept.

        Never over a real peer's record. A newer bundle replaces an older one
        for the same fingerprint even at the cap, since that is how a rotated
        key is learned; a brand-new fingerprint at the cap displaces the
        oldest, because an identity dropped here is simply asked for again
        when next needed, which a refused one would be on every pass.
        """
        if record.fingerprint in self.peers:
            return False
        existing = self.introduced.get(record.fingerprint)
        if existing is not None:
            # Issue #914: merged, not replaced. A bundle verifies against
            # itself alone, so one from before a compromise verifies too; the
            # key history already on file -- from an earlier bundle or a
            # carrier's chain -- must survive it, or the compromised key
            # would be current here again.
            merged = merge_key_chain(existing, record.transitions)
            if merged is None:
                return False
            older = record.descriptor.payload.get("created_at", "") < existing.descriptor.payload.get("created_at", "")
            descriptor = existing.descriptor
            if not older and descriptor_verifies_under_chain(record.descriptor, existing, merged):
                descriptor = record.descriptor
            record = replace(record, transitions=merged, descriptor=descriptor)
            # The same bundle again is not news. Reporting it as learned made
            # every refresh write to the database, release everything that
            # waited for the node and download it all once more.
            if (
                record.descriptor.to_dict() == existing.descriptor.to_dict()
                and [t.to_dict() for t in record.transitions] == [t.to_dict() for t in existing.transitions]
            ):
                return False
        elif len(self.introduced) >= max_introduced:
            self.introduced.pop(next(iter(self.introduced)))
        self.introduced.pop(record.fingerprint, None)
        self.introduced[record.fingerprint] = record
        return True

    def record_candidate(self, fingerprint: str, descriptor: EndpointDescriptor, *, max_candidates: int) -> bool:
        """Record a secondhand, unverified descriptor. Returns whether it
        was actually recorded -- skipped if `fingerprint` is already a
        verified peer (nothing gained from a secondhand claim about
        someone already directly known), if a candidate already on file
        for it has an equal-or-newer `created_at`, or if it would be a
        brand-new entry past `max_candidates` (refreshing an existing
        candidate's own descriptor is still allowed past the cap)."""
        if fingerprint in self.peers:
            return False
        existing = self.candidate_descriptors.get(fingerprint)
        if existing is not None and descriptor.payload.get("created_at", "") <= existing.payload.get(
            "created_at", ""
        ):
            return False
        if existing is None and len(self.candidate_descriptors) >= max_candidates:
            return False
        self.candidate_descriptors[fingerprint] = descriptor
        return True


@dataclass
class BoardEventState:
    """Board/event projection state (issue #78): verified board_genesis
    per board, and each board_post's verified board_post_edit chain.
    `known_event_ids`/`events` deliberately stay directly on `LinkNode`
    -- they're the shared dedup/store substrate every object type uses
    (key_transition, link_message, ...), not a board-specific concern."""

    # board_id -> the verified board_genesis on file for it. A
    # board_post is only ever accepted for a board_id already present
    # here (module docstring's "no relay from a stranger" boundary,
    # applied to boards).
    boards: dict[str, BoardGenesis] = field(default_factory=dict)
    # root_post_id (a board_post's own content_id) -> its verified edit
    # chain, oldest first. Holds a mix of BoardPostEdit (self-authored)
    # and BoardPostModeratorEdit/BoardPostTombstone (origin-authorized,
    # design doc §9.5, issue #88) entries -- all three extend the same
    # linear chain, distinguished only by which type a given entry
    # actually is, not by separate storage. Deliberately not a generic
    # reusable chain-walker -- a single linear list per post, ordering
    # enforced by "does previous_event_id match the current head" alone,
    # a shape simpler than key_transition's two-interleaved-purposes
    # chain.
    post_edits: dict[str, tuple[BoardPostEdit | BoardPostModeratorEdit | BoardPostTombstone, ...]] = field(
        default_factory=dict
    )

    def genesis_for(self, board_id: str) -> BoardGenesis | None:
        return self.boards.get(board_id)

    def has_conflicting_genesis(self, board_id: str, content_id: str) -> bool:
        """Whether a *different* genesis is already on file for
        `board_id` -- one board_id may never acquire two distinct
        geneses."""
        existing = self.boards.get(board_id)
        return existing is not None and existing.content_id != content_id

    def record_genesis(self, genesis: BoardGenesis) -> None:
        self.boards[genesis.payload["board_id"]] = genesis

    def edit_chain(self, root_post_id: str) -> tuple[BoardPostEdit | BoardPostModeratorEdit | BoardPostTombstone, ...]:
        return self.post_edits.get(root_post_id, ())

    def is_tombstoned(self, root_post_id: str) -> bool:
        """Whether `root_post_id`'s current chain head is already a
        `BoardPostTombstone` -- design doc §9.5: a tombstone is
        terminal, so no further edit of any kind may extend past it."""
        chain = self.edit_chain(root_post_id)
        return bool(chain) and isinstance(chain[-1], BoardPostTombstone)

    def extend_edit_chain(
        self, root_post_id: str, edit: BoardPostEdit | BoardPostModeratorEdit | BoardPostTombstone
    ) -> None:
        self.post_edits[root_post_id] = self.edit_chain(root_post_id) + (edit,)

    def forget_edit(self, root_post_id: str, content_id: str) -> None:
        """Issue #683: drop an edit that was accepted but never stored (its
        board has no local copy yet), with every edit after it in the chain,
        since each of those extends it and none was stored either. Otherwise a
        resend after the SysOp accepts the board is taken for a duplicate and
        never reaches persistence."""
        chain = self.edit_chain(root_post_id)
        for index, edit in enumerate(chain):
            if edit.content_id == content_id:
                if index:
                    self.post_edits[root_post_id] = chain[:index]
                else:
                    self.post_edits.pop(root_post_id, None)
                return


@dataclass
class ChannelEventState:
    """Channel/event projection state (design doc §9.6, issue #87): the
    channel-side counterpart to `BoardEventState`'s `boards` half only --
    no edit-chain equivalent, since a `channel_message` has no local
    edit concept at all (module docstring)."""

    # channel_id -> the verified channel_genesis on file for it. A
    # channel_message is only ever accepted for a channel_id already
    # present here, the same boundary BoardEventState.boards already
    # establishes for board_post.
    channels: dict[str, ChannelGenesis] = field(default_factory=dict)

    def genesis_for(self, channel_id: str) -> ChannelGenesis | None:
        return self.channels.get(channel_id)

    def has_conflicting_genesis(self, channel_id: str, content_id: str) -> bool:
        """Whether a *different* genesis is already on file for
        `channel_id` -- mirrors `BoardEventState.has_conflicting_genesis`
        exactly."""
        existing = self.channels.get(channel_id)
        return existing is not None and existing.content_id != content_id

    def record_genesis(self, genesis: ChannelGenesis) -> None:
        self.channels[genesis.payload["channel_id"]] = genesis


@dataclass
class FileAreaEventState:
    """File-area/event projection state (design doc §11, issue #89): the
    file-area-side counterpart to `BoardEventState`'s `boards` half only
    -- no edit-chain equivalent, since a `file_descriptor` has no local
    edit concept at all (a changed file is a new upload with its own
    fresh file_id, module docstring)."""

    # area_id -> the verified file_area_genesis on file for it. A
    # file_descriptor is only ever accepted for an area_id already
    # present here, the same boundary BoardEventState.boards already
    # establishes for board_post.
    areas: dict[str, FileAreaGenesis] = field(default_factory=dict)

    def genesis_for(self, area_id: str) -> FileAreaGenesis | None:
        return self.areas.get(area_id)

    def has_conflicting_genesis(self, area_id: str, content_id: str) -> bool:
        """Whether a *different* genesis is already on file for
        `area_id` -- mirrors `BoardEventState.has_conflicting_genesis`
        exactly."""
        existing = self.areas.get(area_id)
        return existing is not None and existing.content_id != content_id

    def record_genesis(self, genesis: FileAreaGenesis) -> None:
        self.areas[genesis.payload["area_id"]] = genesis


@dataclass
class CommunityEventState:
    """Link Community state (issue #1308): the verified geneses, by
    `community_id`, and the closures. A membership list or closure is only
    accepted for a Community whose genesis is here. Which membership list is
    in force is the projection's call (`netbbs.link.communities`), newest
    `created_at` wins, as for `board_posting`."""

    communities: dict[str, CommunityGenesis] = field(default_factory=dict)
    closures: dict[str, CommunityClosure] = field(default_factory=dict)
    # Issue #1357: the membership list in force per Community, newest
    # `created_at` then content id (the projection's own order), for whether
    # a Community-scoped Link moderator covers a resource.
    members: dict[str, CommunityMembers] = field(default_factory=dict)

    def genesis_for(self, community_id: str) -> CommunityGenesis | None:
        return self.communities.get(community_id)

    def record_members(self, members: CommunityMembers) -> None:
        community_id = members.payload["community_id"]
        held = self.members.get(community_id)
        key = (str(members.payload.get("created_at", "")), members.content_id)
        if held is None or key > (str(held.payload.get("created_at", "")), held.content_id):
            self.members[community_id] = members

    def communities_listing(self, origin: str, kind: str, resource_id: str) -> set[str]:
        """The open Communities of `origin` whose list names `resource_id`
        among its `kind` ("boards", "channels")."""
        found = set()
        for community_id, members in self.members.items():
            genesis = self.communities.get(community_id)
            if genesis is None or genesis.payload.get("origin_fingerprint") != origin:
                continue
            if community_id in self.closures:
                continue
            if resource_id in members.payload.get("members", {}).get(kind, ()):
                found.add(community_id)
        return found

    def record_genesis(self, genesis: CommunityGenesis) -> None:
        self.communities[genesis.payload["community_id"]] = genesis


#: Issue #589: how far back a refused chain extension is compared for a fork,
#: how many observed equivocations wait for the sync pass, and how many
#: pairs are remembered so the same fork offered again is not noted twice.
_MAX_FORK_SCAN = 64
_MAX_OBSERVED_EQUIVOCATIONS = 32
_MAX_EQUIVOCATION_PAIRS_REMEMBERED = 1024


@dataclass
class BoardLifecycleState:
    """Board lifecycle/origin state (issue #78, issue #53): board-origin
    succession, tracked separately from the board/event projection
    above because it has its own chain (`board_lifecycle_head`,
    starting from the board's own genesis) with its own mutual-consent
    rule, distinct from a `board_post_edit`'s per-post chain."""

    # issue #53: board_id -> the fingerprint currently authoritative for
    # it, once a board_origin_transfer_accepted has been verified --
    # absent means "still the genesis's own origin," see
    # current_origin.
    board_origin: dict[str, str] = field(default_factory=dict)
    # issue #53: board_id -> the content_id a new lifecycle event (an
    # offer or an acceptance) must reference as its own
    # previous_event_id -- absent means "still genesis," see
    # current_lifecycle_head.
    board_lifecycle_head: dict[str, str] = field(default_factory=dict)
    # issue #53: board_id -> its single outstanding, not-yet-accepted
    # board_origin_transfer_offer, if any -- at most one may be in
    # flight per board at a time (see BoardOriginTransferOffer's own
    # docstring for why this doesn't support more).
    pending_origin_transfers: dict[str, BoardOriginTransferOffer] = field(default_factory=dict)
    # Design doc §9.5, issue #88: board_id -> the verified board_closure
    # on file for it, once accepted -- absent means "not closed."
    # Closure is terminal: once present, no further lifecycle event
    # (another closure, or a fresh origin-transfer offer) is accepted
    # for that board_id (see handle_events' own BOARD_CLOSURE_OBJECT_
    # TYPE/BOARD_ORIGIN_TRANSFER_OFFER_OBJECT_TYPE branches).
    board_closures: dict[str, BoardClosure] = field(default_factory=dict)

    def current_origin(self, board_id: str, genesis_origin_fingerprint: str) -> str:
        """The fingerprint currently authoritative for `board_id` --
        `board_origin`'s override if a transfer has ever completed, else
        the caller-supplied genesis claim (`LinkNode.current_board_
        origin` supplies `self.board_events.boards[board_id].payload
        ["origin_fingerprint"]`, keeping this type independent of
        `BoardEventState`)."""
        return self.board_origin.get(board_id, genesis_origin_fingerprint)

    def current_lifecycle_head(self, board_id: str, genesis_content_id: str) -> str:
        """The content_id a *new* lifecycle event for `board_id` must
        reference as its own `previous_event_id` -- the latest accepted
        lifecycle event if one exists, else the caller-supplied genesis
        content_id."""
        return self.board_lifecycle_head.get(board_id, genesis_content_id)

    def pending_offer(self, board_id: str) -> BoardOriginTransferOffer | None:
        return self.pending_origin_transfers.get(board_id)

    def record_offer(self, board_id: str, offer: BoardOriginTransferOffer) -> None:
        self.pending_origin_transfers[board_id] = offer
        self.board_lifecycle_head[board_id] = offer.content_id

    def record_acceptance(self, board_id: str, *, new_origin_fingerprint: str, accepted_content_id: str) -> None:
        self.board_origin[board_id] = new_origin_fingerprint
        self.board_lifecycle_head[board_id] = accepted_content_id
        del self.pending_origin_transfers[board_id]

    def is_closed(self, board_id: str) -> bool:
        return board_id in self.board_closures

    def record_closure(self, board_id: str, closure: BoardClosure) -> None:
        self.board_closures[board_id] = closure
        self.board_lifecycle_head[board_id] = closure.content_id


@dataclass
class RelayState:
    """Relay/reachability state (issue #78, issue #58): this node's own
    outstanding/granted relay relationships in both directions. Mostly
    mutated by callers *outside* this module (`netbbs.link.transport`'s
    relay-consent routes) -- `handle_relay_consent_request`/`_response`'s
    own docstrings describe why this layer verifies but deliberately
    does not decide accept/decline here. Grouping these three dicts
    gives that external policy state one named home instead of three
    loose fields directly on `LinkNode`."""

    # issue #58: relay_fingerprint -> the still-outstanding
    # RelayConsentRequest this node itself sent and hasn't yet gotten a
    # reply to -- self-origination bookkeeping the caller sets directly
    # before dialing out (`netbbs.link.transport.request_relay_consent`),
    # mirroring `BoardLifecycleState.pending_origin_transfers`' own
    # "this node's own request, never routed through handle_events"
    # shape.
    pending_own_relay_requests: dict[str, RelayConsentRequest] = field(default_factory=dict)
    # issue #58: requester_fingerprint -> when this node (acting as the
    # relay) agreed to serve it, once granted. Whether to grant is a
    # resource-cap/opt-out policy decision this pure/in-memory layer
    # has no config to make (see `handle_relay_consent_request`'s own
    # docstring) -- the caller applies the decision to this dict directly
    # after calling that method, the same "verify here, mutate there"
    # split `record_board_origin_change` already uses for a bystander
    # node's own board state.
    relaying_for: dict[str, str] = field(default_factory=dict)
    # issue #58: relay_fingerprint -> when that candidate accepted this
    # node's own relay_consent_request, once granted -- what
    # `netbbs.link.boards`-equivalent code for endpoint descriptors
    # (issue #58 task #23) reads to populate this node's own published
    # `relays` field.
    relays_serving_me: dict[str, str] = field(default_factory=dict)


@dataclass
class InventoryRequestState:
    """Bounded, process-local replay state for signed inventory pulls.

    Keys are `(requester_fingerprint, nonce)` and values are the local
    receipt time. Signed timestamps make old requests invalid across a
    restart; this cache additionally rejects an exact replay while a
    fresh request could otherwise still be accepted.
    """

    seen_nonces: dict[tuple[str, str], datetime] = field(default_factory=dict)


@dataclass
class LinkNode:
    """
    This node's own Link protocol state: its identity, what it's
    learned about its peers, and which events it's already seen.
    Transport-agnostic (see module docstring) — a caller wires this up
    to however messages actually travel.

    Internal state is grouped by concern (issue #78) rather than one
    ever-growing flat collection of unrelated dicts: `peer_directory`
    (peer/discovery), `board_events` (board/event projection),
    `board_lifecycle` (board origin/succession), `relay_state` (relay/
    reachability). `known_event_ids`/`events` stay directly here as the
    shared substrate every object type uses, not owned by any one
    family. A future state family (inventory/pull catch-up, linked-
    channel lifecycle) should become its own such grouped type, not a
    thirteenth flat field here.

    The flat `peers`/`boards`/`post_edits`/`board_origin`/`board_
    lifecycle_head`/`pending_origin_transfers`/`candidate_descriptors`/
    `pending_own_relay_requests`/`relaying_for`/`relays_serving_me`
    properties below exist purely for external backward compatibility:
    `netbbs.link.store`/`.sync`/`.transport`/`.relay_selection` and
    `netbbs.net.admin_flow` (plus their own tests) read and mutate these
    by direct attribute access -- `node.peers[x] = y`, `node.relaying_
    for.pop(...)`, `len(node.board_lifecycle_head)`. Each property
    returns the exact same live dict the grouped state object owns,
    never a copy, so every existing external access pattern keeps
    working unchanged -- this refactor moves where the data is
    *defined*, not what it means to read or mutate it from outside
    `LinkNode`.
    """

    identity: NodeIdentity
    known_event_ids: set[str] = field(default_factory=set)
    events: dict[str, dict] = field(default_factory=dict)
    peer_directory: PeerDirectory = field(default_factory=PeerDirectory)
    board_events: BoardEventState = field(default_factory=BoardEventState)
    board_lifecycle: BoardLifecycleState = field(default_factory=BoardLifecycleState)
    # Issue #1359 (design doc §16, issue #1357, Decision 5): linked channels'
    # origin succession, the same state keyed by channel_id (no closure).
    channel_lifecycle: BoardLifecycleState = field(default_factory=BoardLifecycleState)
    relay_state: RelayState = field(default_factory=RelayState)
    inventory_requests: InventoryRequestState = field(default_factory=InventoryRequestState)
    trust_pull_requests: InventoryRequestState = field(default_factory=InventoryRequestState)
    identity_requests: InventoryRequestState = field(default_factory=InventoryRequestState)
    deferred_events: DeferredEvents = field(default_factory=DeferredEvents)
    # Issue #685: per responder, how many paged inventory declarations this
    # node has sent it, so successive passes walk the pages in turn rather
    # than landing on the same one. One entry per seed dialled; memory only,
    # since a restart merely starts the walk again.
    inventory_page_cursors: dict[str, int] = field(default_factory=dict)
    # Issue #630: fingerprints named by content this node recently served, in
    # least-recently-served order; and (carrier, fingerprint) pairs a carrier
    # could not answer for, with the time to ask again.
    served_signers: dict[str, None] = field(default_factory=dict)
    unanswered_identities: dict[tuple[str, str], float] = field(default_factory=dict)
    # The identity whose signing key the event in hand was last checked
    # against; see `handle_events_tolerantly`.
    _last_key_resolved_for: str | None = field(default=None, repr=False)
    # Design doc §9.6, issue #87.
    channel_events: ChannelEventState = field(default_factory=ChannelEventState)
    # Design doc §11, issue #89.
    file_area_events: FileAreaEventState = field(default_factory=FileAreaEventState)
    # Issue #1308: Link Communities.
    community_events: CommunityEventState = field(default_factory=CommunityEventState)
    # Issue #1357: the moderator roster in force per origin, as
    # (effective_at, content_id, entries) -- what a delegated moderator's
    # action is checked against on receipt (Decision 2).
    moderator_rosters: dict[str, tuple[str, str, list]] = field(default_factory=dict)
    # Issue #834: routine Link states (a subject on probation here, a relay
    # candidate not reached) the node log has already explained once since
    # this process started, so they are not repeated on every sync pass.
    explained_in_log: set[str] = field(default_factory=set)
    # Issue #672: stored copies that verify only under a key their signer has
    # since marked compromised, by content ID, with that signer. Not known, so
    # not declared in inventory and not served, and so asked for again: the
    # signer re-signed its content in its compromise response, and the fresh
    # copy (same envelope, so the same content ID) replaces the stale one in
    # place. Loaded from `link_events.stale_signer` at startup.
    stale_copies: dict[str, str] = field(default_factory=dict)
    # (signer, key) pairs `sweep_compromised_copies` has already looked for:
    # each newly compromised key costs one pass over the stored events, once.
    compromise_swept: set[tuple[str, str]] = field(default_factory=set)
    # Per identity, (chain length, last transition's content ID) as last
    # looked at by the sweep, so an unchanged chain is never verified again.
    _chain_seen: dict[str, tuple[int, str | None]] = field(default_factory=dict, repr=False)
    # Changes the store has yet to record, drained by
    # `netbbs.link.transport.persist_stale_copy_changes`: copies newly found
    # stale, and fresh copies that replaced stale ones.
    stale_marks_pending: dict[str, str] = field(default_factory=dict)
    refreshed_pending: dict[str, dict] = field(default_factory=dict)
    # Issue #844: per peer this node dials, what it last learned about that
    # peer taking this node's own content. Memory only; see `PeerExchange`.
    peer_exchange: dict[str, PeerExchange] = field(default_factory=dict)
    # Issue #589: equivocation this node has seen with its own eyes -- two
    # different objects one node signed into one chain slot -- as (subject
    # fingerprint, embedded evidence), waiting for the sync pass to record
    # them (`netbbs.link.trust_issuance.record_observed_equivocation`).
    # Memory only and bounded: a full queue drops the newest, which the same
    # fork offered again on a later pass refills.
    observed_equivocations: list[tuple[str, dict]] = field(default_factory=list, repr=False, compare=False)
    _equivocation_pairs_seen: set[frozenset[str]] = field(default_factory=set, repr=False, compare=False)
    # Issue #860: told about each carried `channel_message` once it is
    # materialized -- (content_id, verified payload, stored line) -- so
    # callers already in the channel see it without rejoining. Set by `netbbs.__main__` to the live-channel bridge; None in
    # a node without one.
    on_channel_message_materialized: (
        Callable[[str, str, Any], Awaitable[None]] | None
    ) = field(default=None, repr=False, compare=False)
    # Issue #700: set to run a sync pass now rather than at the end of the
    # interval -- the SysOp's `[R]etry now`, or a trust decision whose effect
    # they are waiting to see. `run_link_sync` waits on it beside its stop
    # event and clears it when it wakes. An `asyncio.Event` binds no loop
    # until it is first awaited, so building one here is safe.
    sync_wake: asyncio.Event = field(default_factory=asyncio.Event, repr=False, compare=False)

    def wake_sync(self) -> None:
        """Ask the sync loop for a pass now (issue #700)."""
        self.sync_wake.set()

    def release_waits(self) -> "ReleasedWaits":
        """Forget every hour-long Link wait held in memory (issue #700), so the
        next pass tries again: events set aside, own events a peer refused one
        by one, and introductions a carrier could not answer (the hourly
        reporter refresh included). The trust-deposit backoff lives in the
        database; see `netbbs.link.trust_carriage.release_trust_deposit_backoffs`."""
        set_aside_at_peers = sum(len(exchange.set_aside) for exchange in self.peer_exchange.values())
        for exchange in self.peer_exchange.values():
            exchange.set_aside.clear()
        introductions = len(self.unanswered_identities)
        self.unanswered_identities.clear()
        return ReleasedWaits(
            set_aside=self.deferred_events.release_all(),
            refused_at_peers=set_aside_at_peers,
            introductions=introductions,
        )

    @property
    def peers(self) -> dict[str, "PeerRecord"]:
        return self.peer_directory.peers

    @property
    def introduced(self) -> dict[str, "PeerRecord"]:
        return self.peer_directory.introduced

    def known_identity(self, fingerprint: str) -> "PeerRecord | None":
        """Whoever this node can verify a signature for: a peer, or an introduced identity.

        For verification only. Anything that decides who may *do* something --
        push events, pull, relay, receive mail -- keeps asking `peers`.
        """
        return self.peers.get(fingerprint) or self.introduced.get(fingerprint)

    @property
    def candidate_descriptors(self) -> dict[str, EndpointDescriptor]:
        return self.peer_directory.candidate_descriptors

    @property
    def boards(self) -> dict[str, BoardGenesis]:
        return self.board_events.boards

    @property
    def channels(self) -> dict[str, ChannelGenesis]:
        return self.channel_events.channels

    @property
    def file_areas(self) -> dict[str, FileAreaGenesis]:
        return self.file_area_events.areas

    @property
    def communities(self) -> dict[str, CommunityGenesis]:
        return self.community_events.communities

    @property
    def post_edits(self) -> dict[str, tuple[BoardPostEdit, ...]]:
        return self.board_events.post_edits

    @property
    def board_origin(self) -> dict[str, str]:
        return self.board_lifecycle.board_origin

    @property
    def board_lifecycle_head(self) -> dict[str, str]:
        return self.board_lifecycle.board_lifecycle_head

    @property
    def pending_origin_transfers(self) -> dict[str, BoardOriginTransferOffer]:
        return self.board_lifecycle.pending_origin_transfers

    @property
    def board_closures(self) -> dict[str, BoardClosure]:
        return self.board_lifecycle.board_closures

    @property
    def pending_own_relay_requests(self) -> dict[str, RelayConsentRequest]:
        return self.relay_state.pending_own_relay_requests

    @property
    def relaying_for(self) -> dict[str, str]:
        return self.relay_state.relaying_for

    @property
    def relays_serving_me(self) -> dict[str, str]:
        return self.relay_state.relays_serving_me

    def build_hello(
        self, *, addresses: list[dict] | None, outgoing_only: bool, created_at: str,
        live_relays: list[str] | None = None,
        friendly_name: str | None = None, canonical_dns_name: str | None = None,
        dial_in: list[str] | tuple[str, ...] | None = None,
        node_page: str | None = None,
        software_version: str | None = None,
        public_boards: list[dict] | tuple[dict, ...] | None = None,
        tagline: str | None = None,
        user_renames: list[dict] | tuple[dict, ...] | None = None,
    ) -> HelloMessage:
        """Build this node's own hello bundle. `addresses`/
        `outgoing_only`/`created_at` are the caller's to supply (node
        network configuration and the current time are not this
        method's concern — see `tests/link_harness.py`'s `FakeClock`
        for how tests keep this deterministic). `relays` (issue #58)
        is **not** a caller-supplied parameter the way those
        three are -- unlike deployment config, `relays_serving_me` is
        already this node's own in-memory state (populated by
        `netbbs.link.transport.request_relay_consent`), so build_hello
        reads it directly rather than making every caller re-thread it
        through."""
        descriptor = build_endpoint_descriptor(
            signing_identity=self.identity.signing_key,
            subject_fingerprint=self.identity.fingerprint,
            addresses=addresses,
            outgoing_only=outgoing_only,
            created_at=created_at,
            relays=list(self.relay_state.relays_serving_me.keys()) or None,
            live_relays=live_relays or None,
            friendly_name=friendly_name,
            canonical_dns_name=canonical_dns_name,
            dial_in=dial_in,
            node_page=node_page,
            software_version=software_version,
            public_boards=public_boards,
            tagline=tagline,
            user_renames=user_renames,
        )
        return HelloMessage(
            root_public_key=bytes(self.identity.root.verify_key),
            transitions=_signing_transitions(self.identity.transitions, self.identity.fingerprint),
            descriptor=descriptor,
        )

    def handle_hello(self, message: HelloMessage, *, max_peers: int | None = None) -> PeerRecord:
        """
        Verify and record an incoming hello. Raises `LinkProtocolError`
        if anything about the bundle doesn't check out. A hello from an
        already-known peer updates that peer's record only if its
        descriptor is newer (`created_at`) than what's currently on
        file — the "latest signed descriptor wins" rule (see
        `EndpointDescriptor`'s own docstring) applied to a *repeated*
        hello, not just the first one.

        `max_peers` (design doc §13.9, issue #60's third operational
        slice): `self.peers` had no cap at all before this -- the
        mirror-image gap to `_MAX_CANDIDATE_DESCRIPTORS` above, since
        any node that completes a *real* hello (not just a claimed
        candidate) became a permanent peer unconditionally. `None`
        (the default) means unbounded, preserving every existing caller
        that doesn't pass it. Same admission idiom as `handle_peer_
        list`'s own candidate cap: a hello from an already-known peer
        (a refresh) is always accepted regardless of the count; only
        admitting a genuinely *new* fingerprint is refused once the cap
        is reached. Deliberately caller-supplied rather than a fixed
        module constant like `_MAX_CANDIDATE_DESCRIPTORS` -- unlike that
        internal bookkeeping cap, this one is meant to be a SysOp-
        tunable quota (`netbbs.net.nodeconfig.LinkConfig.max_peers`),
        matching issue #60's own "configurable with safe defaults"
        wording. Only threaded into the *inbound* hello path today
        (`netbbs.link.transport.LinkServer._handle_hello`/`_handle_
        relay_mailbox_pickup`) -- outbound dialing (`dial_hello`) is
        left unbounded by this specific cap, since it's already
        indirectly bounded by `_MAX_CANDIDATE_DESCRIPTORS` plus the
        operator's own deliberately small configured seed list, not an
        open admission surface a stranger controls the way inbound
        hellos are.
        """
        record = self._verify_hello_bundle(message, what="hello")
        claimed_fingerprint = record.fingerprint

        existing = self.peers.get(claimed_fingerprint)
        if existing is not None and message.descriptor.payload["created_at"] < existing.descriptor.payload["created_at"]:
            return existing  # stale hello -- keep what's on file, not an error

        if existing is None and max_peers is not None and len(self.peers) >= max_peers:
            raise LinkProtocolError(
                f"hello from {claimed_fingerprint} refused: already at this node's own "
                f"max_peers limit ({max_peers})"
            )
        if existing is not None:
            record = self._merge_known_chain(existing, record)

        self.peer_directory.admit(record)
        # Issue #672: a hello carries the whole chain, so it is often how a
        # compromise arrives, ahead of the revoke the same peer then pushes.
        self.sweep_compromised_copies(only=claimed_fingerprint)
        return record

    def _merge_known_chain(self, existing: "PeerRecord", record: "PeerRecord") -> "PeerRecord":
        """A repeated hello's record, keeping every transition already on file.

        A bundle verifies against itself alone, so an older prefix of a node's
        chain -- one that ends before a compromise revoke -- verifies too, and
        would make the compromised key current again for whoever holds it
        (issue #624). Transitions are append-only history: what this node has
        verified stays, the hello can only add to it, and the descriptor must
        verify against the current key of the merged chain. The merge also
        keeps the transport transitions a hello bundle never carries.
        """
        known = {t.content_id for t in existing.transitions}
        merged = existing.transitions + tuple(t for t in record.transitions if t.content_id not in known)
        if merged == record.transitions:
            return record
        try:
            current = resolve_current_operational_key(
                merged, root_verify_key=existing.root_verify_key,
                subject_fingerprint=existing.fingerprint, purpose="signing",
            )
        except NodeIdentityError as exc:
            raise LinkProtocolError(
                f"hello from {existing.fingerprint} conflicts with the key history on file: {exc}"
            ) from exc
        if current is None or not verify_endpoint_descriptor(
            record.descriptor, nacl.signing.VerifyKey(base64.b64decode(current))
        ):
            raise LinkProtocolError(
                f"hello from {existing.fingerprint} is signed by a key its own key history on file "
                "has replaced -- refusing an older chain"
            )
        return replace(record, transitions=merged)

    def _verify_hello_bundle(self, message: HelloMessage, *, what: str) -> PeerRecord:
        """Check a hello bundle against nothing but itself, and return its record.

        The bundle authenticates itself: only the holder of the root key could
        produce a transition chain that verifies against it and whose current
        signing key signed the descriptor. That is why the same check serves a
        hello received directly and one handed over by a carrier (issue #630):
        who delivered it never entered into it.
        """
        root_verify_key = nacl.signing.VerifyKey(message.root_public_key)
        claimed_fingerprint = fingerprint_from_verify_key(root_verify_key)

        for transition in message.transitions:
            self._check_protocol_version(transition.envelope, kind="key_transition", sender_fingerprint=claimed_fingerprint)
        self._check_protocol_version(message.descriptor.envelope, kind="endpoint_descriptor", sender_fingerprint=claimed_fingerprint)

        try:
            current_signing_key_b64 = resolve_current_operational_key(
                message.transitions,
                root_verify_key=root_verify_key,
                subject_fingerprint=claimed_fingerprint,
                purpose="signing",
            )
        except NodeIdentityError as exc:
            raise LinkProtocolError(f"hello from {claimed_fingerprint} has an unverifiable transition chain: {exc}") from exc
        if current_signing_key_b64 is None:
            raise LinkProtocolError(f"hello from {claimed_fingerprint} has no currently-authorized signing key")

        signing_verify_key = nacl.signing.VerifyKey(base64.b64decode(current_signing_key_b64))
        if not verify_endpoint_descriptor(message.descriptor, signing_verify_key):
            raise LinkProtocolError(
                f"hello from {claimed_fingerprint}'s descriptor does not verify against its "
                "current signing key"
            )
        if message.descriptor.payload.get("subject_fingerprint") != claimed_fingerprint:
            raise LinkProtocolError(
                f"hello claiming to be {claimed_fingerprint} carries a descriptor for a "
                f"different subject ({message.descriptor.payload.get('subject_fingerprint')!r})"
            )

        from netbbs.link.node_profiles import profile_claims_are_canonical

        if not profile_claims_are_canonical(message.descriptor.payload):
            raise LinkProtocolError(f"{what} from {claimed_fingerprint} carries invalid profile claims")

        return PeerRecord(
            fingerprint=claimed_fingerprint,
            root_public_key=message.root_public_key,
            transitions=message.transitions,
            descriptor=message.descriptor,
        )

    def authenticated_signing_key(self, message: HelloMessage, fingerprint: str) -> nacl.signing.VerifyKey:
        """The current signing key of `fingerprint`, authenticated by a hello
        bundle the caller carried rather than by this node having met it
        (issue #632: a relay authenticating the issuer of a bundle deposit).

        The bundle verifies against nothing but its own root key, whose hash
        must be `fingerprint`. What this node already holds for the identity
        is merged in first, append-only (`merge_key_chain`), so a stale bundle
        from before a compromise cannot make the stolen key current again.
        Nothing is admitted or stored. Raises `LinkProtocolError` when the
        bundle does not verify, names another identity, or leaves no current
        key."""
        record = self._verify_hello_bundle(message, what="authentication")
        if record.fingerprint != fingerprint:
            raise LinkProtocolError(f"identity bundle is for {record.fingerprint}, not {fingerprint}")
        known = self.known_identity(fingerprint)
        transitions = record.transitions
        if known is not None:
            merged = merge_key_chain(known, record.transitions)
            if merged is None:
                raise LinkProtocolError(f"identity bundle for {fingerprint} conflicts with the chain on file")
            transitions = merged
        try:
            current = resolve_current_operational_key(
                transitions, root_verify_key=record.root_verify_key,
                subject_fingerprint=fingerprint, purpose="signing",
            )
        except NodeIdentityError as exc:
            raise LinkProtocolError(f"identity bundle for {fingerprint} does not verify: {exc}") from exc
        if current is None:
            raise LinkProtocolError(f"{fingerprint} has no currently-authorized signing key")
        return nacl.signing.VerifyKey(base64.b64decode(current))

    def handle_introduction(self, message: HelloMessage) -> PeerRecord | None:
        """Learn a third node's identity from a carrier (issue #630, design doc §10.6).

        Verified exactly as a direct hello is. Returns the record if it was
        kept, `None` if this node already knows the identity better (a real
        peer, or a newer introduced bundle) or the bundle is this node's own.
        Raises `LinkProtocolError` for a bundle that does not verify.

        What this grants is narrow on purpose. The identity can be used to
        verify carried content, and appears to the SysOp as a probationary
        trust subject. It is not a peer: it cannot push
        events, pull, relay, or be mailed, all of which still require a
        completed hello.
        """
        record = self._verify_hello_bundle(message, what="introduction")
        if record.fingerprint == self.identity.fingerprint:
            return None
        if not self.peer_directory.introduce(record, max_introduced=_MAX_INTRODUCED_IDENTITIES):
            return None
        self.sweep_compromised_copies(only=record.fingerprint)  # issue #672, as in handle_hello
        return record

    def handle_events_tolerantly(
        self, sender_fingerprint: str, raw_events: list[dict]
    ) -> "TolerantOutcome":
        """`handle_events`, for a batch a carrier assembled (issue #630).

        Events are handled one at a time, in order. One this node cannot use
        *yet* -- its signer unknown, or what it builds on not received -- is
        set aside and returned with the reason, and the rest are handled. An
        event that is *wrong* still ends the response, as before: handling
        stops there and the refusal is returned.

        Returned and not raised, because what was accepted before it has to
        reach the caller. It is already in this node's memory and so counts as
        known; a caller that never heard of it would persist none of it, and
        it would never be accepted, and so never persisted, again.
        """
        if len(raw_events) > _MAX_EVENTS_PER_REQUEST:
            raise LinkProtocolError(
                f"{sender_fingerprint} sent {len(raw_events)} events in one request, more than "
                f"the {_MAX_EVENTS_PER_REQUEST} this node accepts in one request -- refusing"
            )
        accepted: list[str] = []
        deferred: list[tuple[dict, MissingDependency]] = []
        skipped: list[str] = []
        # Content IDs set aside in this call, with the identity each waits for.
        set_aside_here: dict[str, str | None] = {}
        # Content IDs left out in this call for an unreadable date, and what
        # builds on them. The carrier offers both again in every response.
        left_out: set[str] = set()

        def _leave_out(raw: dict) -> None:
            with contextlib.suppress(Exception):  # unvalidated input, as above
                content_id = event_content_id(raw["envelope"])
                left_out.add(content_id)
                skipped.append(content_id)

        def _set_aside(raw: dict, exc: MissingDependency) -> None:
            deferred.append((raw, exc))
            try:
                set_aside_here[event_content_id(raw["envelope"])] = exc.missing_identity
            except Exception:  # noqa: BLE001 -- unvalidated input
                pass

        for raw in raw_events:
            self._last_key_resolved_for = None
            try:
                accepted.extend(self.handle_events(sender_fingerprint, [raw]))
            except MissingDependency as exc:
                if self._builds_on(raw, left_out):
                    _leave_out(raw)
                else:
                    _set_aside(raw, exc)
            except UnreadableDate:
                _leave_out(raw)
            except LinkProtocolError as exc:
                if self._signed_by_compromised_key(raw):
                    skipped.append(event_content_id(raw["envelope"]))
                    continue
                if self._builds_on(raw, left_out):
                    _leave_out(raw)
                    continue
                # An event that builds on one set aside, in this response or
                # an earlier one, fails in whatever way its branch checks a
                # chain: "does not extend the current head", say, and not
                # "unknown predecessor". It waits for the same thing its
                # predecessor does. Without this it would end every response
                # it appears in, the refresh its predecessor needs included.
                waits_with = self._set_aside_predecessor(raw, set_aside_here)
                if waits_with is not None:
                    _set_aside(raw, MissingDependency(str(exc), missing_identity=waits_with[0]))
                    continue
                # An event checked against an *introduced* identity that does
                # not verify is, in the ordinary case, this node holding a
                # bundle from before that node rotated its key: a third node's
                # transitions are never gossiped, so a fresher bundle is the
                # only way to learn them. Set aside and named, so the caller
                # asks for one. Which identity that was is what the key
                # resolution itself recorded, since a tombstone, a closure or
                # a file descriptor does not name its signer in its payload;
                # the payload is the fallback for a refusal raised before any
                # key was resolved.
                signer = self._last_key_resolved_for
                stale = [signer] if signer in self.introduced else [
                    fp for fp in referenced_identities(raw) if fp in self.introduced
                ]
                if not stale:
                    return TolerantOutcome(accepted, deferred, exc, tuple(skipped))
                _set_aside(raw, MissingDependency(str(exc), missing_identity=stale[0]))
            except Exception as exc:  # noqa: BLE001 -- unvalidated input, e.g. a float that cannot be canonicalized
                # `handle_events` parses before it validates, and a parse can
                # fail in ways that are not a protocol refusal. Pushed events
                # get a 400 for it; here an escape would end the sync task
                # and lose what this response had already had accepted.
                return TolerantOutcome(
                    accepted, deferred, LinkProtocolError(f"malformed event: {exc}"), tuple(skipped)
                )
        return TolerantOutcome(accepted, deferred, None, tuple(skipped))

    def _signed_by_compromised_key(self, raw: dict) -> bool:
        """Whether `raw` verifies only under a key its signer marked compromised.

        The signer is whoever the refused branch resolved a key for. A
        compromised key's signature is no evidence of anything, so this
        answers only "is this a known-dead copy", never "is this authentic".
        """
        signer = self._last_key_resolved_for
        record = self.known_identity(signer) if signer is not None else None
        if record is None:
            return False
        try:
            history = operational_key_history(
                record.transitions, root_verify_key=record.root_verify_key,
                subject_fingerprint=signer, purpose="signing",
            )
            message = canonical_bytes(raw["envelope"])
            signature = base64.b64decode(raw["signature"])
        except Exception:  # noqa: BLE001 -- unvalidated input
            return False
        for record in history:
            if record.status != "compromised":
                continue
            try:
                key = nacl.signing.VerifyKey(base64.b64decode(record.key_b64))
            except Exception:  # noqa: BLE001 -- unvalidated input, see _superseded_signing_keys
                continue
            if verify_signature(key, message, signature):
                return True
        return False

    @staticmethod
    def _builds_on(raw: dict, content_ids: set[str]) -> bool:
        """Whether `raw` names one of `content_ids` as its predecessor or its post."""
        envelope = raw.get("envelope") if isinstance(raw, dict) else None
        payload = envelope.get("payload") if isinstance(envelope, dict) else None
        return isinstance(payload, dict) and any(
            isinstance(payload.get(key), str) and payload[key] in content_ids
            for key in ("previous_event_id", "root_post_id")
        )

    def _set_aside_predecessor(
        self, raw: dict, set_aside_here: dict[str, str | None]
    ) -> tuple[str | None] | None:
        """Whether `raw` names, anywhere at the top of its payload, the content
        ID of an event that is set aside; returns a 1-tuple of the identity that
        one waits for (which may be `None`), or `None` if it names no such event."""
        envelope = raw.get("envelope") if isinstance(raw, dict) else None
        payload = envelope.get("payload") if isinstance(envelope, dict) else None
        if not isinstance(payload, dict):
            return None
        for value in payload.values():
            if not isinstance(value, str):
                continue
            if value in set_aside_here:
                return (set_aside_here[value],)
            entry = self.deferred_events.entries.get(value)
            if entry is not None:
                return (entry[2],)
        return None

    def note_served_signers(self, raw_events: list[dict]) -> None:
        """Remember whose content this node just served (issue #630).

        An identity request is answered only for these. A requester needs the
        identity of whoever signed what it was just sent and of nobody else, so
        answering for any fingerprint a peer cares to name would hand a peer
        still on probation, which is refused the peer list, a way to read this
        node's peer set one guess at a time, descriptors and addresses
        included.
        """
        for raw in raw_events:
            for fingerprint in self._signers_of(raw):
                self.served_signers.pop(fingerprint, None)
                self.served_signers[fingerprint] = None
        while len(self.served_signers) > _MAX_SERVED_SIGNERS:
            self.served_signers.pop(next(iter(self.served_signers)))

    def _signers_of(self, raw: dict) -> list[str]:
        """Whoever signed `raw`, as far as this node can tell."""
        signers = referenced_identities(raw)
        # A closure, a tombstone, a moderator's edit or a file descriptor
        # is signed by its resource's origin and does not say so in its
        # payload. A requester that has to refresh that origin's bundle
        # names it all the same, and must not be told it is unknown.
        origin = self._resource_origin(_event_resource(raw))
        if origin is not None and origin not in signers:
            signers.append(origin)
        return signers

    def build_carried_key_chains(
        self, raw_events: list[dict], *, requester_fingerprint: str, declared_ids: Iterable[str] = (),
    ) -> list[dict]:
        """The signing-key histories of whoever signed `raw_events` (issue #914).

        Served beside an inventory response so that a requester who knows a
        signer only by introduction learns of a rotation -- above all a
        compromise -- on the same pull that brings that signer's content. A
        stale bundle still treats a compromised key as current, so old-key
        content verifies there and nothing would otherwise prompt a refresh
        (design doc §8.11). Each chain verifies against the root key the
        requester already holds; who carried it adds nothing.

        Only a chain with news in it: a lone authorization is what every
        bundle of that node already holds. Not this node's own chain, which
        its peers have from its hello and its gossip, nor the requester's.
        Bounded by `MAX_CARRIED_KEY_CHAINS` and `MAX_CARRIED_CHAIN_TRANSITIONS`.

        Issue #672: also the chain of whoever signed what the requester
        `declared_ids` it holds, when this node knows that signer marked a
        key compromised. A requester that already holds a stale copy is
        served nothing of that signer's, so without this it would never hear
        of the compromise, keep the stale copy, and never ask for the
        re-signed one. Only such signers: an ordinary response stays as it
        was.
        """
        chains: list[dict] = []
        seen: set[str] = {self.identity.fingerprint, requester_fingerprint}
        compromised_signers = {fingerprint for fingerprint, _ in self.compromise_swept}
        held = (
            [self.events[cid] for cid in declared_ids if cid in self.events]
            if compromised_signers - seen else []
        )
        for served, raw in [*((True, raw) for raw in raw_events), *((False, raw) for raw in held)]:
            for fingerprint in self._signers_of(raw):
                if not served and fingerprint not in compromised_signers:
                    continue
                if fingerprint in seen:
                    continue
                seen.add(fingerprint)
                record = self.known_identity(fingerprint)
                if record is None:
                    continue
                transitions = _signing_transitions(record.transitions, fingerprint)
                if len(transitions) < 2 or len(transitions) > MAX_CARRIED_CHAIN_TRANSITIONS:
                    continue
                chains.append({
                    "fingerprint": fingerprint,
                    "root_public_key": base64.b64encode(record.root_public_key).decode("ascii"),
                    "transitions": [t.to_dict() for t in transitions],
                })
                if len(chains) >= MAX_CARRIED_KEY_CHAINS:
                    return chains
        return chains

    def apply_carried_key_chains(self, chains: object) -> list["PeerRecord"]:
        """Merge the key chains a carrier served into identities this node
        knows only by introduction (issue #914). Returns the records that
        changed, for the caller to persist.

        Only an introduced identity is updated. A direct peer's chain comes
        from that peer itself, by hello and gossip, and is never taken from a
        third node; an identity this node has never been introduced to is
        learned whole through an introduction, which brings its descriptor
        too. A chain is checked against the root key already on file, merged
        as `merge_key_chain` does, and skipped if it does not verify: a carrier
        that sends a bad one costs only that chain. The descriptor on file is
        kept even if the merged chain has since replaced the key that signed
        it -- it says where the node is, not what to believe it signed.
        """
        if not isinstance(chains, list):
            return []
        changed: list[PeerRecord] = []
        for item in chains[:MAX_CARRIED_KEY_CHAINS]:
            try:
                fingerprint = item["fingerprint"]
                existing = self.introduced.get(fingerprint) if isinstance(fingerprint, str) else None
                if existing is None or fingerprint in self.peers:
                    continue
                if base64.b64decode(item["root_public_key"]) != existing.root_public_key:
                    continue
                raw_transitions = item["transitions"]
                if not isinstance(raw_transitions, list) or len(raw_transitions) > MAX_CARRIED_CHAIN_TRANSITIONS:
                    continue
                transitions = tuple(KeyTransition.from_dict(raw) for raw in raw_transitions)
                for transition in transitions:
                    self._check_protocol_version(
                        transition.envelope, kind="key_transition", sender_fingerprint=fingerprint,
                    )
                # Inside the guard: the merge is the first thing to read each
                # transition's payload, which nothing above has checked exists
                # (review of #1027). Outside it, one malformed chain ended the
                # whole sync pass with that seed.
                merged = merge_key_chain(existing, transitions)
            except (KeyError, TypeError, ValueError, LinkProtocolError):
                continue
            except Exception:  # noqa: BLE001 -- unvalidated input
                continue
            if merged is None or merged == existing.transitions:
                continue
            record = replace(existing, transitions=merged)
            self.introduced[fingerprint] = record
            changed.append(record)
        if changed:
            # Issue #672: a chain carried here can be how this node first
            # hears of a compromise; what that key signed is stale from now.
            self.sweep_compromised_copies()
        return changed

    def sweep_compromised_copies(self, only: str | None = None) -> int:
        """Mark stale every stored copy that verifies only under a key its
        signer has marked compromised (issue #672). Returns how many.

        A copy accepted before the compromise was learned stays accepted and,
        until now, stayed declared and served: inventory diffs by content ID,
        and a re-signed copy has the same one. Marked stale, it is neither
        declared nor served, so the next inventory exchange asks for it again
        and takes the re-signed copy (`_take_fresh_copy`). Each hop learns
        the compromise in turn -- from the signer's own revoke, or from the
        chain a carrier attaches (issue #914) -- so the fresh copies travel
        through any chain of carriers with no change on the wire.

        Bounded: an identity's chain is looked at again only when it has
        changed since last time (`only` narrows the look to the one identity
        a hello or introduction just changed), and each newly compromised key
        is looked for once, over the stored events inventory carries, and only
        in events that name that identity as their signer. The materialized posts, lines and
        files stay as they are; only the signed copy is in question. This
        node's own content is never in `events` and so never swept.
        """
        own = self.identity.fingerprint
        identities = {**self.introduced, **self.peers}
        names = identities if only is None else {only: identities[only]} if only in identities else {}
        newly: dict[str, list[nacl.signing.VerifyKey]] = {}
        acceptable: dict[str, list[nacl.signing.VerifyKey]] = {}
        for fingerprint, record in names.items():
            if fingerprint == own:
                continue
            # Review of #1034: what was seen last time is checked before any
            # signature is, so a hello that changes nothing costs nothing for
            # this or any other identity.
            transitions = record.transitions
            seen = (len(transitions), transitions[-1].content_id if transitions else None)
            if self._chain_seen.get(fingerprint) == seen:
                continue
            self._chain_seen[fingerprint] = seen
            if not any(t.payload.get("compromised") is True for t in transitions):
                continue
            try:
                history = operational_key_history(
                    transitions, root_verify_key=record.root_verify_key,
                    subject_fingerprint=fingerprint, purpose="signing",
                )
                acceptable_b64 = verifying_operational_keys(
                    transitions, root_verify_key=record.root_verify_key,
                    subject_fingerprint=fingerprint, purpose="signing",
                )
            except Exception:  # noqa: BLE001 -- a chain that does not resolve has nothing to sweep
                continue
            new_keys = [r.key_b64 for r in history
                        if r.status == "compromised" and (fingerprint, r.key_b64) not in self.compromise_swept]
            if not new_keys:
                continue
            self.compromise_swept.update((fingerprint, key) for key in new_keys)
            newly[fingerprint] = _verify_keys(new_keys)
            acceptable[fingerprint] = _verify_keys(acceptable_b64)
        if not newly:
            return 0
        found = 0
        for content_id, raw in list(self.events.items()):
            if content_id in self.stale_copies:
                continue
            try:
                if raw["envelope"]["object_type"] not in REFETCHABLE_OBJECT_TYPES:
                    continue
                # Review of #1034: only the event's own signer's keys are
                # tried. A chain is any root's to write, and nothing stops one
                # node authorizing another's public key and then calling it
                # compromised; tested against every identity, that would have
                # marked the other node's content stale. Its own signer's chain
                # is the only one that can speak for it.
                signers = [fp for fp in self._signers_of(raw) if fp in newly]
                if not signers:
                    continue
                message = canonical_bytes(raw["envelope"])
                signature = base64.b64decode(raw["signature"])
            except Exception:  # noqa: BLE001 -- unvalidated input already on file
                continue
            for fingerprint in signers:
                if not any(verify_signature(key, message, signature) for key in newly[fingerprint]):
                    continue
                if any(verify_signature(key, message, signature) for key in acceptable[fingerprint]):
                    continue
                self.known_event_ids.discard(content_id)
                self.stale_copies[content_id] = fingerprint
                self.stale_marks_pending[content_id] = fingerprint
                found += 1
                break
        return found

    def _take_fresh_copy(self, raw: dict) -> bool:
        """Whether `raw` is an event this node holds only a stale copy of
        (issue #672); if it is a fresh copy, it replaces the stale one.

        The content ID covers the envelope and not the signature, so the same
        ID means the same event. A copy that verifies under a key its signer
        still stands behind replaces the stale one; any other copy of it -- a
        second stale one, from a carrier that has not heard yet -- is dropped,
        as the stale one would be refused if it came new.
        """
        try:
            content_id = event_content_id(raw["envelope"])
        except Exception:  # noqa: BLE001 -- left for the branches to refuse
            return False
        signer = self.stale_copies.get(content_id)
        if signer is None:
            return False
        record = self.known_identity(signer)
        try:
            keys = _verify_keys(verifying_operational_keys(
                record.transitions, root_verify_key=record.root_verify_key,
                subject_fingerprint=signer, purpose="signing",
            )) if record is not None else []
            message = canonical_bytes(raw["envelope"])
            signature = base64.b64decode(raw["signature"])
        except Exception:  # noqa: BLE001 -- unvalidated input
            return True
        if not any(verify_signature(key, message, signature) for key in keys):
            return True
        del self.stale_copies[content_id]
        self.stale_marks_pending.pop(content_id, None)
        self.known_event_ids.add(content_id)
        self.events[content_id] = raw
        self.refreshed_pending[content_id] = raw
        return True

    def build_peer_list(self) -> PeerListMessage:
        """This node's own currently-verified peers' endpoint
        descriptors, to share with a directly-connected peer (design
        doc §12's "signed peer-list exchange"). Only ever
        drawn from `self.peers` (each one verified via a real completed
        hello) -- never re-shares a candidate this node itself learned
        secondhand, so a claim's provenance never grows past one hop of
        "someone I've actually talked to vouches this address is worth
        trying.\"

        At most `_MAX_PEER_LIST_ENTRIES_PER_REQUEST` of them, the most recently
        signed first (issue #703): a receiver refuses a longer list outright, so
        a node that had met more peers than that sent every requester a list it
        would reject. The freshest descriptors are the ones most worth dialing.
        """
        descriptors = sorted(
            (peer.descriptor for peer in self.peer_directory.peers.values()),
            key=lambda descriptor: str(descriptor.payload.get("created_at", "")),
            reverse=True,
        )
        return PeerListMessage(descriptors=tuple(descriptors[:_MAX_PEER_LIST_ENTRIES_PER_REQUEST]))

    def handle_peer_list(self, sender_fingerprint: str, message: PeerListMessage) -> list[str]:
        """
        Record candidate addresses shared by `sender_fingerprint`, who
        must already be a completed peer (same "no relay from a
        stranger" boundary `handle_events` enforces). Returns the
        fingerprints newly recorded or refreshed, purely informational.

        **Nothing here is cryptographically verified against a resolved
        signing key, deliberately** -- a descriptor's own signature
        can't be checked without that subject's root key/transition
        chain, which this node doesn't have for a stranger yet -- "a
        weak prior worth trying, not trusting outright." Real trust
        only ever happens once this node dials a
        candidate directly and completes its own hello with it, the
        same self-authenticating process any first contact already
        goes through.

        Skips: this node's own fingerprint; any fingerprint already a
        verified peer (nothing gained from a secondhand claim about
        someone already directly known -- `handle_hello` is the only
        path that ever populates `self.peers`); a stale descriptor
        (older `created_at` than a candidate already on file for the
        same fingerprint); and, once `_MAX_CANDIDATE_DESCRIPTORS` is
        reached, any fingerprint not already present (refreshing an
        existing candidate's own descriptor is still allowed past the
        cap, adding a brand new one is not).
        """
        if sender_fingerprint not in self.peers:
            raise LinkProtocolError(
                f"received a peer list from {sender_fingerprint}, which has no completed hello"
            )
        if len(message.descriptors) > _MAX_PEER_LIST_ENTRIES_PER_REQUEST:
            raise LinkProtocolError(
                f"peer list from {sender_fingerprint} carries "
                f"{len(message.descriptors)} descriptors, more than the "
                f"{_MAX_PEER_LIST_ENTRIES_PER_REQUEST} this node accepts in one request -- refusing"
            )

        recorded: list[str] = []
        for descriptor in message.descriptors:
            candidate_fingerprint = descriptor.payload.get("subject_fingerprint")
            if candidate_fingerprint is None:
                continue
            if candidate_fingerprint == self.identity.fingerprint:
                continue
            if candidate_fingerprint in self.peers:
                # Issue #270: a known peer's descriptor *can* be refreshed
                # secondhand -- an outgoing-only peer never re-hellos this
                # node directly, yet its advertised live relays change.
                # Unlike a stranger's, this descriptor is verifiable: the
                # peer's current signing key is on file, so a newer,
                # correctly signed descriptor replaces the record exactly
                # as a repeated hello would; anything else is ignored.
                if self._refresh_known_peer_descriptor(candidate_fingerprint, descriptor):
                    recorded.append(candidate_fingerprint)
                continue
            if candidate_fingerprint in self.introduced:
                # Issue #700: the same for a node known only by introduction,
                # whose signing key is on file just as a peer's is. Its record
                # was otherwise refreshed at most hourly, so a reporter that
                # had just gained a relay stayed "cannot be dialed" for up to
                # an hour while the answer sat among the candidates. Recorded
                # as a candidate as well, below, as before.
                if self._refresh_known_peer_descriptor(candidate_fingerprint, descriptor, introduced=True):
                    recorded.append(candidate_fingerprint)
            if self.peer_directory.record_candidate(
                candidate_fingerprint, descriptor, max_candidates=_MAX_CANDIDATE_DESCRIPTORS
            ):
                recorded.append(candidate_fingerprint)
        return recorded

    def _refresh_known_peer_descriptor(
        self, fingerprint: str, descriptor: EndpointDescriptor, *, introduced: bool = False
    ) -> bool:
        records = self.introduced if introduced else self.peers
        peer = records[fingerprint]
        if str(descriptor.payload.get("created_at", "")) <= str(peer.descriptor.payload.get("created_at", "")):
            return False
        try:
            # Same gate a repeated hello gets: a descriptor from a later
            # protocol is refused at the version boundary, never persisted
            # and re-advertised by a node that does not understand it.
            self._check_protocol_version(descriptor.envelope, kind="endpoint_descriptor", sender_fingerprint=fingerprint)
            signing_verify_key = self._resolve_sender_signing_key(peer, fingerprint, "peer-list descriptor")
        except (LinkProtocolError, NodeIdentityError):
            return False
        if not verify_endpoint_descriptor(descriptor, signing_verify_key):
            return False
        from netbbs.link.node_profiles import profile_claims_are_canonical
        if not profile_claims_are_canonical(descriptor.payload):
            return False
        records[fingerprint] = PeerRecord(
            fingerprint=peer.fingerprint, root_public_key=peer.root_public_key,
            transitions=peer.transitions, descriptor=descriptor,
        )
        return True

    def handle_relay_consent_request(self, sender_fingerprint: str, request: RelayConsentRequest) -> None:
        """
        Verify an incoming `relay_consent_request` (design doc §12,
        issue #58) from `sender_fingerprint`, who must already
        be a completed peer -- the same "no relay from a stranger"
        boundary every other acceptance rule in this module applies,
        satisfied here by the mutual hello a candidate relay and a
        prospective requester must have already exchanged before either
        one calls this (a hello is mutual by construction -- see
        `handle_hello`).

        Raises `LinkProtocolError` if anything doesn't check out.
        **Deliberately does not decide accept/decline, and does not
        touch `relaying_for`** -- a resource-cap/opt-out check needs
        config this pure/in-memory layer doesn't have (module docstring:
        transport-agnostic, no idea about deployment). The caller
        (`netbbs.link.transport`'s `/relay-consent` route handler) makes
        that policy call and records its own outcome into `relaying_for`
        directly once this method returns without raising.
        """
        if sender_fingerprint not in self.peers:
            raise LinkProtocolError(
                f"received a relay_consent_request from {sender_fingerprint}, which has no "
                "completed hello -- refusing (no relay from a stranger yet)"
            )
        sender = self.peers[sender_fingerprint]

        if request.payload.get("requester_fingerprint") != sender_fingerprint:
            raise LinkProtocolError(
                f"{sender_fingerprint} sent a relay_consent_request claiming a different "
                f"requester_fingerprint ({request.payload.get('requester_fingerprint')!r}) -- refusing"
            )
        if request.payload.get("relay_fingerprint") != self.identity.fingerprint:
            raise LinkProtocolError(
                f"relay_consent_request from {sender_fingerprint} names a different relay "
                f"({request.payload.get('relay_fingerprint')!r}), not this node "
                f"({self.identity.fingerprint!r}) -- refusing"
            )

        signing_verify_key = self._resolve_sender_signing_key(sender, sender_fingerprint, "relay_consent_request")
        if not verify_relay_consent_request(request, signing_verify_key):
            raise LinkProtocolError(
                f"relay_consent_request from {sender_fingerprint} does not verify against its "
                "current signing key"
            )

    def handle_relay_consent_response(
        self, sender_fingerprint: str, response: RelayConsentResponse, *, original_request: RelayConsentRequest
    ) -> None:
        """
        Verify an incoming `relay_consent_response` from `sender_
        fingerprint` (the candidate relay this node itself asked),
        answering `original_request` -- the caller's own still-
        outstanding request it's tracking in `pending_own_relay_
        requests` (the same cross-check discipline `_resolve_own_link_
        message` applies to a message acknowledgement: a reply is only
        meaningful about something this node itself actually sent, not
        an arbitrary content_id a peer could otherwise name).

        Raises `LinkProtocolError` if anything doesn't check out.
        **Deliberately does not touch `relays_serving_me`** -- same
        "verify here, mutate there" split as `handle_relay_consent_
        request`; the caller applies `response.payload["accepted"]`
        after this returns without raising.
        """
        if sender_fingerprint not in self.peers:
            raise LinkProtocolError(
                f"received a relay_consent_response from {sender_fingerprint}, which has no "
                "completed hello -- refusing (no relay from a stranger yet)"
            )
        sender = self.peers[sender_fingerprint]

        if response.payload.get("relay_fingerprint") != sender_fingerprint:
            raise LinkProtocolError(
                f"{sender_fingerprint} sent a relay_consent_response claiming a different "
                f"relay_fingerprint ({response.payload.get('relay_fingerprint')!r}) -- refusing"
            )
        if response.payload.get("relay_fingerprint") != original_request.payload.get("relay_fingerprint"):
            # Catches a *different*, also-completed peer answering on
            # behalf of whoever the outstanding request actually named --
            # the content_id match alone doesn't rule this out, since
            # nothing above ties "who answered" back to "who was asked"
            # except this explicit cross-check.
            raise LinkProtocolError(
                f"{sender_fingerprint} answered a relay_consent_request that was addressed to "
                f"a different relay ({original_request.payload.get('relay_fingerprint')!r}) -- refusing"
            )
        if response.payload.get("requester_fingerprint") != self.identity.fingerprint:
            raise LinkProtocolError(
                f"relay_consent_response from {sender_fingerprint} names a different requester "
                f"({response.payload.get('requester_fingerprint')!r}), not this node "
                f"({self.identity.fingerprint!r}) -- refusing"
            )
        if response.payload.get("request_content_id") != original_request.content_id:
            raise LinkProtocolError(
                f"relay_consent_response from {sender_fingerprint} answers "
                f"{response.payload.get('request_content_id')!r}, not the outstanding request "
                f"({original_request.content_id!r}) -- refusing"
            )

        signing_verify_key = self._resolve_sender_signing_key(sender, sender_fingerprint, "relay_consent_response")
        if not verify_relay_consent_response(response, signing_verify_key):
            raise LinkProtocolError(
                f"relay_consent_response from {sender_fingerprint} does not verify against its "
                "current signing key"
            )

    def handle_inventory_request(
        self,
        sender_fingerprint: str,
        request: InventoryRequest,
        *,
        now_iso: str | None = None,
    ) -> None:
        """
        Issues #106/#124: authenticate an inventory requester before allowing
        the empty-request discovery issue #94 correctly added. Mirrors
        `handle_relay_consent_request`'s own three-part check exactly:
        the sender must already be a completed peer (the same "no pull
        from a stranger" boundary `handle_events`/`handle_peer_list`
        already enforce), the signed `requester_fingerprint` inside the
        request must actually match `sender_fingerprint` (so a completed
        peer can't enumerate on some *other* peer's behalf), and the
        signature must verify against the sender's current resolved
        signing key -- proving current possession of that identity, not
        merely a previously-observed, publicly-discoverable fingerprint
        (see `InventoryRequest`'s own docstring for the full history of
        why this replaced the pre-#106 "no signature needed" reasoning).
        The signed responder must be this node, the timestamp must lie
        within the bounded skew window, and the requester's nonce must
        not have been accepted recently.

        Raises `LinkProtocolError` if anything doesn't check out. The
        caller (`netbbs.link.transport`'s `/inventory` route handler)
        turns that into an outright refusal, never partial/degraded
        disclosure -- there is no "authenticated enough to get *some*
        answer" tier here, matching every other pull/push route's own
        all-or-nothing verification outcome.
        """
        if sender_fingerprint not in self.peers:
            raise LinkProtocolError(
                f"received an inventory_request from {sender_fingerprint}, which has no "
                "completed hello -- refusing (no pull from a stranger)"
            )
        sender = self.peers[sender_fingerprint]

        if request.requester_fingerprint != sender_fingerprint:
            raise LinkProtocolError(
                f"{sender_fingerprint} sent an inventory_request claiming a different "
                f"requester_fingerprint ({request.requester_fingerprint!r}) -- refusing"
            )

        if request.responder_fingerprint != self.identity.fingerprint:
            raise LinkProtocolError(
                f"inventory_request from {sender_fingerprint} is addressed to "
                f"{request.responder_fingerprint!r}, not this node "
                f"({self.identity.fingerprint!r}) -- refusing"
            )

        signing_verify_key = self._resolve_sender_signing_key(sender, sender_fingerprint, "inventory_request")
        if not verify_inventory_request(
            requester_fingerprint=request.requester_fingerprint,
            responder_fingerprint=request.responder_fingerprint,
            created_at=request.created_at,
            nonce=request.nonce,
            boards=request.boards,
            channels=request.channels,
            file_areas=request.file_areas,
            signature=request.signature,
            signing_verify_key=signing_verify_key,
            not_carried=request.not_carried,
            page=request.page,
            communities=request.communities,
        ):
            raise LinkProtocolError(
                f"inventory_request from {sender_fingerprint} does not verify against its "
                "current signing key"
            )

        if len(request.nonce) != 32 or any(character not in hexdigits for character in request.nonce):
            raise LinkProtocolError(
                f"inventory_request from {sender_fingerprint} has an invalid nonce -- refusing"
            )

        received_at = _parse_aware_timestamp(now_iso or utc_now_iso(), field_name="current time")
        created_at = _parse_aware_timestamp(
            request.created_at, field_name="inventory_request.created_at"
        )
        age_seconds = (received_at - created_at).total_seconds()
        if abs(age_seconds) > _INVENTORY_REQUEST_FRESHNESS_SECONDS:
            raise LinkProtocolError(
                f"inventory_request from {sender_fingerprint} is outside the "
                f"{_INVENTORY_REQUEST_FRESHNESS_SECONDS}-second freshness window -- refusing"
            )

        replay_cutoff = received_at.timestamp() - _INVENTORY_REQUEST_FRESHNESS_SECONDS
        for key, seen_at in list(self.inventory_requests.seen_nonces.items()):
            if seen_at.timestamp() < replay_cutoff:
                self.inventory_requests.seen_nonces.pop(key, None)

        replay_key = (sender_fingerprint, request.nonce)
        if replay_key in self.inventory_requests.seen_nonces:
            raise LinkProtocolError(
                f"inventory_request from {sender_fingerprint} reuses a recent nonce -- refusing"
            )

        while len(self.inventory_requests.seen_nonces) >= _MAX_SEEN_INVENTORY_REQUEST_NONCES:
            oldest_key = next(iter(self.inventory_requests.seen_nonces))
            self.inventory_requests.seen_nonces.pop(oldest_key)
        self.inventory_requests.seen_nonces[replay_key] = received_at

    def handle_trust_pull_request(
        self,
        sender_fingerprint: str,
        request: TrustPullRequest,
        *,
        now_iso: str | None = None,
    ) -> None:
        """Authenticate one explicit, replay-bounded trust subscription pull."""
        if sender_fingerprint not in self.peers:
            raise LinkProtocolError("refusing trust pull from a peer without a completed hello")
        if request.requester_fingerprint != sender_fingerprint:
            raise LinkProtocolError("trust pull requester does not match the wire peer")
        if request.responder_fingerprint != self.identity.fingerprint:
            raise LinkProtocolError("trust pull is addressed to a different responder")
        verify_key = self._resolve_sender_signing_key(
            self.peers[sender_fingerprint], sender_fingerprint, "trust_pull_request"
        )
        if not request.verifies(verify_key):
            raise LinkProtocolError("trust pull signature does not verify")
        received_at = _parse_aware_timestamp(now_iso or utc_now_iso(), field_name="current time")
        created_at = _parse_aware_timestamp(request.created_at, field_name="trust_pull_request.created_at")
        if abs((received_at - created_at).total_seconds()) > _TRUST_PULL_FRESHNESS_SECONDS:
            raise LinkProtocolError("trust pull is outside the five-minute freshness window")
        cutoff = received_at.timestamp() - _TRUST_PULL_FRESHNESS_SECONDS
        seen = self.trust_pull_requests.seen_nonces
        for key, seen_at in list(seen.items()):
            if seen_at.timestamp() < cutoff:
                seen.pop(key, None)
        replay_key = (sender_fingerprint, request.nonce)
        if replay_key in seen:
            raise LinkProtocolError("trust pull reuses a recent nonce")
        while len(seen) >= _MAX_SEEN_TRUST_PULL_NONCES:
            seen.pop(next(iter(seen)))
        seen[replay_key] = received_at

    def handle_trust_deposit(
        self, sender_fingerprint: str, authorization: "InventoryRequest", raw_objects: object
    ) -> tuple[list, int, str | None]:
        """Authenticate a deposit of a node's own trust objects (issue #627).

        Returns the objects that verify, the number that do not, and the
        content ID of the last object *sent*, kept or not: that is what the
        depositor will say its next deposit continues from, so it is what this
        node has to remember, or a page ending in an object an earlier key
        signed would read as lost on every pass. The
        sender must be a completed peer this node has agreed to relay for:
        relay consent (§8.5) is the existing opt-in and the existing cap on
        whom this node holds things for. `authorization` is the signed, fresh,
        replay-bounded envelope the file route also borrows. The objects are
        issuer-signed and would verify whoever sent them, but the *order* they
        are stored in is the order subscribers read them in, and a third party
        replaying a withdrawn vouch ahead of its revocation would bring it
        back to life. Only the issuer may deposit, so only the issuer orders.

        An object that does not verify under the sender's *current* key is
        counted and left out, not refused: an issuer's own store keeps what
        its earlier keys signed, nobody holding its current key can use those,
        and it re-signs what still matters when it rotates.
        """
        from netbbs.link.trust_wire import (
            MAX_TRUST_OBJECTS_PER_RESPONSE, SignedTrustObject, TrustPayloadError,
            TrustSignatureError, TrustWireError,
        )

        if sender_fingerprint not in self.relaying_for:
            raise LinkProtocolError(
                f"this node does not relay for {sender_fingerprint}, and carries trust objects "
                "only for nodes it relays for"
            )
        self.handle_inventory_request(sender_fingerprint, authorization)
        if authorization.boards or authorization.channels or authorization.file_areas:
            raise LinkProtocolError("trust deposit authorization must carry an empty inventory")
        if not isinstance(raw_objects, list) or len(raw_objects) > MAX_TRUST_OBJECTS_PER_RESPONSE:
            raise LinkProtocolError(
                f"a trust deposit is a list of at most {MAX_TRUST_OBJECTS_PER_RESPONSE} objects"
            )
        verify_key = self.resolve_peer_signing_key(sender_fingerprint, "trust deposit")
        verified = []
        unverifiable = 0
        last_sent: str | None = None
        if raw_objects:
            try:
                last_sent = event_content_id(raw_objects[-1]["envelope"])
            except Exception as exc:  # noqa: BLE001 -- unvalidated input
                raise LinkProtocolError(f"malformed trust object in deposit: {exc}") from exc
        for raw in raw_objects:
            try:
                obj = SignedTrustObject.from_dict(raw, issuer_verify_key=verify_key)
            except TrustSignatureError:
                unverifiable += 1
                continue
            except TrustPayloadError:
                # Authentic, and not something this release understands: a
                # newer issuer's object type or version. A carrier has no use
                # for the payload, and refusing would stop that issuer's
                # deposits at this object for as long as this relay stays on
                # its version. Carried as it is; a subscriber that
                # understands it is who it is for.
                obj = SignedTrustObject(
                    envelope=raw["envelope"], signature=base64.b64decode(raw["signature"])
                )
            except TrustWireError as exc:
                raise LinkProtocolError(f"malformed trust object in deposit: {exc}") from exc
            payload = obj.envelope.get("payload")
            if not isinstance(payload, dict) or payload.get("issuer_fingerprint") != sender_fingerprint:
                raise LinkProtocolError("a node may deposit only the trust objects it issued itself")
            verified.append(obj)
        return verified, unverifiable, last_sent

    def handle_identity_request(
        self,
        sender_fingerprint: str,
        request: IdentityRequest,
        *,
        now_iso: str | None = None,
    ) -> None:
        """Authenticate one request for third nodes' hello bundles (issue #630).

        The same checks every other pull makes, for the same reasons: a
        completed hello with the requester, the signed requester matching the
        wire peer, this node named as responder, a signature under the
        requester's current key, a five-minute freshness window, and a bounded
        nonce cache. What is being asked for is public-key material and a
        descriptor this node already shares in its peer list, but who may ask
        is still "someone this node has met", like everything else.
        """
        if sender_fingerprint not in self.peers:
            raise LinkProtocolError(
                "refusing an identity request from a peer without a completed hello"
            )
        if request.requester_fingerprint != sender_fingerprint:
            raise LinkProtocolError("identity request requester does not match the wire peer")
        if request.responder_fingerprint != self.identity.fingerprint:
            raise LinkProtocolError("identity request is addressed to a different responder")
        verify_key = self._resolve_sender_signing_key(
            self.peers[sender_fingerprint], sender_fingerprint, "identity_request"
        )
        if not request.verifies(verify_key):
            raise LinkProtocolError("identity request signature does not verify")
        received_at = _parse_aware_timestamp(now_iso or utc_now_iso(), field_name="current time")
        created_at = _parse_aware_timestamp(
            request.created_at, field_name="identity_request.created_at"
        )
        if abs((received_at - created_at).total_seconds()) > _TRUST_PULL_FRESHNESS_SECONDS:
            raise LinkProtocolError(
                "identity request is outside the five-minute freshness window"
            )
        cutoff = received_at.timestamp() - _TRUST_PULL_FRESHNESS_SECONDS
        seen = self.identity_requests.seen_nonces
        for key, seen_at in list(seen.items()):
            if seen_at.timestamp() < cutoff:
                seen.pop(key, None)
        replay_key = (sender_fingerprint, request.nonce)
        if replay_key in seen:
            raise LinkProtocolError("identity request reuses a recent nonce")
        while len(seen) >= _MAX_SEEN_TRUST_PULL_NONCES:
            seen.pop(next(iter(seen)))
        seen[replay_key] = received_at

    def _resource_origin(self, resource: tuple[str, str] | None) -> str | None:
        """The node currently authoritative for a carried resource, if this node knows it."""
        if resource is None:
            return None
        kind, resource_id = resource
        if kind == "boards":
            return self.current_board_origin(resource_id) if resource_id in self.boards else None
        if kind == "communities":
            genesis = self.communities.get(resource_id)
            origin = genesis.payload.get("origin_fingerprint") if genesis is not None else None
            return origin if isinstance(origin, str) and origin else None
        if kind == "channels":
            return self.current_channel_origin(resource_id) if resource_id in self.channels else None
        genesis = self.file_areas.get(resource_id)
        origin = genesis.payload.get("origin_fingerprint") if genesis is not None else None
        return origin if isinstance(origin, str) and origin else None

    def build_identity_response(self, subjects: tuple[str, ...]) -> list[dict]:
        """The hello bundles this node holds for `subjects`, among the nodes whose
        content it recently served (`note_served_signers`); the rest are simply absent.

        Peers and introduced identities alike. The peer list shares only what
        this node learned first-hand, because a secondhand *address* is a
        weaker claim the further it travels. A bundle is not a claim: it
        verifies against itself or it does not, so how this node came by it
        changes nothing for the requester, and refusing to pass on an
        introduced one would only break a board carried across two hops.
        """
        bundles: list[dict] = []
        for fingerprint in subjects:
            # Also for a node this one relays for (issue #627): it chose this
            # node to be reached through and publishes that in its own
            # descriptor, and a subscriber to what it deposits here has to be
            # able to learn who it is.
            answerable = fingerprint in self.served_signers or fingerprint in self.relaying_for
            record = self.known_identity(fingerprint) if answerable else None
            if record is None:
                continue
            bundles.append(
                HelloMessage(
                    root_public_key=record.root_public_key,
                    transitions=_signing_transitions(record.transitions, record.fingerprint),
                    descriptor=record.descriptor,
                ).to_dict()
            )
        return bundles

    def resolve_peer_signing_key(
        self, fingerprint: str, kind: str = "signed object"
    ) -> nacl.signing.VerifyKey:
        """Resolve a completed peer's current operational signing key."""
        if fingerprint not in self.peers:
            raise LinkProtocolError(f"unknown issuer {fingerprint}")
        return self._resolve_sender_signing_key(self.peers[fingerprint], fingerprint, kind)

    def resolve_known_signing_key(
        self, fingerprint: str, kind: str = "signed object"
    ) -> nacl.signing.VerifyKey:
        """The current signing key of a node this one can verify: a peer, or one
        known by introduction (issue #627).

        For checking a signature on something that node issued and a third
        party delivered, which is all a trust object fetched from a carrier is.
        Anything that authenticates a *wire peer* keeps using
        `resolve_peer_signing_key`.
        """
        record = self.known_identity(fingerprint)
        if record is None:
            raise LinkProtocolError(f"unknown issuer {fingerprint}")
        return self._resolve_sender_signing_key(record, fingerprint, kind)

    def resolve_known_superseded_signing_keys(self, fingerprint: str) -> list[nacl.signing.VerifyKey]:
        """`resolve_peer_superseded_signing_keys`, for a peer or an introduced node."""
        record = self.known_identity(fingerprint)
        if record is None:
            raise LinkProtocolError(f"unknown issuer {fingerprint}")
        return self._superseded_signing_keys(record)

    def resolve_peer_superseded_signing_keys(self, fingerprint: str) -> list[nacl.signing.VerifyKey]:
        """The signing keys a completed peer used before its current one.

        For the trust pull (issue #589): an issuer's stream keeps what its
        previous keys signed, and a subscriber has to be able to recognize
        such an object as permanently unverifiable rather than as one signed
        by a key it has not learned yet.
        """
        if fingerprint not in self.peers:
            raise LinkProtocolError(f"unknown issuer {fingerprint}")
        return self._superseded_signing_keys(self.peers[fingerprint])

    def _superseded_signing_keys(self, peer: "PeerRecord") -> list[nacl.signing.VerifyKey]:
        fingerprint = peer.fingerprint
        keys: list[nacl.signing.VerifyKey] = []
        for key in superseded_operational_keys(
            peer.transitions, root_verify_key=peer.root_verify_key,
            subject_fingerprint=fingerprint, purpose="signing",
        ):
            # Nothing before this ever decoded a *historical* key: hello and
            # gossiped transitions only decode the current one. A root-signed
            # chain may therefore carry an old entry that is not a key at all,
            # and such an entry simply cannot have signed anything.
            try:
                keys.append(nacl.signing.VerifyKey(base64.b64decode(key, validate=True)))
            except Exception:  # noqa: BLE001 -- binascii.Error, nacl's ValueError/TypeError
                continue
        return keys

    def _check_protocol_version(self, envelope: dict, *, kind: str, sender_fingerprint: str | None = None) -> None:
        """
        Design doc §13.11, issue #60: every canonical envelope already
        carries `netbbs_protocol` (`build_envelope`) -- this
        was the first thing anywhere in this codebase to actually read
        it back on receipt. Exact match only, never a supported range:
        there is nothing to be forward/backward-compatible *with* yet,
        since `NETBBS_PROTOCOL_VERSION` has only ever been `1` -- the
        point of this check is having a real, tested gate in place
        *before* a version 2 ever exists, not guessing at compatibility
        rules for a wire change nobody has designed. Called once per
        envelope at `handle_events`' own single object_type-extraction
        point (covering all nine event types from one call site) and
        against `handle_hello`'s own embedded transitions/descriptor
        envelopes -- never duplicated per object type.
        """
        version = envelope.get("netbbs_protocol")
        if version != NETBBS_PROTOCOL_VERSION:
            source = f"{sender_fingerprint} sent" if sender_fingerprint is not None else "received"
            raise LinkProtocolError(
                f"{source} a {kind} with netbbs_protocol={version!r}, this node only "
                f"understands {NETBBS_PROTOCOL_VERSION!r} -- refusing rather than risk "
                "misinterpreting an incompatible payload shape"
            )

    def _resolve_sender_signing_key(self, sender: "PeerRecord", sender_fingerprint: str, kind: str) -> nacl.signing.VerifyKey:
        """Shared by the `board_genesis`/`board_post` branches below:
        resolve `sender`'s *current* signing key from its own tracked
        transition chain — the same verification shape `handle_hello`
        already uses for a descriptor, applied here to a gossiped
        event instead."""
        self._last_key_resolved_for = sender_fingerprint
        signing_key_b64 = resolve_current_operational_key(
            sender.transitions,
            root_verify_key=sender.root_verify_key,
            subject_fingerprint=sender_fingerprint,
            purpose="signing",
        )
        if signing_key_b64 is None:
            raise LinkProtocolError(f"rejected {kind} from {sender_fingerprint}: no currently-authorized signing key")
        return nacl.signing.VerifyKey(base64.b64decode(signing_key_b64))

    def is_signed_letter_from(self, raw: dict, sender_fingerprint: str) -> bool:
        """Whether `raw` is a `link_message` its claimed home node, a peer
        this node has met, really signed -- checked without accepting it.

        For a refusal worth recording (issue #820): a push names its sender
        only in its URL, so a letter refused before `handle_events` verified
        it proves nothing about who sent it until this says so. Any failure
        is `False`; nothing here raises."""
        sender = self.peers.get(sender_fingerprint)
        if sender is None:
            return False
        try:
            message = LinkMessage.from_dict(raw)
            if message.payload["sender"]["home_node_fingerprint"] != sender_fingerprint:
                return False
            keys = self._resolve_sender_content_keys(sender, sender_fingerprint, "link_message")
            return any(verify_link_message(message, key) for key in keys)
        except Exception:  # noqa: BLE001 -- unverified input
            return False

    def _resolve_sender_content_keys(
        self, sender: "PeerRecord", sender_fingerprint: str, kind: str
    ) -> list[nacl.signing.VerifyKey]:
        """Every key a signature on `sender`'s long-lived content may verify
        under (issue #624): the current one, then each key its chain retired
        without calling it compromised (`verifying_operational_keys`).

        Only for events -- a post, a genesis, a descriptor, a message. A
        board created last year was signed by last year's key, and a peer
        joining that board today must still accept it or a routine rotation
        would cut every new subscriber off from the node's past. Requests,
        hellos and trust objects keep `_resolve_sender_signing_key`: those
        are signed fresh or re-issued on rotation, so an old key there is
        either a replay or a stale copy.
        """
        self._last_key_resolved_for = sender_fingerprint
        keys = verifying_operational_keys(
            sender.transitions,
            root_verify_key=sender.root_verify_key,
            subject_fingerprint=sender_fingerprint,
            purpose="signing",
        )
        if not keys or keys[0] != resolve_current_operational_key(
            sender.transitions, root_verify_key=sender.root_verify_key,
            subject_fingerprint=sender_fingerprint, purpose="signing",
        ):
            raise LinkProtocolError(f"rejected {kind} from {sender_fingerprint}: no currently-authorized signing key")
        # A key in a peer's chain is root-signed but never checked to be a
        # key at all; one that is not must refuse the event, not escape as a
        # decode error past every caller that catches only protocol errors.
        resolved: list[nacl.signing.VerifyKey] = []
        for key in keys:
            try:
                resolved.append(nacl.signing.VerifyKey(base64.b64decode(key)))
            except Exception:  # noqa: BLE001 -- unvalidated input, see _superseded_signing_keys
                continue
        return resolved

    def _check_board_post_content_size(self, payload: dict, sender_fingerprint: str, kind: str) -> None:
        """Shared by the `board_post`/`board_post_edit` branches below
        (design doc §13.9, issue #60's third operational slice): neither
        had any size validation on receive before this, unlike a locally
        created post (`netbbs.boards.posts.create_post`'s own `MAX_
        SUBJECT_BYTES`/`MAX_BODY_BYTES` check) -- a peer could push an
        arbitrarily large signed post and this node would verify,
        accept, and persist the full envelope regardless of size."""
        subject_bytes = len(payload.get("subject", "").encode("utf-8"))
        if subject_bytes > _MAX_BOARD_POST_SUBJECT_BYTES:
            raise LinkProtocolError(
                f"{sender_fingerprint} sent a {kind} with a {subject_bytes}-byte subject, more "
                f"than the {_MAX_BOARD_POST_SUBJECT_BYTES} bytes this node accepts -- refusing"
            )
        body_bytes = len(payload.get("body", "").encode("utf-8"))
        if body_bytes > _MAX_BOARD_POST_BODY_BYTES:
            raise LinkProtocolError(
                f"{sender_fingerprint} sent a {kind} with a {body_bytes}-byte body, more than "
                f"the {_MAX_BOARD_POST_BODY_BYTES} bytes this node accepts -- refusing"
            )
        if "poll" in payload:
            # Issue #1299: a poll travels inside its post; a malformed one is
            # shown as a plain post, an oversized one is refused here.
            poll_bytes = len(json.dumps(payload["poll"]).encode("utf-8"))
            if poll_bytes > _MAX_BOARD_POLL_FIELD_BYTES:
                raise LinkProtocolError(
                    f"{sender_fingerprint} sent a {kind} with a {poll_bytes}-byte poll, more than "
                    f"the {_MAX_BOARD_POLL_FIELD_BYTES} bytes this node accepts -- refusing"
                )

    def _check_board_poll_vote_shape(self, payload: dict, sender_fingerprint: str) -> None:
        """A `board_poll_vote` names a poll and one to ten distinct answer
        positions, and is dated (issue #1299). Whether those answers exist,
        and how many the poll allows, is judged where the vote is counted."""
        choices = payload.get("choices")
        if (
            not isinstance(payload.get("root_post_id"), str)
            or not isinstance(choices, list)
            or not 1 <= len(choices) <= _MAX_BOARD_POLL_VOTE_CHOICES
            or any(not isinstance(c, int) or isinstance(c, bool) or c < 0 for c in choices)
            or len(set(choices)) != len(choices)
            or not isinstance(payload.get("nonce"), str)
        ):
            raise LinkProtocolError(f"{sender_fingerprint} sent a malformed board_poll_vote -- refusing")
        self._check_readable_date(payload, sender_fingerprint, "board_poll_vote")

    def _check_readable_date(self, payload: dict, sender_fingerprint: str, kind: str) -> None:
        """Every screen that lists a post or file shows its `created_at`, and
        expiry counts from it (issue #1631). Any ISO 8601 spelling will do,
        with an offset or without one, which is read as UTC."""
        try:
            parse_utc_iso(payload.get("created_at"))
        except (TypeError, ValueError) as exc:
            raise UnreadableDate(
                f"{sender_fingerprint} sent a {kind} with an unreadable date -- refusing"
            ) from exc

    def _check_file_descriptor_content_size(self, payload: dict, sender_fingerprint: str) -> None:
        """Design doc §11.2, issue #89: `file_descriptor` has no local
        precedent to validate against at all (see this module's own
        `_MAX_FILE_DESCRIPTOR_*` constants' docstring) -- a peer could
        otherwise push a `file_descriptor` naming an absurdly long
        filename/description, or claiming an absurd `size_bytes`, and
        this node would verify, accept, and persist it regardless."""
        filename_bytes = len(payload.get("filename", "").encode("utf-8"))
        if filename_bytes > _MAX_FILE_DESCRIPTOR_FILENAME_BYTES:
            raise LinkProtocolError(
                f"{sender_fingerprint} sent a file_descriptor with a {filename_bytes}-byte filename, "
                f"more than the {_MAX_FILE_DESCRIPTOR_FILENAME_BYTES} bytes this node accepts -- refusing"
            )
        description_bytes = len(payload.get("description", "").encode("utf-8"))
        if description_bytes > _MAX_FILE_DESCRIPTOR_DESCRIPTION_BYTES:
            raise LinkProtocolError(
                f"{sender_fingerprint} sent a file_descriptor with a {description_bytes}-byte "
                f"description, more than the {_MAX_FILE_DESCRIPTOR_DESCRIPTION_BYTES} bytes this "
                "node accepts -- refusing"
            )
        size_bytes = payload.get("size_bytes")
        if not isinstance(size_bytes, int) or size_bytes < 0:
            raise LinkProtocolError(
                f"{sender_fingerprint} sent a file_descriptor with an invalid size_bytes "
                f"({size_bytes!r}) -- refusing"
            )
        if size_bytes > _MAX_CATALOGUED_FILE_SIZE_BYTES:
            raise LinkProtocolError(
                f"{sender_fingerprint} sent a file_descriptor claiming {size_bytes} bytes, more "
                f"than the {_MAX_CATALOGUED_FILE_SIZE_BYTES} bytes this node accepts -- refusing"
            )

    def _resolve_own_link_message(self, message_content_id: str | None) -> LinkMessage:
        """Shared by the `link_message_accepted`/`link_message_bounced`
        branches below: an acknowledgement is only meaningful about a
        `link_message` this node itself actually originated -- not an
        arbitrary content_id a peer could otherwise use to smuggle an
        acknowledgement for someone else's message past this node's own
        acceptance rules."""
        original_raw = self.events.get(message_content_id)
        if original_raw is None or original_raw["envelope"]["object_type"] != LINK_MESSAGE_OBJECT_TYPE:
            raise LinkProtocolError(
                f"received an acknowledgement for {message_content_id!r}, which is not a "
                "link_message this node knows about -- refusing"
            )
        original_message = LinkMessage.from_dict(original_raw)
        if original_message.payload.get("sender", {}).get("home_node_fingerprint") != self.identity.fingerprint:
            raise LinkProtocolError(
                f"received an acknowledgement for {message_content_id!r}, which this node "
                "did not originate -- refusing"
            )
        return original_message

    def current_board_origin(self, board_id: str) -> str:
        """The fingerprint currently authoritative for `board_id`
        (design doc §13, issue #53) -- `self.board_origin`'s
        override if a transfer has ever completed, else the board's own
        genesis claim. Mirrors `netbbs.link.boards.board_origin_
        fingerprint`'s exact same two-tier resolution, applied here to
        this node's in-memory state instead of a DB row -- both must
        agree, since the DB-side version is this same fact persisted."""
        return self.board_lifecycle.current_origin(
            board_id, self.board_events.boards[board_id].payload["origin_fingerprint"]
        )

    def current_channel_origin(self, channel_id: str) -> str:
        """The node currently authoritative for linked channel `channel_id`:
        the new origin once a transfer completed, else the genesis's (issue
        #1359). Agrees with `netbbs.link.channels.channel_origin_fingerprint`."""
        return self.channel_lifecycle.current_origin(
            channel_id, self.channel_events.channels[channel_id].payload["origin_fingerprint"]
        )

    def _lifecycle_chain(self, board_id: str) -> list[dict]:
        """The lifecycle events on file for `board_id`, newest first: walked
        back from the head through `previous_event_id`, at most
        `_MAX_FORK_SCAN` steps, stopping at the genesis."""
        chain: list[dict] = []
        genesis = self.board_events.genesis_for(board_id)
        cursor = self.board_lifecycle.board_lifecycle_head.get(board_id)
        while cursor is not None and len(chain) < _MAX_FORK_SCAN:
            if genesis is not None and cursor == genesis.content_id:
                break
            raw = self.events.get(cursor)
            if not isinstance(raw, dict):
                break
            chain.append(raw)
            cursor = raw.get("envelope", {}).get("payload", {}).get("previous_event_id")
        return chain

    def _note_chain_fork(self, raw: dict, candidates: list[dict]) -> None:
        """Keep `raw` and an object on file as evidence when one node signed
        both into the same chain slot (issue #589, design doc §12.5).

        Called where a chain refuses an extension that does not follow its
        head. Most such refusals are reordering -- an extension of a head this
        node has not seen yet, which occupies no slot already taken -- and
        note nothing. A different object already in the same slot is a fork;
        it is equivocation only if both verify under one node's keys as this
        node knows them (`reproduce_equivocation`, the same check a receiver
        of the resulting signal makes). Never raises.
        """
        try:
            slot = equivocation_slot(raw)
            if slot is None:
                return
            incoming_id = event_content_id(raw["envelope"])
            # The newest `_MAX_FORK_SCAN`: post and key chains come oldest first,
            # and a fork at a recent slot -- a node restored from a backup -- is
            # the one that matters (review of #1048). The lifecycle chain comes
            # newest first but is already cut to that length.
            for existing in candidates[-_MAX_FORK_SCAN:]:
                if equivocation_slot(existing) != slot or event_content_id(existing["envelope"]) == incoming_id:
                    continue
                self._note_equivocation(existing, raw)
                return
        except Exception:  # noqa: BLE001 -- evidence gathering must never change how the batch is judged
            return

    def _note_equivocation(self, first: dict, second: dict) -> None:
        pair = frozenset({event_content_id(first["envelope"]), event_content_id(second["envelope"])})
        if pair in self._equivocation_pairs_seen or len(self.observed_equivocations) >= _MAX_OBSERVED_EQUIVOCATIONS:
            return
        evidence = build_equivocation_evidence(first, second)
        subject = first["envelope"]["payload"].get("subject_fingerprint")  # a key transition's own node
        candidates = [*([subject] if isinstance(subject, str) else []),
                      *self._signers_of(first), *self._signers_of(second)]
        for signer in dict.fromkeys(candidates):
            if signer == self.identity.fingerprint:
                continue
            record = self.known_identity(signer)
            keys = subject_keys_from_record(record) if record is not None else None
            if keys is not None and reproduce_equivocation(evidence["data"], subject_fingerprint=signer, keys=keys):
                if len(self._equivocation_pairs_seen) >= _MAX_EQUIVOCATION_PAIRS_REMEMBERED:
                    self._equivocation_pairs_seen.clear()
                self._equivocation_pairs_seen.add(pair)
                self.observed_equivocations.append((signer, evidence))
                return

    def current_board_lifecycle_head(self, board_id: str) -> str:
        """The content_id a *new* lifecycle event for `board_id` (an
        offer or an acceptance) must reference as its own `previous_
        event_id` (design doc §13, issue #53) -- the latest
        accepted lifecycle event if one exists, else the board's own
        genesis. Mirrors `netbbs.link.boards._current_lifecycle_head`'s
        own reasoning, applied to this node's in-memory state."""
        return self.board_lifecycle.current_lifecycle_head(board_id, self.board_events.boards[board_id].content_id)

    def handle_events(self, sender_fingerprint: str, raw_events: list[dict]) -> list[str]:
        """
        Accept zero or more incoming signed events from a peer that has
        already completed a hello (see module docstring — a stranger's
        events are refused, not queued/relayed). Returns the
        content_ids of events newly accepted; already-seen ones are
        silently skipped (§7: transport-level dedup is a performance
        optimization, not a safety mechanism -- idempotency for an
        already-applied event does not depend solely on `known_event_
        ids` still holding the entry, see below).

        Recognized `object_type`s: `key_transition`; `board_genesis`/
        `board_post`; `board_post_edit`/`board_post_moderator_edit`/
        `board_post_tombstone` (design doc §9.5, issue #88); `board_
        origin_transfer_offer`/`board_origin_transfer_accepted`/`board_
        closure` (design doc §9.4/§9.5, issues #53/#88); `channel_
        genesis`/`channel_message` (design doc §9.6, issue #87);
        `file_area_genesis`/`file_descriptor` (design doc §11, issue
        #89); and `link_message`/`link_message_accepted`/`link_message_
        bounced` (design doc §13). `board_genesis`/`board_post`/
        `channel_genesis`/`channel_message`/`file_area_genesis`/`file_
        descriptor` have no per-object chain to self-heal against
        (immutable content, nothing to project beyond "does it exist,"
        or one-per-board/channel/area and never resent as a candidate
        extension of anything) -- for these, `known_event_ids` dedup
        alone is what's built so far, which is already correct.

        `board_post_edit`/`board_post_moderator_edit`/`board_post_
        tombstone` all extend the *same* single linear per-root-post
        chain (`self.post_edits`) and get the same chain-membership
        self-heal `key_transition` has. They differ only in
        authorization and terminality: `board_post_edit` requires the
        edit's claimed author to match the root post's own author,
        verified against that author's home node; `board_post_
        moderator_edit`/`board_post_tombstone` carry no author to check
        at all, verified instead against the board's *current origin*
        (`current_board_origin`) -- the local `BoardPermission.EDIT`/
        `DELETE` check that gates *building* either of these two happens
        once, on the origin node, before it's ever signed (see
        `netbbs.link.boards.queue_board_post_moderator_edit_if_linked`/
        `queue_board_post_tombstone_if_linked`). A tombstone is terminal
        for its chain -- once a chain's head is one, no further edit of
        any kind is accepted for that root post (`BoardEventState.is_
        tombstoned`).

        `board_origin_transfer_offer`/`_accepted`/`board_closure` extend
        a *different* per-board chain (`board_lifecycle_head`, starting
        from the board's own genesis) with the same "does previous_
        event_id match the current head" discipline, plus their own
        rules: an offer or a closure is only accepted directly from a
        board's own *current* origin (`current_board_origin`, not
        merely `board_genesis`'s original claim -- a board can change
        hands more than once), an acceptance is only accepted directly
        from that specific offer's own named new origin, with at most
        one outstanding offer tolerated per board at a time (see
        `BoardOriginTransferOffer`'s own docstring for why), and a
        `board_closure` is terminal for the whole board -- once a board
        is closed, no further lifecycle event of any kind (a fresh
        offer, or a second closure) is accepted for it.

        `link_message`/`link_message_accepted`/`link_message_bounced`
        are immutable, single-shot content like `board_post` -- `known_
        event_ids` dedup alone, no chain. Their acceptance rule is
        stricter than any board event's, though: a `link_message` is
        accepted only when `recipient.home_node_fingerprint` names
        *this* node specifically (a point-to-point framing,
        never "anyone carrying this board"); an accepted/bounced
        acknowledgement is accepted only when it references a
        `link_message` this node itself actually originated, from the
        node that message's own recipient names. Mailbox delivery,
        ciphertext decryption, and building the reply acknowledgement
        are deliberately **not** done here -- see this module's own
        docstring on why this layer stays pure/synchronous/in-memory;
        that's `netbbs.link.mail`'s job, called by whichever transport
        handler persists what `handle_events` accepted (the same
        division `LinkServer._handle_events` already applies to board
        events).
        """
        sender = self.peers.get(sender_fingerprint)
        if sender is None:
            raise LinkProtocolError(f"received events from {sender_fingerprint}, which has no completed hello")
        if len(raw_events) > _MAX_EVENTS_PER_REQUEST:
            raise LinkProtocolError(
                f"{sender_fingerprint} sent {len(raw_events)} events in one request, more than "
                f"the {_MAX_EVENTS_PER_REQUEST} this node accepts in one request -- refusing "
                "(design doc §13.9: a genuine backlog still drains over several passes)"
            )

        accepted: list[str] = []
        for raw in raw_events:
            object_type = raw["envelope"]["object_type"]
            self._check_protocol_version(raw["envelope"], kind=object_type, sender_fingerprint=sender_fingerprint)

            if self.stale_copies and self._take_fresh_copy(raw):
                # Issue #672: an event this node holds only a stale copy of.
                # Its projection already exists; only the signature changes.
                continue

            if object_type == KEY_TRANSITION_OBJECT_TYPE:
                transition = KeyTransition.from_dict(raw)
                if transition.content_id in self.known_event_ids:
                    continue

                if any(existing.content_id == transition.content_id for existing in sender.transitions):
                    # Already integrated into sender's own chain
                    # (permanent, never-purged key-lifecycle state) even
                    # though known_event_ids doesn't currently have it --
                    # a legitimate resend ("push every transition every
                    # pass," or a future purged-then-resent dedup entry),
                    # not a fork attempt: a genuine fork
                    # carries a *different* content_id claiming the same
                    # previous_transition_id, so it never matches here and
                    # still reaches -- and is still rejected by -- the
                    # resolve_current_operational_key check below. Self-
                    # heals the fast-path cache from the authoritative chain
                    # state rather than re-verifying from scratch.
                    self.known_event_ids.add(transition.content_id)
                    self.events.setdefault(transition.content_id, raw)
                    continue

                if transition.payload.get("subject_fingerprint") != sender_fingerprint:
                    raise LinkProtocolError(
                        f"{sender_fingerprint} sent a key_transition for a different subject "
                        f"({transition.payload.get('subject_fingerprint')!r}) -- refusing"
                    )

                self._note_chain_fork(raw, [existing.to_dict() for existing in sender.transitions])
                candidate_transitions = sender.transitions + (transition,)
                try:
                    resolve_current_operational_key(
                        candidate_transitions,
                        root_verify_key=sender.root_verify_key,
                        subject_fingerprint=sender_fingerprint,
                        purpose=transition.payload["purpose"],
                    )
                except NodeIdentityError as exc:
                    raise LinkProtocolError(f"rejected key_transition from {sender_fingerprint}: {exc}") from exc

                sender.transitions = candidate_transitions
                self.known_event_ids.add(transition.content_id)
                self.events[transition.content_id] = raw
                accepted.append(transition.content_id)
                if transition.payload.get("compromised") is True:
                    # Issue #672: before the next event in this push, which
                    # may be a re-signed copy of something now stale.
                    self.sweep_compromised_copies(only=sender_fingerprint)

            elif object_type == BOARD_GENESIS_OBJECT_TYPE:
                genesis = BoardGenesis.from_dict(raw)
                if genesis.content_id in self.known_event_ids:
                    continue

                # Issue #85: verified against the *content's own claimed
                # origin*, not required to equal sender_fingerprint --
                # this is what makes genuine multi-hop relay (an
                # inventory response from a node that merely carries
                # this board) verifiable at all. The origin must still
                # be a peer this node has *independently* completed a
                # hello with at some point (never merely "whoever is on
                # the other end of this HTTP call") -- "no relay from a
                # stranger" now means the *origin*, not the *carrier*,
                # must already be known.
                origin_fingerprint = genesis.payload.get("origin_fingerprint")
                origin_peer = self.known_identity(origin_fingerprint)
                if origin_peer is None:
                    raise MissingDependency(
                        f"received a board_genesis originated by {origin_fingerprint}, which has "
                        "no completed hello with this node -- refusing (no relay from a stranger)",
                        missing_identity=origin_fingerprint,
                    )

                board_id = genesis.payload["board_id"]
                if self.board_events.has_conflicting_genesis(board_id, genesis.content_id):
                    raise LinkProtocolError(
                        f"received a conflicting board_genesis for board_id {board_id!r} -- a "
                        "different genesis is already on file for it"
                    )

                signing_verify_keys = self._resolve_sender_content_keys(origin_peer, origin_fingerprint, "board_genesis")
                if not any(verify_board_genesis(genesis, key) for key in signing_verify_keys):
                    raise LinkProtocolError(
                        f"board_genesis from origin {origin_fingerprint} does not verify against "
                        "its signing keys"
                    )

                self.board_events.record_genesis(genesis)
                self.known_event_ids.add(genesis.content_id)
                self.events[genesis.content_id] = raw
                accepted.append(genesis.content_id)

            elif object_type == BOARD_POST_OBJECT_TYPE:
                post = BoardPost.from_dict(raw)
                if post.content_id in self.known_event_ids:
                    continue

                board_id = post.payload.get("board_id")
                if self.board_events.genesis_for(board_id) is None:
                    raise MissingDependency(
                        f"received a board_post for board_id {board_id!r}, which has no verified "
                        "board_genesis on file -- refusing (no relay from a stranger yet)"
                    )
                self._check_board_post_content_size(post.payload, sender_fingerprint, "board_post")

                author = post.payload.get("author", {})
                author_kind = author.get("kind")
                if author_kind != "node_vouched_user":
                    raise LinkProtocolError(
                        f"board_post author kind {author_kind!r} is not yet supported "
                        "(only node_vouched_user is built)"
                    )
                # Issue #85: same relaxation as board_genesis above --
                # verified against the author's own home node, which
                # must independently be a known peer, not required to
                # equal sender_fingerprint.
                home_node_fingerprint = author.get("home_node_fingerprint")
                author_peer = self.known_identity(home_node_fingerprint)
                if author_peer is None:
                    raise MissingDependency(
                        f"received a board_post vouched for by {home_node_fingerprint}, which has "
                        "no completed hello with this node -- refusing (no relay from a stranger)",
                        missing_identity=home_node_fingerprint,
                    )

                signing_verify_keys = self._resolve_sender_content_keys(author_peer, home_node_fingerprint, "board_post")
                if not any(verify_board_post(post, key) for key in signing_verify_keys):
                    raise LinkProtocolError(
                        f"board_post from home node {home_node_fingerprint} does not verify "
                        "against its signing keys"
                    )
                self._check_readable_date(post.payload, sender_fingerprint, "board_post")

                self.known_event_ids.add(post.content_id)
                self.events[post.content_id] = raw
                accepted.append(post.content_id)

            elif object_type == BOARD_POST_EDIT_OBJECT_TYPE:
                edit = BoardPostEdit.from_dict(raw)
                if edit.content_id in self.known_event_ids:
                    continue

                root_post_id = edit.payload.get("root_post_id")
                root_raw = self.events.get(root_post_id)
                if root_raw is None:
                    raise MissingDependency(
                        f"received a board_post_edit for root post {root_post_id!r}, which is "
                        "unknown -- refusing (no relay from a stranger yet)"
                    )
                root_post = BoardPost.from_dict(root_raw)
                self._check_board_post_content_size(edit.payload, sender_fingerprint, "board_post_edit")

                edit_author = edit.payload.get("author")
                if edit_author != root_post.payload.get("author"):
                    raise LinkProtocolError(
                        f"board_post_edit for root post {root_post_id!r} has an author that "
                        "doesn't match the root post's own author -- a moderator edit must be "
                        "sent as board_post_moderator_edit instead (design doc §9.5, issue #88)"
                    )
                # Issue #85: same relaxation as board_post above.
                home_node_fingerprint = edit_author.get("home_node_fingerprint")
                edit_author_peer = self.known_identity(home_node_fingerprint)
                if edit_author_peer is None:
                    raise MissingDependency(
                        f"received a board_post_edit vouched for by {home_node_fingerprint}, "
                        "which has no completed hello with this node -- refusing (no relay "
                        "from a stranger)",
                        missing_identity=home_node_fingerprint,
                    )

                existing_chain = self.board_events.edit_chain(root_post_id)
                if any(existing.content_id == edit.content_id for existing in existing_chain):
                    # Exact resend of an already-integrated edit: a safe
                    # no-op, self-healing known_event_ids, not a fork attempt.
                    self.known_event_ids.add(edit.content_id)
                    self.events.setdefault(edit.content_id, raw)
                    continue

                # Design doc §9.5, issue #88: a tombstone is terminal --
                # no further edit of any kind extends past it.
                if self.board_events.is_tombstoned(root_post_id):
                    raise LinkProtocolError(
                        f"root post {root_post_id!r} has been tombstoned -- refusing a further "
                        "board_post_edit"
                    )

                current_head = existing_chain[-1].content_id if existing_chain else root_post_id
                if edit.payload.get("previous_event_id") != current_head:
                    self._note_chain_fork(raw, [existing.to_dict() for existing in existing_chain])
                    raise LinkProtocolError(
                        f"board_post_edit for root post {root_post_id!r} does not extend the "
                        f"current head ({current_head!r}) -- refusing (reordering "
                        "isn't tolerated, a full resend recovers, same model as key_transition)"
                    )

                signing_verify_keys = self._resolve_sender_content_keys(
                    edit_author_peer, home_node_fingerprint, "board_post_edit"
                )
                if not any(verify_board_post_edit(edit, key) for key in signing_verify_keys):
                    raise LinkProtocolError(
                        f"board_post_edit from home node {home_node_fingerprint} does not verify "
                        "against its signing keys"
                    )
                self._check_readable_date(edit.payload, sender_fingerprint, "board_post_edit")

                self.board_events.extend_edit_chain(root_post_id, edit)
                self.known_event_ids.add(edit.content_id)
                self.events[edit.content_id] = raw
                accepted.append(edit.content_id)

            elif object_type == BOARD_POST_MODERATOR_EDIT_OBJECT_TYPE:
                # Design doc §9.5, issue #88: mirrors BOARD_POST_EDIT_
                # OBJECT_TYPE above exactly (same per-post chain), except
                # verified against the board's *current origin* -- there
                # is no author to cross-check here, since this type
                # never claims to be self-authored.
                mod_edit = BoardPostModeratorEdit.from_dict(raw)
                if mod_edit.content_id in self.known_event_ids:
                    continue

                root_post_id = mod_edit.payload.get("root_post_id")
                if root_post_id not in self.events:
                    raise MissingDependency(
                        f"received a board_post_moderator_edit for root post {root_post_id!r}, "
                        "which is unknown -- refusing (no relay from a stranger yet)"
                    )
                board_id = mod_edit.payload.get("board_id")
                if self.board_events.genesis_for(board_id) is None:
                    raise MissingDependency(
                        f"received a board_post_moderator_edit for board_id {board_id!r}, which "
                        "has no verified board_genesis on file -- refusing (no relay from a "
                        "stranger yet)"
                    )
                self._check_root_on_board(root_post_id, board_id, "board_post_moderator_edit")
                self._check_board_post_content_size(mod_edit.payload, sender_fingerprint, "board_post_moderator_edit")

                existing_chain = self.board_events.edit_chain(root_post_id)
                if any(existing.content_id == mod_edit.content_id for existing in existing_chain):
                    self.known_event_ids.add(mod_edit.content_id)
                    self.events.setdefault(mod_edit.content_id, raw)
                    continue

                if self.board_events.is_tombstoned(root_post_id):
                    raise LinkProtocolError(
                        f"root post {root_post_id!r} has been tombstoned -- refusing a further "
                        "board_post_moderator_edit"
                    )

                current_head = existing_chain[-1].content_id if existing_chain else root_post_id
                if mod_edit.payload.get("previous_event_id") != current_head:
                    self._note_chain_fork(raw, [existing.to_dict() for existing in existing_chain])
                    raise LinkProtocolError(
                        f"board_post_moderator_edit for root post {root_post_id!r} does not "
                        f"extend the current head ({current_head!r})"
                    )

                # Issue #85-shaped relaxation: the board's current origin
                # must independently be a known peer, regardless of who
                # relayed this edit. Issue #1357: a delegated moderator's
                # home node signs instead, once the origin's roster says so.
                if "moderator" in mod_edit.payload:
                    current_origin, origin_peer = self._delegated_board_signer(
                        mod_edit.payload, board_id, "edit", "board_post_moderator_edit",
                    )
                else:
                    current_origin = self.current_board_origin(board_id)
                    origin_peer = self.known_identity(current_origin)
                if origin_peer is None:
                    raise MissingDependency(
                        f"received a board_post_moderator_edit for board_id {board_id!r} whose "
                        f"current origin ({current_origin!r}) has no completed hello with this "
                        "node -- refusing (no relay from a stranger)",
                        missing_identity=current_origin,
                    )

                signing_verify_keys = self._resolve_sender_content_keys(
                    origin_peer, current_origin, "board_post_moderator_edit"
                )
                if not any(verify_board_post_moderator_edit(mod_edit, key) for key in signing_verify_keys):
                    raise LinkProtocolError(
                        f"board_post_moderator_edit from current origin {current_origin} does "
                        "not verify against its signing keys"
                    )
                self._check_readable_date(mod_edit.payload, sender_fingerprint, "board_post_moderator_edit")

                self.board_events.extend_edit_chain(root_post_id, mod_edit)
                self.known_event_ids.add(mod_edit.content_id)
                self.events[mod_edit.content_id] = raw
                accepted.append(mod_edit.content_id)

            elif object_type == BOARD_POST_TOMBSTONE_OBJECT_TYPE:
                # Design doc §9.5, issue #88: a terminal entry on the
                # same per-post chain -- otherwise verified exactly like
                # BOARD_POST_MODERATOR_EDIT_OBJECT_TYPE above.
                tombstone = BoardPostTombstone.from_dict(raw)
                if tombstone.content_id in self.known_event_ids:
                    continue

                root_post_id = tombstone.payload.get("root_post_id")
                if root_post_id not in self.events:
                    raise MissingDependency(
                        f"received a board_post_tombstone for root post {root_post_id!r}, which "
                        "is unknown -- refusing (no relay from a stranger yet)"
                    )
                board_id = tombstone.payload.get("board_id")
                if self.board_events.genesis_for(board_id) is None:
                    raise MissingDependency(
                        f"received a board_post_tombstone for board_id {board_id!r}, which has "
                        "no verified board_genesis on file -- refusing (no relay from a stranger "
                        "yet)"
                    )
                self._check_root_on_board(root_post_id, board_id, "board_post_tombstone")

                existing_chain = self.board_events.edit_chain(root_post_id)
                if any(existing.content_id == tombstone.content_id for existing in existing_chain):
                    self.known_event_ids.add(tombstone.content_id)
                    self.events.setdefault(tombstone.content_id, raw)
                    continue

                if self.board_events.is_tombstoned(root_post_id):
                    raise LinkProtocolError(
                        f"root post {root_post_id!r} is already tombstoned -- refusing a second "
                        "board_post_tombstone"
                    )

                current_head = existing_chain[-1].content_id if existing_chain else root_post_id
                if tombstone.payload.get("previous_event_id") != current_head:
                    self._note_chain_fork(raw, [existing.to_dict() for existing in existing_chain])
                    raise LinkProtocolError(
                        f"board_post_tombstone for root post {root_post_id!r} does not extend "
                        f"the current head ({current_head!r})"
                    )

                if "moderator" in tombstone.payload:
                    # Issue #1357, as for a moderator edit above.
                    current_origin, origin_peer = self._delegated_board_signer(
                        tombstone.payload, board_id, "delete", "board_post_tombstone",
                    )
                else:
                    current_origin = self.current_board_origin(board_id)
                    origin_peer = self.known_identity(current_origin)
                if origin_peer is None:
                    raise MissingDependency(
                        f"received a board_post_tombstone for board_id {board_id!r} whose "
                        f"current origin ({current_origin!r}) has no completed hello with this "
                        "node -- refusing (no relay from a stranger)",
                        missing_identity=current_origin,
                    )

                signing_verify_keys = self._resolve_sender_content_keys(
                    origin_peer, current_origin, "board_post_tombstone"
                )
                if not any(verify_board_post_tombstone(tombstone, key) for key in signing_verify_keys):
                    raise LinkProtocolError(
                        f"board_post_tombstone from current origin {current_origin} does not "
                        "verify against its signing keys"
                    )
                self._check_readable_date(tombstone.payload, sender_fingerprint, "board_post_tombstone")

                self.board_events.extend_edit_chain(root_post_id, tombstone)
                self.known_event_ids.add(tombstone.content_id)
                self.events[tombstone.content_id] = raw
                accepted.append(tombstone.content_id)

            elif object_type == CHANNEL_GENESIS_OBJECT_TYPE:
                # Design doc §9.6, issue #87: mirrors BOARD_GENESIS_
                # OBJECT_TYPE above exactly, including the issue #85
                # multi-hop relaxation from day one -- channels never had
                # the older "sender must equal origin" restriction to
                # begin with.
                channel_genesis = ChannelGenesis.from_dict(raw)
                if channel_genesis.content_id in self.known_event_ids:
                    continue

                origin_fingerprint = channel_genesis.payload.get("origin_fingerprint")
                origin_peer = self.known_identity(origin_fingerprint)
                if origin_peer is None:
                    raise MissingDependency(
                        f"received a channel_genesis originated by {origin_fingerprint}, which has "
                        "no completed hello with this node -- refusing (no relay from a stranger)",
                        missing_identity=origin_fingerprint,
                    )

                channel_id = channel_genesis.payload["channel_id"]
                if self.channel_events.has_conflicting_genesis(channel_id, channel_genesis.content_id):
                    raise LinkProtocolError(
                        f"received a conflicting channel_genesis for channel_id {channel_id!r} -- a "
                        "different genesis is already on file for it"
                    )

                signing_verify_keys = self._resolve_sender_content_keys(
                    origin_peer, origin_fingerprint, "channel_genesis"
                )
                if not any(verify_channel_genesis(channel_genesis, key) for key in signing_verify_keys):
                    raise LinkProtocolError(
                        f"channel_genesis from origin {origin_fingerprint} does not verify against "
                        "its signing keys"
                    )

                self.channel_events.record_genesis(channel_genesis)
                self.known_event_ids.add(channel_genesis.content_id)
                self.events[channel_genesis.content_id] = raw
                accepted.append(channel_genesis.content_id)

            elif object_type == CHANNEL_MESSAGE_OBJECT_TYPE:
                # Mirrors BOARD_POST_OBJECT_TYPE above minus the reply/
                # parent_post_id structure boards have and channels don't.
                channel_message = ChannelMessage.from_dict(raw)
                if channel_message.content_id in self.known_event_ids:
                    continue

                channel_id = channel_message.payload.get("channel_id")
                if self.channel_events.genesis_for(channel_id) is None:
                    raise MissingDependency(
                        f"received a channel_message for channel_id {channel_id!r}, which has no "
                        "verified channel_genesis on file -- refusing (no relay from a stranger yet)"
                    )
                # channel_message's own payload has no "subject" key at
                # all, so this shared helper's subject-length check is
                # naturally a no-op here (payload.get("subject", "")
                # falls back to "") -- no synthetic dict needed.
                self._check_board_post_content_size(channel_message.payload, sender_fingerprint, "channel_message")
                if "block" in channel_message.payload:
                    # Issue #1373: a bot's block travels inside its line; a
                    # malformed one is shown as the fallback body, an
                    # oversized one is refused here, as a poll is.
                    block_bytes = bot_block_bytes(channel_message.payload["block"])
                    if block_bytes > BOT_BLOCK_MAX_BYTES:
                        raise LinkProtocolError(
                            f"{sender_fingerprint} sent a channel_message with a {block_bytes}-byte block, more "
                            f"than the {BOT_BLOCK_MAX_BYTES} bytes this node accepts -- refusing"
                        )
                # Before `known_event_ids`/`events` are touched, like every
                # other check on this branch (Codex review). `created_at`
                # is rendered on every entry into the channel now that chat
                # timestamps default on, so an unparseable one is a
                # protocol-level refusal rather than something to discover
                # at materialization: a rejection raised after acceptance
                # would leave the process considering an unpersisted event
                # known -- retries skip it, and it is gossiped onward --
                # while `persist_accepted_events` turns the raised
                # `LinkChannelsError` into a 500 on a direct push and an
                # aborted inventory sync. `.get`, not `[...]`, so a payload
                # missing the field entirely is a `LinkProtocolError` too
                # rather than a `KeyError` nothing is written to catch.
                _parse_aware_timestamp(
                    channel_message.payload.get("created_at"),
                    field_name="channel_message.created_at",
                )

                author = channel_message.payload.get("author", {})
                author_kind = author.get("kind")
                if author_kind != "node_vouched_user":
                    raise LinkProtocolError(
                        f"channel_message author kind {author_kind!r} is not yet supported "
                        "(only node_vouched_user is built)"
                    )
                home_node_fingerprint = author.get("home_node_fingerprint")
                author_peer = self.known_identity(home_node_fingerprint)
                if author_peer is None:
                    raise MissingDependency(
                        f"received a channel_message vouched for by {home_node_fingerprint}, which "
                        "has no completed hello with this node -- refusing (no relay from a stranger)",
                        missing_identity=home_node_fingerprint,
                    )

                signing_verify_keys = self._resolve_sender_content_keys(
                    author_peer, home_node_fingerprint, "channel_message"
                )
                if not any(verify_channel_message(channel_message, key) for key in signing_verify_keys):
                    raise LinkProtocolError(
                        f"channel_message from home node {home_node_fingerprint} does not verify "
                        "against its signing keys"
                    )

                self.known_event_ids.add(channel_message.content_id)
                self.events[channel_message.content_id] = raw
                accepted.append(channel_message.content_id)

            elif object_type == FILE_AREA_GENESIS_OBJECT_TYPE:
                # Design doc §11, issue #89: mirrors CHANNEL_GENESIS_
                # OBJECT_TYPE above exactly.
                file_area_genesis = FileAreaGenesis.from_dict(raw)
                if file_area_genesis.content_id in self.known_event_ids:
                    continue

                origin_fingerprint = file_area_genesis.payload.get("origin_fingerprint")
                origin_peer = self.known_identity(origin_fingerprint)
                if origin_peer is None:
                    raise MissingDependency(
                        f"received a file_area_genesis originated by {origin_fingerprint}, which "
                        "has no completed hello with this node -- refusing (no relay from a "
                        "stranger)",
                        missing_identity=origin_fingerprint,
                    )

                area_id = file_area_genesis.payload["area_id"]
                if self.file_area_events.has_conflicting_genesis(area_id, file_area_genesis.content_id):
                    raise LinkProtocolError(
                        f"received a conflicting file_area_genesis for area_id {area_id!r} -- a "
                        "different genesis is already on file for it"
                    )

                signing_verify_keys = self._resolve_sender_content_keys(
                    origin_peer, origin_fingerprint, "file_area_genesis"
                )
                if not any(verify_file_area_genesis(file_area_genesis, key) for key in signing_verify_keys):
                    raise LinkProtocolError(
                        f"file_area_genesis from origin {origin_fingerprint} does not verify "
                        "against its signing keys"
                    )

                self.file_area_events.record_genesis(file_area_genesis)
                self.known_event_ids.add(file_area_genesis.content_id)
                self.events[file_area_genesis.content_id] = raw
                accepted.append(file_area_genesis.content_id)

            elif object_type == FILE_DESCRIPTOR_OBJECT_TYPE:
                # Design doc §11.2, issue #89: mirrors CHANNEL_MESSAGE_
                # OBJECT_TYPE above, minus the author tagged union -- a
                # file_descriptor has none, verified against the area's
                # own origin instead (no origin-succession built for file
                # areas in this issue, so this is always the genesis's
                # own claim, never a "current origin" resolution the way
                # a board's is).
                descriptor = FileDescriptor.from_dict(raw)
                if descriptor.content_id in self.known_event_ids:
                    continue

                area_id = descriptor.payload.get("area_id")
                genesis = self.file_area_events.genesis_for(area_id)
                if genesis is None:
                    raise MissingDependency(
                        f"received a file_descriptor for area_id {area_id!r}, which has no "
                        "verified file_area_genesis on file -- refusing (no relay from a "
                        "stranger yet)"
                    )
                self._check_file_descriptor_content_size(descriptor.payload, sender_fingerprint)

                origin_fingerprint = genesis.payload["origin_fingerprint"]
                origin_peer = self.known_identity(origin_fingerprint)
                if origin_peer is None:
                    raise MissingDependency(
                        f"received a file_descriptor for area_id {area_id!r} whose origin "
                        f"({origin_fingerprint!r}) has no completed hello with this node -- "
                        "refusing (no relay from a stranger)",
                        missing_identity=origin_fingerprint,
                    )

                signing_verify_keys = self._resolve_sender_content_keys(
                    origin_peer, origin_fingerprint, "file_descriptor"
                )
                if not any(verify_file_descriptor(descriptor, key) for key in signing_verify_keys):
                    raise LinkProtocolError(
                        f"file_descriptor from origin {origin_fingerprint} does not verify "
                        "against its signing keys"
                    )
                self._check_readable_date(descriptor.payload, sender_fingerprint, "file_descriptor")

                self.known_event_ids.add(descriptor.content_id)
                self.events[descriptor.content_id] = raw
                accepted.append(descriptor.content_id)

            elif object_type == BOARD_ORIGIN_TRANSFER_OFFER_OBJECT_TYPE:
                offer = BoardOriginTransferOffer.from_dict(raw)
                if offer.content_id in self.known_event_ids:
                    continue

                board_id = offer.payload.get("board_id")
                if self.board_events.genesis_for(board_id) is None:
                    raise MissingDependency(
                        f"received a board_origin_transfer_offer for board_id {board_id!r}, "
                        "which has no verified board_genesis on file -- refusing (no relay "
                        "from a stranger yet)"
                    )
                # Design doc §9.5, issue #88: closure is terminal -- no
                # further lifecycle event, including a fresh transfer
                # offer, is accepted once a board is closed.
                if self.board_lifecycle.is_closed(board_id):
                    raise LinkProtocolError(
                        f"board_id {board_id!r} is closed -- refusing a further lifecycle event"
                    )

                # Issue #85: same relaxation as board_genesis above --
                # the board's current origin must independently be a
                # known peer, regardless of who relayed this offer.
                current_origin = self.current_board_origin(board_id)
                origin_peer = self.known_identity(current_origin)
                if origin_peer is None:
                    raise MissingDependency(
                        f"received a board_origin_transfer_offer for board_id {board_id!r} whose "
                        f"current origin ({current_origin!r}) has no completed hello with this "
                        "node -- refusing (no relay from a stranger)",
                        missing_identity=current_origin,
                    )
                old_origin_fingerprint = offer.payload.get("old_origin_fingerprint")
                if old_origin_fingerprint != current_origin:
                    raise LinkProtocolError(
                        f"board_origin_transfer_offer for board_id {board_id!r} claims an "
                        f"old_origin_fingerprint ({old_origin_fingerprint!r}) that doesn't "
                        f"match its actual current origin ({current_origin!r})"
                    )
                existing_offer = self.board_lifecycle.pending_offer(board_id)
                if existing_offer is not None:
                    if existing_offer.content_id == offer.content_id:
                        # Issue #86: exact resend of the still-pending
                        # offer -- a safe no-op, self-healing known_
                        # event_ids from the authoritative pending-offer
                        # state rather than treating a legitimate resend
                        # ("push everything every pass," or a
                        # purged-then-resent dedup entry) as a genuine
                        # second, conflicting offer. Same shape key_
                        # transition/board_post_edit already use for
                        # their own chains.
                        self.known_event_ids.add(offer.content_id)
                        self.events.setdefault(offer.content_id, raw)
                        continue
                    raise LinkProtocolError(
                        f"board_id {board_id!r} already has an outstanding, unaccepted "
                        "origin-transfer offer -- at most one may be in flight at a time"
                    )

                current_head = self.current_board_lifecycle_head(board_id)
                if offer.payload.get("previous_event_id") != current_head:
                    self._note_chain_fork(raw, self._lifecycle_chain(board_id))
                    raise LinkProtocolError(
                        f"board_origin_transfer_offer for board_id {board_id!r} does not "
                        f"extend the current lifecycle head ({current_head!r})"
                    )

                signing_verify_keys = self._resolve_sender_content_keys(
                    origin_peer, current_origin, "board_origin_transfer_offer"
                )
                if not any(verify_board_origin_transfer_offer(offer, key) for key in signing_verify_keys):
                    raise LinkProtocolError(
                        f"board_origin_transfer_offer from current origin {current_origin} does "
                        "not verify against its signing keys"
                    )

                self.board_lifecycle.record_offer(board_id, offer)
                self.known_event_ids.add(offer.content_id)
                self.events[offer.content_id] = raw
                accepted.append(offer.content_id)

            elif object_type == BOARD_ORIGIN_TRANSFER_ACCEPTED_OBJECT_TYPE:
                transfer_accepted = BoardOriginTransferAccepted.from_dict(raw)
                if transfer_accepted.content_id in self.known_event_ids:
                    continue

                board_id = transfer_accepted.payload.get("board_id")
                if self.board_lifecycle.board_lifecycle_head.get(board_id) == transfer_accepted.content_id:
                    # Issue #86: exact resend of the acceptance already
                    # recorded as this board's current lifecycle head --
                    # a safe no-op, self-healing known_event_ids from the
                    # authoritative board_lifecycle_head state rather
                    # than depending solely on the fast dedup cache
                    # still holding this content_id (the same gap key_
                    # transition/board_post_edit/the offer branch above
                    # already close for their own chains). Checked
                    # *before* the "outstanding offer" lookup below,
                    # since record_acceptance already deleted the
                    # pending offer this event once accepted -- that
                    # lookup alone can't distinguish "already applied"
                    # from "no relay from a stranger."
                    self.known_event_ids.add(transfer_accepted.content_id)
                    self.events.setdefault(transfer_accepted.content_id, raw)
                    continue

                offer = self.board_lifecycle.pending_offer(board_id)
                if offer is None:
                    raise MissingDependency(
                        f"received a board_origin_transfer_accepted for board_id {board_id!r}, "
                        "which has no outstanding offer on file -- refusing (no relay from a "
                        "stranger yet)"
                    )
                if transfer_accepted.payload.get("previous_event_id") != offer.content_id:
                    raise LinkProtocolError(
                        f"board_origin_transfer_accepted for board_id {board_id!r} does not "
                        f"reference the outstanding offer ({offer.content_id!r})"
                    )

                new_origin_fingerprint = offer.payload.get("new_origin_fingerprint")
                if transfer_accepted.payload.get("new_origin_fingerprint") != new_origin_fingerprint:
                    raise LinkProtocolError(
                        f"board_origin_transfer_accepted for board_id {board_id!r} names a "
                        "new_origin_fingerprint that doesn't match the offer it's accepting"
                    )
                # Issue #85: same relaxation as the offer branch above --
                # the offer's named new origin must independently be a
                # known peer, regardless of who relayed this acceptance.
                new_origin_peer = self.known_identity(new_origin_fingerprint)
                if new_origin_peer is None:
                    raise MissingDependency(
                        f"received a board_origin_transfer_accepted for board_id {board_id!r} "
                        f"whose named new origin ({new_origin_fingerprint!r}) has no completed "
                        "hello with this node -- refusing (no relay from a stranger)",
                        missing_identity=new_origin_fingerprint,
                    )

                signing_verify_keys = self._resolve_sender_content_keys(
                    new_origin_peer, new_origin_fingerprint, "board_origin_transfer_accepted"
                )
                if not any(verify_board_origin_transfer_accepted(transfer_accepted, key) for key in signing_verify_keys):
                    raise LinkProtocolError(
                        f"board_origin_transfer_accepted from new origin {new_origin_fingerprint} "
                        "does not verify against its signing keys"
                    )

                self.board_lifecycle.record_acceptance(
                    board_id,
                    new_origin_fingerprint=new_origin_fingerprint,
                    accepted_content_id=transfer_accepted.content_id,
                )
                self.known_event_ids.add(transfer_accepted.content_id)
                self.events[transfer_accepted.content_id] = raw
                accepted.append(transfer_accepted.content_id)

            elif object_type == BOARD_CLOSURE_OBJECT_TYPE:
                # Design doc §9.5, issue #88: extends the same lifecycle
                # chain the offer/accepted branches above extend, and is
                # verified the same way an offer is (current origin's
                # signing key) -- but is terminal, recorded via
                # record_closure rather than record_offer/_acceptance.
                closure = BoardClosure.from_dict(raw)
                if closure.content_id in self.known_event_ids:
                    continue

                board_id = closure.payload.get("board_id")
                if self.board_events.genesis_for(board_id) is None:
                    raise MissingDependency(
                        f"received a board_closure for board_id {board_id!r}, which has no "
                        "verified board_genesis on file -- refusing (no relay from a stranger "
                        "yet)"
                    )
                existing_closure = self.board_lifecycle.board_closures.get(board_id)
                if existing_closure is not None:
                    if existing_closure.content_id == closure.content_id:
                        # Exact resend of the already-recorded closure --
                        # a safe no-op, self-healing known_event_ids from
                        # the authoritative board_closures state, the
                        # same shape the offer/accepted branches use.
                        self.known_event_ids.add(closure.content_id)
                        self.events.setdefault(closure.content_id, raw)
                        continue
                    self._note_chain_fork(raw, self._lifecycle_chain(board_id))
                    raise LinkProtocolError(
                        f"board_id {board_id!r} is already closed -- refusing a second, "
                        "different board_closure"
                    )

                current_origin = self.current_board_origin(board_id)
                origin_peer = self.known_identity(current_origin)
                if origin_peer is None:
                    raise MissingDependency(
                        f"received a board_closure for board_id {board_id!r} whose current "
                        f"origin ({current_origin!r}) has no completed hello with this node -- "
                        "refusing (no relay from a stranger)",
                        missing_identity=current_origin,
                    )

                current_head = self.current_board_lifecycle_head(board_id)
                if closure.payload.get("previous_event_id") != current_head:
                    self._note_chain_fork(raw, self._lifecycle_chain(board_id))
                    raise LinkProtocolError(
                        f"board_closure for board_id {board_id!r} does not extend the current "
                        f"lifecycle head ({current_head!r})"
                    )

                signing_verify_keys = self._resolve_sender_content_keys(origin_peer, current_origin, "board_closure")
                if not any(verify_board_closure(closure, key) for key in signing_verify_keys):
                    raise LinkProtocolError(
                        f"board_closure from current origin {current_origin} does not verify "
                        "against its signing keys"
                    )

                self.board_lifecycle.record_closure(board_id, closure)
                self.known_event_ids.add(closure.content_id)
                self.events[closure.content_id] = raw
                accepted.append(closure.content_id)

            elif object_type == BOARD_POSTING_OBJECT_TYPE:
                # Design doc §9.3, issue #993: who may post, set by the
                # board's current origin. Outside the lifecycle chain (see
                # BoardPosting): verified against whoever is the origin now;
                # which setting is in force is the projection's call
                # (`materialize_carried_board_posting`, latest wins).
                posting = BoardPosting.from_dict(raw)
                if posting.content_id in self.known_event_ids:
                    continue

                board_id = posting.payload.get("board_id")
                if self.board_events.genesis_for(board_id) is None:
                    raise MissingDependency(
                        f"received a board_posting for board_id {board_id!r}, which has no "
                        "verified board_genesis on file -- refusing (no relay from a stranger yet)"
                    )
                if posting.payload.get("posting") not in BOARD_POSTING_MODES:
                    raise LinkProtocolError(
                        f"board_posting for board_id {board_id!r} names an unknown posting mode"
                    )
                current_origin = self.current_board_origin(board_id)
                if posting.payload.get("origin_fingerprint") != current_origin:
                    # A setting the board's origin before a transfer signed,
                    # still relayed by a peer that has it on file: nothing to
                    # apply, and no reason to refuse the batch it came in
                    # (review of PR #1024). Skipped, not stored -- it cannot be
                    # verified against the current origin's keys.
                    continue
                origin_peer = self.known_identity(current_origin)
                if origin_peer is None:
                    raise MissingDependency(
                        f"received a board_posting for board_id {board_id!r} whose current origin "
                        f"({current_origin!r}) has no completed hello with this node -- refusing "
                        "(no relay from a stranger)",
                        missing_identity=current_origin,
                    )
                signing_verify_keys = self._resolve_sender_content_keys(origin_peer, current_origin, "board_posting")
                if not any(verify_board_posting(posting, key) for key in signing_verify_keys):
                    raise LinkProtocolError(
                        f"board_posting from current origin {current_origin} does not verify "
                        "against its signing keys"
                    )

                self.known_event_ids.add(posting.content_id)
                self.events[posting.content_id] = raw
                accepted.append(posting.content_id)

            elif object_type == LINK_MESSAGE_OBJECT_TYPE:
                message = LinkMessage.from_dict(raw)
                if message.content_id in self.known_event_ids:
                    continue

                recipient = message.payload.get("recipient", {})
                if recipient.get("home_node_fingerprint") != self.identity.fingerprint:
                    raise LinkProtocolError(
                        f"received a link_message addressed to "
                        f"{recipient.get('home_node_fingerprint')!r}, not this node "
                        f"({self.identity.fingerprint!r}) -- refusing (strictly "
                        "point-to-point, no relay on behalf of a different recipient)"
                    )

                sender_info = message.payload.get("sender", {})
                sender_kind = sender_info.get("kind")
                if sender_kind != "node_vouched_user":
                    raise LinkProtocolError(
                        f"link_message sender kind {sender_kind!r} is not yet supported "
                        "(only node_vouched_user is built)"
                    )
                home_node_fingerprint = sender_info.get("home_node_fingerprint")
                if home_node_fingerprint != sender_fingerprint:
                    raise LinkProtocolError(
                        f"{sender_fingerprint} sent a link_message vouching for a different "
                        f"home node ({home_node_fingerprint!r}) -- refusing (no relay from a "
                        "stranger yet)"
                    )

                signing_verify_keys = self._resolve_sender_content_keys(sender, sender_fingerprint, "link_message")
                if not any(verify_link_message(message, key) for key in signing_verify_keys):
                    raise LinkProtocolError(
                        f"link_message from {sender_fingerprint} does not verify against its "
                        "signing keys"
                    )

                self.known_event_ids.add(message.content_id)
                self.events[message.content_id] = raw
                accepted.append(message.content_id)

            elif object_type == LINK_MESSAGE_ACCEPTED_OBJECT_TYPE:
                accepted_ack = LinkMessageAccepted.from_dict(raw)
                if accepted_ack.content_id in self.known_event_ids:
                    continue

                message_content_id = accepted_ack.payload.get("message_content_id")
                original_message = self._resolve_own_link_message(message_content_id)

                recipient_node_fingerprint = accepted_ack.payload.get("recipient_node_fingerprint")
                if recipient_node_fingerprint != sender_fingerprint:
                    raise LinkProtocolError(
                        f"{sender_fingerprint} sent a link_message_accepted vouching for a "
                        f"different recipient node ({recipient_node_fingerprint!r}) -- refusing"
                    )
                expected_recipient = original_message.payload.get("recipient", {}).get("home_node_fingerprint")
                if sender_fingerprint != expected_recipient:
                    raise LinkProtocolError(
                        f"{sender_fingerprint} sent a link_message_accepted for "
                        f"{message_content_id!r}, but that message was addressed to a "
                        f"different recipient node ({expected_recipient!r}) -- refusing"
                    )

                signing_verify_keys = self._resolve_sender_content_keys(
                    sender, sender_fingerprint, "link_message_accepted"
                )
                if not any(verify_link_message_accepted(accepted_ack, key) for key in signing_verify_keys):
                    raise LinkProtocolError(
                        f"link_message_accepted from {sender_fingerprint} does not verify "
                        "against its signing keys"
                    )

                self.known_event_ids.add(accepted_ack.content_id)
                self.events[accepted_ack.content_id] = raw
                accepted.append(accepted_ack.content_id)

            elif object_type == LINK_MESSAGE_BOUNCED_OBJECT_TYPE:
                bounced = LinkMessageBounced.from_dict(raw)
                if bounced.content_id in self.known_event_ids:
                    continue

                message_content_id = bounced.payload.get("message_content_id")
                original_message = self._resolve_own_link_message(message_content_id)

                recipient_node_fingerprint = bounced.payload.get("recipient_node_fingerprint")
                if recipient_node_fingerprint != sender_fingerprint:
                    raise LinkProtocolError(
                        f"{sender_fingerprint} sent a link_message_bounced vouching for a "
                        f"different recipient node ({recipient_node_fingerprint!r}) -- refusing"
                    )
                expected_recipient = original_message.payload.get("recipient", {}).get("home_node_fingerprint")
                if sender_fingerprint != expected_recipient:
                    raise LinkProtocolError(
                        f"{sender_fingerprint} sent a link_message_bounced for "
                        f"{message_content_id!r}, but that message was addressed to a "
                        f"different recipient node ({expected_recipient!r}) -- refusing"
                    )

                signing_verify_keys = self._resolve_sender_content_keys(
                    sender, sender_fingerprint, "link_message_bounced"
                )
                if not any(verify_link_message_bounced(bounced, key) for key in signing_verify_keys):
                    raise LinkProtocolError(
                        f"link_message_bounced from {sender_fingerprint} does not verify "
                        "against its signing keys"
                    )

                self.known_event_ids.add(bounced.content_id)
                self.events[bounced.content_id] = raw
                accepted.append(bounced.content_id)

            elif (
                object_type == COMMUNITY_GENESIS_OBJECT_TYPE
                or object_type == COMMUNITY_MEMBERS_OBJECT_TYPE
                or object_type == COMMUNITY_CLOSURE_OBJECT_TYPE
            ):
                community_id = self._accept_community_event(object_type, raw)
                if community_id is not None:
                    accepted.append(community_id)
            elif object_type == CHANNEL_ORIGIN_TRANSFER_OFFER_OBJECT_TYPE:
                content_id = self._accept_channel_transfer_offer(raw)
                if content_id is not None:
                    accepted.append(content_id)
            elif object_type == CHANNEL_ORIGIN_TRANSFER_ACCEPTED_OBJECT_TYPE:
                content_id = self._accept_channel_transfer_accepted(raw)
                if content_id is not None:
                    accepted.append(content_id)
            elif object_type == CHANNEL_TOPIC_OBJECT_TYPE:
                content_id = self._accept_channel_topic(raw)
                if content_id is not None:
                    accepted.append(content_id)
            elif object_type == CHANNEL_RESTRICTION_OBJECT_TYPE:
                content_id = self._accept_channel_restriction(raw)
                if content_id is not None:
                    accepted.append(content_id)
            elif object_type == LINK_MODERATORS_OBJECT_TYPE:
                content_id = self._accept_link_moderators(raw)
                if content_id is not None:
                    accepted.append(content_id)
            elif object_type == BOARD_POLL_VOTE_OBJECT_TYPE:
                # Issue #1299: a vote on a poll on a Linked board, signed by
                # the voter's home node like a post. Only the board's genesis
                # is a dependency: the poll's own post may arrive later (and
                # is never in `self.events` on the node that posted it), so
                # the vote is kept and counted once its poll is here.
                vote = BoardPollVote.from_dict(raw)
                if vote.content_id in self.known_event_ids:
                    continue

                board_id = vote.payload.get("board_id")
                if self.board_events.genesis_for(board_id) is None:
                    raise MissingDependency(
                        f"received a board_poll_vote for board_id {board_id!r}, which has no verified "
                        "board_genesis on file -- refusing (no relay from a stranger yet)"
                    )
                self._check_board_poll_vote_shape(vote.payload, sender_fingerprint)
                author = vote.payload.get("author", {})
                if not isinstance(author, dict) or author.get("kind") != "node_vouched_user":
                    raise LinkProtocolError("board_poll_vote author kind is not node_vouched_user -- refusing")
                home_node_fingerprint = author.get("home_node_fingerprint")
                if not isinstance(author.get("local_user_id"), str) or not author.get("local_user_id"):
                    raise LinkProtocolError("board_poll_vote names no voter -- refusing")
                voter_peer = self.known_identity(home_node_fingerprint)
                if voter_peer is None:
                    raise MissingDependency(
                        f"received a board_poll_vote vouched for by {home_node_fingerprint}, which has "
                        "no completed hello with this node -- refusing (no relay from a stranger)",
                        missing_identity=home_node_fingerprint,
                    )
                signing_verify_keys = self._resolve_sender_content_keys(
                    voter_peer, home_node_fingerprint, "board_poll_vote"
                )
                if not any(verify_board_poll_vote(vote, key) for key in signing_verify_keys):
                    raise LinkProtocolError(
                        f"board_poll_vote from home node {home_node_fingerprint} does not verify "
                        "against its signing keys"
                    )

                self.known_event_ids.add(vote.content_id)
                self.events[vote.content_id] = raw
                accepted.append(vote.content_id)

            else:
                # Issue #1022 (design doc §7.5): a type this node does not
                # understand is kept and relayed, never projected, and is no
                # reason to refuse the rest of what came with it.
                opaque_id = self._accept_opaque(raw, object_type)
                if opaque_id is not None:
                    accepted.append(opaque_id)

        return accepted

    def _accept_community_event(self, object_type: str, raw: dict) -> str | None:
        """Issue #1308: a Link Community's genesis, membership list or
        closure. All three are signed by the Community's origin -- who signed
        its genesis; a Community's origin never moves (Decision 7) -- and
        verified against that origin's keys, so a carrier may relay them
        (multi-hop, as for boards) but never author them. Returns the content
        ID when newly accepted, `None` when there is nothing new."""
        event_class = {
            COMMUNITY_GENESIS_OBJECT_TYPE: CommunityGenesis,
            COMMUNITY_MEMBERS_OBJECT_TYPE: CommunityMembers,
            COMMUNITY_CLOSURE_OBJECT_TYPE: CommunityClosure,
        }[object_type]
        event = event_class.from_dict(raw)
        if event.content_id in self.known_event_ids:
            return None
        payload = event.payload
        community_id = payload.get("community_id")
        if not isinstance(community_id, str) or not community_id:
            raise LinkProtocolError(f"{object_type} names no community_id")

        if object_type == COMMUNITY_GENESIS_OBJECT_TYPE:
            origin = payload.get("origin_fingerprint")
            name, created_at = payload.get("name"), payload.get("created_at")
            if not isinstance(name, str) or not name.strip() or not isinstance(created_at, str):
                raise LinkProtocolError(f"community_genesis {community_id!r} has no name or created_at")
            if not isinstance(origin, str) or community_id != community_link_id(
                origin_fingerprint=origin, name=name, created_at=created_at
            ):
                raise LinkProtocolError(
                    f"community_genesis {community_id!r} does not match the id its origin, name and "
                    "time give it -- refusing"
                )
            existing = self.community_events.genesis_for(community_id)
            if existing is not None and existing.content_id != event.content_id:
                raise LinkProtocolError(
                    f"received a conflicting community_genesis for community_id {community_id!r}"
                )
        else:
            genesis = self.community_events.genesis_for(community_id)
            if genesis is None:
                # Waits for its genesis, as a member id waits for its own.
                raise MissingDependency(
                    f"received a {object_type} for community_id {community_id!r}, which has no "
                    "verified community_genesis on file -- refusing (no relay from a stranger yet)"
                )
            origin = genesis.payload["origin_fingerprint"]
            if payload.get("origin_fingerprint") != origin:
                raise LinkProtocolError(
                    f"{object_type} for community_id {community_id!r} names an origin other than "
                    "the Community's -- refusing"
                )
            if object_type == COMMUNITY_MEMBERS_OBJECT_TYPE:
                problem = community_members_problem(payload.get("members"))
                if problem is not None:
                    raise LinkProtocolError(f"community_members for {community_id!r}: {problem}")
                if not isinstance(payload.get("created_at"), str):
                    raise LinkProtocolError(f"community_members for {community_id!r} has no created_at")
                if community_id in self.community_events.closures:
                    # Closed: no list is in force any more. Nothing to apply,
                    # and no reason to refuse what came with it.
                    return None
            else:
                existing_closure = self.community_events.closures.get(community_id)
                if existing_closure is not None:
                    if existing_closure.content_id == event.content_id:
                        self.known_event_ids.add(event.content_id)
                        self.events.setdefault(event.content_id, raw)
                        return None
                    raise LinkProtocolError(
                        f"community_id {community_id!r} is already closed -- refusing a second, "
                        "different community_closure"
                    )

        origin_peer = self.known_identity(origin)
        if origin_peer is None:
            raise MissingDependency(
                f"received a {object_type} originated by {origin}, which has no completed hello "
                "with this node -- refusing (no relay from a stranger)",
                missing_identity=origin,
            )
        signing_verify_keys = self._resolve_sender_content_keys(origin_peer, origin, object_type)
        if not any(verify_community_event(event, key) for key in signing_verify_keys):
            raise LinkProtocolError(f"{object_type} from origin {origin} does not verify against its signing keys")

        if object_type == COMMUNITY_GENESIS_OBJECT_TYPE:
            self.community_events.record_genesis(event)
        elif object_type == COMMUNITY_MEMBERS_OBJECT_TYPE:
            self.community_events.record_members(event)
        elif object_type == COMMUNITY_CLOSURE_OBJECT_TYPE:
            self.community_events.closures[community_id] = event
        self.known_event_ids.add(event.content_id)
        self.events[event.content_id] = raw
        return event.content_id

    def _accept_link_moderators(self, raw: dict) -> str | None:
        """Issue #1357, Decision 1: an origin's roster of delegated
        moderators. Signed by that origin and verified against its keys, so a
        carrier may relay one (served with the origin's resources) but never
        author one. Which roster is in force is decided where it is stored,
        by effective time (`netbbs.link.moderators.store_received_roster`).
        Returns the content ID when newly accepted, `None` when known."""
        event = LinkModerators.from_dict(raw)
        if event.content_id in self.known_event_ids:
            return None
        payload = event.payload
        origin = payload.get("origin_fingerprint")
        if not isinstance(origin, str) or not origin:
            raise LinkProtocolError("link_moderators names no origin")
        problem = link_moderators_problem(payload.get("entries"))
        if problem is not None:
            raise LinkProtocolError(f"link_moderators from {origin}: {problem}")
        if not isinstance(payload.get("created_at"), str):
            raise LinkProtocolError(f"link_moderators from {origin} has no created_at")
        origin_peer = self.known_identity(origin)
        if origin_peer is None:
            raise MissingDependency(
                f"received a link_moderators of {origin}, which has no completed hello with this "
                "node -- refusing (no relay from a stranger)",
                missing_identity=origin,
            )
        signing_verify_keys = self._resolve_sender_content_keys(origin_peer, origin, LINK_MODERATORS_OBJECT_TYPE)
        if not any(verify_link_moderators(event, key) for key in signing_verify_keys):
            raise LinkProtocolError(f"link_moderators from origin {origin} does not verify against its signing keys")
        self.record_moderator_roster(raw, effective_time(payload.get("created_at"), utc_now_iso()))
        self.known_event_ids.add(event.content_id)
        self.events[event.content_id] = raw
        return event.content_id

    def _accept_channel_transfer_offer(self, raw: dict) -> str | None:
        """Issue #1359 (Decision 5): the first half of a linked channel's
        origin handoff, checked exactly as `board_origin_transfer_offer` is:
        signed by the current origin, naming it as the old one, extending the
        lifecycle head, and the only offer outstanding."""
        offer = ChannelOriginTransferOffer.from_dict(raw)
        if offer.content_id in self.known_event_ids:
            return None
        channel_id = offer.payload.get("channel_id")
        genesis = self.channel_events.genesis_for(channel_id)
        if genesis is None:
            raise MissingDependency(
                f"received a channel_origin_transfer_offer for channel_id {channel_id!r}, which has no "
                "verified channel_genesis on file -- refusing (no relay from a stranger yet)"
            )
        current_origin = self.current_channel_origin(channel_id)
        origin_peer = self.known_identity(current_origin)
        if origin_peer is None:
            raise MissingDependency(
                f"received a channel_origin_transfer_offer for channel_id {channel_id!r} whose current "
                f"origin ({current_origin!r}) has no completed hello with this node -- refusing",
                missing_identity=current_origin,
            )
        if offer.payload.get("old_origin_fingerprint") != current_origin:
            raise LinkProtocolError(
                f"channel_origin_transfer_offer for channel_id {channel_id!r} claims an old origin "
                f"that doesn't match its current origin ({current_origin!r})"
            )
        existing = self.channel_lifecycle.pending_offer(channel_id)
        if existing is not None:
            if existing.content_id == offer.content_id:
                self.known_event_ids.add(offer.content_id)
                self.events.setdefault(offer.content_id, raw)
                return None
            raise LinkProtocolError(
                f"channel_id {channel_id!r} already has an outstanding, unaccepted origin-transfer offer "
                "-- at most one may be in flight at a time"
            )
        head = self.channel_lifecycle.current_lifecycle_head(channel_id, genesis.content_id)
        if offer.payload.get("previous_event_id") != head:
            self._note_chain_fork(raw, self._channel_lifecycle_chain(channel_id))
            raise LinkProtocolError(
                f"channel_origin_transfer_offer for channel_id {channel_id!r} does not extend the current "
                f"lifecycle head ({head!r})"
            )
        keys = self._resolve_sender_content_keys(origin_peer, current_origin, CHANNEL_ORIGIN_TRANSFER_OFFER_OBJECT_TYPE)
        if not any(verify_channel_origin_transfer(offer, key) for key in keys):
            raise LinkProtocolError(
                f"channel_origin_transfer_offer from current origin {current_origin} does not verify "
                "against its signing keys"
            )
        self.channel_lifecycle.record_offer(channel_id, offer)
        self.known_event_ids.add(offer.content_id)
        self.events[offer.content_id] = raw
        return offer.content_id

    def _accept_channel_transfer_accepted(self, raw: dict) -> str | None:
        """Issue #1359 (Decision 5): the second half, signed by the node the
        outstanding offer names; only this moves the channel's origin."""
        accepted = ChannelOriginTransferAccepted.from_dict(raw)
        if accepted.content_id in self.known_event_ids:
            return None
        channel_id = accepted.payload.get("channel_id")
        if self.channel_lifecycle.board_lifecycle_head.get(channel_id) == accepted.content_id:
            # A resend of the acceptance already in force (as for a board).
            self.known_event_ids.add(accepted.content_id)
            self.events.setdefault(accepted.content_id, raw)
            return None
        offer = self.channel_lifecycle.pending_offer(channel_id)
        if offer is None:
            raise MissingDependency(
                f"received a channel_origin_transfer_accepted for channel_id {channel_id!r}, which has no "
                "outstanding offer on file -- refusing (no relay from a stranger yet)"
            )
        if accepted.payload.get("previous_event_id") != offer.content_id:
            raise LinkProtocolError(
                f"channel_origin_transfer_accepted for channel_id {channel_id!r} does not reference the "
                f"outstanding offer ({offer.content_id!r})"
            )
        new_origin = offer.payload.get("new_origin_fingerprint")
        if accepted.payload.get("new_origin_fingerprint") != new_origin:
            raise LinkProtocolError(
                f"channel_origin_transfer_accepted for channel_id {channel_id!r} names a new origin that "
                "doesn't match the offer it's accepting"
            )
        new_peer = self.known_identity(new_origin)
        if new_peer is None:
            raise MissingDependency(
                f"received a channel_origin_transfer_accepted for channel_id {channel_id!r} whose new "
                f"origin ({new_origin!r}) has no completed hello with this node -- refusing",
                missing_identity=new_origin,
            )
        keys = self._resolve_sender_content_keys(new_peer, new_origin, CHANNEL_ORIGIN_TRANSFER_ACCEPTED_OBJECT_TYPE)
        if not any(verify_channel_origin_transfer(accepted, key) for key in keys):
            raise LinkProtocolError(
                f"channel_origin_transfer_accepted from new origin {new_origin} does not verify against "
                "its signing keys"
            )
        self.channel_lifecycle.record_acceptance(
            channel_id, new_origin_fingerprint=new_origin, accepted_content_id=accepted.content_id,
        )
        self.known_event_ids.add(accepted.content_id)
        self.events[accepted.content_id] = raw
        return accepted.content_id

    def _channel_lifecycle_chain(self, channel_id: str) -> list[dict]:
        """A linked channel's lifecycle events on file, newest first, for fork
        evidence -- `_lifecycle_chain`'s walk, for a channel."""
        chain: list[dict] = []
        genesis = self.channel_events.genesis_for(channel_id)
        cursor = self.channel_lifecycle.board_lifecycle_head.get(channel_id)
        while cursor is not None and len(chain) < _MAX_FORK_SCAN:
            if genesis is not None and cursor == genesis.content_id:
                break
            raw = self.events.get(cursor)
            if not isinstance(raw, dict):
                break
            chain.append(raw)
            cursor = raw.get("envelope", {}).get("payload", {}).get("previous_event_id")
        return chain

    def _accept_channel_topic(self, raw: dict) -> str | None:
        """Issue #1357, Decision 4: a linked channel's topic, signed by its
        origin or by a delegated moderator's home node with `topic`. The
        newest wins, decided where it is stored."""
        event = ChannelTopic.from_dict(raw)
        if event.content_id in self.known_event_ids:
            return None
        problem = channel_topic_problem(event.payload)
        if problem is not None:
            raise LinkProtocolError(problem)
        signer, signer_peer = self._channel_moderation_signer(event.payload, "topic", "channel_topic")
        keys = self._resolve_sender_content_keys(signer_peer, signer, CHANNEL_TOPIC_OBJECT_TYPE)
        if not any(verify_channel_topic(event, key) for key in keys):
            raise LinkProtocolError(f"channel_topic from {signer} does not verify against its signing keys")
        self.known_event_ids.add(event.content_id)
        self.events[event.content_id] = raw
        return event.content_id

    def _channel_moderation_signer(self, payload: dict, permission: str, what: str):
        """Who must have signed a moderation event for a linked channel: its
        origin, or -- with `moderator` -- that moderator's home node, once the
        origin's roster grants `permission` (Decision 2)."""
        channel_id = payload["channel_id"]
        genesis = self.channel_events.genesis_for(channel_id)
        if genesis is None:
            raise MissingDependency(
                f"received a {what} for channel_id {channel_id!r}, which has no verified "
                "channel_genesis on file -- refusing (no relay from a stranger yet)"
            )
        origin = self.current_channel_origin(channel_id)
        if "moderator" in payload:
            return self._delegated_signer(
                payload, kind="channel", resource_id=channel_id, origin=origin, permission=permission, what=what,
            )
        peer = self.known_identity(origin)
        if peer is None:
            raise MissingDependency(
                f"received a {what} for channel_id {channel_id!r} whose origin ({origin!r}) "
                "has no completed hello with this node -- refusing (no relay from a stranger)",
                missing_identity=origin,
            )
        return origin, peer

    def _accept_channel_restriction(self, raw: dict) -> str | None:
        """Issue #1357, Decision 3: a mute or ban in a linked channel, signed
        by its origin or by a delegated moderator's home node with
        `moderate`. Which one is in force is decided where it is stored
        (`netbbs.link.channel_moderation`). Returns the content ID when newly
        accepted, `None` when known."""
        event = ChannelRestriction.from_dict(raw)
        if event.content_id in self.known_event_ids:
            return None
        payload = event.payload
        problem = channel_restriction_problem(payload)
        if problem is not None:
            raise LinkProtocolError(problem)
        signer, signer_peer = self._channel_moderation_signer(payload, "moderate", "channel_restriction")
        keys = self._resolve_sender_content_keys(signer_peer, signer, CHANNEL_RESTRICTION_OBJECT_TYPE)
        if not any(verify_channel_restriction(event, key) for key in keys):
            raise LinkProtocolError(f"channel_restriction from {signer} does not verify against its signing keys")
        self.known_event_ids.add(event.content_id)
        self.events[event.content_id] = raw
        return event.content_id

    def record_moderator_roster(self, raw: dict, effective_at: str) -> None:
        """Keep `raw` as its origin's roster in force when it is newer, by
        effective time then content id (Decision 8) -- the same order the
        stored copy keeps (`netbbs.link.moderators.store_received_roster`)."""
        payload = raw["envelope"]["payload"]
        origin = payload["origin_fingerprint"]
        content_id = event_content_id(raw["envelope"])
        held = self.moderator_rosters.get(origin)
        if held is None or (effective_at, content_id) > (held[0], held[1]):
            self.moderator_rosters[origin] = (effective_at, content_id, list(payload["entries"]))

    def _check_root_on_board(self, root_post_id: str, board_id: str, what: str) -> None:
        """A moderator's revision is authorized for the board it names, so it
        must be a revision of a post on that board (review of #1361): else a
        grant on one board would reach posts on any other."""
        root = self.events[root_post_id]["envelope"]["payload"].get("board_id")
        if root != board_id:
            raise LinkProtocolError(
                f"{what} names board_id {board_id!r}, but its root post {root_post_id!r} is on {root!r}"
            )

    def _delegated_board_signer(self, payload: dict, board_id: str, permission: str, what: str):
        """For a board moderator event carrying `moderator` (issue #1357,
        Decision 2): see `_delegated_signer`, against the board's current
        origin."""
        return self._delegated_signer(
            payload, kind="board", resource_id=board_id, origin=self.current_board_origin(board_id),
            permission=permission, what=what,
        )

    def _delegated_signer(self, payload: dict, *, kind: str, resource_id: str, origin: str, permission: str, what: str):
        """For a moderation event carrying `moderator` (issue #1357,
        Decision 2): the moderator's home node, once `origin`'s roster here
        grants them `permission` on the resource. Revocation is on receipt: a
        roster without the grant refuses the event whatever its `created_at`
        says. Returns `(fingerprint, peer)`."""
        moderator = payload.get("moderator")
        if (
            not isinstance(moderator, dict)
            or set(moderator) != {"kind", "home_node_fingerprint", "local_user_id"}
            or moderator.get("kind") != "node_vouched_user"
            or not isinstance(moderator.get("home_node_fingerprint"), str)
            or not isinstance(moderator.get("local_user_id"), str)
        ):
            raise LinkProtocolError(f"{what} names a malformed moderator -- refusing")
        home = moderator["home_node_fingerprint"]
        if home == origin:
            raise LinkProtocolError(f"{what} names a moderator of the origin itself -- refusing")
        roster = self.moderator_rosters.get(origin)
        granted = _delegated_permissions(
            roster[2] if roster is not None else [],
            home_node_fingerprint=home, local_user_id=moderator["local_user_id"],
            resource_kind=kind, resource_id=resource_id,
            community_ids=self.community_events.communities_listing(origin, kind + "s", resource_id),
        )
        if permission not in granted:
            raise LinkProtocolError(
                f"{what} by {moderator['local_user_id']!r} of {home}, whom the {kind}'s origin's roster "
                f"here does not let {permission} -- refusing"
            )
        peer = self.known_identity(home)
        if peer is None:
            raise MissingDependency(
                f"received a {what} by a moderator of {home}, which has no completed hello with this "
                "node -- refusing (no relay from a stranger)",
                missing_identity=home,
            )
        return home, peer

    def _accept_opaque(self, raw: dict, object_type: object) -> str | None:
        """Take an event of a type this node does not understand (issue
        #1022): only its shape and size are checked, since who must sign it
        depends on the type. Returns its content id, or `None` if it is
        already known. Persisting it, within the per-peer bounds, is
        `netbbs.link.transport.persist_accepted_events`' job."""
        if not isinstance(object_type, str) or not _OPAQUE_TYPE_RE.fullmatch(object_type):
            raise LinkProtocolError(f"malformed event object_type: {object_type!r}")
        if not isinstance(raw.get("signature"), str) or not isinstance(raw["envelope"].get("payload"), dict):
            raise LinkProtocolError(f"malformed {object_type} event")
        if len(json.dumps(raw, separators=(",", ":"))) > OPAQUE_EVENT_MAX_BYTES:
            raise LinkProtocolError(
                f"{object_type} event is larger than the {OPAQUE_EVENT_MAX_BYTES} bytes this node keeps "
                "of an event type it does not understand"
            )
        try:
            content_id = event_content_id(raw["envelope"])
        except Exception as exc:  # noqa: BLE001 -- unvalidated input
            raise LinkProtocolError(f"malformed {object_type} event: {exc}") from exc
        if content_id in self.known_event_ids:
            return None
        self.known_event_ids.add(content_id)
        self.events[content_id] = raw
        return content_id
