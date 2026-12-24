"""
Caller-facing MRC bridge wiring in `netbbs.net.chat_flow` (issue #275):
the real `_chat_loop` driven by a scripted `FakeSession`, a real
`MrcBridge` connected to `tests.mrc_fake_hub.FakeMrcHub` over loopback
-- the join notice, message relay, `/who`/`/names`/`/mrc`, the leave
LOGOFF, and an inbound MRC line rendered to the caller as an external
author. `mrc_bridge=None` (no running node) must leave chat exactly as
it was.
"""

from __future__ import annotations

import asyncio
import contextlib
import random

import pytest

from netbbs.auth.users import create_user
from netbbs.chat.channels import create_channel
from netbbs.chat.hub import ChatHub
from netbbs.chat.mailbox import MessageMailbox
from netbbs.chat.presence import PresenceRegistry
from netbbs.chat.scrollback import get_scrollback
from netbbs.mrc.bridge import MrcBridge, MrcState
from netbbs.mrc.settings import MrcSettings, save_mrc_settings, set_mrc_paused, set_mrc_room
from netbbs.net import chat_flow
from netbbs.net.char_input import InputHistory
from netbbs.rendering.ansi import strip_ansi
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane
from tests.mrc_fake_hub import FakeMrcHub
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
    return create_user(db, "sysop", password="hunter2", user_level=255)


@pytest.fixture
def alice(db):
    return create_user(db, "alice", password="hunter2", user_level=10)


@pytest.fixture
def channel(db, sysop):
    return create_channel(db, "lobby", creator=sysop)


class _Rig:
    """One fake hub plus one connected bridge, torn down together."""

    def __init__(self, fake: FakeMrcHub, bridge: MrcBridge):
        self.fake = fake
        self.bridge = bridge

    async def close(self) -> None:
        await self.bridge.close()
        await self.fake.close()


async def _rig(db, lane, hub, channel, *, room: str = "lobby") -> _Rig:
    fake = FakeMrcHub()
    await fake.start()
    save_mrc_settings(db, MrcSettings(enabled=True, host="127.0.0.1", port=fake.port, tls=False, site_name="My Board"))
    set_mrc_room(db, channel, room)
    bridge = MrcBridge(
        hub=hub, lane=lane, version="5.7.0", rng=random.Random(1),
        min_backoff_seconds=0.05, max_backoff_seconds=0.2, stable_after_seconds=0.0, per_user_interval_seconds=0.0,
    )
    await bridge.start()
    deadline = asyncio.get_running_loop().time() + 30.0
    while bridge.state is not MrcState.CONNECTED:
        assert asyncio.get_running_loop().time() < deadline, bridge.status()
        await asyncio.sleep(0.01)
    return _Rig(fake, bridge)


class _QueueSession(FakeSession):
    """`FakeSession` whose input arrives through a queue, so a test can
    push a line *after* the chat loop has already joined the channel --
    `FakeSession.read_line` itself blocks forever once its scripted
    list is exhausted and never looks again."""

    def __init__(self):
        super().__init__([])
        self.inputs: asyncio.Queue[str] = asyncio.Queue()

    async def read_line(self, echo=True, history=None, completer=None, *, live_buffer=None, lock=None, list_candidates=None, **_ignored):
        return await self.inputs.get()


