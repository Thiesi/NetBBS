"""Every request a quarantined node may no longer make, one test each (issue #1638).

`LinkServer` asks the trust policy in each request handler of its own, so each
of those questions needs its own proof. Every request here is complete and
correctly signed: it is answered while its node is trusted, and the policy is
the only thing that refuses it afterwards.
"""

from __future__ import annotations

import asyncio
import secrets

import aiohttp
import pytest

from netbbs.link.enforcement import (
    REASON_NODE_QUARANTINED,
    REASON_USER_QUARANTINED,
    ensure_node_subject,
)
from netbbs.link.events import build_relay_consent_request
from netbbs.link.introduction import build_identity_request
from netbbs.link.node_identity import bootstrap_node_identity
from netbbs.link.protocol import FileChunkRequest, LinkNode
from netbbs.link.store import build_inventory_request
from netbbs.link.transport import LINK_PATH_PREFIX
from netbbs.link.trust import (
    TrustDimension,
    TrustState,
    TrustSubject,
    register_subject,
    set_trust_override,
)
from netbbs.link.trust_wire import build_trust_pull_request
from netbbs.timeutil import utc_now_iso
from tests.test_link_attestation_bundles import _bundle
from tests.test_link_transport import _hello_for, _link_message_for, _NodeDb, _run_server


class _Cast:
    """Bob's server, Alice who asks things of it, and Carol whose mail Bob
    holds. Alice is a peer, and Bob relays for her and for Carol."""

    def __init__(self, tmp_path) -> None:
        self.alice, self.bob, self.carol = (bootstrap_node_identity(name) for name in ("alice", "bob", "carol"))
        self.db = _NodeDb(tmp_path, "bob")
        self.node = LinkNode(identity=self.bob)
        self.node.handle_hello(_hello_for(LinkNode(identity=self.alice)))
        for relayed in (self.alice, self.carol):
            self.node.relaying_for[relayed.fingerprint] = utc_now_iso()
            ensure_node_subject(self.db.db, relayed.fingerprint)
            self.judge(TrustSubject.node(relayed.fingerprint), TrustState.ESTABLISHED)

    def judge(self, subject: TrustSubject, state: TrustState) -> None:
        dimensions = (
            (TrustDimension.IDENTITY_INTEGRITY, TrustDimension.RESOURCE_BEHAVIOR)
            if state == TrustState.ESTABLISHED else (TrustDimension.RESOURCE_BEHAVIOR,)
        )
        for dimension in dimensions:
            set_trust_override(self.db.db, subject, dimension, state, reason="test", now_iso=utc_now_iso())

    def pull_authorization(self):
        return build_inventory_request(
            self.db.db, signing_identity=self.alice.signing_key, requester_fingerprint=self.alice.fingerprint,
            responder_fingerprint=self.bob.fingerprint, include_inventory=False,
        )


def _by_alice(route: str):
    return lambda cast: f"{route}/{cast.alice.fingerprint}"


def _for_carol(cast: _Cast) -> str:
    return f"relay-mailbox/{cast.carol.fingerprint}/deposit"


def _pull(cast: _Cast) -> dict:
    return cast.pull_authorization().to_dict()


def _trust_pull(cast: _Cast) -> dict:
    return build_trust_pull_request(
        signing_identity=cast.alice.signing_key, requester_fingerprint=cast.alice.fingerprint,
        responder_fingerprint=cast.bob.fingerprint, issuer_fingerprint=cast.bob.fingerprint,
    ).to_dict()


def _trust_deposit(cast: _Cast) -> dict:
    return {"authorization": _pull(cast), "objects": [], "after_content_id": None}


def _identities(cast: _Cast) -> dict:
    return build_identity_request(
        signing_identity=cast.alice.signing_key, requester_fingerprint=cast.alice.fingerprint,
        responder_fingerprint=cast.bob.fingerprint, subjects=[cast.carol.fingerprint],
    ).to_dict()


def _file_chunk(cast: _Cast) -> dict:
    return FileChunkRequest(
        transfer_id=secrets.token_hex(8), file_id="no-such-file", chunk_index=0, max_chunk_size=1024,
        authorization=cast.pull_authorization(),
    ).to_dict()


