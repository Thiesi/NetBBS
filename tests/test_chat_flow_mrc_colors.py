"""
Issue #298 from the caller's side, on the same rig as
`tests/test_chat_flow_mrc.py` (whose fixtures and helpers this reuses):
MRC colors rendered or stripped per viewer, live and on replay, and
`/mrc <subcommand>` replies shown to the asker alone.
"""

from __future__ import annotations

import asyncio

from netbbs.chat.hub import ParticipantId
from netbbs.chat.mailbox import MessageMailbox
from netbbs.chat.scrollback import record_message
from netbbs.mrc.bridge import MrcNotice
from netbbs.net import chat_flow
from netbbs.net.char_input import InputHistory
from netbbs.net.mrc_color_preference import set_mrc_colors_enabled
from netbbs.rendering.ansi import fg
from netbbs.rendering.pipe_codes import cga_to_xterm
from tests.eventually import eventually
from tests.test_chat_flow_mrc import (  # noqa: F401 -- fixtures
    _QueueSession,
    _rig,
    _run,
    _text,
    _wait_for,
    alice,
    channel,
    db,
    hub,
    lane,
    presence,
    sysop,
)


def test_mrc_colors_are_rendered_or_stripped_per_viewer(db, lane, hub, presence, channel, alice):
    async def scenario(expect_color: bool):
        rig = await _rig(db, lane, hub, channel)
        try:
            async def push(session):
                await rig.fake.send_line("bob~Other~lobby~~~lobby~|03<|11bob|03>|16|07 |12blue words|07 here~")
                await rig.fake.send_line("bob~Other~lobby~~~lobby~|15* |13bob |09waves~")
                await rig.fake.send_line("SERVER~~~CLIENT~~~ROOMTOPIC:lobby:|14be |15excellent~")
                # Issue #536: wait for the last of the three to land
                # rather than sleeping and hoping. The topic arrives
                # after the two messages, so it is the one to watch.
                await _wait_for(
                    lambda: "excellent" in _text(session),
                    what="all three inbound MRC lines to be rendered",
                )

            session, _ = await _run(
                lane, hub, presence, channel, alice, ["/quit"], mrc_bridge=rig.bridge, while_joined=push,
            )
            raw = "\n".join(session.written)
            text = _text(session)
            # Issue #899 follow-up: an [MRC] badge in front, no "(MRC)" after the name.
            assert "[MRC] <bob@Other> blue words here" in text
            assert "(MRC)" not in text
            # The action bullet itself follows the viewer's Unicode-style
            # preference; what matters here is one name, then the words.
            assert "bob@Other waves" in text
            assert "[MRC] room topic: be excellent" in text
            assert "<bob>" not in text and "|12" not in text and "|14" not in text
            # CGA |12 light red, |09 light blue, |14 yellow -> xterm 9, 12, 11.
            assert (fg(cga_to_xterm(12)) in raw) is expect_color
            assert (fg(cga_to_xterm(9)) in raw) is expect_color
            assert (fg(cga_to_xterm(14)) in raw) is expect_color
        finally:
            await rig.close()

    asyncio.run(scenario(True))
    set_mrc_colors_enabled(db, alice, False)
    asyncio.run(scenario(False))


def test_scrollback_replay_renders_mrc_colors_the_same_way(db, lane, hub, presence, channel, alice):
    record_message(
        db, channel, kind="message", author_label="bob@Other (MRC)", author_fingerprint=None,
        body="|12earlier|07 words", external_source="mrc", index_body="earlier words",
    )

    async def scenario():
        session, _ = await _run(lane, hub, presence, channel, alice, ["/quit"])
        raw = "\n".join(session.written)
        assert "[MRC] <bob@Other> earlier words" in _text(session)
        assert fg(cga_to_xterm(12)) in raw
    asyncio.run(scenario())