async def _run(lane, hub, presence, channel, user, lines, *, mrc_bridge=None, while_joined=None):
    """Drive `_chat_loop`. With `while_joined`, the scripted `lines` are
    fed only once the caller is actually in the channel (a `ChatHub`
    participant), after that coroutine ran -- so the fake hub can push
    inbound traffic the caller is there to receive."""
    mailbox = MessageMailbox()
    history = InputHistory()
    if while_joined is None:
        session = FakeSession(lines)
        loop_coro = chat_flow._chat_loop(session, lane, hub, presence, mailbox, history, channel, user, mrc_bridge=mrc_bridge)
        return session, await asyncio.wait_for(loop_coro, timeout=4)

    session = _QueueSession()
    task = asyncio.create_task(
        chat_flow._chat_loop(session, lane, hub, presence, mailbox, history, channel, user, mrc_bridge=mrc_bridge)
    )
    # Both tasks' whole lifetimes are owned from here (AGENTS.md, "own
    # async tasks" -- Codex review, the same finding `_browse_until`
    # took one round earlier, and then the callback task this very fix
    # introduced took one round after that).
    # `while_joined` now waits on conditions that can time out or raise,
    # and an early exit used to leave this loop running into the
    # fixtures' teardown with its own exception unretrieved -- so a chat
    # loop that died before rendering what was awaited was reported as
    # the wait's five-second timeout instead.
    callback = None
    try:
        # `_wait_for` watches the task too: a loop that has already
        # finished means the condition will never hold, and whatever it
        # died of is the failure worth reporting.
        await _wait_for(
            lambda: hub.participant_count(channel.name) > 0,
            what="the caller to join the channel", timeout=2.0, task=task,
        )
        # `while_joined` is handed the session so it can wait for what
        # it pushed to actually arrive, rather than sleeping a fixed
        # interval and hoping (issue #536). The join above already waits
        # on a condition; inbound delivery deserves the same treatment.
        #
        # Raced against the chat loop rather than simply awaited (Codex
        # review). The callback does its own waiting, and a loop that
        # dies while it waits would otherwise let it spend its whole
        # timeout -- after which the timeout is the exception reported
        # and the real one is retrieved and dropped by the cleanup
        # below. Whichever finishes first decides.
        callback = asyncio.ensure_future(while_joined(session))
        await asyncio.wait({callback, task}, return_when=asyncio.FIRST_COMPLETED)
        if task.done() and not callback.done():
            callback.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await callback
            # Re-raises whatever the loop died of. A loop that merely
            # ended says so instead.
            task.result()
            raise AssertionError("the chat loop ended before while_joined finished")
        await callback
        for line in lines:
            session.inputs.put_nowait(line)
        return session, await asyncio.wait_for(task, timeout=4)
    finally:
        # `callback` included, and for the reason `task` is: an outer
        # cancellation -- a test-level timeout, say -- can land while
        # `asyncio.wait` is pending, and a callback left running then
        # goes on driving the session and the bridge through the
        # fixtures' teardown, with its own exception unretrieved.
        # Cancelled first, then gathered, and nothing raised from here
        # (Codex review). Cancelling a chat loop can raise from its own
        # database/MRC leave cleanup, and awaiting each task in turn
        # meant that exception replaced the assertion or callback
        # failure this block is unwinding -- or, if the first one raised,
        # meant the second was never cancelled at all. `return_exceptions`
        # retrieves every outcome without letting any of them speak over
        # the failure already in flight.
        owned = [t for t in (callback, task) if t is not None]
        for task_to_stop in owned:
            task_to_stop.cancel()
        await asyncio.gather(*owned, return_exceptions=True)


async def _wait_for(predicate, *, what: str, timeout: float = 5.0, task=None) -> None:
    """Wait until `predicate()` holds, or fail saying what never came.

    Issue #536: several tests here pushed a line into the fake hub, slept
    a fixed fraction of a second, and asserted. That is a bet on the host
    being fast enough -- one this project lost the first time the suite
    ran on its own NetBSD box, where the same tests failed
    deterministically. A generous timeout costs nothing when the
    condition is met promptly, which is the normal case, and the failure
    message names what was being waited for instead of leaving a missing
    line of text to be reverse-engineered.

    `task`, if given, is the session driving the condition. Without it a
    session that fails before rendering what is awaited is reported as a
    timeout five seconds later, and the real exception is then lost to
    the caller's cleanup -- the secondary failure replacing the actual
    one (Codex review).
    """
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if task is not None and task.done():
            # Re-raises whatever the session died of; a session that
            # simply ended says so, rather than timing out in silence.
            task.result()
            raise AssertionError(f"the session ended before {what}")
        assert asyncio.get_running_loop().time() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


def _text(session: FakeSession) -> str:
    return strip_ansi("\n".join(session.written))


def test_join_announces_caller_and_explains_the_bridge(db, lane, hub, presence, channel, alice):
    async def scenario():
        rig = await _rig(db, lane, hub, channel)
        try:
            session, _ = await _run(lane, hub, presence, channel, alice, ["/quit"], mrc_bridge=rig.bridge)
            text = _text(session)
            normalized = " ".join(text.split())
            assert "bridged to MRC room #lobby on 127.0.0.1" in normalized
            assert "your handle 'alice' is visible" in normalized
            newroom = await rig.fake.wait_for(lambda p: p.body == "NEWROOM::lobby")
            assert newroom.from_user == "alice"
            await rig.fake.wait_for(lambda p: p.body == "LOGOFF" and p.from_user == "alice")
        finally:
            await rig.close()
    asyncio.run(scenario())


