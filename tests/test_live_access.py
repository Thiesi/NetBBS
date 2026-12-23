"""Tightened settings reach callers who are already inside (issue #1625).

A board, a file area and a channel are entered once and may be visited for
hours, each on the snapshot of its settings taken on the way in. A caller who
no longer meets the entry rules is put out at once, with their text kept; one
who may no longer write reads on; and moderation holds the next post.
"""

from __future__ import annotations

import asyncio
import inspect
from datetime import date
from types import SimpleNamespace

import pytest

from netbbs.attestation import attest_name, set_birthdate
from netbbs.auth.users import SYSOP_LEVEL, create_user
from netbbs.boards.boards import create_board, delete_board, update_board
from netbbs.boards.polls import default_closes_at, PollError, PollSpec, cast_vote, get_poll
from netbbs.boards.posts import (
    CrosspostRefused,
    PostError,
    create_crosspost,
    create_post,
    edit_post,
    list_posts_page,
)
from netbbs.chat import ChatHub, add_member
from netbbs.chat.channels import create_channel, update_channel
from netbbs.chat.scrollback import get_scrollback
from netbbs.files.areas import create_file_area, update_file_area
from netbbs.files.entries import FileEntryError, list_files_page, list_pending_files, upload_file
from netbbs.moderation import BoardPermission
from netbbs.moderation.roles import grant_permissions, revoke_permissions
from netbbs.net import admin_boards, admin_chat, admin_files, admin_users, chat_flow, file_flow, live_access
from netbbs.net.board_flow import _show_board
from netbbs.net.draft_storage import drafts_directory
from netbbs.net.live_access import recheck_visits, visiting
from netbbs.net.notices import pending_notices
from netbbs.net.session_registry import ActiveSessionRegistry
from netbbs.permissions import InsufficientLevelError
from netbbs.rendering import strip_ansi
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane
from tests.test_admin_flow import FakeSession as ConsoleSession
from tests.test_chat_channel_close import _enter
from tests.test_chat_flow_moderation import FakeSession as ChatSession
from tests.test_login_flow_fullscreen_editor import FakeSession


class Inside(FakeSession):
    """A caller who types a script and then sits at the prompt. `at_prompt`
    is set once they do; `type` gives them more to type."""

    def __init__(self, script):
        super().__init__(script)
        self.at_prompt = asyncio.Event()
        self._more = asyncio.Event()

    def type(self, *keys):
        self._inputs.extend(keys)
        self.at_prompt.clear()
        self._more.set()

    async def _wait(self):
        while not self._inputs:
            self._more.clear()
            self.at_prompt.set()
            await self._more.wait()

    async def read_line(self, echo=True, history=None, completer=None, **kwargs):
        await self._wait()
        return await super().read_line(echo)

    async def read_key(self, echo=True):
        await self._wait()
        return await super().read_key(echo)

    async def read_editor_key(self, **kwargs):
        await self._wait()
        return await super().read_editor_key()

    @property
    def text(self):
        return strip_ansi("".join(self.written))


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
    return create_user(db, "sysop", password="hunter2pw", user_level=SYSOP_LEVEL)


@pytest.fixture
def alice(db):
    user = create_user(db, "alice", password="hunter2pw", user_level=10)
    set_birthdate(db, user, date(2010, 1, 1))
    return user


def _change(db, update, resource, by, **changes):
    """Save `resource` with only `changes` changed, as its console screen does."""
    settings = {
        name: getattr(resource, name)
        for name in inspect.signature(update).parameters if name not in ("db", "changed_by") and hasattr(resource, name)
    }
    update(db, resource, **{**settings, **changes}, changed_by=by)


def _board(db, sysop, **settings):
    board = create_board(db, "general", creator=sysop, **settings)
    create_post(db, board, sysop, "Welcome", "Read me")
    return board


def _area(db, sysop, **settings):
    area = create_file_area(db, "uploads", creator=sysop, **settings)
    upload_file(db, area, sysop, "readme.txt", b"hello")
    return area


PLACES = {"board": (_board, update_board), "area": (_area, update_file_area)}