def test_mrc_subcommands_ask_the_hub_and_show_the_reply_to_the_asker_only(db, lane, hub, presence, channel, alice):
    async def scenario():
        rig = await _rig(db, lane, hub, channel)
        try:
            carol_queue = hub.join(channel.name, ParticipantId("carol", 9))
            session = _QueueSession()
            task = asyncio.create_task(
                chat_flow._chat_loop(
                    session, lane, hub, presence, MessageMailbox(), InputHistory(), channel, alice,
                    mrc_bridge=rig.bridge,
                )
            )
            await rig.fake.wait_for(lambda p: p.body == "NEWROOM::lobby" and p.from_user == "alice")
            now = rig.bridge._clock()
            rig.bridge._clock = lambda: now  # a slow host must not refill the allowance
            queue_of_alice, = (q for pid, q in hub._channels[channel.name].items() if pid.username == "alice")
            answers, real_put = [], queue_of_alice.put_nowait

            def put_nowait(item):
                if isinstance(item, MrcNotice) and item.kind == "reply":
                    answers.append(item)
                real_put(item)

            queue_of_alice.put_nowait = put_nowait
            session.inputs.put_nowait("/mrc rooms")
            await rig.fake.wait_for(lambda p: p.body == "LIST" and p.from_user == "alice")
            # The next question comes after the first answer's lines, but
            # maybe before the pause that ends it.
            assert await eventually(lambda: len(answers) >= 2 and queue_of_alice.empty())
            session.inputs.put_nowait("/mrc bbses phenom")
            await rig.fake.wait_for(lambda p: p.body == "CONNECTED phenom")
            session.inputs.put_nowait("/mrc ctcp bob version")
            await rig.fake.wait_for(lambda p: p.body == "[CTCP] alice bob VERSION")
            # Three asks spent the caller's own burst (the same allowance a
            # chat line uses); the fourth waits for it to refill.
            session.inputs.put_nowait("/mrc send TOPICS")
            assert await eventually(
                lambda: "(not sent to MRC: you're sending faster than MRC allows)" in _text(session)
            )
            now += 1.1
            session.inputs.put_nowait("/mrc send TOPICS")
            await rig.fake.wait_for(lambda p: p.body == "TOPICS")
            session.inputs.put_nowait("/mrc rooms extra")
            session.inputs.put_nowait("/mrc bogus")
            session.inputs.put_nowait("/mrc ctcp bob")
            assert await eventually(lambda: _text(session).count("Usage: /mrc") == 3)
            assert await eventually(lambda: " CONNECTED reply line 2 phenom" in _text(session).splitlines())
            session.inputs.put_nowait("/quit")
            await asyncio.wait_for(task, timeout=4)
            text = _text(session)
            # One titled block per answer, even with the second asked
            # before the first went quiet, its lines indented under it
            # without a badge of their own.
            assert "MRC hub · /mrc rooms" in text and "MRC hub · /mrc bbses phenom" in text
            lines = text.splitlines()
            assert " LIST reply line 1" in lines and " LIST reply line 2" in lines
            assert " CONNECTED reply line 2 phenom" in lines
            assert "[MRC] LIST reply line" not in text
            assert text.count("Usage: /mrc") == 3
            assert "Unknown /mrc subcommand: bogus" in text
            # Carol, in the same channel, saw none of the replies.
            while not carol_queue.empty():
                item = carol_queue.get_nowait()
                assert not (isinstance(item, MrcNotice) and item.kind == "reply"), item
        finally:
            await rig.close()
    asyncio.run(scenario())


def test_mrc_subcommand_failures_are_explained(db, lane, hub, presence, channel, alice):
    async def scenario():
        rig = await _rig(db, lane, hub, channel)
        try:
            await rig.bridge.close()
            session, _ = await _run(
                lane, hub, presence, channel, alice, ["/mrc motd", "/quit"], mrc_bridge=rig.bridge,
            )
            assert "(not sent to MRC: the MRC link is offline)" in _text(session)
        finally:
            await rig.close()
    asyncio.run(scenario())


