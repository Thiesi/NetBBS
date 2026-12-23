"""The main menu fits the terminal it is drawn on (issue #1639).

The menu decided about its descriptions from the terminal's height alone, so
at 80x24 one Community, a staff entry or a notice pushed the heading and the
first entries off the top. These draw the finished screen -- heading,
masthead, entries, notices and prompt -- and look at the rows left on the
terminal once everything above them has scrolled away.
"""

from __future__ import annotations

import asyncio
import re
import shutil
import sys

import pytest

from netbbs.auth.users import SYSOP_LEVEL, create_user, get_user_by_id, set_can_verify_identity
from netbbs.boards import create_board
from netbbs.boards.posts import create_post
from netbbs.chat.channels import create_channel
from netbbs.chat.mailbox import MessageMailbox
from netbbs.chat.membership import create_invitation
from netbbs.communities import create_community
from netbbs.doors.registry import create_door
from netbbs.mail import send_mail
from netbbs.moderation.roles import BoardPermission, grant_permissions
from netbbs.net.main_menu import _draw_main_menu, main_menu_entries, menu_label_key
from netbbs.net.main_menu_banner import main_menu_banner_path, set_main_menu_banner_enabled
from netbbs.net.maintenance import MaintenanceMode
from netbbs.net.menu_description_preference import set_menu_description_level
from netbbs.net.notices import announce
from netbbs.net.redraw_preference import set_redraw_in_place_enabled
from netbbs.net.session_registry import ActiveSessionRegistry
from netbbs.net.shutdown import NodeControls
from netbbs.rendering import strip_ansi
from netbbs.rendering.width import display_width
from netbbs.staff_pages import create_page
from netbbs.storage.database import Database
from tests.test_detail_view import ScriptedSession
from tests.test_web_click_keys import _key_at

ROLES = ("caller", "moderator", "sysop")
SIZES = ((80, 24), (80, 25), (40, 24), (132, 50))
MASTHEAD = b"+--------------------------------+\r\n|   THE EMPTY INKWELL            |\r\n+--------------------------------+"


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "node.db")
    yield database
    database.close()


def _node(db) -> dict[str, object]:
    """A node on which every role has every entry it can have: a door, a
    Community, held posts, pending accounts, a page and an invitation."""
    sysop = create_user(db, "sysop", password="hunter2", user_level=SYSOP_LEVEL)
    caller = create_user(db, "caller", password="hunter2", user_level=10)
    moderator = create_user(db, "moderator", password="hunter2", user_level=50)
    create_user(db, "newcomer", password="hunter2", pending_approval=True)
    create_community(db, "Fountain pens", creator=sysop)
    create_door(db, "Trivia", sys.executable, creator=sysop)
    board = create_board(db, "Trading Post", creator=sysop, moderated=True)
    grant_permissions(
        db, moderator, object_type="board", object_id=board.id, permissions=BoardPermission.APPROVE, granted_by=sysop
    )
    create_post(db, board, caller, "For sale", "a pen")
    channel = create_channel(db, "inkwell", creator=sysop, members_only=True)
    for guest in (caller, moderator):
        create_invitation(db, channel, guest, invited_by=sysop)
        send_mail(db, sysop, guest, "Welcome", "Hello.")
    create_page(db, caller, "Printer on fire", place="Main menu", recipient_online=True)
    set_can_verify_identity(db, moderator, True, changed_by=sysop)
    users = {"caller": caller, "moderator": moderator, "sysop": sysop}
    for user in users.values():
        set_redraw_in_place_enabled(db, user, True)
    return {role: get_user_by_id(db, user.id) for role, user in users.items()}


def _controls() -> NodeControls:
    return NodeControls(
        session_registry=ActiveSessionRegistry(), maintenance=MaintenanceMode(),
        shutdown_event=asyncio.Event(), graceful_delay_seconds=60.0,
    )


def _draw(db, user, size, *, notices: bool = False) -> ScriptedSession:
    session = ScriptedSession([], width=size[0], height=size[1])
    mailbox = MessageMailbox()
    if notices:
        announce(session, "Your post in Trading Post was approved.")
        mailbox.deliver(session, "Message from sysop: the kettle is on", "2026-12-23T10:00:00.000000Z")
    asyncio.run(_draw_main_menu(session, db, mailbox, user, node_controls=_controls()))
    return session


def _visible_rows(session: ScriptedSession) -> list[str]:
    """What is left on the terminal: the last rows of the finished screen."""
    return session.on_terminal()[-session.terminal_height:]


def _labels(db, user) -> list[str]:
    entries = main_menu_entries(ScriptedSession([]), db, user, _controls())
    return [strip_ansi(label) for label in entries.labels]


