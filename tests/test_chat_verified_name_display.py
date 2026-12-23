"""
Tests for GitHub issue #64: wiring the real-name-attestation
anti-forgery display into the live chat message stream —
`netbbs.net.chat_flow._chat_author_label`/`_render_channel_message`
and the live-session fail-closed re-check.

Distinct from `tests/test_attestation.py` (the underlying
`format_verified_name_unit`/`format_name_for_resource` primitives in
isolation) and `tests/test_chat_nick.py` (`/nick`'s own alias mechanics,
untouched here) — these drive the real `_chat_loop` dispatcher end to
end, the same way `tests/test_chat_action.py`/
`tests/test_terminal_sanitization.py` do.

`netbbs.net.chat_flow` uses the two-lane database execution model
(issue #57) -- `_chat_loop` takes a `DatabaseLane` instead of a
`Database`.
`_chat_author_label`/`_message_author_label`/`_render_channel_message`/
`_live_send_refusal` are leaf functions dispatched
*through* the lane elsewhere, unchanged here -- still called directly
with `db`, since these tests exercise them in isolation, not through
`_chat_loop`.
"""

from __future__ import annotations

import asyncio

import pytest

from netbbs.attestation import attest_name, set_display_name
from netbbs.auth.users import SYSOP_LEVEL, create_user
from netbbs.chat.channels import create_channel, update_channel
from netbbs.chat.hub import ChatHub
from netbbs.chat.mailbox import MessageMailbox
from netbbs.chat.nick import set_nick
from netbbs.chat.presence import PresenceRegistry
from netbbs.chat.scrollback import get_scrollback, record_message
from netbbs.link.node_identity import bootstrap_node_identity
from netbbs.link.protocol import LinkNode
from netbbs.link.store import save_peer
from netbbs.net import chat_flow
from netbbs.net.char_input import InputHistory
from netbbs.net.notices import pending_notices
from netbbs.rendering import MUTED_COLOR, VERIFIED_COLOR, fg
from netbbs.rendering.ansi import strip_ansi
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane
from tests.test_chat_flow_moderation import FakeSession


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
def hub():
    return ChatHub()


@pytest.fixture
def presence():
    return PresenceRegistry()


@pytest.fixture
def sysop(db):
    return create_user(db, "sysop", password="hunter2", user_level=SYSOP_LEVEL)


@pytest.fixture
def alice(db):
    return create_user(db, "alice", password="hunter2", user_level=10)


@pytest.fixture
def bob(db):
    return create_user(db, "bob", password="hunter2", user_level=10)


@pytest.fixture
def open_channel(db, sysop):
    return create_channel(db, "lobby", creator=sysop)


@pytest.fixture
def gated_channel(db, sysop):
    return create_channel(db, "verified-lounge", name_requirement="verified_and_displayed", creator=sysop)


def _written(session: FakeSession) -> str:
    return "\n".join(session.written)


async def _run(lane, hub, presence, channel, user, lines):
    session = FakeSession(lines)
    mailbox = MessageMailbox()
    history = InputHistory()
    action = await asyncio.wait_for(
        chat_flow._chat_loop(session, lane, hub, presence, mailbox, history, channel, user), timeout=2
    )
    return session, action


async def _join_and_wait(lane, hub, presence, channel, user, session):
    """Same polled-join reasoning as every other chat test file: joining
    happens via the lane's queued execution rather than a fixed number of
    event-loop yields, so tests must poll for it instead of assuming a
    fixed `asyncio.sleep(0)` will suffice."""
    mailbox = MessageMailbox()
    history = InputHistory()
    task = asyncio.create_task(
        chat_flow._chat_loop(session, lane, hub, presence, mailbox, history, channel, user)
    )
    while hub.participant_count(channel.name) < 1:
        await asyncio.sleep(0)
    return task, mailbox, history


# -- _chat_author_label composition -------------------------------------------


def test_non_gated_channel_shows_no_verified_styling(db, open_channel, alice, sysop):
    attest_name(db, alice, "Alice Smith", verifier=sysop)
    label = chat_flow._chat_author_label(db, open_channel, alice, verified_name="Alice Smith")
    assert label == "alice"
    assert "(=" not in label