@pytest.fixture(params=PLACES)
def place(request, db, sysop):
    """A board and a file area in turn, with what shows it and changes it."""
    make, update = PLACES[request.param]
    resource = make(db, sysop)

    async def show(session, lane, user):
        if request.param == "board":
            await _show_board(session, db, resource, user)
        else:
            await file_flow._show_area(session, lane, resource, user)

    return SimpleNamespace(
        kind=request.param, resource=resource, show=show,
        change=lambda **changes: _change(db, update, resource, sysop, **changes),
    )


async def _at_prompt(session, task):
    waiting = asyncio.create_task(session.at_prompt.wait())
    await asyncio.wait({waiting, task}, return_when=asyncio.FIRST_COMPLETED)
    waiting.cancel()
    if task.done():
        task.result()
        raise AssertionError("the caller left")


def _visit(show, then, script=()):
    """Run `show(session)` until its caller sits at the prompt after
    `script`, then `then(session, task)`. Returns the session."""

    async def scenario():
        session = Inside(list(script))
        task = asyncio.create_task(show(session))
        try:
            await _at_prompt(session, task)
            await then(session, task)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return session

    return asyncio.run(scenario())


def _notices(session) -> str:
    return strip_ansi("\n".join(pending_notices(session)))


def _drafts(db) -> list[str]:
    return [path.read_text(encoding="utf-8") for path in drafts_directory(db).glob("*.draft")]


def _pushed(lane, change):
    """`change`, stored by a SysOp on this node, reaching a caller at the
    prompt: they are back on their list without another key."""

    async def then(_session, task):
        change()
        await recheck_visits(lane)
        await asyncio.wait_for(task, 5)

    return then


# -- what is written goes by the settings stored now ---------------------------


def test_moderation_switched_on_holds_the_next_post_of_a_caller_already_there(db, sysop, alice):
    board = _board(db, sysop)
    mine = create_post(db, board, alice, "Before", "text")
    other = create_board(db, "other", creator=sysop)
    _change(db, update_board, board, sysop, moderated=True)

    assert create_post(db, board, alice, "After", "text").status == "pending"
    edit_post(db, mine, board, subject="Before", body="changed", edited_by=alice)
    assert list_posts_page(db, board, sysop).posts[-1].body == "text"
    copies = create_crosspost(db, [board, other], alice, "Both", "text")
    assert [copy.status for copy in copies] == ["pending", "approved"]


def test_a_raised_write_level_refuses_a_caller_already_there(db, sysop, alice):
    board = _board(db, sysop)
    voted = create_post(db, board, sysop, "Lunch?", "", poll=PollSpec(("yes", "no"), max_choices=1, closes_at=default_closes_at()))
    other = create_board(db, "other", creator=sysop)
    _change(db, update_board, board, sysop, min_write_level=200)

    with pytest.raises(InsufficientLevelError):
        create_post(db, board, alice, "After", "text")
    with pytest.raises(CrosspostRefused):
        create_crosspost(db, [other, board], alice, "Both", "text")
    with pytest.raises(PollError, match="may post on this board"):
        cast_vote(db, get_poll(db, voted.root_post_id), board, alice, [0])
    assert list_posts_page(db, other, alice).posts == []
    assert not db.connection.in_transaction


@pytest.mark.parametrize("gate", [{"min_age": 18}, {"name_requirement": "verified"}])
def test_the_age_and_name_gates_refuse_a_post_and_an_upload(db, sysop, alice, gate):
    board, area = _board(db, sysop), _area(db, sysop)
    _change(db, update_board, board, sysop, **gate)
    _change(db, update_file_area, area, sysop, **gate)

    with pytest.raises(PostError):
        create_post(db, board, alice, "After", "text")
    with pytest.raises(FileEntryError):
        upload_file(db, area, alice, "late.txt", b"late")


def test_moderation_switched_on_holds_an_upload_already_under_way(db, sysop, alice):
    area = _area(db, sysop)
    _change(db, update_file_area, area, sysop, moderated=True)
    assert upload_file(db, area, alice, "late.txt", b"late").status == "pending"


def test_a_page_is_not_loaded_for_a_caller_shut_out_since(db, sysop, alice):
    board, area = _board(db, sysop), _area(db, sysop)
    _change(db, update_board, board, sysop, min_read_level=200)
    _change(db, update_file_area, area, sysop, min_read_level=200)
    with pytest.raises(InsufficientLevelError):
        list_posts_page(db, board, alice)
    with pytest.raises(InsufficientLevelError):
        list_files_page(db, area, alice)