def test_message_and_action_are_relayed_under_the_callers_handle(db, lane, hub, presence, channel, alice):
    async def scenario():
        rig = await _rig(db, lane, hub, channel)
        try:
            session, _ = await _run(
                lane, hub, presence, channel, alice, ["hello mrc", "/me waves", "/quit"], mrc_bridge=rig.bridge,
            )
            # Issue #298: the wire body carries the handle in the network's
            # own convention, so other boards show who said it.
            chat = await rig.fake.wait_for(lambda p: p.body == "|08<|14alice|08>|16|07 hello mrc")
            assert (chat.from_user, chat.from_site, chat.to_room) == ("alice", "My_Board", "lobby")
            await rig.fake.wait_for(lambda p: p.body == "|15* |13alice waves")
            assert "not relayed" not in _text(session)
            assert [m.body for m in get_scrollback(db, channel) if m.kind == "message"] == ["hello mrc"]
        finally:
            await rig.close()
    asyncio.run(scenario())


def test_inbound_mrc_line_is_rendered_as_an_external_author(db, lane, hub, presence, channel, alice):
    async def scenario():
        rig = await _rig(db, lane, hub, channel)
        try:
            async def push(session):
                await rig.fake.send_line("bob~Other~lobby~~~lobby~|12greetings \x1b[31mfrom afar~")
                await _wait_for(
                    lambda: "greetings from afar" in _text(session),
                    what="the inbound MRC line to be rendered",
                )

            session, _ = await _run(
                lane, hub, presence, channel, alice, ["/quit"], mrc_bridge=rig.bridge, while_joined=push,
            )
            text = _text(session)
            assert "[MRC] <bob@Other> greetings from afar" in text
            # The remote line's own SGR was stripped at the wire boundary.
            assert "\x1b[31m" not in "\n".join(session.written)
            recorded = [m for m in get_scrollback(db, channel) if m.kind == "message"]
            assert [(m.author_label, m.author_fingerprint, m.body) for m in recorded] == [
                ("bob@Other (MRC)", None, "|12greetings from afar"),
            ]
        finally:
            await rig.close()
    asyncio.run(scenario())


def test_who_names_and_mrc_show_the_hub_roster_and_link_state(db, lane, hub, presence, channel, alice):
    async def scenario():
        rig = await _rig(db, lane, hub, channel)
        try:
            rig.fake.users[("other", "bob")] = "lobby"
            rig.fake.users[("third", "carol")] = "lobby"
            session, _ = await _run(
                lane, hub, presence, channel, alice, ["/who", "/names", "/mrc", "/quit"], mrc_bridge=rig.bridge,
            )
            # The roster arrives asynchronously from the hub's USERLIST
            # reply; a second pass once it has landed is the real check.
            await rig.fake.wait_for(lambda p: p.body == "USERLIST")
            deadline = asyncio.get_running_loop().time() + 30.0
            while not rig.bridge.remote_roster(channel):
                assert asyncio.get_running_loop().time() < deadline
                await asyncio.sleep(0.01)
            session, _ = await _run(
                lane, hub, presence, channel, alice, ["/who", "/names", "/mrc", "/quit"], mrc_bridge=rig.bridge,
            )
            text = _text(session)
            assert "bob@other (on MRC)" in text
            assert "carol@third (on MRC)" in text
            assert "bob@other (on MRC), carol@third (on MRC)" in text  # /names
            rows = [" ".join(line.split()) for line in text.splitlines()]
            assert "bob@other on MRC" in rows and "carol@third on MRC" in rows  # /who
            assert "Room #lobby" in rows and "Link CONNECTED" in rows  # /mrc
            assert any(row.startswith("Hub 127.0.0.1:") for row in rows)
            assert "Users 2 on MRC: bob@other, carol@third" in rows
        finally:
            await rig.close()
    asyncio.run(scenario())


def test_paused_bridge_is_honest_in_mrc_and_status_line(db, lane, hub, presence, channel, alice):
    async def scenario():
        rig = await _rig(db, lane, hub, channel)
        try:
            set_mrc_paused(db, channel, True)
            await rig.bridge.refresh_channel_mappings()
            session, _ = await _run(lane, hub, presence, channel, alice, ["hi", "/mrc", "/quit"], mrc_bridge=rig.bridge)
            text = _text(session)
            assert "bridged to MRC room" not in text  # no opt-in banner while paused
            assert "Link paused by the SysOp -- nothing is relayed either way" in [
                " ".join(line.split()) for line in text.splitlines()
            ]
            await asyncio.sleep(0.1)
            assert not rig.fake.packets(body_prefix="hi")
            groups = chat_flow._render_chat_status_line(db, hub, presence, channel, alice)
            assert "[MRC]" not in "".join(span.text for span in groups[0])
            set_mrc_paused(db, channel, False)
            groups = chat_flow._render_chat_status_line(db, hub, presence, channel, alice)
            assert "".join(span.text for span in groups[0]).endswith("[PUBLIC][MRC]")
        finally:
            await rig.close()
    asyncio.run(scenario())