def test_required_arguments_and_the_wire_limit_are_checked_before_sending(db, lane, hub, presence, channel, alice):
    async def scenario():
        rig = await _rig(db, lane, hub, channel)
        try:
            session, _ = await _run(
                lane, hub, presence, channel, alice,
                ["/mrc info", "/mrc lastseen", "/mrc send HELP " + "x" * 200, "/mrc bbses", "/quit"],
                mrc_bridge=rig.bridge,
            )
            text = _text(session)
            assert text.count("Usage: /mrc") == 2
            assert "(not sent to MRC: that command is longer than MRC allows (140 characters))" in text
            # `bbses` takes an optional argument, so the bare form is sent.
            await rig.fake.wait_for(lambda p: p.body == "CONNECTED")
            assert not [p for p in rig.fake.received if p.body in ("INFO", "LASTSEEN") or p.body.startswith("HELP")]
        finally:
            await rig.close()
    asyncio.run(scenario())


def test_help_lists_the_subcommands(db, lane, hub, presence, channel, alice):
    async def scenario():
        rig = await _rig(db, lane, hub, channel)
        try:
            session, _ = await _run(lane, hub, presence, channel, alice, ["/help mrc", "/quit"], mrc_bridge=rig.bridge)
            # The syntax and description occupy separate aligned columns;
            # check both ends of the long syntax rather than assuming their
            # physical rows are contiguous in flattened terminal text.
            text = " ".join(_text(session).split())
            assert "/mrc [rooms|who|bbses" in text
            assert "CLIENTINFO>]" in text
            assert "Show this channel's MRC bridge" in text
            assert "you opted in." in text
        finally:
            await rig.close()
    asyncio.run(scenario())


def test_remote_nickname_color_survives_live_delivery_and_scrollback(db, lane, hub, presence, channel, alice):
    async def scenario():
        rig = await _rig(db, lane, hub, channel)
        try:
            async def push(session):
                await rig.fake.send_line("bob~Other~lobby~~~lobby~|03<|11bob|03>|16|07 distinct body~")
                await _wait_for(lambda: "distinct body" in _text(session), what="styled message")
            session, _ = await _run(lane, hub, presence, channel, alice, ["/quit"], mrc_bridge=rig.bridge, while_joined=push)
            assert fg(cga_to_xterm(11)) + "bob" in "\n".join(session.written)
            replay, _ = await _run(lane, hub, presence, channel, alice, ["/quit"], mrc_bridge=rig.bridge)
            assert fg(cga_to_xterm(11)) + "bob" in "\n".join(replay.written)
            assert _text(replay).count("[MRC] <bob@Other>") == 1
        finally:
            await rig.close()
    asyncio.run(scenario())


def test_mrc_speaker_is_badged_and_its_site_has_its_own_color(db, channel, alice):
    # Issue #899 follow-up: the site after the `@` in MRC_SITE_COLOR, never
    # NODE_COLOR, so an MRC caller does not read as a linked one.
    from netbbs.net import chat_flow
    from netbbs.rendering import MRC_SITE_COLOR, MUTED_COLOR, NODE_COLOR, colored

    message = record_message(
        db, channel, kind="message", author_label="bob@Other (MRC)", author_fingerprint=None,
        body="hi", external_source="mrc",
    )
    rendered = chat_flow._render_channel_message(db, channel, alice, message)

    assert colored("[MRC] ", fg_color=MUTED_COLOR) in rendered
    assert colored("@", fg_color=MUTED_COLOR) + colored("Other", fg_color=MRC_SITE_COLOR) in rendered
    assert colored("Other", fg_color=NODE_COLOR) not in rendered