def test_gated_channel_unverified_user_shows_no_verified_styling(db, gated_channel, alice):
    label = chat_flow._chat_author_label(db, gated_channel, alice, verified_name=None)
    assert label == "alice"


def test_gated_channel_verified_no_nick_uses_display_name_or_username(db, gated_channel, alice, sysop):
    set_display_name(db, alice, "Al")
    attest_name(db, alice, "Alice Smith", verifier=sysop)
    label = chat_flow._chat_author_label(db, gated_channel, alice, verified_name="Alice Smith")
    assert label.startswith("Al ")
    assert "(=Alice Smith=)" in label
    assert fg(VERIFIED_COLOR) in label


def test_gated_channel_verified_with_nick_is_alias_username_and_real_name(db, gated_channel, alice, sysop):
    # Issue #64 kept the display name out of this form; issue #843 puts
    # the username beside the alias: "nick|username (=Real Name=)".
    set_display_name(db, alice, "Al")
    set_nick(db, alice, "ali")
    attest_name(db, alice, "Alice Smith", verifier=sysop)
    label = chat_flow._chat_author_label(db, gated_channel, alice, verified_name="Alice Smith")
    assert strip_ansi(label) == "ali (alice) (=Alice Smith=)"


def test_unresolvable_author_never_gets_verified_styling(db, gated_channel):
    record_message(db, gated_channel, kind="message", author_label="ghost", body="hello")
    message = get_scrollback(db, gated_channel)[0]
    label = chat_flow._message_author_label(db, gated_channel, message, None)
    assert label == "ghost"
    assert "\x1b[" not in label


def test_live_linked_channel_message_surfaces_an_undismissed_node_identity_collision(
    db, open_channel, alice, tmp_path,
):
    def peer(label: str):
        node = LinkNode(identity=bootstrap_node_identity(tmp_path / label))
        return node.handle_hello(node.build_hello(
            addresses=None, outgoing_only=True, created_at="2026-09-04T00:00:00+00:00",
            friendly_name="Familiar Node", canonical_dns_name=f"{label}.example.org",
        ))

    original = peer("original")
    replacement = peer("replacement")
    save_peer(db, original)
    save_peer(db, replacement)
    message = record_message(
        db, open_channel, kind="message", author_label="remote-user@Familiar Node",
        author_fingerprint=replacement.fingerprint, body="hello from the replacement",
    )

    rendered = chat_flow._render_channel_message(db, open_channel, alice, message)

    assert "Caution: this familiar node name has a different cryptographic identity." in rendered
    # Two known nodes go by the name, so it keeps its DNS name (issue #899).
    assert "<remote-user@Familiar Node · replacement.example.org>" in strip_ansi(rendered)
    assert "hello from the replacement" in rendered


# -- live self / live other / scrollback replay parity ------------------------


def test_live_message_shows_verified_unit_to_sender_and_recipient(db, lane, hub, presence, gated_channel, alice, bob, sysop):
    attest_name(db, alice, "Alice Smith", verifier=sysop)
    attest_name(db, bob, "Bob Jones", verifier=sysop)  # or he could not be there
    set_nick(db, alice, "ali")

    async def scenario():
        watcher = FakeSession()
        watcher_task, mailbox, history = await _join_and_wait(lane, hub, presence, gated_channel, bob, watcher)

        actor = FakeSession(["hello everyone", "/quit"])
        await asyncio.wait_for(
            chat_flow._chat_loop(actor, lane, hub, presence, mailbox, history, gated_channel, alice), timeout=2
        )
        watcher_task.cancel()
        await asyncio.gather(watcher_task, return_exceptions=True)
        return actor, watcher

    actor_session, watcher_session = asyncio.run(scenario())
    for text in (_written(actor_session), _written(watcher_session)):
        assert "ali (alice)" in strip_ansi(text)
        assert "(=Alice Smith=)" in text
        assert "hello everyone" in text