# -- put out at once -----------------------------------------------------------


@pytest.mark.parametrize("gate, why", [
    ({"min_read_level": 50}, "access level"),
    ({"min_age": 18}, "age requirement"),
])
def test_a_caller_at_the_prompt_is_put_out_of_a_board_or_area(db, lane, alice, place, gate, why):
    session = _visit(lambda s: place.show(s, lane, alice), _pushed(lane, lambda: place.change(**gate)))
    assert place.resource.name in _notices(session)
    assert why in _notices(session)


@pytest.mark.parametrize("gate, lost", [
    ({"min_write_level": 50}, True),
    ({"name_requirement": "verified"}, True),
    ({"moderated": True}, False),
])
def test_a_caller_who_only_loses_writing_stays_as_a_reader(db, lane, alice, place, gate, lost):
    write = "[P]ost" if place.kind == "board" else "[U]pload"

    async def then(session, task):
        assert write in session.text
        place.change(**gate)
        await recheck_visits(lane)
        await asyncio.sleep(0)
        assert not task.done()
        session.written.clear()
        session.type("CTRL+L")
        await _at_prompt(session, task)
        assert (write not in session.text) is lost
        assert ("Welcome" if place.kind == "board" else "readme.txt") in session.text

    session = _visit(lambda s: place.show(s, lane, alice), then)
    assert _notices(session) == ""


@pytest.mark.parametrize("gate, why", [
    ({"min_level": 50}, "access level"),
    ({"min_age": 18}, "age limit"),
    ({"name_requirement": "verified"}, "verified real name"),
    ({"members_only": True}, "members only"),
])
def test_a_caller_is_put_out_of_a_channel_at_once(db, lane, sysop, alice, gate, why):
    channel = create_channel(db, "lobby", creator=sysop)
    hub = ChatHub()
    session = ChatSession([])

    async def scenario():
        task = await _enter(lane, hub, channel, alice, session)
        _change(db, update_channel, channel, sysop, **gate)
        await recheck_visits(lane)
        return await asyncio.wait_for(task, 5)

    assert isinstance(asyncio.run(scenario()), chat_flow._ToPicker)
    assert "#lobby" in _notices(session) and why in _notices(session)
    assert hub.participant_ids("lobby") == []
    assert [entry.kind for entry in get_scrollback(db, channel)] == ["join", "leave"]


def test_a_member_stays_when_a_channel_becomes_members_only(db, lane, sysop, alice):
    channel = create_channel(db, "lobby", creator=sysop)
    add_member(db, channel, alice, granted_by=sysop)

    async def scenario():
        task = await _enter(lane, ChatHub(), channel, alice, ChatSession([]))
        _change(db, update_channel, channel, sysop, members_only=True)
        await recheck_visits(lane)
        await asyncio.sleep(0.05)
        assert not task.done()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_a_deleted_board_puts_its_callers_out(db, lane, sysop, alice):
    board = _board(db, sysop)
    session = _visit(
        lambda s: _show_board(s, db, board, alice),
        _pushed(lane, lambda: delete_board(db, board, deleted_by=sysop)),
    )
    assert "closed by the SysOp" in _notices(session)


# -- the console's own screens push it -----------------------------------------


@pytest.mark.parametrize("kind", ["board", "area"])
def test_saving_the_console_screen_puts_callers_out(db, lane, sysop, alice, kind):
    resource = (_board if kind == "board" else _area)(db, sysop)

    async def show(session):
        if kind == "board":
            await _show_board(session, db, resource, alice)
        else:
            await file_flow._show_area(session, lane, resource, alice)

    async def then(_session, task):
        console = ConsoleSession(["0", "3", "50", "s", "b"])
        if kind == "board":
            await admin_boards._board_detail_screen(console, lane, sysop, resource)
        else:
            await admin_files._area_detail_screen(console, lane, sysop, resource)
        await asyncio.wait_for(task, 5)

    assert "access level" in _notices(_visit(show, then))


def test_saving_a_channel_on_its_console_screen_puts_callers_out(db, lane, sysop, alice):
    channel = create_channel(db, "lobby", creator=sysop)
    session = ChatSession([])

    async def scenario():
        hub = ChatHub()
        task = await _enter(lane, hub, channel, alice, session)
        await admin_chat._channel_screen(
            ConsoleSession(["0", "3", "50", "s", "b"]), lane, sysop, existing=channel, chat_hub=hub
        )
        await asyncio.wait_for(task, 5)

    asyncio.run(scenario())
    assert "access level" in _notices(session)