def _relay_consent(cast: _Cast) -> dict:
    return build_relay_consent_request(
        signing_identity=cast.alice.signing_key, requester_fingerprint=cast.alice.fingerprint,
        relay_fingerprint=cast.bob.fingerprint, created_at=utc_now_iso(),
    ).to_dict()


def _letter_for_carol(cast: _Cast) -> dict:
    return _link_message_for(cast.alice, cast.carol.fingerprint).to_dict()


def _bundle_for_carol(cast: _Cast) -> dict:
    return {
        "attestation_bundle": _bundle(cast.alice, cast.carol).to_dict(),
        "issuer_hello": _hello_for(LinkNode(identity=cast.alice)).to_dict(),
    }


def _hello(cast: _Cast) -> dict:
    return _hello_for(LinkNode(identity=cast.alice)).to_dict()


def _ask(cast: _Cast, path, body, *, verdict) -> tuple[tuple[int, dict], tuple[int, dict]]:
    """The same kind of request before and after `verdict()`: the answers'
    status and JSON."""

    async def post(session, base_url):
        async with session.post(f"{base_url}{LINK_PATH_PREFIX}/{path(cast)}", json=body(cast)) as response:
            return response.status, await response.json()

    async def scenario():
        server = await _run_server(cast.node, lambda: _hello_for(cast.node), cast.db.lane, enforce_trust_policy=True)
        try:
            async with aiohttp.ClientSession() as session:
                base_url = f"http://127.0.0.1:{server.port}"
                before = await post(session, base_url)
                verdict()
                return before, await post(session, base_url)
        finally:
            await server.stop()

    return asyncio.run(scenario())


@pytest.fixture
def cast(tmp_path):
    cast = _Cast(tmp_path)
    yield cast
    cast.db.close()


@pytest.mark.parametrize(
    ("path", "body", "quarantined", "answer_when_trusted"),
    [
        pytest.param(_by_alice("inventory"), _pull, "alice", 200, id="inventory"),
        pytest.param(_by_alice("trust-pull"), _trust_pull, "alice", 200, id="trust-pull"),
        pytest.param(_by_alice("trust-deposit"), _trust_deposit, "alice", 200, id="trust-deposit"),
        pytest.param(_by_alice("identities"), _identities, "alice", 200, id="identities"),
        # A file Bob does not have: the policy speaks before he looks for it.
        pytest.param(_by_alice("file-chunk"), _file_chunk, "alice", 410, id="file-chunk"),
        pytest.param(_by_alice("peers"), _pull, "alice", 200, id="peer-list"),
        pytest.param(_by_alice("relay-consent"), _relay_consent, "alice", 200, id="relay-consent"),
        pytest.param(_for_carol, _letter_for_carol, "carol", 200, id="mailbox-deposit"),
        pytest.param(_for_carol, _bundle_for_carol, "carol", 200, id="attestation-deposit"),
        pytest.param(lambda cast: "relay-mailbox/pickup", _hello, "alice", 200, id="mailbox-pickup"),
    ],
)
def test_a_quarantined_nodes_request_is_refused_by_policy(cast, path, body, quarantined, answer_when_trusted):
    subject = TrustSubject.node(getattr(cast, quarantined).fingerprint)

    before, after = _ask(cast, path, body, verdict=lambda: cast.judge(subject, TrustState.QUARANTINED))

    assert before[0] == answer_when_trusted, before
    assert after == (403, {
        "error": "Link policy rejected this request", "reason_code": REASON_NODE_QUARANTINED,
    })


def test_mail_from_a_quarantined_author_is_not_held_for_its_recipient(cast):
    """A deposit names two parties. The recipient is in good standing here."""
    author = TrustSubject.user(cast.alice.fingerprint, "alice-the-user")
    register_subject(cast.db.db, author, first_accepted_at=utc_now_iso(), now_iso=utc_now_iso())

    before, after = _ask(
        cast, _for_carol, _letter_for_carol, verdict=lambda: cast.judge(author, TrustState.QUARANTINED)
    )

    assert before[0] == 200, before
    assert after == (403, {
        "error": "Link policy rejected this request", "reason_code": REASON_USER_QUARANTINED,
    })
    assert cast.db.db.connection.execute("SELECT COUNT(*) FROM link_relay_mailbox").fetchone()[0] == 1