def _assert_whole_menu(session: ScriptedSession, labels: list[str]) -> None:
    rows = _visible_rows(session)
    screen = "\n".join(rows)
    assert any(row.endswith("Main menu") for row in rows), f"the heading scrolled away\n{screen}"
    missing = [label for label in labels if label not in screen]
    assert not missing, f"scrolled away: {missing}\n{screen}"
    assert rows[-1].endswith("Choice: "), screen
    assert all(display_width(row) <= session.terminal_width for row in rows), screen


@pytest.mark.parametrize("masthead", [False, True], ids=["plain", "masthead"])
@pytest.mark.parametrize("notices", [False, True], ids=["quiet", "notices"])
@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("size", SIZES, ids=lambda size: f"{size[0]}x{size[1]}")
def test_the_heading_and_every_entry_stay_visible(db, size, role, notices, masthead):
    user = _node(db)[role]
    if masthead:
        main_menu_banner_path(db).write_bytes(MASTHEAD)
        set_main_menu_banner_enabled(db, True)
    session = _draw(db, user, size, notices=notices)

    _assert_whole_menu(session, _labels(db, user))
    # Nothing at all scrolled: the masthead and the notices are there too.
    screen = "\n".join(_visible_rows(session))
    assert len(session.on_terminal()) <= size[1], "\n".join(session.on_terminal())
    assert ("THE EMPTY INKWELL" in screen) == masthead
    if notices:
        unwrapped = " ".join(screen.split())
        assert "Your post in Trading Post was approved." in unwrapped and "the kettle is on" in unwrapped


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("size", SIZES, ids=lambda size: f"{size[0]}x{size[1]}")
def test_a_menu_drawn_below_the_last_screen_fits_too(db, size, role):
    """With redraw-in-place off the screen scrolls; its own rows still fit."""
    user = _node(db)[role]
    set_redraw_in_place_enabled(db, user, False)
    session = _draw(db, user, size, notices=True)
    _assert_whole_menu(session, _labels(db, user))


@pytest.mark.parametrize("role", ROLES)
def test_a_tall_masthead_does_not_push_the_heading_off(db, role):
    """No form fits under twenty rows of art. Its top scrolls away, as it
    always did; the heading and the entries under it do not."""
    user = _node(db)[role]
    main_menu_banner_path(db).write_bytes(b"\r\n".join(b"art row %02d" % row for row in range(20)))
    set_main_menu_banner_enabled(db, True)
    _assert_whole_menu(_draw(db, user, (80, 24), notices=True), _labels(db, user))


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
@pytest.mark.parametrize("size", [(80, 24), (40, 24), (40, 14)], ids=lambda size: f"{size[0]}x{size[1]}")
def test_a_click_on_any_entry_gives_its_key(db, size):
    """The browser terminal ends an entry at two spaces, so every form of the
    menu keeps two between entries."""
    user = _node(db)["sysop"]
    labels = _labels(db, user)
    rows = _visible_rows(_draw(db, user, size))
    cases, expected = [], []
    for label in labels:
        row = next(row for row in rows if label in row)
        for column in (row.index(label) + 1, row.index(label) + len(label) - 1):
            cases.append((row, column))
            expected.append(menu_label_key(label))
    assert _key_at(cases) == expected


@pytest.mark.parametrize("level", ["brief", "detailed"])
def test_descriptions_stay_where_the_whole_menu_fits(db, level):
    user = _node(db)["sysop"]
    set_menu_description_level(db, user, level)
    session = _draw(db, user, (132, 50))
    screen = "\n".join(session.on_terminal())
    assert "Read and post messages" in screen
    assert "Descriptions hidden" not in screen


def test_a_callers_off_setting_is_never_raised(db):
    user = _node(db)["caller"]
    set_menu_description_level(db, user, "off")
    for size in SIZES:
        screen = "\n".join(_draw(db, user, size).on_terminal())
        assert "Read and post" not in screen
        assert "Descriptions hidden" not in screen


def test_an_unknown_height_draws_the_menu_as_asked_for(db):
    user = _node(db)["sysop"]
    unknown, tall = _draw(db, user, (80, None)), _draw(db, user, (80, 200))
    clock = re.compile(r"\d\d:\d\d:\d\d")
    assert [clock.sub("", row) for row in unknown.on_terminal()] == [clock.sub("", row) for row in tall.on_terminal()]
    assert "Read and post messages" in "\n".join(unknown.on_terminal())


@pytest.mark.parametrize("width", [1, 7, 20, 40, 80])
@pytest.mark.parametrize("height", [1, 2, 5, 12])
def test_a_tiny_terminal_still_gets_every_entry_written(db, width, height):
    user = _node(db)["sysop"]
    written = "".join("".join(row for row in _draw(db, user, (width, height)).on_terminal()).split())
    for label in _labels(db, user):
        assert "".join(label.split()) in written