# -- unfinished text and a permission lost while writing ------------------------


@pytest.mark.parametrize("script", [
    ["p", "Hello", "The whole text"],
    ["p", "Hello", "The whole text", "/done"],
], ids=["in the editor", "on the review screen"])
def test_the_text_of_a_caller_put_out_is_kept_as_a_draft(db, lane, sysop, alice, script):
    board = _board(db, sysop)
    session = _visit(
        lambda s: _show_board(s, db, board, alice),
        _pushed(lane, lambda: _change(db, update_board, board, sysop, min_read_level=50)),
        script,
    )
    assert _drafts(db) == ["The whole text"]
    assert "access level" in _notices(session)


def _granted(db, sysop, alice, **levels):
    """A board above alice's level that a grant lets her into, and its end."""
    board = _board(db, sysop, **levels)
    permissions = BoardPermission.READ | BoardPermission.WRITE
    where = {"object_type": "board", "object_id": board.id, "permissions": permissions}
    grant_permissions(db, alice, granted_by=sysop, **where)
    return board, lambda: revoke_permissions(db, alice, revoked_by=sysop, **where)


def test_a_grant_revoked_while_composing_refuses_the_post_and_keeps_the_text(db, lane, sysop, alice):
    board, revoke = _granted(db, sysop, alice, min_write_level=200)

    async def then(session, task):
        revoke()
        await recheck_visits(lane)
        session.type("p")
        await _at_prompt(session, task)
        assert "you may no longer post here" in session.text + _notices(session)
        assert not task.done()

    _visit(lambda s: _show_board(s, db, board, alice), then, ["p", "Hello", "The whole text", "/done"])
    assert _drafts(db) == ["The whole text"]
    assert len(list_posts_page(db, board, sysop).posts) == 1


def test_a_reading_grant_revoked_in_the_console_puts_its_holder_out(db, lane, sysop, alice):
    board, _revoke = _granted(db, sysop, alice, min_read_level=200, min_write_level=200)

    async def then(_session, task):
        console = ConsoleSession(["0", "1", "0", "1", "y"])
        await admin_boards._revoke_moderator_screen(console, lane, sysop)
        await asyncio.wait_for(task, 5)

    session = _visit(lambda s: _show_board(s, db, board, alice), then)
    assert "access level" in _notices(session)


def test_a_verification_revoked_in_the_console_puts_its_holder_out_of_a_channel(db, lane, sysop, alice):
    channel = create_channel(db, "verified", creator=sysop, name_requirement="verified")
    attest_name(db, alice, "Alice Example", verifier=sysop)
    session = ChatSession([])

    async def scenario():
        task = await _enter(lane, ChatHub(), channel, alice, session)
        await admin_users._revoke_verification(ConsoleSession(["y"]), lane, sysop, alice)
        await asyncio.wait_for(task, 5)

    asyncio.run(scenario())
    assert "verified real name" in _notices(session)


# -- an upload under way -------------------------------------------------------


def _upload_during(monkeypatch, db, lane, area, alice, change):
    """alice uploads by Zmodem; `change` is stored while the bytes come in."""

    async def receive_file(_session, *, max_bytes, dest_path):
        dest_path.write_bytes(b"late")
        change()
        return SimpleNamespace(
            filename="late.txt", size_bytes=4,
            sha256="7a1c3f1c1b1d1f2b1c7e2b0f5b0d7e0b6a3b1c4d5e6f708192a3b4c5d6e7f809",
        )

    monkeypatch.setattr(file_flow.zmodem, "receive_file", receive_file)
    monkeypatch.setattr(file_flow, "supports_zmodem", lambda _session: True)

    async def then(session, task):
        session.written.clear()
        session.type("u")
        await _at_prompt(session, task)

    return _visit(lambda s: file_flow._show_area(s, lane, area, alice), then)


def test_an_upload_finishing_after_moderation_is_switched_on_is_held(monkeypatch, db, lane, sysop, alice):
    area = _area(db, sysop)
    _upload_during(
        monkeypatch, db, lane, area, alice,
        lambda: _change(db, update_file_area, area, sysop, moderated=True),
    )
    assert [entry.filename for entry in list_pending_files(db, area, requesting_user=sysop)] == ["late.txt"]