def test_scrollback_replay_matches_live_rendering(db, lane, hub, presence, gated_channel, alice, bob, sysop):
    attest_name(db, alice, "Alice Smith", verifier=sysop)
    set_nick(db, alice, "ali")

    asyncio.run(_run(lane, hub, presence, gated_channel, alice, ["hello everyone", "/quit"]))

    late_session, _ = asyncio.run(_run(lane, hub, presence, gated_channel, bob, ["/quit"]))
    replay_text = _written(late_session)
    assert "ali (alice)" in strip_ansi(replay_text)
    assert "(=Alice Smith=)" in replay_text
    assert "hello everyone" in replay_text


def test_me_action_shows_verified_unit(db, lane, hub, presence, gated_channel, alice, sysop):
    attest_name(db, alice, "Alice Smith", verifier=sysop)
    session, _ = asyncio.run(_run(lane, hub, presence, gated_channel, alice, ["/me waves", "/quit"]))
    text = _written(session)
    assert "(=Alice Smith=)" in text
    assert "waves" in text


def test_join_notice_shows_verified_unit_to_other_participant(db, lane, hub, presence, gated_channel, alice, bob, sysop):
    attest_name(db, alice, "Alice Smith", verifier=sysop)
    attest_name(db, bob, "Bob Jones", verifier=sysop)  # or he could not be there

    async def scenario():
        watcher = FakeSession()
        watcher_task, mailbox, history = await _join_and_wait(lane, hub, presence, gated_channel, bob, watcher)
        await asyncio.wait_for(
            chat_flow._chat_loop(
                FakeSession(["/quit"]), lane, hub, presence, mailbox, history, gated_channel, alice
            ),
            timeout=2,
        )
        watcher_task.cancel()
        await asyncio.gather(watcher_task, return_exceptions=True)
        return watcher

    watcher_session = asyncio.run(scenario())
    text = _written(watcher_session)
    assert "has joined the channel" in text
    assert "(=Alice Smith=)" in text


# -- frozen at writing (design doc §5.5) ----------------------------------------


def test_a_line_written_before_verification_never_gains_the_unit(db, gated_channel, alice, bob, sysop):
    recorded = record_message(
        db, gated_channel, kind="message", author_label=alice.username, body="hi", author_user_id=alice.id,
    )
    attest_name(db, alice, "Alice Smith", verifier=sysop)
    replayed = get_scrollback(db, gated_channel)[0]
    assert replayed.id == recorded.id and replayed.author_verified_name is None
    assert "(=" not in chat_flow._render_channel_message(db, gated_channel, bob, replayed)


def test_a_line_keeps_the_name_it_was_written_under(db, gated_channel, alice, bob, sysop):
    from netbbs.attestation import revoke_attestation

    attest_name(db, alice, "Alice Smith", verifier=sysop)
    record_message(db, gated_channel, kind="message", author_label=alice.username, body="hi", author_user_id=alice.id)
    attest_name(db, alice, "Alice Jones", verifier=sysop)
    replayed = get_scrollback(db, gated_channel)[0]
    rendered = chat_flow._render_channel_message(db, gated_channel, bob, replayed)
    assert "(=Alice Smith=)" in rendered and "Jones" not in rendered
    revoke_attestation(db, alice, "name", actor=sysop)
    assert "(=Alice Smith=)" in chat_flow._render_channel_message(db, gated_channel, bob, replayed)


def test_a_channel_that_stops_displaying_names_shows_no_frozen_unit(db, gated_channel, alice, bob, sysop):
    attest_name(db, alice, "Alice Smith", verifier=sysop)
    record_message(db, gated_channel, kind="message", author_label=alice.username, body="hi", author_user_id=alice.id)
    channel = update_channel(
        db, gated_channel, name=gated_channel.name, description=gated_channel.description,
        min_level=gated_channel.min_level, category_id=gated_channel.category_id, pinned=gated_channel.pinned,
        hidden=gated_channel.hidden, members_only=gated_channel.members_only,
        allow_member_invites=gated_channel.allow_member_invites, min_age=gated_channel.min_age,
        name_requirement=None, community_id=gated_channel.community_id, changed_by=sysop,
    )
    replayed = get_scrollback(db, channel)[0]
    assert replayed.author_verified_name == "Alice Smith"
    assert "(=" not in chat_flow._render_channel_message(db, channel, bob, replayed)