def test_a_long_hub_answer_is_paged_and_an_empty_enter_turns_the_page(db, lane, hub, presence, channel, alice):
    from netbbs.timeutil import utc_now_iso

    async def scenario():
        rig = await _rig(db, lane, hub, channel)
        try:
            session = _QueueSession()
            session.terminal_width, session.terminal_height = 80, 12  # pages of six rows
            task = asyncio.create_task(
                chat_flow._chat_loop(
                    session, lane, hub, presence, MessageMailbox(), InputHistory(), channel, alice,
                    mrc_bridge=rig.bridge,
                )
            )
            await rig.fake.wait_for(lambda p: p.body == "NEWROOM::lobby" and p.from_user == "alice")
            session.inputs.put_nowait("/mrc bbses")
            await rig.fake.wait_for(lambda p: p.body == "CONNECTED")
            [participant] = hub.participants_for_username(channel.name, "alice")
            for index in range(20):
                await hub.send_to(channel.name, participant, MrcNotice(f"board {index:02}", utc_now_iso(), kind="reply"))
            assert await eventually(lambda: "PgDn more · PgUp back · Esc done" in _text(session))
            text = _text(session)
            assert "MRC hub · /mrc bbses" in text and "page 1 of 4" in text
            assert " board 05" in text.splitlines() and "board 06" not in text
            assert "[MRC] board" not in text
            session.inputs.put_nowait("")
            assert await eventually(lambda: "board 11" in _text(session))
            text = _text(session)
            assert "2/4" in text and "page 2 of 4" in text and "board 12" not in text
            shown = text.count("board ")
            # Any other line drops the pages still held.
            session.inputs.put_nowait("hello")
            await rig.fake.wait_for(lambda p: "hello" in p.body)
            session.inputs.put_nowait("")
            await asyncio.sleep(0.3)
            assert _text(session).count("board ") == shown
            session.inputs.put_nowait("/quit")
            await asyncio.wait_for(task, timeout=4)
        finally:
            await rig.close()
    asyncio.run(scenario())


def test_an_answer_completing_behind_a_pager_waits_for_its_pages(db, lane, hub, presence, channel, alice):
    # Review of #1257: one shared pager slot let a second answer overwrite
    # the first's unread pages. The second now waits, and says so.
    from netbbs.timeutil import utc_now_iso

    async def scenario():
        rig = await _rig(db, lane, hub, channel)
        try:
            session = _QueueSession()
            session.terminal_width, session.terminal_height = 80, 12  # pages of six rows
            task = asyncio.create_task(
                chat_flow._chat_loop(
                    session, lane, hub, presence, MessageMailbox(), InputHistory(), channel, alice,
                    mrc_bridge=rig.bridge,
                )
            )
            await rig.fake.wait_for(lambda p: p.body == "NEWROOM::lobby" and p.from_user == "alice")
            session.inputs.put_nowait("/mrc bbses")
            await rig.fake.wait_for(lambda p: p.body == "CONNECTED")
            [participant] = hub.participants_for_username(channel.name, "alice")
            for index in range(10):
                await hub.send_to(channel.name, participant, MrcNotice(f"board {index:02}", utc_now_iso(), kind="reply"))
            # Every row collected (the queue drained, the last one rendered),
            # then asked again well inside the first answer's quiet second.
            assert await eventually(lambda: hub._channels[channel.name][participant].empty())
            await asyncio.sleep(0.2)
            session.inputs.put_nowait("/mrc motd")
            await rig.fake.wait_for(lambda p: p.body == "MOTD")
            assert await eventually(lambda: "the hub answered /mrc motd" in _text(session))
            text = _text(session)
            assert "page 1 of 2" in text and "MOTD reply line 1" not in text
            session.inputs.put_nowait("")
            assert await eventually(lambda: "board 09" in _text(session))
            assert "page 2 of 2 · PgDn: the answer to /mrc motd" in _text(session)
            assert "MOTD reply line 1" not in _text(session)
            session.inputs.put_nowait("")
            assert await eventually(lambda: "MRC hub · /mrc motd" in _text(session))
            assert " MOTD reply line 1" in _text(session).splitlines()
            session.inputs.put_nowait("/quit")
            await asyncio.wait_for(task, timeout=4)
        finally:
            await rig.close()
    asyncio.run(scenario())