def test_an_upload_finishing_after_the_level_is_raised_is_refused_not_a_lost_line(
    monkeypatch, db, lane, sysop, alice
):
    area = _area(db, sysop)
    session = _upload_during(
        monkeypatch, db, lane, area, alice,
        lambda: _change(db, update_file_area, area, sysop, min_write_level=200),
    )
    assert "The upload was not stored: you may no longer upload here." in session.text
    assert "readme.txt" in session.text
    assert [entry.filename for entry in list_files_page(db, area, sysop).entries] == ["readme.txt"]


# -- a change nothing pushes: the standalone admin CLI --------------------------


def test_a_change_from_outside_the_node_takes_effect_at_the_next_key(db, lane, alice, place):
    async def then(session, task):
        place.change(min_read_level=50)
        await asyncio.sleep(0.02)
        assert not task.done()
        session.type("CTRL+L")
        await asyncio.wait_for(task, 5)

    assert "access level" in _notices(_visit(lambda s: place.show(s, lane, alice), then))


def test_a_change_from_outside_the_node_reaches_a_caller_reading_a_post(db, lane, sysop, alice):
    board = _board(db, sysop)

    async def then(session, task):
        assert "[R]eply" in session.text
        _change(db, update_board, board, sysop, min_write_level=50)
        session.written.clear()
        session.type("r")  # no longer offered: the post is drawn again without it
        await _at_prompt(session, task)
        assert "Read me" in session.text and "[R]eply" not in session.text

    _visit(lambda s: _show_board(s, db, board, alice), then, ["0", "1"])


@pytest.mark.parametrize("gate", [{"min_level": 50}, {"members_only": True}])
def test_a_change_from_outside_the_node_stops_the_next_chat_line(db, sysop, alice, gate):
    channel = create_channel(db, "lobby", creator=sysop)
    assert chat_flow._live_send_refusal(db, channel, alice) is None
    _change(db, update_channel, channel, sysop, **gate)
    assert "no longer meet" in chat_flow._live_send_refusal(db, channel, alice)


# -- one way out among others --------------------------------------------------


def test_a_line_dropped_while_being_put_out_still_ends_the_session(db, lane, alice, place):
    async def then(_session, task):
        place.change(min_read_level=50)
        await recheck_visits(lane)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert _notices(_visit(lambda s: place.show(s, lane, alice), then)) == ""


def test_a_level_unwind_passes_through_a_visit_being_put_out(db, lane, alice, place):
    """Both at once: the caller goes on to the main menu, still connected."""
    registry = ActiveSessionRegistry()
    outcome = []

    async def show(session):
        registry.enter(session)
        registry.arm_level_unwind(session, True)
        try:
            await place.show(session, lane, alice)
        except asyncio.CancelledError:
            outcome.append(registry.finish_level_unwind(session))

    async def then(session, task):
        place.change(min_read_level=50)
        await recheck_visits(lane)
        registry.request_level_unwind(session)
        await asyncio.wait_for(task, 5)
        assert task.cancelling() == 0

    _visit(show, then)
    assert outcome == [True]


@pytest.mark.parametrize("outer_too", [False, True])
def test_a_caller_is_taken_only_as_far_out_as_they_must_go(lane, outer_too):
    """A place inside another. An outer refusal that follows before the caller
    has left the inner one takes them on with the same cancellation: a second
    would read as a lost line."""
    refused = {"outer": None, "inner": None}
    left = []

    async def show(session):
        async with visiting(session, lane.path, lambda _db: refused["outer"]):
            async with visiting(session, lane.path, lambda _db: refused["inner"]):
                await session.read_key()
            left.append("inner")
            await session.read_key()
        left.append("outer")

    async def then(session, task):
        for place, reason in (("inner", "not in here"), *([("outer", "not at all")] if outer_too else [])):
            refused[place] = reason
            live_access._put_out(next(v for v in live_access._visits if v.refusal(None) == reason), reason)
        if outer_too:
            await asyncio.wait_for(task, 5)
        else:
            await _at_prompt(session, task)
        assert task.cancelling() == 0

    session = _visit(show, then)
    assert left == (["outer"] if outer_too else ["inner"])
    assert ("not at all" if outer_too else "not in here") in _notices(session)