# -- SGR sequencing: nested colored segments must not swallow the outer color


def test_verified_unit_does_not_swallow_trailing_color(db, gated_channel, alice, sysop):
    attest_name(db, alice, "Alice Smith", verifier=sysop)
    recorded = record_message(
        db, gated_channel, kind="join", author_label=alice.username, author_fingerprint=alice.fingerprint,
        author_user_id=alice.id,
    )
    line = chat_flow._render_channel_message(db, gated_channel, alice, recorded)
    assert "(=Alice Smith=)" in line
    suffix_index = line.index(" has joined the channel.")
    # MUTED_COLOR must be freshly re-established immediately before the
    # trailing text, not left however the verified unit's own reset left
    # it -- the exact nesting hazard GitHub issue #64 point 4 flagged.
    assert line[suffix_index - len(fg(MUTED_COLOR)) : suffix_index] == fg(MUTED_COLOR)


# -- fail-closed live re-check (GitHub issue #64 point 5) ---------------------


def test_a_verified_caller_may_stay_and_send(db, gated_channel, alice, sysop):
    attest_name(db, alice, "Alice Smith", verifier=sysop)
    assert chat_flow._live_send_refusal(db, gated_channel, alice) is None


def test_an_unverified_caller_may_not_stay_or_send(db, gated_channel, alice):
    assert chat_flow._live_send_refusal(db, gated_channel, alice) is not None


def _tighten_to_verified_and_displayed(db, channel, *, changed_by):
    return update_channel(
        db,
        channel,
        name=channel.name,
        description=channel.description,
        min_level=channel.min_level,
        category_id=channel.category_id,
        pinned=channel.pinned,
        hidden=channel.hidden,
        members_only=channel.members_only,
        allow_member_invites=channel.allow_member_invites,
        min_age=channel.min_age,
        name_requirement="verified_and_displayed",
        community_id=channel.community_id,
        changed_by=changed_by,
    )


def test_message_refused_once_channel_becomes_gated_mid_session(db, lane, hub, presence, open_channel, alice, sysop):
    # alice's session "joined" (entered _chat_loop) while the channel was
    # still open -- the channel is tightened *after* that, simulating a
    # long-lived session whose entry-time authorization has gone stale.
    stale_channel = open_channel
    _tighten_to_verified_and_displayed(db, open_channel, changed_by=sysop)

    session, action = asyncio.run(_run(lane, hub, presence, stale_channel, alice, ["still here", "/quit"]))

    assert isinstance(action, chat_flow._ToPicker)
    # Carried to the channel list the caller lands on (issue #716): written
    # here, the chat screen's exit clear would take it.
    assert "no longer meet" in "".join(pending_notices(session))
    kinds = [m.kind for m in get_scrollback(db, open_channel)]
    assert "message" not in kinds  # the refused send was never recorded


def test_me_action_refused_once_channel_becomes_gated_mid_session(db, lane, hub, presence, open_channel, alice, sysop):
    stale_channel = open_channel
    _tighten_to_verified_and_displayed(db, open_channel, changed_by=sysop)

    session, action = asyncio.run(_run(lane, hub, presence, stale_channel, alice, ["/me waves", "/quit"]))

    assert isinstance(action, chat_flow._ToPicker)
    # Carried to the channel list the caller lands on (issue #716): written
    # here, the chat screen's exit clear would take it.
    assert "no longer meet" in "".join(pending_notices(session))
    kinds = [m.kind for m in get_scrollback(db, open_channel)]
    assert "action" not in kinds


def test_message_still_accepted_when_requirements_still_met(db, lane, hub, presence, gated_channel, alice, sysop):
    attest_name(db, alice, "Alice Smith", verifier=sysop)
    session, action = asyncio.run(_run(lane, hub, presence, gated_channel, alice, ["hi there", "/quit"]))
    assert isinstance(action, chat_flow._Quit)
    assert "hi there" in _written(session)