def test_offline_hub_keeps_chat_local_and_says_so(db, lane, hub, presence, channel, alice):
    async def scenario():
        rig = await _rig(db, lane, hub, channel)
        try:
            await rig.fake.close()
            deadline = asyncio.get_running_loop().time() + 30.0
            while rig.bridge.state is MrcState.CONNECTED:
                assert asyncio.get_running_loop().time() < deadline
                await asyncio.sleep(0.01)
            session, _ = await _run(lane, hub, presence, channel, alice, ["still here", "/quit"], mrc_bridge=rig.bridge)
            text = _text(session)
            assert "The MRC link is currently offline" in text
            assert "not relayed to MRC: the MRC link is offline" in text
            assert [m.body for m in get_scrollback(db, channel) if m.kind == "message"] == ["still here"]
            # Review of #275: the message is rendered and delivered locally
            # *before* the ancillary relay notice is written to the sender,
            # as the `/me` path already did.
            written = [strip_ansi(line) for line in session.written]
            rendered = max(i for i, line in enumerate(written) if "still here" in line and "not relayed" not in line)
            notice = next(i for i, line in enumerate(written) if "not relayed to MRC" in line)
            assert rendered < notice
        finally:
            await rig.bridge.close()
    asyncio.run(scenario())


def test_no_bridge_leaves_chat_untouched(db, lane, hub, presence, channel, alice):
    session, _ = asyncio.run(_run(lane, hub, presence, channel, alice, ["hello", "/mrc", "/quit"]))
    text = _text(session)
    assert "MRC room" not in text
    assert "This channel isn't bridged to MRC." in text
    assert [m.body for m in get_scrollback(db, channel) if m.kind == "message"] == ["hello"]


def test_mrc_command_is_only_suggested_in_a_mapped_channel(db, channel, alice):
    assert not chat_flow._channel_is_mrc_bridged(db, channel, alice)
    set_mrc_room(db, channel, "lobby")
    assert chat_flow._channel_is_mrc_bridged(db, channel, alice)
    assert "mrc" in chat_flow._COMMAND_INFO and "mrc" in chat_flow._COMMANDS


def test_status_counts_remote_roster_without_inventing_remote_away(db, lane, hub, presence, channel, alice):
    async def scenario():
        rig = await _rig(db, lane, hub, channel)
        try:
            async def push(session):
                # The hub answers the list asked for on entering; ours comes after.
                await _wait_for(lambda: rig.bridge.room_presence(channel)[0] is not None, what="the hub's own list")
                await rig.fake.send_line("SERVER~~~CLIENT~~lobby~USERLIST:alice@My_Board,bob@Other,carol@Third~")
                await _wait_for(lambda: len(rig.bridge.remote_roster(channel)) == 2, what="remote roster")
                await rig.fake.send_line("bob~Other~lobby~~~lobby~status repaint~")
                await _wait_for(lambda: "2 MRC" in _text(session), what="MRC occupancy in status bar")
            session, _ = await _run(lane, hub, presence, channel, alice, ["/quit"], mrc_bridge=rig.bridge, while_joined=push)
            assert "1 here (0 away)" in _text(session)
            assert "3 online" not in _text(session)
        finally:
            await rig.close()
    asyncio.run(scenario())


def test_hub_reply_rows_do_not_repaint_the_status_bar(db, lane, hub, presence, channel, alice, monkeypatch):
    render_status = chat_flow._render_chat_status_line
    paints = []

    def count_paints(*args, **kwargs):
        paints.append(None)
        return render_status(*args, **kwargs)

    async def scenario():
        clock_started = asyncio.Event()

        async def parked_clock(*args, **kwargs):
            clock_started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(chat_flow, "_render_chat_status_line", count_paints)
        monkeypatch.setattr(chat_flow, "_clock_loop", parked_clock)
        rig = await _rig(db, lane, hub, channel)
        rig.fake.reply_lines = lambda command, params: [f"help row {i}" for i in range(12)]
        try:
            async def push(session):
                await asyncio.wait_for(clock_started.wait(), timeout=2)
                before = len(paints)
                assert rig.bridge.send_hub_command(channel, alice.username, "HELP") is None
                await _wait_for(lambda: "help row 11" in _text(session), what="complete hub reply")
                await lane.run(lambda db: None)  # finish any queued status render
                assert len(paints) == before
                # Ordinary incoming chat still triggers its normal repaint.
                await rig.fake.send_line("bob~Other~lobby~~~lobby~live message~")
                await _wait_for(lambda: len(paints) > before, what="chat status repaint")

            await _run(lane, hub, presence, channel, alice, ["/quit"], mrc_bridge=rig.bridge, while_joined=push)
        finally:
            await rig.close()
    asyncio.run(scenario())
