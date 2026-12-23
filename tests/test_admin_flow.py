"""
Tests for the shared SysOp admin menu, `netbbs.net.admin_flow.admin_menu`
-- the single implementation
both the in-BBS [S]ysOp main-menu option and the standalone `python -m
netbbs.admin` CLI tool call. Driven with a scripted `FakeSession`
(single ordered input queue serving both `read_key`/`read_line`, same
as a real terminal has no concept of "key mode" vs "line mode" beyond
what the caller asks for).
"""

from __future__ import annotations

import asyncio
import base64
import re
import threading
from datetime import date

import nacl.signing
import pytest

from netbbs.attestation import (
    attest_age,
    attest_name,
    get_attestation,
    set_attestation_link_visible,
)
from netbbs.auth.users import SYSOP_LEVEL, count_sysops, create_user, list_users
from netbbs.identity.keys import Identity, IdentityKind
from netbbs.net.admin_flow import admin_menu
from netbbs.link.trust import (
    TrustDimension,
    TrustState,
    TrustSubject,
    get_effective_trust_state,
    list_sole_authorities,
    list_trust_domains,
    register_subject,
    set_trust_override,
)
from netbbs.link.remote_attestation import (
    reconcile_issued_attestations,
    build_remote_attestation,
    configure_attestation_authority,
    configure_attestation_recipient,
    get_remote_attestation_state,
    ingest_remote_attestation,
    list_attestation_authorities,
    list_attestation_recipients,
)
from netbbs.net.char_input import EditorKey, EditorKeyKind
from netbbs.net.maintenance import MaintenanceMode
from netbbs.net.session import Session
from netbbs.net.session_registry import ActiveSessionRegistry
from netbbs.net.shutdown import NodeControls
from netbbs.rendering import ACCENT_COLOR, MENU_KEY_COLOR, MUTED_COLOR, colored
from netbbs.rendering.width import display_width
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane
from tests.test_shutdown import _hold_registered
from netbbs.net import admin_ui
from netbbs.net import admin_maintenance
from netbbs.net import admin_trust
from netbbs.net import admin_doors

# Sentinel strings in FakeSession's single scripted-input queue that
# read_editor_key maps to
# non-CHAR EditorKeyKinds, rather than treating them as literal typed
# text -- keeps the whole file's "one ordered queue for every kind of
# read" convention intact instead of adding a second, incompatible
# queue just for editor-driven tests.
_EDITOR_KEY_SENTINELS: dict[str, EditorKeyKind] = {
    "ENTER": EditorKeyKind.ENTER,
    "BACKSPACE": EditorKeyKind.BACKSPACE,
    "DELETE": EditorKeyKind.DELETE,
    "TAB": EditorKeyKind.TAB,
    "ESCAPE": EditorKeyKind.ESCAPE,
    "UP": EditorKeyKind.UP,
    "DOWN": EditorKeyKind.DOWN,
    "LEFT": EditorKeyKind.LEFT,
    "RIGHT": EditorKeyKind.RIGHT,
    "HOME": EditorKeyKind.HOME,
    "END": EditorKeyKind.END,
    "PAGE_UP": EditorKeyKind.PAGE_UP,
    "PAGE_DOWN": EditorKeyKind.PAGE_DOWN,
}


class FakeSession(Session):
    def __init__(self, inputs: list[str] | None = None):
        self._inputs = list(inputs or [])
        self.written: list[str] = []
        self.terminal_width = 80
        self.node_display_name = "NetBBS"
        self.terminal_height = 24
        self.peer_address = None

    async def write(self, text: str) -> None:
        self.written.append(text)

    async def read_line(self, echo: bool = True, history=None, completer=None, **kwargs) -> str:
        if not self._inputs:
            raise AssertionError("FakeSession ran out of scripted input (read_line)")
        return self._inputs.pop(0)

    async def read_key(self, echo: bool = True) -> str:
        if not self._inputs:
            raise AssertionError("FakeSession ran out of scripted input (read_key)")
        return self._inputs.pop(0)

    async def read_editor_key(self, *, distinguish_ctrl_h: bool = False) -> EditorKey:
        if not self._inputs:
            raise AssertionError("FakeSession ran out of scripted input (read_editor_key)")
        raw = self._inputs.pop(0)
        if raw in _EDITOR_KEY_SENTINELS:
            return EditorKey(_EDITOR_KEY_SENTINELS[raw])
        if raw.startswith("CTRL+"):
            return EditorKey(EditorKeyKind.CTRL, char=raw[len("CTRL+") :].lower())
        if raw == "":
            return EditorKey(EditorKeyKind.ENTER)
        return EditorKey(EditorKeyKind.CHAR, char=raw)

    async def close(self) -> None:
        pass

    async def read_byte(self) -> int | None:
        raise NotImplementedError

    async def write_raw(self, data: bytes) -> None:
        raise NotImplementedError


def _written_text(session: FakeSession) -> str:
    return "".join(session.written)


def _announced_text(session: FakeSession) -> str:
    """The outcomes a screen queued for the next console redraw.

    An action no longer writes its one-line result; it announces it, and
    whichever console screen is drawn next shows it above its prompt. A
    test that drives one screen function directly never draws that next
    screen, so it reads the queue instead."""

    return _visible("\r\n".join(admin_ui._take_notices(session)))


def _last_render(text: str, marker: str) -> str:
    """Everything drawn by the render that most recently showed
    `marker`.

    The screen redraws in place, so cumulative output still holds every
    earlier page. Slicing from the marker itself worked while the
    filter/sort lines were drawn *above* the list; `pick_item` puts that
    standing state in its trailer, below the rows (issue #537), so the
    page is what comes *before* the last marker and after the render
    before it. Anchored on the blank line each render opens with.
    """
    end = text.rindex(marker)
    start = text.rfind("Choice: ", 0, end)
    return text[start if start != -1 else 0 : end]


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _visible(text: str) -> str:
    """Strip SGR escapes -- these breadcrumb screens render with
    unicode_style on by default (test users take the preference's own
    default, per netbbs.net.unicode_style_preference), which colors the
    "NetBBS / Section / Title" breadcrumb's ancestor and final segments
    separately (see netbbs.rendering.layout.screen_title), so a literal
    text assertion has to look past the color codes between segments."""
    return _ANSI_RE.sub("", text)


def _normalized_visible(text: str) -> str:
    """Collapse physical wrapping when an assertion concerns prose."""
    return " ".join(_visible(text).split())


def _assert_wrapped_token_visible(text: str, token: str, width: int) -> None:
    """Every piece of an over-width identifier/path remains visible."""
    visible = _visible(text)
    assert all(display_width(line) <= width + 4 for line in visible.splitlines())
    compact = re.sub(r"[\s|\u2502]", "", visible)
    assert re.sub(r"\s", "", token) in compact


def _openssh_line(verify_key: nacl.signing.VerifyKey) -> str:
    def encode_string(b: bytes) -> bytes:
        return len(b).to_bytes(4, "big") + b

    blob = encode_string(b"ssh-ed25519") + encode_string(bytes(verify_key))
    return "ssh-ed25519 " + base64.b64encode(blob).decode() + " test@comment"


@pytest.fixture(autouse=True)
def isolated_door_career_directory(tmp_path, monkeypatch):
    directory = tmp_path / "voidrunner-careers"
    monkeypatch.setenv("VOIDRUNNER_SAVE_DIR", str(directory))
    return directory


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
    return create_user(db, "sysop", password="hunter2", user_level=SYSOP_LEVEL)


def _run(session, lane, user):
    asyncio.run(admin_menu(session, lane, user))


def test_sysop_lands_on_an_operations_overview(db, lane, sysop):
    session = FakeSession(["b"])

    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    assert "SysOp operations console" in text
    # Style spec (round following the pre-5.0.0 "beautify" audit): a
    # live state indicator drops its brackets for a colored "●" dot by
    # default -- "[LOCAL ADMIN]"/"[DISABLED]" are the pre-spec form.
    assert "● LOCAL ADMIN" in text
    # Standalone mode (no `node_controls`) can't observe whether the
    # live node actually has Link configured, so it must not claim
    # "DISABLED" -- that would assert a real, observed config state
    # this session has no way to know (Codex follow-up, PR #197
    # review). See test_link_shows_disabled_badge_only_when_actually_
    # observed_in_bbs for the in-BBS case where "DISABLED" is correct.
    assert "● UNAVAILABLE" in text
    assert "● DISABLED" not in text
    assert "Moderation: 0 pending" in text
    # On the 24-row test terminal the landing page draws its compact
    # health panel -- one row a group, the group's name as the row label --
    # so that the whole screen fits.
    assert "BACKUP never" in _normalized_visible(text)
    assert "CONSOLE" in text
    assert "QUICK" in text


def test_sysop_status_panels_format_backup_time_to_configured_seconds(db, lane, sysop):
    from netbbs.backup import create_backup
    from netbbs.timeutil import set_display_format

    set_display_format(db, "%Y/%m/%d %H:%M:%S")
    identity_dir = db.path.parent / "netbbs_identity"
    create_backup(
        db_path=db.path,
        identity_dir=identity_dir,
        destination=db.path.parent / "backup1",
    )

    session = FakeSession(["o", "b", "b"])
    _run(session, lane, sysop)
    # The landing page's compact panel (24-row terminal) labels its row
    # "BACKUP"; the Operations panel still says "Backup:".
    backup_lines = [
        line
        for line in _visible(_written_text(session)).split("\r\n")
        if "Backup:" in line or re.search(r"^\W*BACKUP ", line)
    ]

    assert any("BACKUP" in line for line in backup_lines)  # landing page
    assert any("Backup:" in line for line in backup_lines)  # Operations panel
    assert all(
        re.search(r"(?:Backup:|BACKUP) +\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}", line)
        for line in backup_lines
    )
    assert all("T" not in line and "Z" not in line for line in backup_lines)


def test_console_shows_descriptions_by_default(db, lane, sysop):
    # GitHub issue #160 pilot: descriptions on by default.
    session = FakeSession(["b"])
    # Tall enough for the landing page's panel and its described menu
    # together; on the classic 24 rows it drops the descriptions to fit.
    session.terminal_height = 40
    _run(session, lane, sysop)
    assert "Manage user accounts" in _written_text(session)
    assert "Descriptions hidden" not in _written_text(session)


def test_console_hides_descriptions_when_sysop_turns_them_off(db, lane, sysop):
    from netbbs.net.menu_description_preference import set_menu_description_level

    set_menu_description_level(db, sysop, "off")
    session = FakeSession(["b"])
    session.terminal_height = 40  # tall enough that only the preference can hide them
    _run(session, lane, sysop)
    assert "Manage user accounts" not in _written_text(session)


def test_console_refresh_key_is_labeled_refresh_not_dashboard(db, lane, sysop):
    # Dogfood follow-up: "[D]ashboard" read as a promise of a separate,
    # deeper stats view -- it's actually a manual redraw of the exact
    # screen already on display. The hotkey moves to "r" since "d"
    # isn't a natural fit for "Refresh".
    session = FakeSession(["r", "b"])
    _run(session, lane, sysop)

    text = _written_text(session)
    # menu_key colors the bracketed hotkey separately from the rest of
    # the word, so "efresh" (not "Refresh") is the contiguous, uncolored
    # substring actually in the rendered text -- same reason other
    # menu_key-label assertions in this file check the tail, not the
    # whole word.
    assert "efresh" in text
    assert "ashboard" not in text
    # Still functions: pressing "r" redraws the same overview screen.
    assert text.count("SysOp operations console") == 2


def test_dashboard_shows_real_node_scale_totals_not_just_pending_counts(db, lane, sysop):
    # Dogfood follow-up: the landing screen previously showed only
    # *pending* counts (always 0 on a quiet node) with no sense of
    # overall node scale at all.
    from netbbs.boards.boards import create_board
    from netbbs.boards.posts import create_post
    from netbbs.files.areas import create_file_area
    from netbbs.files.entries import upload_file

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    board = create_board(db, "General", creator=sysop)
    create_post(db, board, alice, "Hello", "Body text")
    area = create_file_area(db, "docs", creator=sysop)
    upload_file(db, area, alice, "readme.txt", b"data")

    session = FakeSession(["b"])
    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    assert "CONTENT" in text
    # 3 users: sysop, alice, plus the fixture's own db setup creates none
    # extra -- counted directly rather than hardcoded in case that
    # changes.
    from netbbs.auth.users import list_users
    assert f"Users: {len(list_users(db))}" in text
    assert "Message boards: 1" in text
    assert "Posts: 1" in text
    assert "File areas: 1" in text
    assert "Files: 1" in text


def test_live_sysop_overview_surfaces_node_and_link_health(db, lane, sysop):
    node_controls = _node_controls()
    link_context = _link_context()
    session = FakeSession(["b"])

    asyncio.run(
        admin_menu(
            session, lane, sysop,
            node_controls=node_controls, link_context=link_context,
        )
    )

    text = _visible(_written_text(session))
    assert "● ONLINE" in text
    assert "Active sessions: 0" in text
    assert "● ATTENTION" in text
    assert "Peers: 0" in text
    assert "Dead letters: 0" in text
    assert "ink status" in text
    assert "[Q]ueue (outbox)" in text


def test_operations_are_a_coherent_top_level_console_area(db, lane, sysop):
    session = FakeSession(["o", "b", "b"])

    _run(session, lane, sysop)

    text = _written_text(session)
    assert "NetBBS › SysOp › Operations" in _visible(text)
    assert "Observe the running node, investigate trouble, and recover work." in text
    # Issue #1158: a key is its label's first letter, and `B` is Back, so
    # backups are `[F]ull backups` -- never a letter bracketed mid-word.
    assert "[F]ull backups" in _visible(text)
    assert "Bac[K]up" not in _visible(text)


def test_operations_console_wraps_actions_on_a_narrow_terminal(db, lane, sysop):
    session = FakeSession(["b"])
    session.terminal_width = 40
    # At 24 rows the section headings give way to the screen's own (issue
    # #1639); this is about the width.
    session.terminal_height = 30

    _run(session, lane, sysop)

    text = _written_text(session)
    assert "SysOp operations console" in text
    assert "CONSOLE" in text
    assert "\r\n" in text[text.index("CONSOLE"):text.index("QUICK")]


# -- Phase-4 trust policy -------------------------------------------------


def test_sysop_menu_reaches_trust_domain_configuration(db, lane, sysop):
    session = FakeSession(
        ["s", "p", "d", "a", "0", "1", "friends", "0", "2", "Known independent operators", "0", "3", "0.75", "s", "b", "b", "b", "b"]
    )
    _run(session, lane, sysop)

    domains = list_trust_domains(db)
    assert [(item.domain_id, item.weight) for item in domains] == [("friends", 0.75)]
    text = _written_text(session)
    assert "NetBBS › SysOp › Settings › Policy trust" in _visible(text)
    assert "Trust domain saved and audited." in text


def test_trust_domains_screen_writes_a_newline_before_the_next_prompt(db, lane, sysop):
    """Dogfood report, from a real SysOp session capture: the typed
    choice and the next prompt rendered glued together on one line
    ("aDomain ID:") because nothing wrote a line break between reading
    the "[A]dd/update or [B]ack:" choice and printing the next prompt --
    true of all five trust-config screens; this is the one the capture
    actually showed."""
    session = FakeSession(
        ["s", "p", "d", "a", "0", "1", "friends", "0", "2", "Known independent operators", "0", "3", "0.75", "s", "b", "b", "b", "b"]
    )
    _run(session, lane, sysop)

    visible = _visible(_written_text(session))
    # The listing is a `show_detail` screen now: its action bar sits on
    # its own row above a "Choice: " prompt, and the line break has to
    # follow that prompt before the editor's "Domain ID" row is drawn.
    listing = visible[visible.index("Policy trust › Trust domains"):]
    assert "[A]dd/update  [B]ack\r\nChoice: \r\n" in listing
    assert listing.index("Choice: \r\n") < listing.index("Domain ID")


def test_trust_domains_screen_rejects_an_unrecognized_key_and_reprompts_instead_of_exiting(
    db, lane, sysop
):
    """Dogfood report, from the same capture: typing anything other than
    "a" (e.g. a typo) at the "[A]dd/update or [B]ack:" prompt silently
    exited back to the parent Trust policy menu with zero feedback,
    indistinguishable from deliberately pressing [B]ack. It should
    instead reject the key and re-prompt on the same screen."""
    session = FakeSession(["s", "p", "d", "q", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    visible = _visible(_written_text(session))
    # Still on the same screen after the rejected "q": `show_detail`
    # rings the bell and keeps waiting on the prompt it already drew
    # instead of redrawing it, so the listing appears once, the bell
    # rings inside it, and the parent menu only comes back (its second
    # draw) after the "b" that actually exits. Had "q" exited, the
    # script's last "b" would have been left unread.
    assert visible.count("[A]dd/update  [B]ack") == 1
    listing = visible[visible.index("[A]dd/update  [B]ack"):]
    assert listing.index("\a") < listing.index("Inspect policy, explain restrictions")
    assert visible.count("Inspect policy, explain restrictions") == 2
    assert session._inputs == []
    assert list_trust_domains(db) == []


def test_trust_domains_screen_gives_a_friendly_message_for_a_non_numeric_weight(db, lane, sysop):
    """Dogfood report, from the same capture: a blank/invalid weight
    leaked Python's own exception text ("could not convert string to
    float: ''") straight to the SysOp, instead of a message matching
    the rest of the admin UI's numeric-input convention (_read_int's
    "Not a number -- cancelled.")."""
    session = FakeSession(["s", "p", "d", "a", "0", "3", "abc", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    text = _written_text(session)
    assert "Not a number." in text
    assert "could not convert string to float" not in text
    assert list_trust_domains(db) == []


def test_trust_history_screen_pauses_before_returning(db, lane, sysop):
    """Dogfood report: this screen used to write its report (or, with an
    empty log, just "No configuration history.") and return immediately
    -- with redraw_in_place on, the next _trust_menu redraw wiped it
    before a SysOp could read it. It must now hold on a real dismiss
    key, matching every other report-then-continue screen in this file."""
    session = FakeSession(["s", "p", "h", "x", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    visible = _visible(_written_text(session))
    assert "No configuration history." in visible
    # Held as a `show_detail` screen now: only [B]ack leaves it, so the
    # stray "x" is refused with a bell and the trust menu is not redrawn
    # until the "b" after it.
    held = visible[visible.index("No configuration history."):]
    assert "[B]ack\r\nChoice: " in held
    assert held.index("\a") < held.index("Inspect policy, explain restrictions")
    assert "[Enter] Continue" not in held


def test_trust_subjects_screen_stays_interactive_when_the_list_is_empty(db, lane, sysop):
    """Dogfood report: with no registered subjects, `pick_item` used to
    hit its silent early-return path (no held prompt at all) since this
    screen passed no `refresh` -- under redraw_in_place, the very next
    _trust_menu redraw erased the "No remote trust subjects..." message
    before it could be read, unlike every sibling trust screen (Domains,
    Anchors, ...), which always holds on an interactive prompt regardless
    of list state. Passing `refresh` puts Subjects on that same
    interactive footing: reaching [B]ack takes a real keystroke, not an
    immediate return."""
    session = FakeSession(["s", "p", "s", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    text = _written_text(session)
    assert "No remote trust subjects have been registered." in text
    assert "Ctrl-R: refresh" in text


def test_sysop_can_apply_reasoned_override_through_real_menu_path(db, lane, sysop):
    subject = TrustSubject.node("remote-node")
    register_subject(db, subject, first_accepted_at="2026-08-01T00:00:00.000000Z")
    session = FakeSession(
        [
            "s", "p", "s", "0", "1",  # choose the only subject
            "o", "0", "1", "r", "0", "2", "d", "0", "3", "resource abuse reviewed", "s",
            "b", "b", "b", "b",
        ]
    )
    _run(session, lane, sysop)

    state = get_effective_trust_state(db, subject, TrustDimension.RESOURCE_BEHAVIOR)
    assert state.state == TrustState.BLOCKED
    assert state.explanation["override_reason"] == "resource abuse reviewed"
    assert "Trust override applied and audited." in _written_text(session)


def test_warned_node_requires_technical_identity_confirmation_for_trust_override(
    db, lane, sysop,
):
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.protocol import LinkNode
    from netbbs.link.store import save_peer

    familiar = LinkNode(identity=bootstrap_node_identity("trust-familiar"))
    changed = LinkNode(identity=bootstrap_node_identity("trust-changed"))

    def admitted(node, *, minute):
        return node.handle_hello(node.build_hello(
            addresses=None,
            outgoing_only=True,
            created_at=f"2026-09-04T09:{minute:02d}:00+00:00",
            friendly_name="Familiar Trust Node",
        ))

    save_peer(db, admitted(familiar, minute=0))
    changed_peer = admitted(changed, minute=1)
    save_peer(db, changed_peer)
    subject = TrustSubject.node(changed_peer.fingerprint)
    register_subject(db, subject, first_accepted_at="2026-09-04T09:01:00.000000Z")
    session = FakeSession([
        "s", "p", "s", "0", "1",
        "o", "0", "1", "r", "0", "2", "d", "0", "3", "reviewed but identity changed", "s", "n",
        "b", "y",  # leave the editor, confirming the discard of the unsaved draft
        "b", "b", "b", "b",
    ])

    _run(session, lane, sysop)

    output = _written_text(session)
    state = get_effective_trust_state(db, subject, TrustDimension.RESOURCE_BEHAVIOR)
    assert "different cryptographic identity" in output
    assert changed_peer.fingerprint in output
    assert "despite the identity warning" in output
    assert "Trust override applied and audited." not in output
    assert state.state == TrustState.PROBATIONARY


def test_trust_override_reconfirms_when_identity_warning_changes_during_prompt(
    db, lane, sysop, monkeypatch,
):
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.protocol import LinkNode
    from netbbs.link.store import save_peer

    first_familiar = LinkNode(identity=bootstrap_node_identity("first-trust-name"))
    second_familiar = LinkNode(identity=bootstrap_node_identity("second-trust-name"))
    changed = LinkNode(identity=bootstrap_node_identity("changing-trust-subject"))

    def admitted(node, *, name, minute):
        return node.handle_hello(node.build_hello(
            addresses=None, outgoing_only=True,
            created_at=f"2026-09-04T10:{minute:02d}:00+00:00",
            friendly_name=name,
        ))

    save_peer(db, admitted(first_familiar, name="First Familiar", minute=0))
    save_peer(db, admitted(second_familiar, name="Second Familiar", minute=0))
    current = admitted(changed, name="First Familiar", minute=1)
    save_peer(db, current)
    subject = TrustSubject.node(current.fingerprint)
    register_subject(db, subject, first_accepted_at="2026-09-04T10:01:00.000000Z")
    confirmations = 0

    async def confirm(session, prompt, *, default):
        nonlocal confirmations
        confirmations += 1
        assert default is False
        if confirmations == 1:
            save_peer(db, admitted(changed, name="Second Familiar", minute=2))
            return True
        return False

    monkeypatch.setattr(admin_trust, "prompt_yes_no", confirm)
    # Dimension (01) -> resource, State (02) -> blocked, Reason (03), [S]ave; the
    # declined re-confirmation leaves the draft, so [B]ack + "y" discards.
    session = FakeSession(["0", "1", "r", "0", "2", "d", "0", "3", "identity changed again", "s", "b", "y"])

    asyncio.run(admin_trust._set_trust_override_screen(session, lane, sysop, subject))

    state = get_effective_trust_state(db, subject, TrustDimension.RESOURCE_BEHAVIOR)
    assert confirmations == 2
    assert state.state == TrustState.PROBATIONARY
    assert "Trust override applied and audited." not in _written_text(session)


def test_sysop_can_clear_a_trust_override_and_view_decision_history_through_real_menu_path(
    db, lane, sysop
):
    """Issue #131's public-readiness gate: the recovery half of the SysOp
    trust surface (`_clear_trust_override_screen`) and the explanation
    surface (`_trust_decision_history_screen`) were only ever exercised
    at the `netbbs.link.trust` function level -- the real Telnet menu
    path to either was untested. Mirrors `test_sysop_can_apply_
    reasoned_override_through_real_menu_path` exactly, one screen
    later: a subject already under an active override, cleared and
    explained through the real menu, not a synthetic fixture."""
    subject = TrustSubject.node("remote-node")
    register_subject(db, subject, first_accepted_at="2026-08-01T00:00:00.000000Z")
    set_trust_override(
        db, subject, TrustDimension.RESOURCE_BEHAVIOR, TrustState.BLOCKED,
        reason="resource abuse reviewed", now_iso="2026-08-01T01:00:00+00:00",
    )
    session = FakeSession(
        [
            "s", "p", "s", "0", "1",  # Trust policy -> Subjects -> the only subject
            "c", "0", "1",  # Clear override -> the only active override
            "h", "b",  # decision history, a held screen left with [B]ack
            "b", "b", "b", "b",
        ]
    )
    _run(session, lane, sysop)

    state = get_effective_trust_state(db, subject, TrustDimension.RESOURCE_BEHAVIOR)
    # Cleared, with no other override or earned evidence left -- falls
    # back to the ordinary default, not a jump straight back to
    # ESTABLISHED (see docs/NetBBS-worklog.md on set_trust_override's
    # own "clear -> probationary, re-vouch separately" recovery shape).
    assert state.state == TrustState.PROBATIONARY

    text = _written_text(session)
    assert "Override cleared; recovery policy was recomputed." in text
    # A held, titled table screen now (no "heading:" line, no raw print).
    visible = _visible(text)
    # The full path is wider than 80 columns, so it collapses to the title.
    screen = visible[visible.index("\r\nTrust decision history\r\n"):]
    history = _normalized_visible(screen)
    # An audit kind alone can be 33 columns, which leaves a details column no
    # room on an 80-column terminal: each entry is a record of labelled fields
    # rather than a table row squeezed past the terminal's edge.
    assert history.index("When:") < history.index("Kind:") < history.index("Details:") < history.index("[B]ack")
    assert all(display_width(row) <= session.terminal_width for row in screen.split("\r\n"))
    assert "No decision history." not in history
    # Details are readable pairs at every depth, not the JSON they are stored as.
    assert "{" not in history
    # The audit trail is real, not empty -- both the original override's
    # own reason and the clear's resulting transition are visible.
    assert "resource abuse reviewed" in text
    assert "blocked" in text and "probationary" in text


def test_reporter_scopes_expand_a_star_and_name_unknown_categories(db, lane, sysop):
    # Issue #745: `identity_integrity:*` saved as a grant that matched
    # nothing, and a mistyped category was just as silent.
    from netbbs.link.trust import list_trusted_reporters

    reporter = "abcdefghijklmnopqrstuvwxyz234567"
    session = FakeSession(
        [
            "s", "p",
            "d", "a", "0", "1", "emergency", "0", "2", "Emergency operator", "0", "3", "1.0", "s", "b",
            "r", "a", "0", "1", "0", "1", reporter, "0", "2", "emergency",
            "0", "3", "identity_integrity:*, content_conduct:spamm", "s", "b",
            "b", "b", "b",
        ]
    )
    _run(session, lane, sysop)
    granted = {(dimension.value, category) for dimension, category in list_trusted_reporters(db)[0].scopes}
    assert ("identity_integrity", "signed_equivocation") in granted
    assert ("identity_integrity", "*") not in granted
    assert ("content_conduct", "spamm") in granted
    text = _visible(_written_text(session))
    assert "Not a category this version knows, so it has no effect yet: content_conduct:spamm." in " ".join(text.split())


def test_declined_sole_authority_confirmation_leaves_policy_safe(db, lane, sysop):
    reporter = "abcdefghijklmnopqrstuvwxyz234567"
    session = FakeSession(
        [
            "s", "p",
            # Trust domains: [A]dd -> editor -> save -> back to the listing -> [B]ack.
            "d", "a", "0", "1", "emergency", "0", "2", "Emergency operator", "0", "3", "1.0", "s", "b",
            # Trusted reporters: Node (01) -> "(type it)" entry -> the fingerprint, then domain/scopes, save.
            "r", "a", "0", "1", "0", "1", reporter, "0", "2", "emergency", "0", "3", "identity_integrity:signed_equivocation", "s", "b",
            # Safety deviations: node (01), Dimension (02) -> [I]dentity, category, justification, save -> DANGER: n,
            # then leave the editor discarding the draft.
            "e", "a", "0", "1", "0", "1", reporter, "0", "2", "i", "0", "3", "signed_equivocation", "0", "4", "because", "s", "n",
            "b", "y", "b",
            "b", "b", "b",
        ]
    )
    _run(session, lane, sysop)
    assert list_sole_authorities(db) == []
    assert "No change made." in _written_text(session)


def test_sysop_menu_reaches_separate_attestation_authority_configuration(
    db, lane, sysop
):
    identity_node = "abcdefghijklmnopqrstuvwxyz234567"
    session = FakeSession(
        [
            "s", "p", "i", "a", "0", "1", "0", "1", identity_node,
            "0", "3", "verified identity contractor", "s", "b", "b", "b", "b",
        ]
    )
    _run(session, lane, sysop)
    authority = list_attestation_authorities(db)[0]
    assert authority.fingerprint == identity_node
    assert authority.attributes == ("age", "name")
    assert "Attestation authority changed and audited." in _written_text(session)


def test_trust_configuration_requires_confirmation_for_a_reused_familiar_name(
    db, lane, sysop,
):
    from netbbs.link.events import build_endpoint_descriptor
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.protocol import PeerRecord
    from netbbs.link.store import save_peer

    original = bootstrap_node_identity("original-familiar-node")
    replacement = bootstrap_node_identity("replacement-familiar-node")

    def save_profile(identity, *, friendly_name, created_at):
        save_peer(
            db,
            PeerRecord(
                fingerprint=identity.fingerprint,
                root_public_key=bytes(identity.root.verify_key),
                transitions=identity.transitions,
                descriptor=build_endpoint_descriptor(
                    signing_identity=identity.signing_key,
                    subject_fingerprint=identity.fingerprint,
                    addresses=None,
                    outgoing_only=True,
                    created_at=created_at,
                    friendly_name=friendly_name,
                ),
            ),
        )

    save_profile(
        original, friendly_name="Familiar Node",
        created_at="2026-09-04T08:00:00+00:00",
    )
    save_profile(
        original, friendly_name="Renamed Original",
        created_at="2026-09-04T08:01:00+00:00",
    )
    save_profile(
        replacement, friendly_name="Familiar Node",
        created_at="2026-09-04T08:02:00+00:00",
    )
    session = FakeSession(
        ["s", "p", "i", "a", "0", "1", "0", "1", "Familiar Node", "n", "b", "b", "b", "b", "b"]
    )

    _run(session, lane, sysop)

    text = _written_text(session)
    assert list_attestation_authorities(db) == []
    assert f"Technical identity: {replacement.fingerprint}" in text
    assert "different cryptographic identity" in text
    assert "impersonation is possible" in text
    assert "No trust policy change made." in text


def test_sysop_menu_can_reject_remote_attestation_for_one_user(db, lane, sysop):
    subject = TrustSubject.user("remote-home", "opaque-user")
    register_subject(db, subject, first_accepted_at="2026-08-01T00:00:00.000000Z")
    key = nacl.signing.SigningKey.generate()
    configure_attestation_authority(
        db, "identity-node", attributes=["name"], reason="reviewed",
        now_iso="2026-08-14T12:00:00.000000Z",
    )
    wire = build_remote_attestation(
        key,
        issuer_fingerprint="identity-node",
        subject=subject,
        attribute="name",
        attested_value="Remote Alice",
        subject_opt_in=True,
        issued_at="2026-08-14T11:59:00.000000Z",
        expires_at="2026-09-14T12:00:00.000000Z",
    )
    ingest_remote_attestation(
        db, wire, issuer_verify_key=key.verify_key,
        now_iso="2026-08-14T12:00:00.000000Z",
    )
    session = FakeSession(
        [
            "s", "p", "s", "0", "1",
            "i", "o", "0", "1", "0", "3", "local document review", "s",
            "b", "b", "b", "b",
        ]
    )
    _run(session, lane, sysop)
    state = get_remote_attestation_state(db, subject, "name")
    assert state.accepted is False
    assert state.reason_code == "sysop_reject"
    assert "Remote attestation override applied and audited." in _written_text(session)


def test_policy_trust_no_longer_offers_anchors(db, lane, sysop):
    """Issue #1528: trust anchors were configured and listed but never read
    by any trust decision, so the screen and its key are gone. [A] on
    Policy trust is now an unhandled key, and nothing writes the table."""
    from netbbs.net.admin_trust import _TRUST_MENU

    assert all("nchors" not in entry.label for entry in _TRUST_MENU)
    session = FakeSession(["s", "p", "a", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "Trust anchors" not in text
    assert "Anchors" not in text
    assert db.connection.execute("SELECT COUNT(*) FROM link_trust_anchors").fetchone()[0] == 0


def test_trust_editors_back_leaves_policy_untouched(db, lane, sysop):
    from netbbs.link.trust import list_sole_authorities, list_trust_domains, list_trusted_reporters

    session = FakeSession([
        "s", "p",
        "d", "a", "0", "1", "half-typed", "0", "2", "A Domain", "b", "y", "b",  # domain editor, then discard
        "r", "a", "b", "b",
        "e", "a", "b", "b",
        "b", "b", "b",
    ])
    _run(session, lane, sysop)
    assert list_trust_domains(db) == []
    assert list_trusted_reporters(db) == []
    assert list_sole_authorities(db) == []
    text = _visible(_written_text(session))
    assert "saved and audited" not in text
    # Each form was opened, and the one that was filled in asked first.
    assert "Domain ID:    half-typed" in text and "Display name: A Domain" in text
    assert text.count("Discard unsaved changes?") == 1
    assert text.count("Discard the draft, nothing saved") >= 3


def test_trust_override_rejected_save_keeps_the_draft(db, lane, sysop):
    """A [S]ave with fields missing is reported through the editor's
    retry path, so what was already entered survives (issue #282)."""
    subject = TrustSubject.node("remote-node")
    register_subject(db, subject, first_accepted_at="2026-08-01T00:00:00.000000Z")
    session = FakeSession([
        "s", "p", "s", "0", "1",
        "o", "0", "3", "resource abuse reviewed", "s",  # reason only -> rejected
        "0", "1", "r", "0", "2", "d", "s",          # add dimension + state, save
        "b", "b", "b", "b",
    ])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "Could not save: choose a Dimension and a State first" in text
    assert "Trust override applied and audited." in text
    state = get_effective_trust_state(db, subject, TrustDimension.RESOURCE_BEHAVIOR)
    assert state.state == TrustState.BLOCKED
    assert state.explanation["override_reason"] == "resource abuse reviewed"


def test_node_picker_selection_still_warns_about_a_reused_familiar_name(db, lane, sysop):
    """Codex review on #290: picking a stored peer from the node picker
    must go through the same changed-identity confirmation a typed
    name does, and declining it keeps the draft without a node. Moved
    from the trust anchor screen to identity authorities, which share the
    node picker, when anchors were removed (issue #1528)."""
    from netbbs.link.events import build_endpoint_descriptor
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.protocol import PeerRecord
    from netbbs.link.store import save_peer

    original = bootstrap_node_identity("original-familiar-node")
    replacement = bootstrap_node_identity("replacement-familiar-node")

    def save_profile(identity, *, friendly_name, created_at):
        save_peer(
            db,
            PeerRecord(
                fingerprint=identity.fingerprint,
                root_public_key=bytes(identity.root.verify_key),
                transitions=identity.transitions,
                descriptor=build_endpoint_descriptor(
                    signing_identity=identity.signing_key,
                    subject_fingerprint=identity.fingerprint,
                    addresses=None,
                    outgoing_only=True,
                    created_at=created_at,
                    friendly_name=friendly_name,
                ),
            ),
        )

    save_profile(original, friendly_name="Familiar Node", created_at="2026-09-04T08:00:00+00:00")
    save_profile(original, friendly_name="Renamed Original", created_at="2026-09-04T08:01:00+00:00")
    save_profile(replacement, friendly_name="Familiar Node", created_at="2026-09-04T08:02:00+00:00")

    # [A]dd -> Node (01) -> pick the replacement (most recently contacted, entry 02) -> warning -> "n".
    session = FakeSession(["s", "p", "i", "a", "0", "1", "0", "2", "n", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "different cryptographic identity" in text
    assert "No trust policy change made." in text
    assert re.search(r"Node: +\(not chosen\)", _visible(text))
    assert list_attestation_authorities(db) == []


def test_attestation_authority_update_keeps_its_existing_scope(db, lane, sysop):
    """Codex review on #290: choosing a node that is already an authority
    seeds the draft from its record, so changing only the reason cannot
    silently widen an age-only scope to age,name."""
    identity_node = "abcdefghijklmnopqrstuvwxyz234567"
    configure_attestation_authority(
        db, identity_node, attributes=["age"], reason="age only", now_iso="2026-09-04T12:00:00.000000Z",
    )
    # [A]dd/update -> Node (01) -> "(type it)" -> the fingerprint -> Reason (03) -> [S]ave.
    session = FakeSession(["s", "p", "i", "a", "0", "1", "0", "1", identity_node, "0", "3", "re-reviewed", "s", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    authority = list_attestation_authorities(db)[0]
    assert authority.attributes == ("age",)
    assert authority.reason == "re-reviewed"
    assert "Attributes: age" in _visible(_written_text(session))


def test_trust_domain_update_keeps_the_stored_weight(db, lane, sysop):
    """Codex review on #290: re-entering an existing domain's ID seeds
    name and weight from it, so renaming alone cannot reset the weight."""
    from netbbs.link.trust import configure_trust_domain

    configure_trust_domain(db, "friends", display_name="Friends", weight=0.25, actor_user_id=sysop.id)
    session = FakeSession(["s", "p", "d", "a", "0", "1", "friends", "0", "2", "Close friends", "s", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    domains = list_trust_domains(db)
    assert [(d.domain_id, d.display_name, d.weight) for d in domains] == [("friends", "Close friends", 0.25)]


def test_trusted_reporter_removal_picker_shows_the_technical_identity(db, lane, sysop):
    """Moved from the trust anchor screen when anchors were removed (issue
    #1528): the removal picker and its confirmation both show the
    technical identity, not only the familiar name."""
    from netbbs.link.trust import configure_trust_domain, configure_trusted_reporter, list_trusted_reporters

    fingerprint = "abcdefghijklmnopqrstuvwxyz234567"
    configure_trust_domain(db, "friends", display_name="Friends", weight=1.0, actor_user_id=sysop.id)
    configure_trusted_reporter(
        db, fingerprint, domain_id="friends", scopes=[("identity_integrity", "signed_equivocation")], actor_user_id=sysop.id,
    )
    # [R]emove -> the only reporter -> confirm.
    session = FakeSession(["s", "p", "r", "r", "0", "1", "y", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert text.count(fingerprint) >= 2  # in the picker row and in the confirmation
    assert list_trusted_reporters(db) == []


# -- create user ----------------------------------------------------------


# Dogfood feature request, issue #160's cursor-navigation follow-up
# (item 4 of the prioritized list): create-user is now a draft-editor
# screen, every field addressable by its own hotkey in any order --
# "u" (username)/"p" (password)/"k" (public key)/"l" (starting level),
# then "c" to create -- rather than the old forced-sequence wizard.


def test_create_user_with_password_only(db, lane, sysop):
    session = FakeSession(["u", "c", "0", "1", "alice", "0", "2", "hunter2", "hunter2", "0", "4", "10", "c", "b", "b"])
    _run(session, lane, sysop)
    created = next(u for u in list_users(db) if u.username == "alice")
    assert created.user_level == 10
    assert "Created 'alice'" in _written_text(session)


def test_create_user_with_pubkey_only_raw_base64(db, lane, sysop):
    verify_key = nacl.signing.SigningKey.generate().verify_key
    raw_b64 = base64.b64encode(bytes(verify_key)).decode()
    session = FakeSession(["u", "c", "0", "1", "bob", "0", "3", raw_b64, "c", "b", "b"])
    _run(session, lane, sysop)
    created = next(u for u in list_users(db) if u.username == "bob")
    assert created.fingerprint is not None


def test_create_user_with_pubkey_only_openssh_line(db, lane, sysop):
    verify_key = nacl.signing.SigningKey.generate().verify_key
    session = FakeSession(["u", "c", "0", "1", "carol", "0", "3", _openssh_line(verify_key), "c", "b", "b"])
    _run(session, lane, sysop)
    created = next(u for u in list_users(db) if u.username == "carol")
    assert created.fingerprint is not None


def test_create_user_with_both_password_and_pubkey(db, lane, sysop):
    verify_key = nacl.signing.SigningKey.generate().verify_key
    raw_b64 = base64.b64encode(bytes(verify_key)).decode()
    session = FakeSession(["u", "c", "0", "1", "dave", "0", "2", "hunter2", "hunter2", "0", "3", raw_b64, "c", "b", "b"])
    _run(session, lane, sysop)
    created = next(u for u in list_users(db) if u.username == "dave")
    assert created.fingerprint is not None


def test_create_user_with_neither_is_cancelled(db, lane, sysop):
    # Attempting [C]reate with both password and key still unset is
    # rejected by create_user's own validation (AuthError), shown
    # inline and the draft kept -- [B]ack then needs a confirmation
    # since the username field was already touched.
    session = FakeSession(["u", "c", "u", "eve", "c", "b", "y", "b", "b"])
    _run(session, lane, sysop)
    assert not any(u.username == "eve" for u in list_users(db))
    assert "needs a password" in _written_text(session)


def test_create_user_with_blank_username_is_cancelled(db, lane, sysop):
    # create_user checks "has a password or key" before it validates the
    # username, so a password is set here to actually reach (and prove)
    # the username-grammar rejection on the still-blank username field.
    session = FakeSession(["u", "c", "0", "2", "hunter2", "hunter2", "c", "b", "y", "b", "b"])
    _run(session, lane, sysop)
    assert "usernames may only contain" in _written_text(session)


# -- list / detail ---------------------------------------------------------


def test_list_users_and_select_shows_detail(db, lane, sysop):
    session = FakeSession(["u", "u", "0", "1", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "sysop" in _written_text(session)
    assert "Level: 255" in _normalized_visible(_written_text(session))


def _user_detail_bar(session) -> list[str]:
    text = _visible(_written_text(session))
    end = text.rfind("[U]se promotion")
    rows = text[text.rfind("\n", 0, end) + 1:].split("\r\n")
    return rows[: next(i for i, row in enumerate(rows) if row.startswith("(Ctrl-H"))]


def test_user_detail_bar_aligns_its_hotkeys_only_where_the_panel_leaves_room(db, lane, sysop):
    """`_fitted_menu` budgets the bar against what is already on screen. The
    account's record continues its fields with no heading of its own, so at
    80x24 a cleared screen has the room and the keys line up in columns
    (maintainer request, 2026-10-09). A screen that scrolls keeps the blank
    row the title is written after, and there the bar stays packed rather
    than push the title away."""
    from netbbs.net.redraw_preference import set_redraw_in_place_enabled
    from netbbs.rendering import clear_screen

    create_user(db, "alice", password="hunter2", user_level=10)

    def aligned(rows: list[str]) -> bool:
        return len(rows) > 1 and len({row.index("[", 1) for row in rows if row.count("[") > 1}) == 1

    set_redraw_in_place_enabled(db, sysop, True)
    cleared = FakeSession(["u", "u", "/", "alice", "b", "b", "b", "b"])
    _run(cleared, lane, sysop)
    text = _visible(_written_text(cleared))
    screen = text[text.rfind(clear_screen(), 0, text.rfind("[U]se promotion")):]
    assert aligned(_user_detail_bar(cleared))
    assert len(screen[: screen.index("Choice:")].split("\r\n")) == 24
    assert "RECORD" not in screen and "Member since:" in screen

    set_redraw_in_place_enabled(db, sysop, False)
    scrolling = FakeSession(["u", "u", "/", "alice", "b", "b", "b", "b"])
    _run(scrolling, lane, sysop)
    assert _user_detail_bar(scrolling)[0].startswith("[L]evel  [U]se promotion rules  ")


def _user_detail_screen_rows(text: str, marker: str) -> list[str]:
    """The cleared user-editor screen drawn just before `marker` was written."""
    end = text.index(marker)
    screen = text[text.rfind("\x1b[2J", 0, end):end]
    return _visible(screen).split("\r\n")


def test_user_detail_edits_the_level_where_it_is_drawn(db, lane, sysop):
    """With redraw-in-place on, `[L]evel` puts the cursor in the level's value
    and the hint on the `Choice:` row, as a Create/Edit screen does -- no
    "New level for" prompt below the screen (maintainer request)."""
    from netbbs.net.admin_fields import _EDIT_HINT
    from netbbs.net.redraw_preference import set_redraw_in_place_enabled

    create_user(db, "alice", password="hunter2", user_level=10)
    set_redraw_in_place_enabled(db, sysop, True)
    session = FakeSession(["u", "u", "/", "alice", "l", "12", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "New level for" not in text
    sgr = r"(?:\x1b\[[0-9;]*m)*"
    move = re.search(
        r"\x1b\[(\d+);1H\x1b\[2K" + sgr + re.escape(_EDIT_HINT) + sgr + r"\x1b\[(\d+);(\d+)H", text,
    )
    assert move is not None
    prompt_row, row, column = (int(value) for value in move.groups())
    rows = _user_detail_screen_rows(text, move.group(0))
    assert rows[row - 1].startswith("> Level:")
    assert rows[row - 1][column - 1:].startswith("10")
    assert rows[prompt_row - 1].startswith("Choice:")
    assert next(u for u in list_users(db) if u.username == "alice").user_level == 12


def test_user_detail_carries_a_refused_level_into_the_next_draw(db, lane, sysop):
    from netbbs.net.redraw_preference import set_redraw_in_place_enabled

    create_user(db, "alice", password="hunter2", user_level=10)
    set_redraw_in_place_enabled(db, sysop, True)
    session = FakeSession(["u", "u", "/", "alice", "l", "not-a-level", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    edit = text.index("Enter saves, Esc cancels")
    redraw = text.index("\x1b[2J", edit)
    assert "Not a level or a level's name" in text[redraw:text.index("Choice:", redraw)]
    assert next(u for u in list_users(db) if u.username == "alice").user_level == 10


def test_user_detail_edits_the_display_name_where_it_is_drawn(db, lane, sysop):
    from netbbs.attestation import get_display_name
    from netbbs.auth.users import get_user_by_username
    from netbbs.net.redraw_preference import set_redraw_in_place_enabled

    create_user(db, "alice", password="hunter2", user_level=10)
    set_redraw_in_place_enabled(db, sysop, True)
    session = FakeSession(["u", "u", "/", "alice", "n", "Alice Moreau", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "(blank clears it" not in text
    move = re.search(r"Enter saves, Esc cancels(?:\x1b\[[0-9;]*m)*\x1b\[(\d+);(\d+)H", text)
    assert move is not None
    row, column = (int(value) for value in move.groups())
    rows = _user_detail_screen_rows(text, move.group(0))
    assert rows[row - 1].startswith("> Display name:")
    assert rows[row - 1][column - 1:].startswith("(not set)")
    assert get_display_name(db, get_user_by_username(db, "alice")) == "Alice Moreau"


def test_user_detail_without_redraw_in_place_still_prompts_below(db, lane, sysop):
    from netbbs.net.redraw_preference import set_redraw_in_place_enabled

    create_user(db, "alice", password="hunter2", user_level=10)
    set_redraw_in_place_enabled(db, sysop, False)
    session = FakeSession(["u", "u", "/", "alice", "l", "12", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "New level for" in text
    assert not re.search(r"\x1b\[\d+;\d+H", text)
    assert next(u for u in list_users(db) if u.username == "alice").user_level == 12


def test_user_detail_ctrl_h_shows_real_help_text_for_every_field(db, lane, sysop):
    # Dogfood feature request: this bespoke cursor-nav screen (built
    # this same session, alongside review_composition) had no on-demand
    # help wired in at all until now.
    alice = create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "u", "/", "alice", "CTRL+H", " ", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    # One row per key the screen offers, not every field's full help.
    assert "Previews gains and losses, then applies" in text
    assert "Blocklist: refused at login even if enabled" in text


def test_user_detail_ctrl_h_narrows_to_the_highlighted_field(db, lane, sysop):
    alice = create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "u", "/", "alice", "DOWN", "CTRL+H", " ", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    # Down lands on "l" (Level, the first of _USER_DETAIL_FIELD_ORDER) --
    # only its own help should show, not every field's.
    assert "decides which boards, file areas" in text.lower()
    assert "previews gains and losses" not in text.lower()  # the whole screen's key list
    assert "moderator scope tiers" not in text.lower()  # that's "i" (Can verify identity)'s own help


def test_user_detail_arrow_nav_activates_the_highlighted_field(db, lane, sysop):
    # Dogfood feature request, issue #160's cursor-navigation follow-up
    # (item 1 of the prioritized list): Down twice from nothing
    # highlighted lands on "t" (Status), the second of the five
    # arrow-selectable fields (_USER_DETAIL_FIELD_ORDER = l, t, i, k, r);
    # Space then activates it exactly like pressing "t" directly would.
    alice = create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "u", "/", "alice", "DOWN", "DOWN", " ", "y", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    updated = next(u for u in list_users(db) if u.username == "alice")
    assert updated.disabled_at is not None


def test_user_detail_escape_clears_the_cursor_highlight_without_leaving(db, lane, sysop):
    alice = create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "u", "s", "alice", "DOWN", "ESCAPE", "b", "b", "b"])
    _run(session, lane, sysop)
    # Esc only cancels the highlight -- the account is untouched and the
    # screen is still reachable (proven by the trailing backs succeeding
    # instead of raising "ran out of scripted input").
    updated = next(u for u in list_users(db) if u.username == "alice")
    assert updated.disabled_at is None


def test_user_detail_edit_profile_opens_the_members_profile(db, lane, sysop):
    """`[E]dit profile`: the member's own Profile, acting on their account,
    the change recorded in its history (design doc §5.6)."""
    from netbbs.moderation.log import list_actions_for_target_user
    from netbbs.net.menu_description_preference import menu_description_level

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    before = menu_description_level(db, alice)
    # 16 is Profile's "Menu descriptions"; Back from Profile, then out.
    session = FakeSession(["u", "u", "/", "alice", "e", "1", "6", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "[E]dit profile" in _visible(_written_text(session))
    assert "alice's profile. Every change is logged." in _visible(_written_text(session))
    assert menu_description_level(db, alice) != before
    assert [e.action for e in list_actions_for_target_user(db, alice.id)] == ["edit_profile"]


def test_user_detail_rejects_an_unknown_key_without_erasing(db, lane, sysop):
    """A key this screen does not use rings the bell and nothing else.
    `read_editor_key` echoes nothing, so the old erase-then-bell backspaced
    over the prompt once per press."""
    create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "u", "/", "alice", "z", "z", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert text.count("\a") >= 2
    assert "\b \b" not in text


def test_user_detail_recent_admin_actions_show_who_performed_them(db, lane, sysop):
    # Dogfood follow-up: this list used to show *what* happened but
    # never *who* did it, even though actor_user_id is stored for
    # exactly this.
    alice = create_user(db, "alice", password="hunter2", user_level=10)
    # The list is a screen of its own now ([H]istory, left with [B]ack);
    # the detail screen only counts the actions.
    session = FakeSession(["u", "u", "0", "1", "l", "20", "h", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    visible = _visible(_written_text(session))
    assert "Admin actions: 1 recorded" in _normalized_visible(visible)
    history = visible[visible.index("alice › Admin actions"):]
    history = _normalized_visible(history[: history.index("Choice: ")])
    assert "When Action By Detail" in history
    # The actor is a column of its own, between the action and its detail.
    assert re.search(r"\d{2}\.\d{2}\.\d{4} \d{2}:\d{2} promote sysop user_level 10 -> 20", history), history


# -- audit log ----------------------------------------------------------


def test_audit_log_empty_state(db, lane, sysop):
    # A held screen: the empty state stays up until [B]ack.
    session = FakeSession(["o", "a", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Nothing logged yet." in _written_text(session)
    assert session._inputs == []


def test_audit_log_lists_actions_across_every_user_and_shows_full_detail(db, lane, sysop):
    # Dogfood follow-up: a SysOp investigating "did anything happen on
    # this node recently" previously had no way to ask that without
    # already knowing which specific user/board/channel to check.
    from netbbs.moderation import record_action

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    record_action(
        db, actor=sysop, action="promote", target_user_id=alice.id, detail="user_level 10 -> 50"
    )

    session = FakeSession(["o", "a", "0", "1", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    text = _written_text(session)
    assert "promote" in text
    # "by sysop" now spans a field-color boundary (dogfood report: the
    # actor gets its own color, distinct from the surrounding "(by "/
    # ")" glue text) -- check the visible (ANSI-stripped) text instead
    # of the raw literal substring.
    assert "by sysop" in _visible(text)
    # The entry's own detail screen, left with [B]ack back to the picker.
    visible = _visible(text)
    detail = visible[visible.index("Audit log › Audit entry"):]
    detail = _normalized_visible(detail[: detail.index("Choice: ")])
    assert "Action: promote By: sysop Target: alice Detail: user_level 10 -> 50" in detail


def test_audit_log_timestamp_uses_the_display_format_not_raw_storage_precision(db, lane, sysop):
    """Dogfood report: `entry.created_at` is `utc_now_iso()`'s own
    always-6-decimal *storage* format (e.g. "2026-08-27T14:12:03.456789Z"
    -- fixed precision so two events never hash/sign differently just
    because one happened to land on a whole second), never meant to
    reach a human directly. The audit log was showing it raw instead of
    going through `format_for_display` like every other timestamp in
    this module -- confirms it's now reformatted (default display
    format has no seconds or sub-second precision at all) both in the
    picker's own row and in an entry's full detail view."""
    from netbbs.moderation import record_action

    record_action(db, actor=sysop, action="promote", detail="user_level 10 -> 50")

    session = FakeSession(["o", "a", "0", "1", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert ".Z" not in text and "Z  promote" not in text  # raw storage suffix never leaks through
    assert re.search(r"\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}", text), f"no display-formatted date found in {text!r}"
    assert not re.search(r"\d{2}:\d{2}:\d{2}\.\d{6}", text), "raw microsecond-precision timestamp leaked through"


def test_list_users_sort_by_highest_level_first_changes_pick_order(db, lane, sysop):
    """Design doc -- Thiesi's own dogfood-testing report: SysOps wanted
    more than the one fixed alphabetical order this screen always used
    to show. "H" (highest level first) puts sysop (255) ahead of alice
    (10), the reverse of alphabetical order for these two names."""
    create_user(db, "alice", password="hunter2", user_level=10)
    # Default is alphabetical ascending -- press "l" twice (once for
    # level ascending, again to flip to descending) to get highest
    # level first.
    session = FakeSession(["u", "u", "l", "l", "0", "1", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Level: 255" in _normalized_visible(_written_text(session))  # sysop, picked as item 01


def test_list_users_defaults_to_alphabetical_ascending_with_no_sort_prompt_needed(db, lane, sysop):
    """List [u]sers jumps straight to the listing now -- no separate
    one-shot sort-order prompt to answer first."""
    create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "u", "0", "1", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "alice" in _written_text(session)  # item 01 alphabetically
    assert "Sorted by: Alphabetical ↑" in _written_text(session)


def test_user_picker_pressing_the_active_sort_key_again_toggles_direction(db, lane, sysop):
    """Thiesi's own follow-up request: A/R/L are live toggles -- the
    second press of the *same* key flips ascending/descending in place,
    without leaving the screen."""
    create_user(db, "alice", password="hunter2", user_level=10)
    # "a" while already on alphabetical-ascending (the default) flips to
    # descending -- sysop (level 255) now sorts before alice (Z before A
    # doesn't apply here, but "sysop" > "alice" alphabetically, so
    # descending puts sysop first).
    session = FakeSession(["u", "u", "a", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Sorted by: Alphabetical ↓" in text
    # Use rindex, not index: the screen redraws in place, so the very
    # first (pre-toggle, ascending) render is still earlier in the
    # cumulative output -- only the *last* render reflects the toggle.
    assert text.rindex("sysop") < text.rindex("alice")


def test_user_picker_pressing_the_active_sort_key_a_third_time_returns_to_ascending(db, lane, sysop):
    session = FakeSession(["u", "u", "a", "a", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Sorted by: Alphabetical ↑" in _written_text(session)


def test_user_picker_switching_to_a_different_sort_mode_starts_ascending(db, lane, sysop):
    """Pressing a *different* mode's key always starts that mode
    ascending, regardless of what direction the previous mode was left
    in."""
    create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "u", "a", "l", "b", "b", "b"])  # a (desc) -> l (level, ascending)
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Sorted by: Level ↑" in text
    assert text.rindex("alice") < text.rindex("sysop")  # alice (10) before sysop (255)


def test_user_picker_registration_toggle_shows_both_directions(db, lane, sysop):
    create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "u", "r", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Sorted by: Registration date ↑" in text
    assert text.rindex("sysop") < text.rindex("alice")  # sysop created first (ascending)


def test_user_picker_search_still_works(db, lane, sysop):
    create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "u", "/", "alice", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    # A single match auto-selects straight into the detail screen.
    assert "Level: 10" in _normalized_visible(_written_text(session))


def test_user_picker_visibility_toggle_hides_disabled_users_on_first_press(db, lane, sysop):
    """The biggest node's own SysOp, dogfooding the sort toggles with a
    real ~50-user roster: [V] cycles all -> active-only -> disabled-only
    -> all. First press hides disabled accounts entirely."""
    from netbbs.auth.users import set_user_disabled

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    bob = create_user(db, "bob", password="hunter2", user_level=10)
    set_user_disabled(db, bob, True, changed_by=sysop)

    session = FakeSession(["u", "u", "v", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    marker = "Showing: Active users only (disabled hidden)"
    assert marker in text
    # The *last* render, not the whole transcript: the screen redraws in
    # place, so the cumulative output still contains the first,
    # pre-toggle page where both users were visible.
    after = _last_render(text, marker)
    assert "alice" in after
    assert "bob" not in after


def test_user_picker_visibility_toggle_shows_only_disabled_on_second_press(db, lane, sysop):
    from netbbs.auth.users import set_user_disabled

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    bob = create_user(db, "bob", password="hunter2", user_level=10)
    set_user_disabled(db, bob, True, changed_by=sysop)

    session = FakeSession(["u", "u", "v", "v", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    marker = "Showing: Disabled users only"
    assert marker in text
    after = _last_render(text, marker)
    assert "bob" in after
    assert "alice" not in after


def test_user_picker_visibility_toggle_returns_to_all_on_third_press(db, lane, sysop):
    from netbbs.auth.users import set_user_disabled

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    bob = create_user(db, "bob", password="hunter2", user_level=10)
    set_user_disabled(db, bob, True, changed_by=sysop)

    session = FakeSession(["u", "u", "v", "v", "v", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    marker = "Showing: All users"
    # rindex: "All users" is also the *initial* pre-toggle state, so a
    # naive `.index()` would match the very first render instead of the
    # one after the third press.
    after = _last_render(text, marker)
    assert "alice" in after
    assert "bob" in after


def test_user_picker_visibility_filter_scopes_search(db, lane, sysop):
    """The whole point of hiding a class of accounts is to stop having to
    look at or reach them -- search should respect the active
    visibility filter, not silently bypass it."""
    from netbbs.auth.users import set_user_disabled

    create_user(db, "alice", password="hunter2", user_level=10)
    bob = create_user(db, "bob", password="hunter2", user_level=10)
    set_user_disabled(db, bob, True, changed_by=sysop)

    # Active-only filter is on; searching for the hidden, disabled "bob"
    # finds nothing even though the account exists.
    session = FakeSession(["u", "u", "v", "/", "bob", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "No matches." in _written_text(session)


def test_list_users_unrecognized_key_sounds_a_bell_and_changes_nothing(db, lane, sysop):
    """An unrecognized key on the listing screen itself follows the same
    bell-only, no-redraw convention netbbs.net.picker.pick_item already
    establishes -- not a lenient fallback, since there's no longer a
    separate one-shot prompt where that made sense."""
    create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "u", "z", "0", "1", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "\b \b\a" in _written_text(session)
    assert "alice" in _written_text(session)  # still item 01 alphabetically -- sort unchanged


def test_central_editor_lets_a_sysop_promote_then_disable_the_same_user_without_repicking(db, lane, sysop):
    """The actual point of consolidating into one editor (design doc --
    Thiesi's own dogfood-testing report): promote, then disable, the
    exact same already-selected account without leaving the screen or
    picking them a second time through a separate flow."""
    create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(
        ["u", "u", "0", "1", "l", "20", "t", "y", "b", "b", "b", "b"]
    )
    _run(session, lane, sysop)
    updated = next(u for u in list_users(db) if u.username == "alice")
    assert updated.user_level == 20
    assert updated.disabled_at is not None


# -- promote/demote ---------------------------------------------------------


def test_promote_demote_changes_level(db, lane, sysop):
    alice = create_user(db, "alice", password="hunter2", user_level=10)
    # alice sorts before sysop alphabetically -- item 01.
    session = FakeSession(["u", "p", "0", "1", "l", "20", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    updated = next(u for u in list_users(db) if u.username == "alice")
    assert updated.user_level == 20


class _SeedRecordingSession(FakeSession):
    """Remembers the value each line read opened on."""

    def __init__(self, inputs):
        super().__init__(inputs)
        self.seeds: list[str] = []

    async def read_line(self, echo: bool = True, history=None, completer=None, **kwargs) -> str:
        self.seeds.append(kwargs.get("initial", ""))
        return await super().read_line(echo, history, completer, **kwargs)


def test_level_prompt_opens_on_the_current_level(db, lane, sysop):
    # Issue #845, F136: the level prompt showed `[10]` beside an empty line,
    # while every Create/Edit screen opens its number in the line itself.
    create_user(db, "alice", password="hunter2", user_level=10)
    session = _SeedRecordingSession(["u", "p", "0", "1", "l", "20", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "10" in session.seeds
    assert "[10]" not in _visible(_written_text(session))


def test_level_prompt_left_as_it_opened_changes_nothing(db, lane, sysop):
    create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "p", "0", "1", "l", "10", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "is now level" not in _written_text(session)


def test_promote_demote_shows_lockout_guard_message(db, lane, sysop):
    # sysop is the only user, and the only active SysOp -- demoting
    # them must be refused, with the message shown on screen, not a
    # crash.
    session = FakeSession(["u", "p", "0", "1", "l", "10", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "only active SysOp-level account" in _written_text(session)
    assert count_sysops(db) == 1


# -- enable/disable ---------------------------------------------------------


def test_disable_enable_toggles_status(db, lane, sysop):
    alice = create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "e", "0", "1", "t", "y", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    updated = next(u for u in list_users(db) if u.username == "alice")
    assert updated.disabled_at is not None


def test_disable_declining_confirmation_leaves_account_active(db, lane, sysop):
    alice = create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "e", "0", "1", "t", "n", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    updated = next(u for u in list_users(db) if u.username == "alice")
    assert updated.disabled_at is None


def test_disable_shows_lockout_guard_message(db, lane, sysop):
    session = FakeSession(["u", "e", "0", "1", "t", "y", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "only active SysOp-level account" in _written_text(session)


# -- local blocklist (dogfood follow-up) -------------------------------------
#
# Enforcement (netbbs.net.login_flow's own distinct "Your access to this
# system has been revoked." message) already existed and was already
# tested elsewhere -- what didn't exist was any way to actually create an
# entry from the interactive product, only a dev/admin script
# (scripts/block_user.py).


def test_restrict_login_blocks_a_user(db, lane, sysop):
    from netbbs.moderation import is_blocked

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "e", "0", "1", "r", "y", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    updated = next(u for u in list_users(db) if u.username == "alice")
    assert is_blocked(db, updated) is True
    assert "is now blocked from logging in" in _written_text(session)


def test_restrict_login_toggle_unblocks_an_already_blocked_user(db, lane, sysop):
    from netbbs.moderation import block_user, is_blocked

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    block_user(db, alice, blocked_by=sysop, reason="pre-blocked for test")
    assert is_blocked(db, alice) is True

    session = FakeSession(["u", "e", "0", "1", "r", "y", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    updated = next(u for u in list_users(db) if u.username == "alice")
    assert is_blocked(db, updated) is False
    assert "can log in again" in _written_text(session)


def test_restrict_login_declining_confirmation_leaves_status_unchanged(db, lane, sysop):
    from netbbs.moderation import is_blocked

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "e", "0", "1", "r", "n", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    assert is_blocked(db, alice) is False


# -- public key -------------------------------------------------------------


def test_admin_can_attach_a_public_key_to_an_existing_password_account(db, lane, sysop):
    # Dogfood follow-up: a self-registered (password-only) account had no
    # way to ever gain key-based login short of a SysOp deleting and
    # recreating it. [K]ey on the user detail screen -- now the shared
    # manage_ssh_keys_screen -- closes that gap.
    alice = create_user(db, "alice", password="hunter2", user_level=10)
    assert alice.fingerprint is None
    verify_key = nacl.signing.SigningKey.generate().verify_key
    raw_b64 = base64.b64encode(bytes(verify_key)).decode()

    session = FakeSession(["u", "e", "0", "1", "k", "a", raw_b64, "phone", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    updated = next(u for u in list_users(db) if u.username == "alice")
    assert updated.fingerprint is not None
    assert "Key 'phone' added." in _written_text(session)


def test_attaching_a_duplicate_public_key_is_refused(db, lane, sysop):
    verify_key = nacl.signing.SigningKey.generate().verify_key
    raw_b64 = base64.b64encode(bytes(verify_key)).decode()
    create_user(db, "bob", verify_key=verify_key, user_level=10)
    alice = create_user(db, "alice", password="hunter2", user_level=10)

    session = FakeSession(["u", "e", "0", "1", "k", "a", raw_b64, "phone", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    updated = next(u for u in list_users(db) if u.username == "alice")
    assert updated.fingerprint is None
    assert "already registered" in _written_text(session)


def test_admin_can_remove_a_public_key_from_a_password_and_key_account(db, lane, sysop):
    # GitHub issue #212: no SysOp-side (or self-service) way existed to
    # remove a key once set. Alice has a password too, so removing her
    # key doesn't lock her account out. Her only key was set at account
    # creation, so it's labeled "default" (add_ssh_key/remove_ssh_key's
    # own convention for an account's first key).
    verify_key = nacl.signing.SigningKey.generate().verify_key
    alice = create_user(db, "alice", password="hunter2", verify_key=verify_key, user_level=10)
    assert alice.fingerprint is not None

    session = FakeSession(["u", "e", "0", "1", "k", "r", "1", "y", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    updated = next(u for u in list_users(db) if u.username == "alice")
    assert updated.fingerprint is None
    assert "Key 'default' removed." in _written_text(session)


def test_admin_removing_a_public_key_refused_with_no_password_set(db, lane, sysop):
    # A key-only account clearing its only credential would lock it out
    # entirely -- must be refused, not silently corrupt the account.
    verify_key = nacl.signing.SigningKey.generate().verify_key
    alice = create_user(db, "alice", verify_key=verify_key, user_level=10)
    assert alice.fingerprint is not None

    session = FakeSession(["u", "e", "0", "1", "k", "r", "1", "y", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    updated = next(u for u in list_users(db) if u.username == "alice")
    assert updated.fingerprint is not None
    assert "no password set" in _written_text(session)


def test_key_list_marks_the_primary_key_and_warns_before_removing_it(db, lane, sysop):
    # Code review follow-up (PR #225): removing the primary key while
    # others remain doesn't drop the account to keyless -- another
    # remaining key gets mechanically promoted -- but that promotion
    # carries no cryptographic proof of continuity (design doc §4.5).
    # Confirms the list surfaces which key is primary and that removing
    # it specifically gets a different, more informative warning than
    # an ordinary (non-primary) key removal does.
    from netbbs.auth.users import add_ssh_key

    verify_key = nacl.signing.SigningKey.generate().verify_key
    alice = create_user(db, "alice", verify_key=verify_key, user_level=10)
    phone_key = nacl.signing.SigningKey.generate()
    alice = add_ssh_key(db, alice, phone_key.verify_key, label="phone", changed_by=sysop)

    session = FakeSession(["u", "e", "0", "1", "k", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "default" in text and "(primary)" in text
    # "phone" is listed too, but never marked primary.
    phone_line = next(line for line in text.split("\r\n") if "phone" in line)
    assert "(primary)" not in phone_line

    session = FakeSession(["u", "e", "0", "1", "k", "r", "1", "n", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "primary key" in text
    assert "won't provably continue this identity" in _normalized_visible(text)

    updated = next(u for u in list_users(db) if u.username == "alice")
    assert updated.fingerprint == alice.fingerprint  # declined -- nothing changed


# -- delete -----------------------------------------------------------------


def test_delete_with_correct_username_confirmation_deletes(db, lane, sysop):
    alice = create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "d", "0", "1", "d", "alice", "b", "b", "b"])
    _run(session, lane, sysop)
    assert not any(u.username == "alice" for u in list_users(db))
    assert "deleted" in _written_text(session)


def test_delete_with_mismatched_confirmation_does_not_delete(db, lane, sysop):
    create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "d", "0", "1", "d", "not-alice", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert any(u.username == "alice" for u in list_users(db))
    assert "Cancelled" in _written_text(session)


def test_delete_with_blank_confirmation_does_not_delete(db, lane, sysop):
    create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "d", "0", "1", "d", "", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert any(u.username == "alice" for u in list_users(db))


def test_delete_warning_describes_retained_session_history_identity_data(db, lane, sysop):
    """Issue #111's own acceptance criterion: the deletion confirmation
    must accurately describe what happens to the deleted account's
    session-history identity data -- it survives, honoring whatever
    name-visibility choice was already in effect, not silently revealed
    or silently erased. Issue #592 renamed the screen those rows are
    read on, so the copy names the previous-callers history now."""
    create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "d", "0", "1", "d", "not-alice", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "previous-callers history" in text
    assert "name-visibility" in text or "visibility choice" in text


# -- GitHub issue #29: disable/delete revoke live sessions -----------------


def test_disable_disconnects_the_targets_live_session(db, lane, sysop):
    async def scenario():
        create_user(db, "alice", password="hunter2", user_level=10)
        node_controls = _node_controls()
        registry = node_controls.session_registry
        alice_session = FakeSession()
        alice_task = asyncio.create_task(_hold_registered(registry, alice_session))
        await asyncio.sleep(0)
        registry.mark_authenticated(alice_session, "alice")

        admin_session = FakeSession(["u", "e", "0", "1", "t", "y", "b", "b", "b", "b"])
        registry.enter(admin_session)
        try:
            await admin_menu(admin_session, lane, sysop, node_controls=node_controls)
        finally:
            registry.leave(admin_session)

        assert alice_task.cancelled() or alice_task.done()
        assert "Disconnected 1" in _written_text(admin_session)

    asyncio.run(scenario())


def test_re_enabling_does_not_disconnect_anyone(db, lane, sysop):
    async def scenario():
        alice = create_user(db, "alice", password="hunter2", user_level=10)
        from netbbs.auth.users import set_user_disabled

        set_user_disabled(db, alice, True, changed_by=sysop)
        node_controls = _node_controls()
        registry = node_controls.session_registry
        alice_session = FakeSession()
        alice_task = asyncio.create_task(_hold_registered(registry, alice_session))
        await asyncio.sleep(0)
        registry.mark_authenticated(alice_session, "alice")

        admin_session = FakeSession(["u", "e", "0", "1", "t", "y", "b", "b", "b", "b"])
        registry.enter(admin_session)
        try:
            await admin_menu(admin_session, lane, sysop, node_controls=node_controls)
        finally:
            registry.leave(admin_session)

        assert not alice_task.cancelled()
        assert "Disconnected" not in _written_text(admin_session)

        alice_task.cancel()
        await asyncio.gather(alice_task, return_exceptions=True)

    asyncio.run(scenario())


def test_delete_disconnects_the_targets_live_session(db, lane, sysop):
    async def scenario():
        create_user(db, "alice", password="hunter2", user_level=10)
        node_controls = _node_controls()
        registry = node_controls.session_registry
        alice_session = FakeSession()
        alice_task = asyncio.create_task(_hold_registered(registry, alice_session))
        await asyncio.sleep(0)
        registry.mark_authenticated(alice_session, "alice")

        admin_session = FakeSession(["u", "d", "0", "1", "d", "alice", "b", "b", "b"])
        registry.enter(admin_session)
        try:
            await admin_menu(admin_session, lane, sysop, node_controls=node_controls)
        finally:
            registry.leave(admin_session)

        assert alice_task.cancelled() or alice_task.done()
        assert "Disconnected 1" in _written_text(admin_session)

    asyncio.run(scenario())


@pytest.mark.parametrize("filter_key, keys, said", [
    ("e", ["t", "y"], "the SysOp has disabled it."),
    ("e", ["r", "y"], "the SysOp has blocked it from logging in."),
    ("d", ["d", "alice"], "the SysOp has deleted it."),
])
@pytest.mark.parametrize("reading", [True, False])
def test_a_disconnected_caller_is_told_why(db, lane, sysop, monkeypatch, filter_key, keys, said, reading):
    """Issue #1641. One who has stopped reading is disconnected all the same."""
    monkeypatch.setattr("netbbs.net.session_registry.NOTICE_TIMEOUT_SECONDS", 5.0 if reading else 0.05)

    class Caller(FakeSession):
        async def write_line(self, text: str = "") -> None:
            if not reading:
                await asyncio.Event().wait()
            await super().write_line(text)

    async def scenario():
        create_user(db, "alice", password="hunter2", user_level=10)
        node_controls = _node_controls()
        registry = node_controls.session_registry
        alice_session = Caller()
        alice_task = asyncio.create_task(_hold_registered(registry, alice_session))
        await asyncio.sleep(0)
        registry.mark_authenticated(alice_session, "alice")

        admin_session = FakeSession(["u", filter_key, "0", "1", *keys, "b", "b", "b", "b"])
        await asyncio.wait_for(admin_menu(admin_session, lane, sysop, node_controls=node_controls), timeout=10)

        assert alice_task.done() and "Disconnected 1" in _written_text(admin_session)
        assert (said in _written_text(alice_session)) is reading

    asyncio.run(scenario())


def test_disable_without_node_controls_does_not_raise(db, lane, sysop):
    """The standalone `python -m netbbs.admin` CLI has no live node
    state (node_controls=None) -- disabling a user there must still
    work, just without anything to disconnect."""
    create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "e", "0", "1", "t", "y", "b", "b", "b", "b"])
    _run(session, lane, sysop)  # must not raise
    updated = next(u for u in list_users(db) if u.username == "alice")
    assert updated.disabled_at is not None


def test_disabling_your_own_account_excludes_your_own_session(db, lane, sysop):
    """Disabling the acting SysOp's own account must not try to
    cancel-and-await its own currently-running task (GitHub issue #29).
    A second SysOp-level account exists specifically so the "can't
    disable the only active SysOp" guard doesn't block this and mask
    the thing actually under test."""
    create_user(db, "zysop", password="hunter2", user_level=SYSOP_LEVEL)  # sorts after "sysop"

    async def scenario():
        node_controls = _node_controls()
        registry = node_controls.session_registry
        admin_session = FakeSession(["u", "e", "0", "1", "t", "y", "b", "b", "b", "b"])
        registry.enter(admin_session)
        registry.mark_authenticated(admin_session, sysop.username)
        try:
            await asyncio.wait_for(
                admin_menu(admin_session, lane, sysop, node_controls=node_controls), timeout=2
            )
        finally:
            registry.leave(admin_session)
        # Reaching here at all (not hanging/erroring) is the assertion --
        # excluding the acting session from disconnect_username avoided
        # the self-cancellation hazard.
        updated = next(u for u in list_users(db) if u.username == sysop.username)
        assert updated.disabled_at is not None

    asyncio.run(scenario())


# -- invalid key: bell only convention ---------------------------------------


def test_invalid_key_writes_only_a_bell(db, lane, sysop):
    session = FakeSession(["z", "b"])
    _run(session, lane, sysop)
    bell_index = session.written.index("\b \b\a")
    assert session.written[bell_index] == "\b \b\a"
    assert session.written[:bell_index].count("Choice: ") == 1


# -- node management -------------------------------------------------------


def _node_controls(*, backup_identity_dir=None) -> NodeControls:
    return NodeControls(
        session_registry=ActiveSessionRegistry(),
        maintenance=MaintenanceMode(),
        shutdown_event=asyncio.Event(),
        graceful_delay_seconds=60.0,
        backup_identity_dir=backup_identity_dir,
    )


def test_node_option_hidden_without_node_controls(db, lane, sysop):
    session = FakeSession(["n", "b", "b"])
    _run(session, lane, sysop)  # _run's admin_menu call passes no node_controls
    bell_index = session.written.index("\b \b\a")
    assert session.written[bell_index] == "\b \b\a"


def test_who_lists_and_disconnects_another_session(db, lane, sysop):
    async def scenario():
        node_controls = _node_controls()
        registry = node_controls.session_registry
        other = FakeSession()
        other_task = asyncio.create_task(_hold_registered(registry, other))
        await asyncio.sleep(0)  # let the other session register

        admin_session = FakeSession(["n", "w", "0", "1", "d", "y", "b", "b", "b"])
        registry.enter(admin_session)
        try:
            await admin_menu(admin_session, lane, sysop, node_controls=node_controls)
        finally:
            registry.leave(admin_session)

        assert other_task.cancelled() or other_task.done()
        text = _written_text(admin_session)
        assert "disconnected" in text
        # Same pick_item semantic field palette asserted by caller Who.
        assert colored("  01. ", fg_color=MENU_KEY_COLOR) in text
        assert f"\x1b[38;5;{ACCENT_COLOR}m(unauthenticated)" in text
        assert f"\x1b[38;5;{MUTED_COLOR}m - connected since " in text

    asyncio.run(scenario())


def test_who_refuses_to_disconnect_own_session(db, lane, sysop):
    async def scenario():
        node_controls = _node_controls()
        registry = node_controls.session_registry

        admin_session = FakeSession(["n", "w", "0", "1", "b", "b", "b"])
        registry.enter(admin_session)
        try:
            await admin_menu(admin_session, lane, sysop, node_controls=node_controls)
        finally:
            registry.leave(admin_session)

        assert "use Logoff instead" in _written_text(admin_session)

    asyncio.run(scenario())


def test_who_screen_explains_what_selecting_a_session_does(db, lane, sysop):
    """Design doc -- node management, Thiesi's own dogfood-testing
    report: previously the screen never said anywhere that selecting a
    session disconnects it -- a SysOp only found out by doing it."""
    async def scenario():
        node_controls = _node_controls()
        session = FakeSession(["n", "w", "b", "b", "b"])
        # With a session to select: over an empty list the line would be an
        # instruction about nothing, and the picker says "No active sessions."
        node_controls.session_registry.enter(session)
        try:
            await admin_menu(session, lane, sysop, node_controls=node_controls)
        finally:
            node_controls.session_registry.leave(session)
        text = _visible(_written_text(session))
        # Shown by the picker itself, directly above its prompt -- written
        # before it, the picker's own clear erased it under redraw-in-place;
        # above the title, it pushed the screen down a row (issue #964).
        hint = text.index("Select a session to disconnect it.")
        assert text.index("page 1/1, 1 total") < hint
        assert text[hint:].split("\n", 1)[1].startswith("Choice:")

    asyncio.run(scenario())


def test_who_screen_delivers_a_custom_message_to_the_target_before_disconnecting(db, lane, sysop):
    async def scenario():
        node_controls = _node_controls()
        registry = node_controls.session_registry
        other = FakeSession()
        other_task = asyncio.create_task(_hold_registered(registry, other))
        await asyncio.sleep(0)

        # pick the session, Message (01), then [D]isconnect + confirm.
        admin_session = FakeSession(
            ["n", "w", "0", "1", "0", "1", "Reconnect in a few minutes.", "d", "y", "b", "b", "b"]
        )
        registry.enter(admin_session)
        try:
            await admin_menu(admin_session, lane, sysop, node_controls=node_controls)
        finally:
            registry.leave(admin_session)

        assert any("Reconnect in a few minutes." in line for line in other.written)
        assert other_task.cancelled() or other_task.done()

    asyncio.run(scenario())


def test_who_screen_with_no_custom_message_sends_nothing_extra_to_the_target(db, lane, sysop):
    async def scenario():
        node_controls = _node_controls()
        registry = node_controls.session_registry
        other = FakeSession()
        other_task = asyncio.create_task(_hold_registered(registry, other))
        await asyncio.sleep(0)

        # Blank message -- the target must receive nothing at all before
        # being disconnected, same as before this feature existed.
        admin_session = FakeSession(["n", "w", "0", "1", "d", "y", "b", "b", "b"])
        registry.enter(admin_session)
        try:
            await admin_menu(admin_session, lane, sysop, node_controls=node_controls)
        finally:
            registry.leave(admin_session)

        assert other.written == []

    asyncio.run(scenario())


def test_who_screen_disconnects_the_exact_session_picked(db, lane, sysop):
    """SysOp disconnect must target the exact selected session (issue
    #113's own acceptance criterion), even when session ids and page
    positions differ."""
    async def scenario():
        node_controls = _node_controls()
        registry = node_controls.session_registry

        # A leaves first, so B and C's real session_id (2, 3) diverges
        # from their page position (1, 2).
        a_task = asyncio.create_task(_hold_registered(registry, FakeSession()))
        await asyncio.sleep(0)
        a_task.cancel()
        await asyncio.gather(a_task, return_exceptions=True)

        b, c = FakeSession(), FakeSession()
        b_task = asyncio.create_task(_hold_registered(registry, b))
        c_task = asyncio.create_task(_hold_registered(registry, c))
        await asyncio.sleep(0)

        # 01 (b, session_id 2), then [D]isconnect and confirm, with no
        # custom message.
        admin_session = FakeSession(["n", "w", "0", "1", "d", "y", "b", "b", "b"])
        registry.enter(admin_session)
        try:
            await admin_menu(admin_session, lane, sysop, node_controls=node_controls)
        finally:
            registry.leave(admin_session)

        await asyncio.sleep(0)
        assert b_task.cancelled() or b_task.done()
        assert not (c_task.cancelled() or c_task.done())

        c_task.cancel()
        await asyncio.gather(c_task, return_exceptions=True)

    asyncio.run(scenario())


async def _run_admin_session_as_its_own_task(session, lane, actor, node_controls, registry):
    """
    Runs `admin_menu` as an independent task with its own `enter()`/
    `leave()`, mirroring how a real connection's `handle_session` always
    runs as its own task in production -- never inline within whatever
    task later triggers a shutdown. Needed specifically for tests that
    go on to `await node_controls.shutdown_event.wait()` from the test's
    *own* task afterward: if `admin_session` were instead registered
    under that same outer task, `disconnect_all()`'s eventual
    cancellation would be cancelling the very task suspended waiting for
    the event it's about to set -- the identical self-referential hazard
    `run_shutdown_sequence`'s fire-and-forget design exists to avoid,
    just recreated inside the test instead of the code under test.
    """
    registry.enter(session)
    try:
        await admin_menu(session, lane, actor, node_controls=node_controls)
    finally:
        registry.leave(session)


def test_shutdown_screen_triggers_the_sequence_as_a_background_task(db, lane, sysop):
    async def scenario():
        node_controls = _node_controls()
        registry = node_controls.session_registry

        # Scripted with trailing "b", "b" to return all the way out --
        # FakeSession's reads never actually suspend, so admin_task runs
        # to completion (including its own registry.leave()) in a single
        # scheduling turn, before the background sequence gets a turn to
        # run at all. That's fine for what this test checks: that the
        # sequence was fired as non-blocking and genuinely takes effect
        # afterward -- "does disconnect_all() reach a still-mid-read
        # session" is already covered thoroughly in tests/test_shutdown.py
        # (via a session that genuinely blocks), not re-proven here.
        # 01 toggles the Mode field to immediate, "s" saves (confirming
        # with "y") -- the draft-editor field screen's own numbers, not
        # the old fixed prompt chain.
        admin_session = FakeSession(["n", "s", "0", "1", "s", "y", "b", "b", "b"])
        admin_task = asyncio.create_task(
            _run_admin_session_as_its_own_task(admin_session, lane, sysop, node_controls, registry)
        )

        await asyncio.wait_for(node_controls.shutdown_event.wait(), timeout=2.0)
        await asyncio.gather(admin_task, return_exceptions=True)

        assert "Shutdown sequence started." in _written_text(admin_session)
        assert node_controls.maintenance.is_active() is True
        assert len(registry) == 0

    asyncio.run(scenario())


def test_shutdown_screen_with_custom_message_replaces_the_default(db, lane, sysop):
    async def scenario():
        node_controls = _node_controls()
        registry = node_controls.session_registry

        other = FakeSession()
        other_task = asyncio.create_task(_hold_registered(registry, other))
        await asyncio.sleep(0)

        admin_session = FakeSession(
            ["n", "s", "0", "1", "0", "3", "Emergency patch, back shortly.", "s", "y", "b", "b", "b"]
        )
        admin_task = asyncio.create_task(
            _run_admin_session_as_its_own_task(admin_session, lane, sysop, node_controls, registry)
        )

        await asyncio.wait_for(node_controls.shutdown_event.wait(), timeout=2.0)
        await asyncio.gather(other_task, admin_task, return_exceptions=True)

        assert any("Emergency patch" in line for line in other.written)
        assert not any("going down now" in line for line in other.written)

    asyncio.run(scenario())


def test_shutdown_screen_declined_confirmation_does_nothing(db, lane, sysop):
    async def scenario():
        node_controls = _node_controls()
        registry = node_controls.session_registry

        # Graceful is already the field screen's default, so no field
        # needs touching -- "s" saves straight away, then declines the
        # final "Confirm graceful shutdown...?" with "n".
        admin_session = FakeSession(["n", "s", "s", "n", "b", "b", "b"])
        registry.enter(admin_session)
        try:
            await admin_menu(admin_session, lane, sysop, node_controls=node_controls)
        finally:
            registry.leave(admin_session)

        assert "Cancelled." in _written_text(admin_session)
        assert node_controls.shutdown_event.is_set() is False
        assert node_controls.maintenance.is_active() is False

    asyncio.run(scenario())


# -- maintenance mode and drain (design doc §13.8) --------------------------


def test_node_menu_shows_maintenance_and_drain_options(db, lane, sysop):
    node_controls = _node_controls()
    session = FakeSession(["n", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, node_controls=node_controls))
    text = _written_text(session)
    # menu_key wraps just the letter itself in ANSI color codes -- the
    # rest of each label (everything after the bracketed key) is what
    # actually appears as a clean, uncolored substring.
    assert "aintenance mode" in text
    assert "rain" in text


def test_node_menu_back_names_the_screen_that_opened_it(db, lane, sysop):
    # Issue #1273: opened from the landing screen's [N]ode, [B]ack returns
    # there, yet the menu always said "Return to Operations".
    session = FakeSession(["n", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, node_controls=_node_controls()))
    text = _written_text(session)
    assert "Return to the SysOp console" in text
    assert "Return to Operations" not in text

    session = FakeSession(["o", "n", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, node_controls=_node_controls()))
    assert "Return to Operations" in _written_text(session)


def test_maintenance_mode_toggle_turns_it_on(db, lane, sysop):
    node_controls = _node_controls()
    session = FakeSession(["n", "m", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, node_controls=node_controls))
    assert node_controls.maintenance.is_lockdown_active() is True
    assert "Maintenance mode is now ON." in _written_text(session)


def test_maintenance_mode_toggle_turns_it_back_off(db, lane, sysop):
    node_controls = _node_controls()
    node_controls.maintenance.enable_lockdown()
    session = FakeSession(["n", "m", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, node_controls=node_controls))
    assert node_controls.maintenance.is_lockdown_active() is False
    assert "Maintenance mode is now off." in _written_text(session)



def test_maintenance_mode_is_a_toggle_on_the_node_menu(db, lane, sysop):
    # Issue #282: [M] used to open a two-line status screen whose only
    # exit was "Turn maintenance mode ON?". It now toggles in place.
    node_controls = _node_controls()
    session = FakeSession(["n", "m", "m", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, node_controls=node_controls))
    text = _written_text(session)
    assert "Turn maintenance mode" not in text
    assert "Maintenance mode is now ON." in text
    assert "Maintenance mode is now off." in text
    assert node_controls.maintenance.is_lockdown_active() is False


def test_maintenance_mode_toggle_does_not_touch_shutdown_lockout(db, lane, sysop):
    """Design doc §13.8: [M]aintenance mode's lockdown flag is entirely
    separate from shutdown's own `is_active()` lockout."""
    node_controls = _node_controls()
    session = FakeSession(["n", "m", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, node_controls=node_controls))
    assert node_controls.maintenance.is_lockdown_active() is True
    assert node_controls.maintenance.is_active() is False


async def _wait_until_done(task: asyncio.Task, *, timeout: float = 2.0) -> None:
    """Polls `task.done()` rather than `await`ing/`wait_for`ing the task
    itself a second time -- a task already finished via cancellation
    re-raises `CancelledError` to *any* subsequent awaiter, not just the
    one it was originally cancelled under, so a caller that only wants
    to know "has this settled yet" (to then check `.cancelled()`
    separately) must not re-await it directly."""
    deadline = asyncio.get_event_loop().time() + timeout
    while not task.done():
        if asyncio.get_event_loop().time() > deadline:
            raise AssertionError("task never finished")
        await asyncio.sleep(0.01)


def test_drain_screen_triggers_the_sequence_as_a_background_task(db, lane, sysop):
    async def scenario():
        node_controls = _node_controls()
        registry = node_controls.session_registry

        other = FakeSession()
        other_task = asyncio.create_task(_hold_registered(registry, other))
        await asyncio.sleep(0)

        admin_session = FakeSession(["n", "d", "0", "1", "0", "s", "y", "b", "b", "b"])
        admin_task = asyncio.create_task(
            _run_admin_session_as_its_own_task(admin_session, lane, sysop, node_controls, registry)
        )
        await asyncio.wait_for(admin_task, timeout=2.0)
        await _wait_until_done(other_task)

        assert "Drain started" in _written_text(admin_session)
        assert other_task.cancelled()

    asyncio.run(scenario())


def test_drain_screen_never_disconnects_the_issuing_sysop(db, lane, sysop):
    async def scenario():
        node_controls = _node_controls()
        registry = node_controls.session_registry

        admin_session = FakeSession(["n", "d", "0", "1", "0", "s", "y", "b", "b", "b"])
        registry.enter(admin_session)
        try:
            await admin_menu(admin_session, lane, sysop, node_controls=node_controls)
        finally:
            registry.leave(admin_session)

        assert "Drain started" in _written_text(admin_session)

    asyncio.run(scenario())


def test_drain_screen_with_custom_message_replaces_the_default(db, lane, sysop):
    async def scenario():
        node_controls = _node_controls()
        registry = node_controls.session_registry

        other = FakeSession()
        other_task = asyncio.create_task(_hold_registered(registry, other))
        await asyncio.sleep(0)

        admin_session = FakeSession(
            ["n", "d", "0", "1", "0", "0", "2", "Reconnect after the upgrade.", "s", "y", "b", "b", "b"]
        )
        admin_task = asyncio.create_task(
            _run_admin_session_as_its_own_task(admin_session, lane, sysop, node_controls, registry)
        )
        await asyncio.wait_for(admin_task, timeout=2.0)
        await _wait_until_done(other_task)

        assert any("Reconnect after the upgrade" in line for line in other.written)

    asyncio.run(scenario())


def test_drain_screen_rejects_a_negative_delay(db, lane, sysop):
    # Unlike the old linear chain, an invalid field entry no longer
    # aborts the whole screen -- it just leaves the Delay field
    # unchanged and redraws, so this needs one more "b" than a
    # successful run to actually leave the draft screen afterward.
    session = FakeSession(["n", "d", "0", "1", "-5", "b", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, node_controls=_node_controls()))
    assert "cannot be negative" in _written_text(session)


def test_drain_screen_rejects_a_non_numeric_delay(db, lane, sysop):
    session = FakeSession(["n", "d", "0", "1", "soon", "b", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, node_controls=_node_controls()))
    assert "Not a number" in _written_text(session)


def test_drain_screen_declined_confirmation_does_nothing(db, lane, sysop):
    async def scenario():
        node_controls = _node_controls()
        registry = node_controls.session_registry

        other = FakeSession()
        other_task = asyncio.create_task(_hold_registered(registry, other))
        await asyncio.sleep(0)

        admin_session = FakeSession(["n", "d", "s", "n", "b", "b", "b"])
        registry.enter(admin_session)
        try:
            await admin_menu(admin_session, lane, sysop, node_controls=node_controls)
        finally:
            registry.leave(admin_session)

        assert "Cancelled." in _written_text(admin_session)
        assert not other_task.done()  # drain never fired -- the other session is untouched

        other_task.cancel()
        await asyncio.gather(other_task, return_exceptions=True)

    asyncio.run(scenario())


# -- cancelling/replacing a scheduled drain or shutdown (design doc -- node --
# -- management, the stacking-bug fix Thiesi's own dogfood testing found) ----


def test_drain_screen_offers_to_cancel_an_already_scheduled_drain(db, lane, sysop):
    """The actual fix for the reported bug: running [D]rain again while
    one is already scheduled must offer an explicit cancel choice
    rather than silently launching a second, uncoordinated countdown."""
    async def scenario():
        node_controls = _node_controls()
        registry = node_controls.session_registry
        loop = asyncio.get_running_loop()
        first_task = asyncio.create_task(asyncio.Event().wait())
        node_controls.drain_scheduler.schedule(first_task, deadline=loop.time() + 60.0, message=None)

        # "d" -> already-scheduled notice -> "c" ([C]ancel it) -> back x3
        admin_session = FakeSession(["n", "d", "c", "b", "b", "b"])
        registry.enter(admin_session)
        try:
            await admin_menu(admin_session, lane, sysop, node_controls=node_controls)
        finally:
            registry.leave(admin_session)

        text = _written_text(admin_session)
        assert "already scheduled" in text
        assert "Scheduled drain cancelled." in text
        assert node_controls.drain_scheduler.is_scheduled() is False
        assert first_task.cancelled()

    asyncio.run(scenario())


def test_drain_screen_declining_the_cancel_offer_replaces_the_existing_schedule(db, lane, sysop):
    async def scenario():
        node_controls = _node_controls()
        registry = node_controls.session_registry
        loop = asyncio.get_running_loop()
        first_task = asyncio.create_task(asyncio.Event().wait())
        node_controls.drain_scheduler.schedule(first_task, deadline=loop.time() + 60.0, message="old message")

        # "d" -> already-scheduled notice -> "r" ([R]eplace it)
        # -> the draft field screen for a new one: "01"/"0" sets Delay,
        # "s"/"y" saves and confirms.
        admin_session = FakeSession(["n", "d", "r", "0", "1", "0", "s", "y", "b", "b", "b"])
        registry.enter(admin_session)
        try:
            await admin_menu(admin_session, lane, sysop, node_controls=node_controls)
        finally:
            registry.leave(admin_session)
        await asyncio.sleep(0)  # let the replaced task's cancellation actually settle

        assert "Drain started" in _written_text(admin_session)
        assert first_task.cancelled()  # the old one was replaced, not left running
        # The new drain's own delay_seconds=0 means it already ran to
        # completion by this point -- is_scheduled() correctly reports
        # False once a task finishes normally, same as any other
        # completed drain; nothing meaningful is left to observe about
        # its own transient scheduled state here.

    asyncio.run(scenario())


def test_shutdown_screen_now_prompts_for_a_delay_like_drain_does(db, lane, sysop):
    """Design doc -- node management, Thiesi's own request: [S]hutdown
    behaves exactly like [D]rain now, an operator-chosen delay instead
    of a fixed config value with no override."""
    async def scenario():
        node_controls = _node_controls()
        registry = node_controls.session_registry

        admin_session = FakeSession(["n", "s", "0", "2", "0.2", "s", "y", "b", "b", "b"])
        registry.enter(admin_session)
        try:
            await admin_menu(admin_session, lane, sysop, node_controls=node_controls)
        finally:
            registry.leave(admin_session)

        assert "Shutdown sequence started." in _written_text(admin_session)
        remaining = node_controls.shutdown_scheduler.remaining_seconds()
        assert remaining is not None and remaining <= 0.25

        node_controls.shutdown_scheduler.cancel()

    asyncio.run(scenario())


def test_shutdown_screen_offers_to_cancel_an_already_scheduled_shutdown(db, lane, sysop):
    async def scenario():
        node_controls = _node_controls()
        node_controls.maintenance.activate()  # a real scheduled shutdown would have done this
        loop = asyncio.get_running_loop()
        first_task = asyncio.create_task(asyncio.Event().wait())
        node_controls.shutdown_scheduler.schedule(first_task, deadline=loop.time() + 60.0, message=None)

        admin_session = FakeSession(["n", "s", "c", "b", "b", "b"])
        node_controls.session_registry.enter(admin_session)
        try:
            await admin_menu(admin_session, lane, sysop, node_controls=node_controls)
        finally:
            node_controls.session_registry.leave(admin_session)

        text = _written_text(admin_session)
        assert "already scheduled" in text
        assert "Scheduled shutdown cancelled." in text
        assert node_controls.shutdown_scheduler.is_scheduled() is False
        assert first_task.cancelled()
        # Cancelling a *scheduled* shutdown must reopen new-login
        # admission -- see MaintenanceMode.deactivate()'s own docstring.
        assert node_controls.maintenance.is_active() is False

    asyncio.run(scenario())


def test_shutdown_screen_refuses_to_cancel_a_signal_triggered_shutdown(db, lane, sysop):
    """Issue #108: a SIGTERM/SIGINT-triggered shutdown (`cancellable=
    False`, matching what `netbbs.__main__._install_signal_handlers`
    actually registers) must not be cancellable -- or silently
    replaceable -- from the in-BBS node menu. Contrast with
    `test_shutdown_screen_offers_to_cancel_an_already_scheduled_
    shutdown` above, the SysOp-created case, which remains fully
    cancellable."""
    async def scenario():
        node_controls = _node_controls()
        node_controls.maintenance.activate()  # a real triggered shutdown would have done this
        loop = asyncio.get_running_loop()
        first_task = asyncio.create_task(asyncio.Event().wait())
        node_controls.shutdown_scheduler.schedule(
            first_task, deadline=loop.time() + 60.0, message=None, source="sigterm", cancellable=False
        )

        # No "c" in this script at all -- the [C]ancel/[R]eplace/[B]ack
        # prelude must never be reached, so there is nothing to choose.
        admin_session = FakeSession(["n", "s", "b", "b", "b"])
        node_controls.session_registry.enter(admin_session)
        try:
            await admin_menu(admin_session, lane, sysop, node_controls=node_controls)
        finally:
            node_controls.session_registry.leave(admin_session)

        text = _written_text(admin_session)
        assert "triggered externally" in text
        assert "SIGTERM" in text
        assert "cannot be cancelled or replaced" in text
        assert "ancel it" not in _visible(text)
        assert "Scheduled shutdown cancelled." not in text
        # Nothing was touched: still scheduled, task still alive, maintenance untouched.
        assert node_controls.shutdown_scheduler.is_scheduled() is True
        assert not first_task.cancelled()
        assert node_controls.maintenance.is_active() is True

        first_task.cancel()
        await asyncio.gather(first_task, return_exceptions=True)

    asyncio.run(scenario())


def test_node_menu_shows_maintenance_and_schedule_status(db, lane, sysop):
    async def scenario():
        node_controls = _node_controls()
        node_controls.maintenance.enable_lockdown()
        loop = asyncio.get_running_loop()
        drain_task = asyncio.create_task(asyncio.Event().wait())
        node_controls.drain_scheduler.schedule(drain_task, deadline=loop.time() + 90.0, message=None)

        session = FakeSession(["n", "b", "b", "b"])
        await admin_menu(session, lane, sysop, node_controls=node_controls)

        text = _normalized_visible(_written_text(session))
        assert "Maintenance mode: ON -- non-SysOp logins are refused" in text
        assert "Drain scheduled: disconnecting non-SysOps in " in text

        drain_task.cancel()
        await asyncio.gather(drain_task, return_exceptions=True)

    asyncio.run(scenario())


def test_node_menu_status_line_notes_a_signal_triggered_shutdown_cannot_be_cancelled(db, lane, sysop):
    """Issue #108: the `[N]ode` menu's own status line (distinct from
    `_shutdown_screen`'s message, checked above) must also surface *why*
    a scheduled shutdown can't be cancelled here, not just that one is
    scheduled -- a SysOp glancing at this screen shouldn't need to enter
    `[S]hutdown` at all to learn that."""
    async def scenario():
        node_controls = _node_controls()
        loop = asyncio.get_running_loop()
        shutdown_task = asyncio.create_task(asyncio.Event().wait())
        node_controls.shutdown_scheduler.schedule(
            shutdown_task, deadline=loop.time() + 30.0, message=None, source="sigint", cancellable=False
        )

        session = FakeSession(["n", "b", "b", "b"])
        await admin_menu(session, lane, sysop, node_controls=node_controls)

        # Normalized: the value wraps under itself on an 80-column terminal.
        text = _normalized_visible(_written_text(session))
        assert "Shutdown scheduled: going down in " in text
        assert "(triggered by SIGINT, cannot be cancelled)" in text

        shutdown_task.cancel()
        await asyncio.gather(shutdown_task, return_exceptions=True)

    asyncio.run(scenario())


# -- [L]ock & drain (design doc §13.8, Thiesi's own dogfood-testing report) --
# -- the combined toggle that engages maintenance mode and a drain together --


def test_node_menu_shows_lock_and_drain_option(db, lane, sysop):
    node_controls = _node_controls()
    session = FakeSession(["n", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, node_controls=node_controls))
    assert "ock & drain" in _written_text(session)


def test_lock_and_drain_screen_engages_lockdown_and_schedules_drain(db, lane, sysop):
    async def scenario():
        node_controls = _node_controls()
        registry = node_controls.session_registry

        other = FakeSession()
        other_task = asyncio.create_task(_hold_registered(registry, other))
        await asyncio.sleep(0)

        admin_session = FakeSession(["n", "l", "0", "1", "0", "s", "y", "b", "b", "b"])
        admin_task = asyncio.create_task(
            _run_admin_session_as_its_own_task(admin_session, lane, sysop, node_controls, registry)
        )
        await asyncio.wait_for(admin_task, timeout=2.0)
        await _wait_until_done(other_task)

        assert node_controls.maintenance.is_lockdown_active() is True
        assert "Locked --" in _written_text(admin_session)
        assert other_task.cancelled()

    asyncio.run(scenario())


def test_lock_and_drain_screen_rejects_a_negative_delay(db, lane, sysop):
    node_controls = _node_controls()
    session = FakeSession(["n", "l", "0", "1", "-5", "b", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, node_controls=node_controls))
    assert "cannot be negative" in _written_text(session)
    assert node_controls.maintenance.is_lockdown_active() is False


def test_lock_and_drain_screen_rejects_a_non_numeric_delay(db, lane, sysop):
    node_controls = _node_controls()
    session = FakeSession(["n", "l", "0", "1", "soon", "b", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, node_controls=node_controls))
    assert "Not a number" in _written_text(session)
    assert node_controls.maintenance.is_lockdown_active() is False


def test_lock_and_drain_screen_declined_final_confirmation_leaves_lockdown_off(db, lane, sysop):
    node_controls = _node_controls()
    session = FakeSession(["n", "l", "s", "n", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, node_controls=node_controls))
    assert "Cancelled." in _written_text(session)
    assert node_controls.maintenance.is_lockdown_active() is False


def test_lock_and_drain_screen_offers_to_cancel_a_bare_already_scheduled_drain(db, lane, sysop):
    """Engaging while a plain [D]rain (no lockdown) is already scheduled
    reuses [D]rain's own "already scheduled -- [C]ancel/[R]eplace/[B]ack" prelude
    verbatim, for consistency."""
    async def scenario():
        node_controls = _node_controls()
        loop = asyncio.get_running_loop()
        drain_task = asyncio.create_task(asyncio.Event().wait())
        node_controls.drain_scheduler.schedule(drain_task, deadline=loop.time() + 60.0, message=None)

        session = FakeSession(["n", "l", "c", "b", "b", "b"])
        await admin_menu(session, lane, sysop, node_controls=node_controls)

        text = _written_text(session)
        assert "already scheduled" in text
        assert "Scheduled drain cancelled." in text
        assert node_controls.maintenance.is_lockdown_active() is False
        assert node_controls.drain_scheduler.is_scheduled() is False
        assert drain_task.cancelled()

    asyncio.run(scenario())


def test_lock_and_drain_screen_cancels_lockdown_and_drain_while_still_counting(db, lane, sysop):
    async def scenario():
        node_controls = _node_controls()
        node_controls.maintenance.enable_lockdown(source="lock_and_drain")
        loop = asyncio.get_running_loop()
        drain_task = asyncio.create_task(asyncio.Event().wait())
        node_controls.drain_scheduler.schedule(
            drain_task, deadline=loop.time() + 60.0, message=None, source="lock_and_drain"
        )

        session = FakeSession(["n", "l", "c", "b", "b", "b"])
        await admin_menu(session, lane, sysop, node_controls=node_controls)

        text = _written_text(session)
        assert "Lock & drain cancelled" in text
        assert node_controls.maintenance.is_lockdown_active() is False
        assert node_controls.drain_scheduler.is_scheduled() is False
        assert drain_task.cancelled()

    asyncio.run(scenario())


def test_lock_and_drain_screen_cancel_after_drain_already_finished(db, lane, sysop):
    """Issue #109's own acceptance criterion: once *this composite
    command's own* lockdown is on (`lockdown_source() ==
    "lock_and_drain"`), a second press still offers to unlock even once
    the drain itself has already finished on its own (no entry left in
    `drain_scheduler` at all here) -- ownership of the lock, not the
    drain's own liveness, is what keeps this "active"."""
    node_controls = _node_controls()
    node_controls.maintenance.enable_lockdown(source="lock_and_drain")
    session = FakeSession(["n", "l", "c", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, node_controls=node_controls))

    text = _written_text(session)
    assert "already finished" in text
    assert "Lock & drain cancelled" in text
    assert node_controls.maintenance.is_lockdown_active() is False


def test_lock_and_drain_screen_declining_cancel_leaves_it_active(db, lane, sysop):
    async def scenario():
        node_controls = _node_controls()
        node_controls.maintenance.enable_lockdown(source="lock_and_drain")
        loop = asyncio.get_running_loop()
        drain_task = asyncio.create_task(asyncio.Event().wait())
        node_controls.drain_scheduler.schedule(
            drain_task, deadline=loop.time() + 60.0, message=None, source="lock_and_drain"
        )

        session = FakeSession(["n", "l", "b", "b", "b", "b"])
        await admin_menu(session, lane, sysop, node_controls=node_controls)

        text = _written_text(session)
        assert "Leaving lock & drain active." in text
        assert node_controls.maintenance.is_lockdown_active() is True
        assert node_controls.drain_scheduler.is_scheduled() is True

        drain_task.cancel()
        await asyncio.gather(drain_task, return_exceptions=True)

    asyncio.run(scenario())


def test_lock_and_drain_screen_still_starts_a_drain_when_maintenance_was_enabled_independently(db, lane, sysop):
    """Issue #109's own concrete bug report: a SysOp enables plain
    `[M]aintenance mode` first, then presses `[L]ock & drain` intending
    to clear current non-SysOps. The old, `is_lockdown_active()`-only
    check reported the composite as "already active" and started no
    drain at all. It must now recognize this lockdown wasn't its own and
    still start the requested drain."""
    async def scenario():
        node_controls = _node_controls()
        node_controls.maintenance.enable_lockdown()  # plain [M], default source="maintenance"

        session = FakeSession(["n", "l", "0", "1", "0", "s", "y", "b", "b", "b"])
        await admin_menu(session, lane, sysop, node_controls=node_controls)

        text = _written_text(session)
        assert "already on (enabled independently" in text
        assert "Drain started" in text
        assert "left as-is" in text
        assert "Lock & drain is active" not in text
        assert "Locked --" not in text

        # The drain was genuinely started and tagged as this command's
        # own, but the pre-existing lock was never reclaimed.
        assert node_controls.drain_scheduler.is_scheduled() is True
        assert node_controls.drain_scheduler.source() == "lock_and_drain"
        assert node_controls.maintenance.is_lockdown_active() is True
        assert node_controls.maintenance.lockdown_source() == "maintenance"

    asyncio.run(scenario())


def test_lock_and_drain_screen_never_disables_maintenance_that_predates_it(db, lane, sysop):
    """Issue #109's own acceptance criterion, made explicit: once a
    drain has been added on top of independently-enabled maintenance
    (the scenario above), a later visit to this screen must not report
    itself as "active" (it still doesn't own the lock) and must never
    offer -- let alone perform -- disabling that pre-existing lock."""
    async def scenario():
        node_controls = _node_controls()
        node_controls.maintenance.enable_lockdown()  # plain [M], pre-dates lock & drain
        loop = asyncio.get_running_loop()
        drain_task = asyncio.create_task(asyncio.Event().wait())
        node_controls.drain_scheduler.schedule(
            drain_task, deadline=loop.time() + 60.0, message=None, source="lock_and_drain"
        )

        # Revisiting the screen: not "Lock & drain is active" (it never
        # owned the lock), but the ordinary "a drain is already
        # scheduled" prelude, answered [C]ancel.
        session = FakeSession(["n", "l", "c", "b", "b", "b"])
        await admin_menu(session, lane, sysop, node_controls=node_controls)

        text = _written_text(session)
        assert "Lock & drain is active" not in text
        assert "Scheduled drain cancelled." in text

        # The drain this command owned is gone; the independently-
        # enabled lock it never owned is completely untouched.
        assert node_controls.drain_scheduler.is_scheduled() is False
        assert drain_task.cancelled()
        assert node_controls.maintenance.is_lockdown_active() is True
        assert node_controls.maintenance.lockdown_source() == "maintenance"

    asyncio.run(scenario())


# -- boards & areas -------------------------------------------------------


def test_create_board_flow(db, lane, sysop):
    # m,m -> board menu; c -> the board's own screen with an empty draft
    # (issue #1081): the cursor starts on Name; Down to Description; Down
    # eight more to Moderated, Enter toggles it; then [S]ave -- every
    # other field stays at its own sensible default (read/write level 0,
    # not pinned, no age/name gate) without a keystroke per field.
    inputs = [
        "m", "m", "c",
        "ENTER", "General",
        "DOWN", "ENTER", "A general board",
        "DOWN", "DOWN", "DOWN", "DOWN", "DOWN", "DOWN", "DOWN", "DOWN", "ENTER",
        "s",
        "b", "b", "b",
    ]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    from netbbs.boards.boards import list_boards

    boards = list_boards(db)
    assert [b.name for b in boards] == ["General"]
    assert boards[0].moderated is True
    assert "Created message board" in _written_text(session)


def test_create_board_name_requirement_label_reads_as_words_not_a_field_name(db, lane, sysop):
    # Dogfood follow-up: issue #153 turned this field from typed text
    # into a cycling toggle, but the on-screen label still showed the
    # raw stored value verbatim ("verified_and_displayed") instead of
    # words a SysOp would actually write.
    # The cursor to Name requirement (the sixth field), Right steps it thrice.
    inputs = ["m", "m", "c", "DOWN", "DOWN", "DOWN", "DOWN", "DOWN", "RIGHT", "RIGHT", "RIGHT", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    text = _written_text(session)
    assert "verified and displayed" in text
    assert "verified_and_displayed" not in text


def test_create_board_ctrl_h_shows_real_help_text_for_every_field(db, lane, sysop):
    # Dogfood feature request: this screen's 10 fields (all but
    # name_requirement, issue #150's own original example) previously
    # had no help= authored at all.
    inputs = ["m", "m", "c", "CTRL+H", " ", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    session.terminal_height = 200  # the whole help on one page: this checks what it says
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "No help is available" not in text
    assert "posts older than this expire" in text.lower()
    assert "take that Community's defaults" in text


def test_create_board_can_be_cancelled_without_creating_anything(db, lane, sysop):
    """Dogfood item 6: no way to cancel mid-creation used to mean
    finishing the wizard and deleting the result afterward -- [B]ack on
    the shared draft editor now discards the whole draft, even after
    fields were already filled in, with nothing ever written. Confirms
    the discard once asked (dogfood follow-up: [B]ack on a changed
    draft now asks first -- see test_create_board_declining_the_discard_
    confirmation_keeps_editing below)."""
    inputs = ["m", "m", "c", "ENTER", "Abandoned", "b", "y", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    from netbbs.boards.boards import list_boards

    assert list_boards(db) == []


def test_create_board_back_with_no_changes_needs_no_confirmation(db, lane, sysop):
    # The confirmation only exists to protect entered-but-unsaved work
    # -- backing straight out of a still-untouched draft (the common
    # "opened the wrong menu" case) must not gain an extra keystroke.
    inputs = ["m", "m", "c", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    assert "Discard unsaved changes?" not in _written_text(session)


def test_create_board_declining_the_discard_confirmation_keeps_editing(db, lane, sysop):
    # Dogfood follow-up: a SysOp who'd already filled in fields could
    # lose all of it with one misplaced [B]ack keystroke. Declining the
    # new confirmation must return to the same draft, not lose it.
    inputs = ["m", "m", "c", "ENTER", "Abandoned", "b", "n", "s", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    from netbbs.boards.boards import list_boards

    assert [b.name for b in list_boards(db)] == ["Abandoned"]


def test_edit_and_delete_board_flow(db, lane, sysop):
    from netbbs.boards.boards import create_board, list_boards

    create_board(db, "General", creator=sysop)

    # list -> pick(01): its own screen (issue #1081), the cursor on Name ->
    # rename -> [S]ave stays on it -> r(emove) -> retype new name -> back x3.
    # Every other field is left untouched (no keystroke needed to "keep" it).
    inputs = [
        "m", "m", "l", "0", "1",
        "ENTER", "General2", "s",
        "r", "General2",
        "b", "b", "b",
    ]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Updated 'General2'" in text
    assert "'General2' deleted." in text
    assert list_boards(db) == []


def test_edit_board_field_menu_can_be_navigated_in_any_order(db, lane, sysop):
    """Proves fields are independently addressable, not a fixed
    sequence -- edits Moderated before Name, the reverse of create's
    own field order in the test above."""
    from netbbs.boards.boards import create_board, get_board_by_name

    create_board(db, "General", creator=sysop)

    inputs = [
        "m", "m", "l", "0", "1", "DOWN", "DOWN", "DOWN", "DOWN", "DOWN", "DOWN", "DOWN", "DOWN", "DOWN", "ENTER", "UP", "UP", "UP", "UP", "UP", "UP", "UP", "UP", "UP", "ENTER", "General2", "s",
        "b", "b", "b", "b", "b",
    ]
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    updated = get_board_by_name(db, "General2")
    assert updated.moderated is True


def test_sysop_approves_a_pending_post_with_zero_grants(db, lane, sysop):
    """Proves the has_permission SysOp bypass reaches this real admin
    UI path, not just the library function in isolation."""
    from netbbs.boards.boards import create_board
    from netbbs.boards.posts import create_post, get_post

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    board = create_board(db, "General", creator=sysop, moderated=True)
    post = create_post(db, board, alice, "Hello", "Body text")
    assert post.status == "pending"

    inputs = ["m", "m", "l", "0", "1", "p", "0", "1", "a", "b", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    assert "Approved" in _written_text(session)
    assert get_post(db, post.post_id).status == "approved"


def test_board_detail_shows_no_posts_yet_for_an_empty_board(db, lane, sysop):
    from netbbs.boards.boards import create_board

    create_board(db, "General", creator=sysop)

    session = FakeSession(["m", "m", "l", "0", "1", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    assert "0 posts (no posts yet)" in _normalized_visible(_written_text(session))


def test_board_detail_shows_post_count_and_last_activity(db, lane, sysop):
    # Dogfood follow-up: a SysOp trying to spot a dead board versus an
    # active one had no way to tell without leaving admin and browsing
    # it as an ordinary reader.
    from netbbs.boards.boards import create_board
    from netbbs.boards.posts import create_post

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    board = create_board(db, "General", creator=sysop)
    create_post(db, board, alice, "Hello", "Body text")
    create_post(db, board, alice, "Second", "More body")

    session = FakeSession(["m", "m", "l", "0", "1", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    assert "2 posts (last post" in _normalized_visible(_written_text(session))


def test_file_area_menu_explains_what_gc_means(db, lane, sysop):
    # GitHub issue #160/#8: a new SysOp had no way to know what "GC"
    # stood for -- the description now spells it out right there.
    session = FakeSession(["m", "f", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Reclaim space from orphaned files" in _written_text(session)


def test_file_area_menu_respects_the_sysop_own_description_setting(db, lane, sysop):
    from netbbs.net.menu_description_preference import set_menu_description_level

    set_menu_description_level(db, sysop, "off")
    session = FakeSession(["m", "f", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Reclaim space from orphaned files" not in _written_text(session)


def test_area_detail_shows_no_files_yet_for_an_empty_area(db, lane, sysop):
    from netbbs.files.areas import create_file_area

    create_file_area(db, "docs", creator=sysop)

    session = FakeSession(["m", "f", "l", "0", "1", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    assert "0 files (no files yet)" in _normalized_visible(_written_text(session))


def test_area_detail_shows_file_count_and_last_activity(db, lane, sysop):
    from netbbs.files.areas import create_file_area
    from netbbs.files.entries import upload_file

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    area = create_file_area(db, "docs", creator=sysop)
    upload_file(db, area, alice, "first.txt", b"data")
    upload_file(db, area, alice, "second.txt", b"data")

    session = FakeSession(["m", "f", "l", "0", "1", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    assert "2 files (last upload" in _normalized_visible(_written_text(session))


# -- linked boards ------------------------------------------------------------


def _link_context():
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.protocol import LinkNode
    from netbbs.link.boards import LinkContext

    node_identity = bootstrap_node_identity("roanoke")
    return LinkContext(link_node=LinkNode(identity=node_identity))


def test_link_this_board_flow(db, lane, sysop):
    from netbbs.boards.boards import create_board
    from netbbs.link.boards import is_board_linked

    board = create_board(db, "General", creator=sysop)
    link_context = _link_context()

    inputs = [
        "m", "m", "l", "0", "1",  # navigate to board detail
        "l",  # [L]ink this board -- opens the draft field-editor screen
        "s",  # save with every field left at its default recommendation
        "b", "b", "b", "b","b"]
    session = FakeSession(inputs)
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _written_text(session)
    assert "Linked 'General'" in text
    assert is_board_linked(db, board)
    assert board.board_id in link_context.link_node.boards
    genesis = link_context.link_node.boards[board.board_id]
    assert genesis.content_id in link_context.link_node.known_event_ids
    assert genesis.payload["origin_fingerprint"] == link_context.node_identity.fingerprint


def test_create_board_screen_fits_a_real_80x24_terminal(db, lane, sysop):
    # Codex review (PR #230): the sectioned Board screen's compact
    # menu-row fallback was verified to fit its own height budget --
    # but that budget itself was never checked against the *actual*
    # rendered output. At a real 80x24 terminal, Board's own 11 fields
    # across 4 sections rendered 27 total lines before this fix (the
    # value list's section headers alone already consumed the entire
    # budget, leaving nothing for the compact menu row underneath,
    # however short) -- the exact "top of the field list scrolls off"
    # regression this whole height-budget system exists to prevent.
    # End-to-end through the real screen and real field specs, not a
    # synthetic proxy, so a future field added to `_board_field_specs`
    # that pushes this over budget again fails here immediately.
    from netbbs.net.admin_boards import _board_screen

    session = FakeSession(["b"])
    asyncio.run(_board_screen(session, lane, sysop, existing=None))
    text = _visible(_written_text(session))
    real_rows = text.rstrip("\r\n").split("\r\n")
    assert len(real_rows) <= session.terminal_height, (
        f"rendered {len(real_rows)} rows, terminal only has {session.terminal_height}"
    )


def test_create_file_area_screen_fits_a_real_80x24_terminal(db, lane, sysop):
    # Same regression as test_create_board_screen_fits_a_real_80x24_
    # terminal above -- _area_field_specs is "identical shape" to
    # _board_field_specs (that module's own docstring), so it hit the
    # exact same overflow.
    from netbbs.net.admin_files import _area_screen

    session = FakeSession(["b"])
    asyncio.run(_area_screen(session, lane, sysop, existing=None))
    text = _visible(_written_text(session))
    real_rows = text.rstrip("\r\n").split("\r\n")
    assert len(real_rows) <= session.terminal_height, (
        f"rendered {len(real_rows)} rows, terminal only has {session.terminal_height}"
    )


def test_create_channel_screen_fits_a_real_80x24_terminal(db, lane, sysop):
    # Same regression as test_create_board_screen_fits_a_real_80x24_
    # terminal above, for the third dense sectioned screen.
    from netbbs.net.admin_chat import _channel_screen

    session = FakeSession(["b"])
    asyncio.run(_channel_screen(session, lane, sysop, existing=None))
    text = _visible(_written_text(session))
    real_rows = text.rstrip("\r\n").split("\r\n")
    assert len(real_rows) <= session.terminal_height, (
        f"rendered {len(real_rows)} rows, terminal only has {session.terminal_height}"
    )


def test_area_and_channel_screens_fit_80x24_and_the_board_screen_80x25(db, lane, sysop):
    # Pagination follow-up (issue tracked alongside Profile's own
    # overflow): Board/Area/Channel already fit exactly within 24 rows
    # unpaginated (the three tests above) after dropping the blank
    # line before each section heading -- confirms they still take
    # that path, not the newer pagination one, now that both exist.
    # Only a screen the *un*paginated fit-check actually rejects should
    # ever show the "Section N of M" hint.
    from netbbs.net.admin_chat import _channel_screen
    from netbbs.net.admin_files import _area_screen
    from netbbs.net.admin_boards import _board_screen

    # The board screen gained "Color in posts" (issue #711), one row past
    # 24: at 80x24 it pages by section, which is that screen's designed
    # overflow, and one row more fits it whole.
    for screen, height in ((_board_screen, 25), (_area_screen, 24), (_channel_screen, 24)):
        session = FakeSession(["b"])
        session.terminal_height = height
        asyncio.run(screen(session, lane, sysop, existing=None))
        text = _visible(_written_text(session))
        assert "< > switches" not in text, f"{screen.__name__} unexpectedly paginated"


def test_link_this_board_screen_keeps_the_draft_after_a_bad_field_entry(db, lane, sysop):
    """Regression for the old fixed linear chain's own bug: a mistyped
    later field (e.g. max post age) used to discard every earlier
    answer and abort the whole screen outright. The draft-editor
    conversion (`_link_board_field_specs`) keeps the draft intact and
    only rejects the one bad field -- proven here by setting Moderated
    to a real recommendation, then typing garbage into a later field,
    then saving and confirming the earlier choice survived."""
    from netbbs.boards.boards import create_board

    board = create_board(db, "General", creator=sysop)
    link_context = _link_context()

    inputs = [
        "m", "m", "l", "0", "1",  # navigate to board detail
        "l",  # [L]ink this board
        "0", "3",  # toggle Moderated (03) -- no recommendation -> yes
        "0", "4", "not-a-number",  # bad entry (04) on a later, unrelated field
        "s",  # save anyway
        "b", "b", "b", "b","b"]
    session = FakeSession(inputs)
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _written_text(session)
    assert "Not a number" in text
    assert "Linked 'General'" in text
    genesis = link_context.link_node.boards[board.board_id]
    assert genesis.payload["default_moderated"] is True
    assert "default_max_post_age_days" not in genesis.payload


def test_link_this_board_is_not_offered_once_already_linked(db, lane, sysop):
    from netbbs.boards.boards import create_board
    from netbbs.link.boards import link_board

    board = create_board(db, "General", creator=sysop)
    link_context = _link_context()
    link_board(db, board, node_identity=link_context.node_identity)

    inputs = ["m", "m", "l", "0", "1", "PAGE_UP", "b", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _written_text(session)
    assert "Linked: yes" in _normalized_visible(text)
    assert "ink this board" not in text  # the [L]ink option itself is hidden


# -- linked file areas ---------------------------------------------------


def test_link_this_file_area_flow(db, lane, sysop):
    """`netbbs.link.files.link_file_area` existed since issue #89 but,
    unlike `link_board`, was never actually reachable from any live UI
    action -- this proves the missing `[L]ink this file area` call site
    added to the file-area admin screen."""
    from netbbs.files.areas import create_file_area
    from netbbs.link.files import is_area_linked

    area = create_file_area(db, "Docs", creator=sysop)
    link_context = _link_context()

    inputs = [
        "m", "f", "l", "0", "1",  # navigate to file area detail
        "l",  # [L]ink this file area -- opens the draft field-editor screen
        "s",  # save with every field left at its default recommendation
        "b", "b", "b", "b","b"]
    session = FakeSession(inputs)
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _written_text(session)
    assert "Linked 'Docs'" in text
    assert is_area_linked(db, area)
    assert area.area_id in link_context.link_node.file_areas
    genesis = link_context.link_node.file_areas[area.area_id]
    assert genesis.content_id in link_context.link_node.known_event_ids
    assert genesis.payload["origin_fingerprint"] == link_context.node_identity.fingerprint


def test_approving_a_pending_file_announces_it_to_link_peers(db, lane, sysop):
    """Issue #464: approving a moderated upload is the other half of
    where a Linked area's catalogue entry gets signed and queued (the
    upload itself is `netbbs.net.file_flow._handle_upload`), mirroring
    `queue_board_post_if_linked` on the post-approval screen. Nothing
    called either for files before, so a Linked file area never
    announced anything it held.

    Asserted through `load_own_file_area_events` -- what
    `netbbs.link.sync` actually pushes -- not merely the column it
    reads."""
    from netbbs.files.areas import create_file_area
    from netbbs.files.entries import upload_file
    from netbbs.link.files import link_file_area, load_own_file_area_events

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    link_context = _link_context()
    area = create_file_area(db, "Docs", creator=sysop, moderated=True)
    link_file_area(db, area, node_identity=link_context.node_identity)
    entry = upload_file(db, area, alice, "game.zip", b"hello", description="Cool Game v1.0")

    def announced():
        return [
            event for event in load_own_file_area_events(db, link_context.node_identity.fingerprint)
            if event.payload.get("file_id") == entry.file_id
        ]

    assert announced() == []  # still pending: never leaked to the network

    inputs = ["m", "f", "l", "0", "1", "p", "0", "1", "a", "b", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    assert "Approved." in _written_text(session)
    descriptors = announced()
    assert len(descriptors) == 1
    assert descriptors[0].payload["description"] == "Cool Game v1.0"


def test_link_this_file_area_is_not_offered_once_already_linked(db, lane, sysop):
    from netbbs.files.areas import create_file_area
    from netbbs.link.files import link_file_area

    from netbbs.files.areas import list_file_areas

    create_file_area(db, "Docs", creator=sysop)
    link_context = _link_context()
    area = list_file_areas(db)[0]
    link_file_area(db, area, node_identity=link_context.node_identity)

    inputs = ["m", "f", "l", "0", "1", "PAGE_UP", "b", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _written_text(session)
    assert "Linked: yes" in _normalized_visible(text)
    assert "ink this file area" not in text  # the [L]ink option itself is hidden


# -- linked channels ------------------------------------------------------


def test_link_this_channel_flow(db, lane, sysop):
    """`netbbs.link.channels.link_channel` existed since issue #87 but,
    unlike `link_board`, was never actually reachable from any live UI
    action -- this proves the missing `[L]ink this channel` call site
    added to the channel admin screen."""
    from netbbs.chat.channels import create_channel
    from netbbs.link.channels import is_channel_linked

    channel = create_channel(db, "Lobby", creator=sysop)
    link_context = _link_context()

    inputs = [
        "m", "l", "l", "0", "1",  # navigate to channel detail
        "l",  # [L]ink this channel -- opens the draft field-editor screen
        "s",  # save with every field left at its default recommendation
        "b", "b", "b", "b",
    ]
    session = FakeSession(inputs)
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _written_text(session)
    assert "Linked 'Lobby'" in text
    assert is_channel_linked(db, channel)
    assert channel.channel_id in link_context.link_node.channels
    genesis = link_context.link_node.channels[channel.channel_id]
    assert genesis.content_id in link_context.link_node.known_event_ids
    assert genesis.payload["origin_fingerprint"] == link_context.node_identity.fingerprint


def test_channel_restrictions_screen_lists_and_lifts_an_active_ban(db, lane, sysop):
    """Dogfood follow-up: a self-ban or a ban placed by any channel
    moderator previously had no interactive recovery path at all -- no
    admin screen anywhere even listed `channel_restrictions` rows, the
    only fix was direct database surgery. `[R]estrictions` on the
    channel detail screen is that missing screen."""
    from netbbs.chat.channels import create_channel
    from netbbs.chat.moderation import ban_user, is_banned

    channel = create_channel(db, "Lobby", creator=sysop)
    alice = create_user(db, "alice", password="hunter2", user_level=10)
    ban_user(db, channel, alice, duration=None, reason="testing", banned_by=sysop)
    assert is_banned(db, channel, alice) is not None

    inputs = [
        "m", "l", "l", "0", "1",  # navigate to channel detail
        "r",  # [R]estrictions
        "0", "1",  # pick the one active restriction
        "y",  # confirm lifting it
        "b", "b", "b", "b", "b",
    ]
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    text = _written_text(session)
    assert "ban -- alice" in text
    assert "Lifted the ban on 'alice'" in text
    assert is_banned(db, channel, alice) is None


def test_channel_restrictions_screen_empty_state_when_nothing_active(db, lane, sysop):
    from netbbs.chat.channels import create_channel

    create_channel(db, "Lobby", creator=sysop)

    inputs = ["m", "l", "l", "0", "1", "r", "b", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    assert "No active mute/ban restrictions on this chat channel." in _written_text(session)


def test_link_this_channel_is_not_offered_once_already_linked(db, lane, sysop):
    from netbbs.chat.channels import create_channel, list_channels
    from netbbs.link.channels import link_channel

    create_channel(db, "Lobby", creator=sysop)
    link_context = _link_context()
    channel = list_channels(db)[0]
    link_channel(db, channel, node_identity=link_context.node_identity)

    inputs = ["m", "l", "l", "0", "1", "PAGE_UP", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _written_text(session)
    assert "Linked: yes" in _normalized_visible(text)
    assert "ink this channel" not in text  # the [L]ink option itself is hidden


def _add_fake_peer(link_context, *, descriptor=None):
    """A minimal but real, correctly-shaped `PeerRecord` for a second
    node -- enough for `_transfer_board_origin_screen` to recognize a
    transfer target as a known peer (design doc §13, issue #53).
    `descriptor` defaults to `None` (every existing caller doesn't
    need one) -- pass a real `EndpointDescriptor` (issue #60's Link
    status screen reads `.payload` off it) when a test needs one."""
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.protocol import PeerRecord

    peer_identity = bootstrap_node_identity("elsewhere")
    peer = PeerRecord(
        fingerprint=peer_identity.fingerprint,
        root_public_key=bytes(peer_identity.root.verify_key),
        transitions=peer_identity.transitions,
        descriptor=descriptor,
    )
    link_context.link_node.peers[peer.fingerprint] = peer
    return peer


def test_transfer_board_origin_flow(db, lane, sysop):
    from netbbs.boards.boards import create_board
    from netbbs.link.boards import link_board

    board = create_board(db, "General", creator=sysop)
    link_context = _link_context()
    link_board(db, board, node_identity=link_context.node_identity)
    peer = _add_fake_peer(link_context)

    inputs = [
        "m", "m", "l", "0", "1",  # navigate to board detail
        "t",  # [T]ransfer origin
        "0", "1",  # select the only peer by friendly name
        "y",  # confirm
        "b", "b", "b", "b","b"]
    session = FakeSession(inputs)
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _written_text(session)
    assert "Offer sent" in text
    assert board.board_id in link_context.link_node.pending_origin_transfers
    offer = link_context.link_node.pending_origin_transfers[board.board_id]
    assert offer.payload["new_origin_fingerprint"] == peer.fingerprint
    assert offer.payload["old_origin_fingerprint"] == link_context.node_identity.fingerprint
    assert peer.fingerprint not in text


def test_transfer_board_origin_disambiguates_duplicate_peer_labels(db, lane, sysop):
    from netbbs.boards.boards import create_board
    from netbbs.link.boards import link_board
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.protocol import LinkNode

    board = create_board(db, "General", creator=sysop)
    link_context = _link_context()
    link_board(db, board, node_identity=link_context.node_identity)
    peers = []
    for label in ("duplicate-a", "duplicate-b"):
        identity = bootstrap_node_identity(label)
        remote = LinkNode(identity=identity)
        peer = link_context.link_node.handle_hello(remote.build_hello(
            addresses=None,
            outgoing_only=True,
            created_at="2026-09-04T00:00:00+00:00",
            friendly_name="Shared Node",
            canonical_dns_name="shared.example.org",
        ))
        link_context.link_node.peers[peer.fingerprint] = peer
        peers.append(peer)

    inputs = [
        "m", "m", "l", "0", "1",
        "t", "0", "1", "n",
        "b", "b", "b", "b","b"]
    session = FakeSession(inputs)
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _visible(_written_text(session))
    assert all(peer.fingerprint in text for peer in peers)
    assert "Offer sent" not in text


def test_transfer_board_origin_warns_before_offering_to_a_changed_identity(
    db, lane, sysop,
):
    from netbbs.boards.boards import create_board
    from netbbs.link.boards import link_board
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.protocol import LinkNode
    from netbbs.link.store import save_peer
    from netbbs.net.admin_boards import _transfer_board_origin_screen

    familiar_node = LinkNode(identity=bootstrap_node_identity("familiar-target"))
    changed_node = LinkNode(identity=bootstrap_node_identity("changed-target"))

    def admitted(node):
        return node.handle_hello(node.build_hello(
            addresses=None,
            outgoing_only=True,
            created_at="2026-09-04T09:30:00+00:00",
            friendly_name="Familiar Target",
            canonical_dns_name="familiar-target.example.org",
        ))

    save_peer(db, admitted(familiar_node))
    changed_peer = admitted(changed_node)
    save_peer(db, changed_peer)

    board = create_board(db, "General", creator=sysop)
    link_context = _link_context()
    link_board(db, board, node_identity=link_context.node_identity)
    link_context.link_node.peers[changed_peer.fingerprint] = changed_peer

    session = FakeSession(["0", "1", "n"])
    asyncio.run(
        _transfer_board_origin_screen(session, lane, board, link_context)
    )

    text = _written_text(session)
    assert "different cryptographic identity" in text
    assert changed_peer.fingerprint in text
    assert "Cancelled." in _announced_text(session)  # queued for the screen drawn next
    assert board.board_id not in link_context.link_node.pending_origin_transfers


def test_close_board_flow(db, lane, sysop):
    from netbbs.boards.boards import create_board
    from netbbs.link.boards import is_board_closed, link_board

    board = create_board(db, "General", creator=sysop)
    link_context = _link_context()
    link_board(db, board, node_identity=link_context.node_identity)

    inputs = [
        "m", "m", "l", "0", "1",  # navigate to board detail
        "c",  # [C]lose board
        "archived",  # optional reason
        "y",  # confirm
        "b", "b", "b", "b","b"]
    session = FakeSession(inputs)
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _written_text(session)
    assert "closed" in text
    assert is_board_closed(db, board)
    assert board.board_id in link_context.link_node.board_closures


def test_close_board_option_is_hidden_once_already_closed(db, lane, sysop):
    from netbbs.boards.boards import create_board
    from netbbs.link.boards import close_board_if_linked, link_board

    board = create_board(db, "General", creator=sysop)
    link_context = _link_context()
    link_board(db, board, node_identity=link_context.node_identity)
    close_board_if_linked(db, board, node_identity=link_context.node_identity)

    inputs = ["m", "m", "l", "0", "1", "PAGE_UP", "b", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _written_text(session)
    assert "lose board" not in text
    assert "ransfer origin" not in text  # closure also suppresses transfer
    assert "Closed: yes -- no longer accepts new posts" in _normalized_visible(text)


def test_transfer_origin_is_not_offered_once_an_offer_is_outstanding(db, lane, sysop):
    from netbbs.boards.boards import create_board
    from netbbs.link.boards import link_board, offer_board_origin_transfer

    board = create_board(db, "General", creator=sysop)
    link_context = _link_context()
    link_board(db, board, node_identity=link_context.node_identity)
    peer = _add_fake_peer(link_context)
    offer = offer_board_origin_transfer(
        db, board, node_identity=link_context.node_identity, new_origin_fingerprint=peer.fingerprint
    )
    link_context.link_node.pending_origin_transfers[board.board_id] = offer

    inputs = ["m", "m", "l", "0", "1", "PAGE_UP", "b", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _written_text(session)
    assert "ransfer origin" not in text
    assert "your own outstanding transfer offer" in text


def test_board_detail_shows_the_origin_fingerprint_when_its_profile_is_unavailable(db, lane, sysop):
    """A carried board whose origin node is not in the in-memory peer map
    must still be attributed to its signed fingerprint, not to a shared
    placeholder that makes two such origins indistinguishable."""
    import json
    from netbbs.boards.boards import create_board
    from netbbs.link.boards import link_board
    from netbbs.link.node_identity import bootstrap_node_identity

    remote_identity = bootstrap_node_identity("elsewhere")
    board = create_board(db, "General", creator=sysop)
    link_context = _link_context()
    genesis = link_board(db, board, node_identity=remote_identity)
    db.connection.execute(
        "UPDATE boards SET link_genesis_json = ? WHERE id = ?", (json.dumps(genesis.to_dict()), board.id)
    )
    db.connection.commit()

    inputs = ["m", "m", "l", "0", "1", "PAGE_UP", "b", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _written_text(session)
    assert f"Origin: {remote_identity.fingerprint}" in _normalized_visible(text)
    assert "unknown linked node" not in text


def test_accept_board_origin_transfer_flow(db, lane, sysop):
    from netbbs.boards.boards import create_board
    from netbbs.link.boards import link_board, offer_board_origin_transfer
    from netbbs.link.node_identity import bootstrap_node_identity

    # A remote node ("elsewhere") is the current origin of a board this
    # node already carries (materialized locally the same way a real
    # sync pass would -- see test_link_boards.py's own materialize_
    # carried_board coverage for that half in isolation).
    remote_identity = bootstrap_node_identity("elsewhere")
    board = create_board(db, "General", creator=sysop)
    link_context = _link_context()
    genesis = link_board(db, board, node_identity=remote_identity)
    # Overwrite the row to look carried, not self-originated, matching
    # what materialize_carried_board would have produced.
    import json
    db.connection.execute(
        "UPDATE boards SET link_genesis_json = ? WHERE id = ?", (json.dumps(genesis.to_dict()), board.id)
    )
    db.connection.commit()

    offer = offer_board_origin_transfer(
        db, board, node_identity=remote_identity, new_origin_fingerprint=link_context.node_identity.fingerprint
    )
    link_context.link_node.pending_origin_transfers[board.board_id] = offer

    inputs = [
        "m", "m", "l", "0", "1",  # navigate to board detail
        "a",  # [A]ccept transfer
        "y",  # confirm
        "b", "b", "b", "b","b"]
    session = FakeSession(inputs)
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _written_text(session)
    assert "Accepted" in text
    assert remote_identity.fingerprint in text
    assert board.board_id not in link_context.link_node.pending_origin_transfers
    assert link_context.link_node.board_origin[board.board_id] == link_context.node_identity.fingerprint

    from netbbs.link.boards import board_origin_fingerprint
    assert board_origin_fingerprint(db, board) == link_context.node_identity.fingerprint


def test_accept_board_origin_transfer_warns_about_a_changed_cryptographic_identity(
    db, lane, sysop,
):
    from netbbs.boards.boards import create_board
    from netbbs.link.boards import link_board, offer_board_origin_transfer
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.protocol import LinkNode
    from netbbs.link.store import save_peer
    from netbbs.net.admin_boards import _accept_board_origin_transfer_screen

    familiar_node = LinkNode(identity=bootstrap_node_identity("familiar-origin"))
    changed_node = LinkNode(identity=bootstrap_node_identity("changed-origin"))

    def admitted(node):
        return node.handle_hello(
            node.build_hello(
                addresses=None,
                outgoing_only=True,
                created_at="2026-09-04T09:00:00+00:00",
                friendly_name="Familiar Origin",
                canonical_dns_name="familiar-origin.example.org",
            )
        )

    save_peer(db, admitted(familiar_node))
    changed_peer = admitted(changed_node)
    save_peer(db, changed_peer)

    board = create_board(db, "General", creator=sysop)
    link_context = _link_context()
    link_board(db, board, node_identity=changed_node.identity)
    offer = offer_board_origin_transfer(
        db,
        board,
        node_identity=changed_node.identity,
        new_origin_fingerprint=link_context.node_identity.fingerprint,
    )
    link_context.link_node.peers[changed_peer.fingerprint] = changed_peer
    link_context.link_node.pending_origin_transfers[board.board_id] = offer

    session = FakeSession(["n"])
    asyncio.run(
        _accept_board_origin_transfer_screen(session, lane, board, link_context)
    )

    text = _written_text(session)
    assert "different cryptographic identity" in text
    assert changed_peer.fingerprint in text
    assert "Cancelled." in _announced_text(session)  # queued for the screen drawn next
    assert board.board_id in link_context.link_node.pending_origin_transfers


def test_approving_a_pending_post_on_a_linked_board_queues_a_board_post(db, lane, sysop):
    from netbbs.boards.boards import create_board
    from netbbs.boards.posts import create_post
    from netbbs.link.boards import link_board

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    board = create_board(db, "General", creator=sysop, moderated=True)
    link_context = _link_context()
    link_board(db, board, node_identity=link_context.node_identity)
    post = create_post(db, board, alice, "Hello", "Body text")

    inputs = ["m", "m", "l", "0", "1", "p", "0", "1", "a", "b", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    row = db.connection.execute(
        "SELECT link_event_json FROM posts WHERE post_id = ?", (post.post_id,)
    ).fetchone()
    assert row["link_event_json"] is not None


def test_create_and_delete_area_flow(db, lane, sysop):
    # m,f -> file-area menu; c -> the shared draft editor (design doc,
    # dogfood feature request) -- n(ame)/d(escription) select a field,
    # then [S]ave; every other field keeps its own default.
    inputs = [
        "m", "f", "c",
        "ENTER", "Docs",
        "DOWN", "ENTER", "Documents area",
        "s",
        "l", "0", "1", "r", "Docs",
        "b", "b", "b",
    ]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    from netbbs.files.areas import list_file_areas

    text = _written_text(session)
    assert "Created file area 'Docs'." in text
    assert "'Docs' deleted." in text
    assert list_file_areas(db) == []


def test_create_area_ctrl_h_shows_real_help_text_for_every_field(db, lane, sysop):
    inputs = ["m", "f", "c", "CTRL+H", " ", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    session.terminal_height = 200  # the whole help on one page: this checks what it says
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "No help is available" not in text
    assert "files older than this expire" in text.lower()


def test_create_area_can_be_cancelled_without_creating_anything(db, lane, sysop):
    """Dogfood item 6: [B]ack on the shared draft editor discards the
    whole draft, even after fields were already filled in. Confirms the
    discard once asked (dogfood follow-up: a changed draft now asks
    first)."""
    inputs = ["m", "f", "c", "ENTER", "Abandoned", "b", "y", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    from netbbs.files.areas import list_file_areas

    assert list_file_areas(db) == []


def test_edit_file_area_flow(db, lane, sysop):
    from netbbs.files.areas import create_file_area, get_file_area_by_name

    create_file_area(db, "Docs", creator=sysop)

    # list -> pick(01): its own screen, the cursor on Name -> rename -> [S]ave.
    inputs = ["m", "f", "l", "0", "1", "ENTER", "Docs2", "s", "b", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    assert "Updated 'Docs2'" in _written_text(session)
    assert get_file_area_by_name(db, "Docs2") is not None


def test_gc_screen_reclaims_an_orphaned_blob(db, lane, sysop):
    """GitHub issue #35: dry-run report, then explicit confirm, then
    actual reclaim -- driven end to end through the admin UI."""
    import os
    import time

    from netbbs.files.areas import create_file_area
    from netbbs.files.entries import delete_file, upload_file
    from netbbs.files.storage import storage_path_for

    area = create_file_area(db, "Docs", creator=sysop)
    entry = upload_file(db, area, sysop, "file.txt", b"hello")
    blob_path = storage_path_for(db, entry.sha256)
    delete_file(db, entry, deleted_by=sysop)
    backdated = time.time() - 7200  # past the default 1-hour safety age
    os.utime(blob_path, (backdated, backdated))

    # [R]eclaim now, then [B]ack off the same screen, which now holds the result.
    inputs = ["m", "f", "g", "r", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    text = _normalized_visible(_written_text(session))
    assert "DRY RUN Would reclaim: 1 orphaned blob(s)" in text
    assert "RESULT Reclaimed: 1 orphaned blob(s)" in text
    assert text.index("Would reclaim: 1") < text.index("Reclaimed: 1")
    assert not blob_path.exists()


def test_gc_screen_declining_confirmation_does_not_delete(db, lane, sysop):
    import os
    import time

    from netbbs.files.areas import create_file_area
    from netbbs.files.entries import delete_file, upload_file
    from netbbs.files.storage import storage_path_for

    area = create_file_area(db, "Docs", creator=sysop)
    entry = upload_file(db, area, sysop, "file.txt", b"hello")
    blob_path = storage_path_for(db, entry.sha256)
    delete_file(db, entry, deleted_by=sysop)
    backdated = time.time() - 7200
    os.utime(blob_path, (backdated, backdated))

    inputs = ["m", "f", "g", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    assert blob_path.exists()


def test_gc_screen_with_nothing_to_reclaim_skips_the_confirmation_prompt(db, lane, sysop):
    inputs = ["m", "f", "g", "b", "b", "b", "b"]  # the report is held; only [B]ack is offered
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    text = _normalized_visible(_written_text(session))
    assert "Would reclaim: 0 orphaned blob(s)" in text
    assert "[R]eclaim now" not in text


def test_prune_drafts_screen_deletes_a_stale_draft(db, lane, sysop):
    """GitHub issue #158: dry-run report, then explicit confirm, then
    actual deletion -- driven end to end through the admin UI, same
    shape as _gc_screen's own equivalent test."""
    import os
    import time

    from netbbs.net.draft_storage import drafts_directory

    stale = drafts_directory(db) / "bio_1.draft"
    stale.write_text("an old bio draft", encoding="utf-8")
    backdated = time.time() - (31 * 24 * 3600)  # past the default 30-day window
    os.utime(stale, (backdated, backdated))

    # [D]elete stale drafts now, then [B]ack off the same screen, which
    # now holds the result.
    inputs = ["o", "p", "d", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    text = _normalized_visible(_written_text(session))
    assert "DRY RUN Would delete: 1 stale draft(s)" in text
    assert "RESULT Deleted: 1 stale draft(s)" in text
    assert text.index("Would delete: 1") < text.index("Deleted: 1")
    assert not stale.exists()


def test_prune_drafts_screen_declining_confirmation_does_not_delete(db, lane, sysop):
    import os
    import time

    from netbbs.net.draft_storage import drafts_directory

    stale = drafts_directory(db) / "bio_1.draft"
    stale.write_text("an old bio draft", encoding="utf-8")
    backdated = time.time() - (31 * 24 * 3600)
    os.utime(stale, (backdated, backdated))

    # Issue #282 shape: there is no yes/no to decline any more -- the
    # delete is an offered hotkey, and declining it is leaving with [B]ack.
    inputs = ["o", "p", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    text = _normalized_visible(_written_text(session))
    assert "Would delete: 1 stale draft(s)" in text
    assert "[D]elete stale drafts now" in text
    assert "Deleted:" not in text
    assert stale.exists()


def test_prune_drafts_screen_with_nothing_stale_skips_the_confirmation_prompt(db, lane, sysop):
    inputs = ["o", "p", "b", "b", "b"]  # the report is held; only [B]ack is offered
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    text = _normalized_visible(_written_text(session))
    assert "Would delete: 0 stale draft(s)" in text
    assert "[D]elete stale drafts now" not in text


def test_prune_drafts_screen_leaves_a_fresh_draft_alone(db, lane, sysop):
    """Acceptance criterion: a draft still within the retention window
    is never pruned, even while the action runs."""
    import os
    import time

    from netbbs.net.draft_storage import drafts_directory

    fresh = drafts_directory(db) / "bio_1.draft"
    fresh.write_text("still working on this", encoding="utf-8")
    os.utime(fresh, (time.time(), time.time()))

    inputs = ["o", "p", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    text = _normalized_visible(_written_text(session))
    assert "Would delete: 0 stale draft(s)" in text
    assert fresh.exists()


def test_sysop_approves_a_pending_file_with_zero_grants(db, lane, sysop):
    from netbbs.files.areas import create_file_area
    from netbbs.files.entries import get_file, upload_file

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    area = create_file_area(db, "Docs", creator=sysop, moderated=True)
    entry = upload_file(db, area, alice, "readme.txt", b"hello")
    assert entry.status == "pending"

    inputs = ["m", "f", "l", "0", "1", "p", "0", "1", "a", "b", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    assert "Approved" in _written_text(session)
    assert get_file(db, entry.file_id).status == "approved"


def test_pending_file_review_shows_a_diz_description_line_by_line(db, lane, sysop):
    """Issue #463: a moderator deciding whether to approve an upload
    reads the archive's own FILE_ID.DIZ, so its lines must not be run
    together into one."""
    from netbbs.files.areas import create_file_area
    from netbbs.files.entries import upload_file

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    area = create_file_area(db, "Docs", creator=sysop, moderated=True)
    upload_file(
        db, area, alice, "game.zip", b"hello",
        description="Cool Game v1.0\nBy Someone",
    )

    # Same walk as the approval test above: the review screen is
    # rendered before the approve keystroke is read.
    inputs = ["m", "f", "l", "0", "1", "p", "0", "1", "a", "b", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    text = _written_text(session)
    assert "Cool Game v1.0" in text
    assert "Cool Game v1.0By Someone" not in text


def test_a_moderator_can_download_a_pending_file_before_deciding(db, lane, sysop):
    """A pending upload is invisible in the file area's own listing
    (`list_files_page` carries approved rows only), so while the file
    screens had `/download <filename>` a moderator inspected one by
    typing its name there. With the slash forms gone this screen is the
    only place that can, and approving a file sight-unseen is the
    decision it exists to ask for.

    The fake transport has no `write_raw`, so the Zmodem send fails --
    what this proves is that the key reaches the transfer path at all,
    and that the screen is still standing afterwards."""
    from netbbs.files.areas import create_file_area
    from netbbs.files.entries import get_file, upload_file

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    area = create_file_area(db, "Docs", creator=sysop, moderated=True)
    entry = upload_file(db, area, alice, "readme.txt", b"hello")

    # Same walk as the approval test above, with [D] in place of [A]:
    # the download leaves the file still pending and the action bar
    # redrawn, so [B] backs out of a decision not yet made.
    inputs = ["m", "f", "l", "0", "1", "p", "0", "1", "d", "b", "b", "b", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    assert "[D]ownload" in text
    assert "readme.txt" in text
    # Reached the send path rather than being refused as an unknown key.
    assert "Starting Zmodem send of 'readme.txt'" in text
    assert get_file(db, entry.file_id).status == "pending"


def test_a_sysop_can_recover_an_expired_file_before_it_is_purged(db, lane, sysop):
    """Issue #639: expiry ends a caller's reach, so the file area's own
    screens never show an expired file again -- and its bytes are
    unrecoverable once the grace period ends. `[E]xpired files` is where
    the SysOp fetches one back in between, without shell access.

    Same fake-transport caveat as the pending download above: the send
    fails, and what this proves is that `[D]` reaches the transfer path
    and the screen is still standing afterwards."""
    import datetime

    from netbbs.files.areas import create_file_area
    from netbbs.files.entries import get_file, upload_file

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    area = create_file_area(db, "Docs", creator=sysop, max_file_age_days=30)
    entry = upload_file(db, area, alice, "old.txt", b"hello")
    upload_file(db, area, alice, "fresh.txt", b"still listed")
    backdated = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=31)
    ).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    db.connection.execute("UPDATE files SET created_at = ? WHERE id = ?", (backdated, entry.id))
    db.connection.commit()

    inputs = ["m", "f", "l", "0", "1", "e", "0", "1", "d", "b", "b", "b", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    assert "[E]xpired files" in text
    assert "Expired files in 'Docs'" in text
    assert "fresh.txt" not in text  # approved files are not the recovery screen's business
    assert "Purge date" in text
    assert "Starting Zmodem send of 'old.txt'" in text
    assert get_file(db, entry.file_id).status == "expired"


def test_create_and_delete_board_category_flow(db, lane, sysop):
    from netbbs.boards.categories import list_top_level_categories

    inputs = [
        "m", "c", "m", "c",
        "ENTER", "Vintage", "DOWN", "ENTER", "Old computers", "s",  # cursor: name, description, save
        "l", "0", "1", "r", "Vintage",  # the category's screen: [R]emove
        "b", "b", "b", "b",
    ]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Created category 'Vintage'." in text
    assert "'Vintage' deleted." in text
    assert list_top_level_categories(db) == []


def test_grant_and_revoke_moderator_flow(db, lane, sysop):
    from netbbs.boards.boards import create_board
    from netbbs.moderation.roles import BoardPermission, has_permission

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    board = create_board(db, "General", creator=sysop)

    # User (01) -> alice, On (02) -> message board General, Preset (04) once -> the
    # limited (approver-only) preset, [S]ave.
    grant_inputs = ["m", "g", "0", "1", "0", "1", "0", "2", "m", "0", "1", "0", "4", "s", "b", "b"]  # On: [m]essage board
    session = FakeSession(grant_inputs)
    _run(session, lane, sysop)
    assert "Granted" in _written_text(session)
    assert has_permission(db, alice, object_type="board", object_id=board.id, permission=BoardPermission.APPROVE)

    # user picker -> alice, then a picker over her actual grants (the only one), confirm.
    revoke_inputs = ["m", "r", "0", "1", "0", "1", "y", "b", "b"]
    session2 = FakeSession(revoke_inputs)
    _run(session2, lane, sysop)
    assert "Revoked" in _written_text(session2)
    assert not has_permission(
        db, alice, object_type="board", object_id=board.id, permission=BoardPermission.APPROVE
    )


def test_grant_blanket_across_all_boards(db, lane, sysop):
    from netbbs.boards.boards import create_board
    from netbbs.moderation.roles import BoardPermission, has_permission

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    board = create_board(db, "General", creator=sysop)

    # User (01), On (02): [A]ll of one kind, [M]essage boards = blanket across all boards,
    # no board picker needed; the default preset is full, [C]ommunity left
    # at "(whole node)".
    inputs = ["m", "g", "0", "1", "0", "1", "0", "2", "a", "m", "s", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    assert "Granted" in _written_text(session)
    assert has_permission(db, alice, object_type="board", object_id=board.id, permission=BoardPermission.DELETE)


def test_create_sub_category_via_the_parent_picker(db, lane, sysop):
    from netbbs.boards.categories import list_subcategories, list_top_level_categories

    inputs = [
        "m", "c", "m",
        "c", "ENTER", "Vintage", "s",
        # second create: the Parent picker lists "(none)" first, Vintage second
        "c", "ENTER", "Amiga", "DOWN", "DOWN", "ENTER", "0", "2", "s",
        "b", "b", "b", "b",
    ]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Created category 'Vintage'." in text and "Created category 'Amiga'." in text
    parents = list_top_level_categories(db)
    assert [c.name for c in parents] == ["Vintage"]
    assert [c.name for c in list_subcategories(db, parents[0].id)] == ["Amiga"]


def test_create_category_blank_name_is_rejected_at_save_and_the_draft_survives(db, lane, sysop):
    from netbbs.boards.categories import list_top_level_categories

    # [S]ave with a blank name is rejected and the editor stays open with
    # the description intact (Codex review on #289): filling the name in
    # and saving again succeeds. Then a second create backs out.
    session = FakeSession([
        "m", "c", "m",
        "c", "DOWN", "ENTER", "Old computers", "s", "UP", "ENTER", "Vintage", "s",
        "c", "b",
        "b", "b", "b", "b",
    ])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "Could not save: name cannot be blank" in text
    assert "Make this a sub-category" not in text
    assert "Created category 'Vintage'." in text
    created = list_top_level_categories(db)
    assert [(c.name, c.description) for c in created] == [("Vintage", "Old computers")]


def test_grant_moderator_back_discards_a_half_built_grant(db, lane, sysop):
    from netbbs.moderation.roles import list_grants_for_user

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    # User (01) chosen, then [B]ack (a changed draft asks first: confirm with "y").
    session = FakeSession(["m", "g", "0", "1", "0", "1", "b", "y", "b", "b"])
    _run(session, lane, sysop)
    assert "Granted" not in _written_text(session)
    assert list_grants_for_user(db, alice) == []


def test_grant_moderator_save_without_a_scope_keeps_the_draft(db, lane, sysop):
    from netbbs.moderation.roles import list_grants_for_user

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    # The rejected [S]ave keeps the editor open with the user still
    # chosen (Codex review on #289): adding the scope and saving works.
    session = FakeSession(["m", "g", "0", "1", "0", "1", "s", "0", "2", "a", "m", "s", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "Could not save: choose a User and a scope under On first" in text
    assert "Granted" in text
    assert [g.object_type for g in list_grants_for_user(db, alice)] == ["board"]


def test_grant_blanket_scoped_to_a_community_via_the_community_field(db, lane, sysop):
    from netbbs.communities import create_community
    from netbbs.moderation.roles import list_grants_for_user

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    retro = create_community(db, "Retro", creator=sysop)
    # On (02) -> blanket boards, Community (03) picker: "(whole node)" first, Retro second.
    session = FakeSession(["m", "g", "0", "1", "0", "1", "0", "2", "a", "m", "0", "3", "0", "2", "s", "b", "b"])
    _run(session, lane, sysop)
    assert "scoped to Community 'Retro'" in _written_text(session)
    grants = list_grants_for_user(db, alice)
    assert len(grants) == 1 and grants[0].object_id is None and grants[0].community_id == retro.id


def test_revoke_moderator_lists_the_users_real_grants(db, lane, sysop):
    """Issue #282: revoking used to require re-describing the grant from
    memory; now the user's actual grants are the picker, which also
    makes "who moderates what" readable at all."""
    from netbbs.boards.boards import create_board
    from netbbs.moderation.roles import BoardPermission, ChannelPermission, grant_permissions, list_grants_for_user

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    board = create_board(db, "General", creator=sysop)
    grant_permissions(db, alice, object_type="board", object_id=board.id, permissions=BoardPermission.APPROVE, granted_by=sysop)
    grant_permissions(db, alice, object_type="channel", object_id=None, permissions=ChannelPermission.MODERATE, granted_by=sysop)

    # Look, then back out: nothing revoked.
    session = FakeSession(["m", "r", "0", "1", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "message board 'General'" in text
    assert "all chat channels (blanket)" in text
    assert "approve" in text and "moderate" in text
    assert len(list_grants_for_user(db, alice)) == 2

    # Pick the second grant and confirm.
    session = FakeSession(["m", "r", "0", "1", "0", "2", "y", "b", "b"])
    _run(session, lane, sysop)
    assert "Revoked the grant on all chat channels (blanket) from 'alice'." in _written_text(session)
    remaining = list_grants_for_user(db, alice)
    assert [g.object_type for g in remaining] == ["board"]


def test_revoke_moderator_with_no_grants_says_so(db, lane, sysop):
    create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["m", "r", "0", "1", "b", "b"])
    _run(session, lane, sysop)
    assert "'alice' has no moderator grants." in _written_text(session)


def test_who_screen_back_from_the_disconnect_screen_touches_nothing(db, lane, sysop):
    async def scenario():
        node_controls = _node_controls()
        registry = node_controls.session_registry
        other = FakeSession()
        other_task = asyncio.create_task(_hold_registered(registry, other))
        await asyncio.sleep(0)

        admin_session = FakeSession(["n", "w", "0", "1", "b", "b", "b", "b"])
        registry.enter(admin_session)
        try:
            await admin_menu(admin_session, lane, sysop, node_controls=node_controls)
        finally:
            registry.leave(admin_session)

        text = _visible(_written_text(admin_session))
        assert "Disconnect " in text and "[D]isconnect" in text
        assert "disconnected." not in text
        assert not other_task.done()
        other_task.cancel()
        await asyncio.gather(other_task, return_exceptions=True)

    asyncio.run(scenario())


# -- doors (issue #172) ------------------------------------------------------


def _quick_exit_door_script(tmp_path):
    script = tmp_path / "quick_exit_door.py"
    script.write_text("pass\n", encoding="utf-8")
    return script


def test_create_and_delete_door_flow(db, lane, sysop, tmp_path):
    import sys

    script = _quick_exit_door_script(tmp_path)

    # m,d -> Doors menu; c -> the shared draft editor -- n(ame)/e(xecutable
    # path) select fields, then [S]ave.
    inputs = [
        "m", "d", "c",
        "ENTER", "Lotto",
        "DOWN", "DOWN", "ENTER", sys.executable,
        "DOWN", "ENTER", str(script),
        "s",
        "l", "0", "1", "d", "Lotto",
        "b", "b", "b",
    ]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    from netbbs.doors import list_doors

    text = _written_text(session)
    assert "Registered door 'Lotto'." in text
    assert "'Lotto' deleted." in text
    assert list_doors(db) == []


def test_create_door_ctrl_h_shows_real_help_text_for_every_field(db, lane, sysop):
    inputs = ["m", "d", "c", "CTRL+H", " ", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    session.terminal_height = 200  # the whole help on one page: this checks what it says
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "No help is available" not in text
    assert "cpu, memory and process" in text.lower()


def test_create_door_can_be_cancelled_without_registering_anything(db, lane, sysop):
    inputs = ["m", "d", "c", "ENTER", "Abandoned", "b", "y", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    from netbbs.doors import list_doors

    assert list_doors(db) == []


def test_edit_door_flow(db, lane, sysop, tmp_path):
    import sys

    from netbbs.doors import create_door, get_door_by_name

    script = _quick_exit_door_script(tmp_path)
    create_door(db, "Lotto", sys.executable, args=(str(script),), creator=sysop)

    # list -> pick(01) -> e(dit) -> rename via the field menu -> [S]ave.
    inputs = ["m", "d", "l", "0", "1", "ENTER", "Lotto2", "s", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    assert "Updated 'Lotto2'." in _written_text(session)
    renamed = get_door_by_name(db, "Lotto2")
    assert renamed.executable_path == sys.executable


def test_door_requires_a_non_blank_executable_path(db, lane, sysop):
    # n(ame) filled in, executable path left blank -- [S]ave should reject
    # rather than register a door that can never actually launch. Save
    # failure loops back to the field editor (no extra dismissal
    # keystroke needed); 'b' then discards the now-changed draft.
    inputs = ["m", "d", "c", "ENTER", "Broken", "s", "b", "y", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    from netbbs.doors import list_doors

    assert "executable path cannot be blank" in _written_text(session).lower()
    assert list_doors(db) == []


# -- channels -------------------------------------------------------------


def test_create_channel_ctrl_h_shows_real_help_text_for_every_field(db, lane, sysop):
    inputs = ["m", "l", "c", "CTRL+H", " ", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    session.terminal_height = 200  # the whole help on one page: this checks what it says
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "No help is available" not in text
    assert "see and join this channel. never taken from" in text.lower()
    assert "invite-only" in text.lower() or "invite from an existing member" in text.lower()


def test_create_channel_flow(db, lane, sysop):
    # m,n -> channel menu; c -> the shared draft editor (design doc,
    # dogfood feature request) -- n(ame)/d(escription) select a field,
    # then [S]ave; every other field keeps its own default.
    inputs = [
        "m", "l", "c",
        "ENTER", "Lobby",
        "DOWN", "ENTER", "A general channel",
        "s",
        "b", "b", "b",
    ]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    from netbbs.chat.channels import list_channels

    channels = list_channels(db)
    assert [c.name for c in channels] == ["Lobby"]
    assert "Created chat channel" in _written_text(session)


def test_create_channel_can_be_cancelled_without_creating_anything(db, lane, sysop):
    """Dogfood item 6: [B]ack on the shared draft editor discards the
    whole draft, even after fields were already filled in. Confirms the
    discard once asked (dogfood follow-up: a changed draft now asks
    first)."""
    inputs = ["m", "l", "c", "ENTER", "Abandoned", "b", "y", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    from netbbs.chat.channels import list_channels

    assert list_channels(db) == []


def test_edit_and_delete_channel_flow(db, lane, sysop):
    from netbbs.chat.channels import create_channel, list_channels

    create_channel(db, "Lobby", creator=sysop)

    # list -> pick(01) -> e(dit) -> rename via the field menu -> [S]ave
    # -> back to detail -> d(elete) -> retype new name -> back x3.
    # Every other field is left untouched.
    inputs = [
        "m", "l", "l", "0", "1",
        "ENTER", "Lobby2", "s",
        "d", "Lobby2",
        "b", "b", "b",
    ]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Updated 'Lobby2'" in text
    assert "'Lobby2' deleted." in text
    assert list_channels(db) == []


def test_create_and_delete_channel_category_flow(db, lane, sysop):
    from netbbs.chat.categories import list_top_level_categories

    inputs = [
        "m", "c", "c", "c",
        "ENTER", "Vintage", "DOWN", "ENTER", "Old radios", "s",  # cursor: name, description, save
        "l", "0", "1", "r", "Vintage",  # the category's screen: [R]emove
        "b", "b", "b", "b",
    ]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Created category 'Vintage'." in text
    assert "'Vintage' deleted." in text
    assert list_top_level_categories(db) == []


def test_grant_and_revoke_moderator_flow_for_channel(db, lane, sysop):
    """Proves the has_permission SysOp bypass and the channel-scope
    additions to _pick_moderator_scope/preset selection reach this real
    admin UI path, not just the library functions in isolation."""
    from netbbs.chat.channels import create_channel
    from netbbs.moderation.roles import ChannelPermission, has_permission

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    channel = create_channel(db, "Lobby", creator=sysop)

    grant_inputs = ["m", "g", "0", "1", "0", "1", "0", "2", "c", "0", "1", "s", "b", "b"]
    session = FakeSession(grant_inputs)
    _run(session, lane, sysop)
    assert "Granted" in _written_text(session)
    assert has_permission(
        db, alice, object_type="channel", object_id=channel.id, permission=ChannelPermission.MODERATE
    )

    revoke_inputs = ["m", "r", "0", "1", "0", "1", "y", "b", "b"]
    session2 = FakeSession(revoke_inputs)
    _run(session2, lane, sysop)
    assert "Revoked" in _written_text(session2)
    assert not has_permission(
        db, alice, object_type="channel", object_id=channel.id, permission=ChannelPermission.MODERATE
    )


def test_grant_blanket_across_all_channels(db, lane, sysop):
    from netbbs.chat.channels import create_channel
    from netbbs.moderation.roles import ChannelPermission, has_permission

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    channel = create_channel(db, "Lobby", creator=sysop)

    # User (01), On (02): [A]ll of one kind, [C]hat channels = blanket across all channels,
    # no channel picker needed; the default preset is full, [C]ommunity left
    # at "(whole node)".
    inputs = ["m", "g", "0", "1", "0", "1", "0", "2", "a", "c", "s", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    assert "Granted" in _written_text(session)
    assert has_permission(
        db, alice, object_type="channel", object_id=channel.id, permission=ChannelPermission.MANAGE_MEMBERS
    )


# -- Communities (design doc §16) -------------------------------------------


def test_create_community_ctrl_h_shows_real_help_text_for_every_field(db, lane, sysop):
    inputs = ["m", "t", "c", "CTRL+H", " ", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    session.terminal_height = 200  # the whole help on one page: this checks what it says
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "No help is available" not in text
    assert "takes it off topics for everyone but sysops" in text.lower()


def test_create_community_flow(db, lane, sysop):
    from netbbs.communities import list_communities

    # content menu -> Communities -> create -> the Community's own screen
    # with an empty draft (issue #1081): the cursor starts on Name, Enter
    # changes it, Down then Enter changes Description, then [S]ave --
    # returns to the community menu, as every create flow does. back x3.
    inputs = ["m", "t", "c", "ENTER", "Vintage Computing", "DOWN", "ENTER", "Old iron", "s", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    communities = list_communities(db)
    assert [c.name for c in communities] == ["Vintage Computing"]
    assert "Created Community 'Vintage Computing'." in _written_text(session)


def test_create_community_can_be_cancelled_without_creating_anything(db, lane, sysop):
    """Dogfood item 6: [B]ack on the shared draft editor discards the
    whole draft, even after fields were already filled in. Confirms the
    discard once asked (dogfood follow-up: a changed draft now asks
    first)."""
    inputs = ["m", "t", "c", "ENTER", "Abandoned", "b", "y", "b", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)
    from netbbs.communities import list_communities

    assert list_communities(db) == []


def test_edit_and_delete_community_flow(db, lane, sysop):
    from netbbs.communities import create_community, list_communities

    create_community(db, "Politics", creator=sysop)

    # content menu -> Communities -> list -> pick(01): its own screen
    # (issue #1081), cursor on Name; Down twice to Hidden, Right steps it
    # -> [S]ave stays on the screen -> r(emove) -> retype name -> back to
    # the (now empty) list, which says so and returns to the community
    # menu -> back x3 (community menu, content menu, admin menu). Every
    # other field is left untouched.
    inputs = [
        "m", "t", "l", "0", "1",
        "DOWN", "DOWN", "RIGHT", "s",
        "r", "Politics",
        "b", "b", "b",
    ]
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    text = _written_text(session)
    assert "Updated 'Politics'" in text
    assert "'Politics' deleted." in text
    assert list_communities(db) == []


def test_the_console_moves_a_community_up_the_callers_list(db, lane, sysop):
    """Issue #838 (F044): "The Clubhouse -- Start here" came last with no
    way to move it. Content -> Communities -> List -> 02 -> Up; leaving
    the screen returns to the list, on the Community just moved."""
    from netbbs.communities import create_community, list_communities

    create_community(db, "Pen Talk", creator=sysop)
    create_community(db, "The Clubhouse", creator=sysop)

    session = FakeSession(["m", "t", "l", "0", "2", "u", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    assert [c.name for c in list_communities(db)] == ["The Clubhouse", "Pen Talk"]
    text = _visible(_written_text(session))
    assert "Place" in text and "2 of 2" in text and "1 of 2" in text
    after_move = text[text.rindex("1 of 2"):]
    assert "> 01." in after_move


def test_create_board_assigns_a_community(db, lane, sysop):
    from netbbs.boards.boards import list_boards
    from netbbs.communities import create_community

    community = create_community(db, "Vintage Computing", creator=sysop)

    inputs = [
        "m", "m", "c",
        "ENTER", "Amiga",
        "DOWN", "DOWN", "DOWN", "DOWN", "DOWN", "DOWN", "ENTER", "0", "1",  # Community field -> straight to the picker -> pick #01
        "s",
        "b", "b", "b",
    ]
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    board = next(b for b in list_boards(db) if b.name == "Amiga")
    assert board.community_id == community.id


def test_admin_category_picker_leak_prevention(db, lane, sysop):
    from netbbs.boards.boards import create_board
    from netbbs.boards.categories import create_category
    from netbbs.communities import create_community

    politics = create_community(db, "Politics", creator=sysop)
    create_community(db, "Vintage Computing", creator=sysop)  # #02, alphabetically after Politics
    hardware = create_category(db, "Hardware", created_by=sysop)
    create_board(db, "elections", community_id=politics.id, category_id=hardware.id, creator=sysop)

    # content menu -> boards -> create: set name, assign a Community
    # (pick Vintage Computing, #02), open the category field -- "Hardware"
    # is only used by a Politics board, so it must not be offered here
    # (design doc §16's admin-side leak prevention): the picker reports
    # no categories exist for this Community rather than showing Hardware.
    inputs = [
        "m", "m", "c",
        "ENTER", "Amiga",
        "DOWN", "DOWN", "DOWN", "DOWN", "DOWN", "DOWN", "ENTER", "0", "2",  # Community: pick #02
        "DOWN", "ENTER",  # Category: the picker
        # The picker no longer returns the instant it finds nothing to
        # offer (issue #530): an empty list is interactive, because
        # [C]reate is something to do there. Backing out of it is now
        # an explicit keystroke rather than automatic.
        "b",
        "s",
        "b", "b", "b",
    ]
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    text = _written_text(session)
    assert "No categories exist yet." in text
    assert "Hardware" not in text


def test_creating_a_category_from_the_picker_keeps_the_community_scope(db, lane, sysop):
    """Codex review on #530. `[C]reate` inside the category picker opens
    a nested editor with its own `[P]arent` picker. Handing that editor
    the *raw* category loader re-listed the categories `_load_top_level`
    had just hidden, and let the new category be nested under one --
    walking around the leak-prevention invariant the test above holds.
    """
    from netbbs.boards.boards import create_board
    from netbbs.boards.categories import create_category
    from netbbs.communities import create_community

    politics = create_community(db, "Politics", creator=sysop)
    create_community(db, "Vintage Computing", creator=sysop)  # #02, alphabetically later
    hardware = create_category(db, "Hardware", created_by=sysop)
    create_board(db, "elections", community_id=politics.id, category_id=hardware.id, creator=sysop)

    # Create a board in Vintage Computing, open its category field, and
    # press [C]reate -- then open the new category's own [P]arent
    # picker. "Hardware" belongs to a Politics board and must not appear
    # there either.
    inputs = [
        "m", "m", "c",
        "ENTER", "Amiga",
        "DOWN", "DOWN", "DOWN", "DOWN", "DOWN", "DOWN", "ENTER", "0", "2",  # Community: pick #02
        "DOWN", "ENTER",  # category field
        "c",            # [C]reate a category from the picker
        "DOWN", "DOWN", "ENTER",  # its Parent field (cursor-chosen, issue #1081)
        "b",            # back out of the parent picker
        "b",            # back out of the create editor
        "b",            # back out of the category picker
        "s",
        "b", "b", "b",
    ]
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    assert "Parent category" in _written_text(session)  # the nested editor's Parent picker was reached
    assert "Hardware" not in _written_text(session)


def test_grant_blanket_scoped_to_a_community(db, lane, sysop):
    from netbbs.boards.boards import create_board
    from netbbs.communities import create_community
    from netbbs.moderation.roles import BoardPermission, has_permission

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    community = create_community(db, "Politics", creator=sysop)
    board = create_board(db, "Elections", community_id=community.id, creator=sysop)
    other_board = create_board(db, "General", creator=sysop)  # not in the Community

    # User (01), On (02) -> [A]ll of one kind, [M]essage boards = blanket across all
    # boards; Community (03) picker lists "(whole node)" first, Politics second;
    # full preset is the default.
    inputs = ["m", "g", "0", "1", "0", "1", "0", "2", "a", "m", "0", "3", "0", "2", "s", "b", "b"]
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    assert "Granted" in _written_text(session)
    assert has_permission(db, alice, object_type="board", object_id=board.id, permission=BoardPermission.DELETE)
    assert not has_permission(
        db, alice, object_type="board", object_id=other_board.id, permission=BoardPermission.DELETE
    )


# -- welcome banner --------------------------------------------------------


def test_banners_and_mastheads_option_appears_in_the_system_submenu(db, lane, sysop):
    # issue #178 folded welcome/logoff/new-account banners and every
    # masthead under this one Settings entry, two levels above where
    # Welcome banner itself lives. Later renamed to "Mastheads & banners"
    # with separate "Ba[n]nners"/"[M]astheads" entries (commits 222042c/
    # 875b5ce), replacing the original single "Banners & [M]astheads" wording.
    # The System menu's own hotkey into it also moved from "b" to "m" in
    # that same restructure.
    session = FakeSession(["s", "m", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Mastheads & banners" in _written_text(session)


def test_welcome_banner_option_appears_in_the_banners_menu(db, lane, sysop):
    # menu_key("W", "elcome banner") highlights the "W" separately, so
    # the contiguous literal text is "elcome banner", not "Welcome banner".
    session = FakeSession(["s", "m", "s", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "elcome banner" in _written_text(session)


def test_enable_with_no_file_present_shows_friendly_error_and_leaves_flag_disabled(db, lane, sysop):
    from netbbs.net.welcome_banner import is_welcome_banner_enabled

    session = FakeSession(["s", "m", "s", "w", "e", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "No banner file found" in _written_text(session)
    assert is_welcome_banner_enabled(db) is False


def test_enable_with_oversized_file_shows_friendly_error_and_leaves_flag_disabled(db, lane, sysop):
    from netbbs.net.welcome_banner import MAX_BANNER_SIZE_BYTES, banner_path, is_welcome_banner_enabled

    banner_path(db).write_bytes(b"x" * (MAX_BANNER_SIZE_BYTES + 1))
    session = FakeSession(["s", "m", "s", "w", "e", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _normalized_visible(_written_text(session))
    assert "over the" in text
    assert "byte limit" in text
    assert is_welcome_banner_enabled(db) is False


def test_enable_with_valid_file_present_succeeds_and_sets_flag(db, lane, sysop):
    from netbbs.net.welcome_banner import banner_path, is_welcome_banner_enabled

    banner_path(db).write_bytes(b"MY CUSTOM BANNER")
    session = FakeSession(["s", "m", "s", "w", "e", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Welcome banner enabled" in _written_text(session)
    assert is_welcome_banner_enabled(db) is True


def test_disable_reverts_flag_without_deleting_file(db, lane, sysop):
    from netbbs.net.welcome_banner import banner_path, is_welcome_banner_enabled, set_welcome_banner_enabled

    banner_path(db).write_bytes(b"MY CUSTOM BANNER")
    set_welcome_banner_enabled(db, True)

    session = FakeSession(["s", "m", "s", "w", "d", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Reverted to the default banner" in _written_text(session)
    assert is_welcome_banner_enabled(db) is False
    assert banner_path(db).read_bytes() == b"MY CUSTOM BANNER"


def test_preview_screen_renders_resolved_banner_content(db, lane, sysop):
    from netbbs.net.welcome_banner import banner_path, set_welcome_banner_enabled

    banner_path(db).write_bytes(b"MY DISTINCTIVE BANNER TEXT")
    set_welcome_banner_enabled(db, True)

    # Trailing "x" dismisses the preview's own "Press any key to
    # continue..." wait (dogfood fix: the preview used to be cleared by
    # the menu's own immediate redraw before it could be read).
    session = FakeSession(["s", "m", "s", "w", "p", "x", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "MY DISTINCTIVE BANNER TEXT" in text
    assert "(Your banner, as callers see it.)" in text
    # Issue #841: no developer diagnostics on this screen.
    assert "Capability:" not in text


def test_preview_screen_with_nothing_saved_shows_the_default_and_says_so(db, lane, sysop):
    # Trailing "x" dismisses the preview's own "Press any key to
    # continue..." wait (dogfood fix: the preview used to be cleared by
    # the menu's own immediate redraw before it could be read).
    session = FakeSession(["s", "m", "s", "w", "p", "x", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _normalized_visible(_written_text(session))
    assert "N E T B B S" in text
    assert "(Nothing saved yet: callers see the default NetBBS banner.)" in text
    assert "enabled=" not in text


def test_preview_of_a_saved_but_disabled_banner_shows_the_saved_art(db, lane, sysop):
    # Issue #841 (F037): right after "Saved ... Use [P]review", the preview
    # showed the default NetBBS banner, someone else's art.
    from netbbs.net.welcome_banner import banner_path

    banner_path(db).write_bytes(b"MY SAVED PEN ART")
    session = FakeSession(["s", "m", "s", "w", "p", "x", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _normalized_visible(_written_text(session))
    assert "MY SAVED PEN ART" in text
    assert "N E T B B S" not in text
    assert "(Saved, but switched off: callers see the default NetBBS banner. [E]nable turns it on.)" in text


def test_welcome_preview_in_ascii_shows_the_ascii_default_callers_get(db, lane, sysop):
    # Review on #889: a caller whose terminal gets ASCII sees the default
    # banner in ASCII before sign-in, so such a SysOp's preview shows that
    # too (the character set replaced the Telnet rule in #929).
    session = FakeSession(["s", "m", "s", "w", "p", "x", "b", "b", "b", "b", "b"])
    session.output_charset = "ascii"
    _run(session, lane, sysop)
    text = _written_text(session)
    start = text.index("Previewing the welcome banner")
    preview = text[start:text.index(" Continue", start)]
    assert "+====" in preview
    assert "╔" not in preview


def test_welcome_preview_notes_a_menu_slot_callers_see_blank(db, lane, sysop):
    # Issue #1057: a banner holding a {menu} region went out raw, braces and
    # all. Callers now see it blank, and the preview tells the SysOp why.
    from netbbs.net.welcome_banner import banner_path, set_welcome_banner_enabled

    banner_path(db).write_bytes(b"Welcome to {node 12}\r\n{menu 20x2}")
    set_welcome_banner_enabled(db, True)
    session = FakeSession(["s", "m", "s", "w", "p", "x", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _normalized_visible(_written_text(session))
    assert "Note: {menu 20x2} at row 2, column 1 is not used in a banner; callers see it blank." in text
    # The preview is the banner as callers get it: filled, no raw tokens.
    preview = text[text.index("Previewing the welcome banner"):text.index("(Your banner")]
    assert "{" not in preview and "Welcome to" in preview


def test_welcome_preview_uses_the_width_callers_get_on_a_terminal_that_wraps_at_once(db, lane, sysop):
    # Review of #1060: a terminal that wraps immediately lays screens out a
    # column narrower (terminal_width) than the art it is sent
    # (physical_width); the preview cut an 80-column banner and noted a
    # problem callers never see.
    from netbbs.net.welcome_banner import banner_path, set_welcome_banner_enabled

    banner_path(db).write_bytes(b"{node 80}")
    set_welcome_banner_enabled(db, True)
    session = FakeSession(["s", "m", "s", "w", "p", "x", "b", "b", "b", "b", "b"])
    session.physical_width = 80
    session.terminal_wraps_immediately = True
    assert session.terminal_width == 79
    _run(session, lane, sysop)
    text = _normalized_visible(_written_text(session))
    assert "runs past column" not in text


def test_banner_previews_count_callers_online_as_callers_see_it(db, lane, sysop):
    # Review of #1060: `{online}` was blank in a preview labelled "as
    # callers see it", while callers saw the count.
    from types import SimpleNamespace

    from netbbs.net.logoff_banner import logoff_banner_path, set_logoff_banner_enabled
    from netbbs.net.welcome_banner import banner_path, set_welcome_banner_enabled

    banner_path(db).write_bytes(b"Now: {online 3} online")
    set_welcome_banner_enabled(db, True)
    logoff_banner_path(db).write_bytes(b"Still here: {online 3} online")
    set_logoff_banner_enabled(db, True)
    node_controls = _node_controls()
    node_controls.session_registry.list_entries = lambda: [
        SimpleNamespace(username="a"), SimpleNamespace(username=None), SimpleNamespace(username="b"),
    ]
    session = FakeSession([
        "s", "m", "s", "w", "p", "x", "b", "l", "p", "x", "b", "b", "b", "b", "b",
    ])
    asyncio.run(admin_menu(session, lane, sysop, node_controls=node_controls))
    text = _normalized_visible(_written_text(session))
    assert "Now: 2 online" in text
    assert "Still here: 2 online" in text


def test_logoff_preview_fills_field_slots_as_your_own_log_off_would(db, lane, sysop):
    # Issue #1057: the log-off preview showed `{user 8}` as typed.
    from netbbs.net.logoff_banner import logoff_banner_path, set_logoff_banner_enabled

    logoff_banner_path(db).write_bytes(b"Bye, {user 8}!")
    set_logoff_banner_enabled(db, True)
    session = FakeSession(["s", "m", "s", "l", "p", "x", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _normalized_visible(_written_text(session))
    preview = text[text.index("Previewing logoff banner"):]
    assert f"Bye, {sysop.username[:8]}" in preview
    assert "{user 8}" not in preview


def test_mastheads_menu_says_each_art_can_be_the_menu_or_list_itself(db, lane, sysop):
    # Issue #1056: since slot art, "above the main menu" was only half true.
    session = FakeSession(["s", "m", "m", "b", "b", "b", "b"])
    session.terminal_width = 132
    _run(session, lane, sysop)
    text = _normalized_visible(_written_text(session))
    assert "Above the menu, or as the menu" in text
    assert "Above the list, or as the list" in text
    assert "Custom art above the main menu" not in text


def test_preview_of_an_oversized_saved_banner_says_why_it_is_not_shown(db, lane, sysop):
    from netbbs.net.welcome_banner import MAX_BANNER_SIZE_BYTES, banner_path

    banner_path(db).write_bytes(b"x" * (MAX_BANNER_SIZE_BYTES + 1))
    session = FakeSession(["s", "m", "s", "w", "p", "x", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _normalized_visible(_written_text(session))
    assert "(The saved file is over 256 KiB or can't be read: callers see the default NetBBS banner.)" in text
    assert "N E T B B S" in text


def test_preview_screen_color_depth_override_forces_truecolor(db, lane, sysop):
    # Dogfood follow-up: this screen used to read session.supports_
    # truecolor directly, silently ignoring the previewing SysOp's own
    # [C]olor depth override -- the one screen that override's own help
    # text promised control over. session.supports_truecolor stays at
    # its default False (no negotiated truecolor) to prove the override
    # alone is what flips the rendering.
    from netbbs.net.color_depth_preference import set_color_depth_override

    set_color_depth_override(db, sysop, "truecolor")
    # Trailing "x" dismisses the preview's own "Press any key to
    # continue..." wait (dogfood fix: the preview used to be cleared by
    # the menu's own immediate redraw before it could be read).
    session = FakeSession(["s", "m", "s", "w", "p", "x", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "\x1b[38;2;" in text  # a real truecolor escape


def test_preview_screen_color_depth_override_forces_256_color(db, lane, sysop):
    # The reverse direction: override wins even when supports_truecolor
    # says the client actually negotiated truecolor.
    from netbbs.net.color_depth_preference import set_color_depth_override

    set_color_depth_override(db, sysop, "256")
    # Trailing "x" dismisses the preview's own "Press any key to
    # continue..." wait (dogfood fix: the preview used to be cleared by
    # the menu's own immediate redraw before it could be read).
    session = FakeSession(["s", "m", "s", "w", "p", "x", "b", "b", "b", "b", "b"])
    session.supports_truecolor = True
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "\x1b[38;5;" in text
    assert "\x1b[38;2;" not in text


def test_edit_option_opens_the_ansi_editor_and_a_save_round_trips_into_banner_path(db, lane, sysop):
    from netbbs.net.welcome_banner import banner_path
    from netbbs.rendering.ansi_art import decode_ansi_bytes
    from netbbs.rendering.ansi_parse import parse_ansi_into_buffer
    from netbbs.rendering.screen_buffer import ScreenBuffer

    session = FakeSession(["s", "m", "s", "w", "o", "A", "CTRL+O", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Saved" in _written_text(session)

    saved = banner_path(db)
    assert saved.exists()
    buf = ScreenBuffer(80, 24)
    parse_ansi_into_buffer(decode_ansi_bytes(saved.read_bytes()), buf)
    assert buf.get_cell(0, 0).char == "A"

    rows = db.connection.execute(
        "SELECT actor_user_id FROM moderation_log WHERE action = 'edit_welcome_banner'"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["actor_user_id"] == sysop.id


def test_edit_then_quit_without_saving_leaves_banner_file_untouched(db, lane, sysop):
    from netbbs.net.welcome_banner import banner_path

    banner_path(db).write_bytes(b"ORIGINAL")

    session = FakeSession(["s", "m", "s", "w", "o", "A", "CTRL+X", "d", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "No changes saved" in _written_text(session)
    assert banner_path(db).read_bytes() == b"ORIGINAL"


# -- welcome-banner gallery (issue #169) -------------------------------------


def test_gallery_option_appears_in_the_welcome_banner_menu(db, lane, sysop):
    session = FakeSession(["s", "m", "s", "w", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "allery" in _written_text(session)


def test_gallery_lists_bundled_welcome_banner_presets_by_name(db, lane, sysop):
    session = FakeSession(["s", "m", "s", "w", "g", "b", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Synthwave / Magenta-Cyan Neon Grid" in text
    assert "Classic BBS" in text


def test_gallery_selecting_a_preset_previews_its_decoded_content_before_applying(db, lane, sysop):
    from netbbs.net.welcome_banner import is_welcome_banner_enabled

    # item 01 on the picker's first page -- Synthwave / Magenta-Cyan Neon Grid.
    # [B]ack from the preview returns to the gallery's own picker, so
    # exiting cleanly needs one extra "b" beyond the usual 3.
    session = FakeSession(["s", "m", "s", "w", "g", "0", "1", "b", "b", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Previewing 'Synthwave / Magenta-Cyan Neon Grid':" in text
    assert "[A]pply" in _visible(text) and "Applied and enabled." not in text
    assert is_welcome_banner_enabled(db) is False


def test_gallery_applying_a_preset_writes_its_bytes_and_enables_the_banner(db, lane, sysop):
    from netbbs.net.banner_presets import WELCOME_BANNER_PRESETS, load_welcome_banner_preset
    from netbbs.net.welcome_banner import banner_path, is_welcome_banner_enabled

    session = FakeSession(["s", "m", "s", "w", "g", "0", "1", "a", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Applied and enabled." in text
    assert is_welcome_banner_enabled(db) is True
    assert banner_path(db).read_bytes() == load_welcome_banner_preset(WELCOME_BANNER_PRESETS[0])

    rows = db.connection.execute(
        "SELECT actor_user_id, detail FROM moderation_log WHERE action = 'apply_welcome_banner_preset'"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["actor_user_id"] == sysop.id
    assert "synthwave" in rows[0]["detail"]


def test_gallery_back_without_selecting_leaves_the_banner_untouched(db, lane, sysop):
    from netbbs.net.welcome_banner import is_welcome_banner_enabled

    session = FakeSession(["s", "m", "s", "w", "g", "b", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert is_welcome_banner_enabled(db) is False


def test_gallery_declining_a_preset_returns_to_the_same_gallery_to_try_another(db, lane, sysop):
    """Dogfood follow-up: declining used to exit all the way back to the
    welcome-banner menu, forcing a SysOp to press [G]allery again just
    to look at the next sample. Confirms browsing several presets in
    one visit -- decline #01, then apply #03 -- works without
    re-entering the gallery in between."""
    from netbbs.net.banner_presets import WELCOME_BANNER_PRESETS, load_welcome_banner_preset
    from netbbs.net.welcome_banner import banner_path, is_welcome_banner_enabled

    session = FakeSession(["s", "m", "s", "w", "g", "0", "1", "b", "0", "3", "a", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Previewing 'Synthwave / Magenta-Cyan Neon Grid':" in text
    assert "Previewing 'Cyberpunk Megacity / Sunset Amber-Gold':" in text
    assert "Applied and enabled." in text
    assert is_welcome_banner_enabled(db) is True
    assert banner_path(db).read_bytes() == load_welcome_banner_preset(WELCOME_BANNER_PRESETS[2])


def test_gallery_apply_choice_drains_a_trailing_enter(db, lane, sysop):
    """Codex review on #291: "A<Enter>" must not carry the Enter into the
    screen drawn next (or, on Back, into the picker)."""
    from netbbs.net.welcome_banner import is_welcome_banner_enabled

    class DrainingSession(FakeSession):
        def __init__(self, inputs):
            super().__init__(inputs)
            self.drains = 0

        async def discard_buffered_enter(self) -> None:
            self.drains += 1

    session = DrainingSession(["s", "m", "s", "w", "g", "0", "1", "a", "b", "b", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop))
    assert session.drains >= 1
    assert is_welcome_banner_enabled(db) is True


# -- welcome-banner filesystem picker (issue #170) --------------------------


def test_from_disk_option_appears_in_the_welcome_banner_menu(db, lane, sysop):
    session = FakeSession(["s", "m", "s", "w", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "rom disk" in _written_text(session)


def test_from_disk_with_no_other_files_shows_an_empty_state_message(db, lane, sysop, tmp_path):
    # Trailing "x" dismisses this screen's own "Press any key to
    # continue..." pause (dogfood fix: without it, redraw_in_place wiped
    # this message before it could be read).
    session = FakeSession(["s", "m", "s", "w", "f", "x", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "No other .ans files found in" in text
    _assert_wrapped_token_visible(text, str(tmp_path), session.terminal_width)


def test_from_disk_excludes_the_current_target_file_and_lists_only_others(db, lane, sysop, tmp_path):
    from netbbs.net.welcome_banner import banner_path

    banner_path(db).write_bytes(b"ALREADY THE CURRENT BANNER")
    (tmp_path / "custom.ans").write_bytes(b"MY OWN ART")

    session = FakeSession(["s", "m", "s", "w", "f", "b", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    # Scoped to the picker screen itself, not the whole session's output --
    # the welcome-banner menu's own status line legitimately shows the
    # current banner's filename too (that's a different, expected thing).
    picker_text = text.split("load from disk")[1].split("Choice:")[0]
    assert "custom.ans" in picker_text
    assert banner_path(db).name not in picker_text


def test_from_disk_selecting_and_declining_previews_but_does_not_load(db, lane, sysop, tmp_path):
    from netbbs.net.welcome_banner import banner_path, is_welcome_banner_enabled

    (tmp_path / "custom.ans").write_bytes(b"MY OWN ART")

    # [B]ack from the preview returns to this same picker, so exiting
    # cleanly needs one extra "b".
    session = FakeSession(["s", "m", "s", "w", "f", "0", "1", "b", "b", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Previewing 'custom.ans':" in text
    assert "[A]pply" in _visible(text) and "Loaded and enabled." not in text
    assert is_welcome_banner_enabled(db) is False
    assert not banner_path(db).exists()


def test_from_disk_selecting_and_confirming_loads_and_enables_it(db, lane, sysop, tmp_path):
    from netbbs.net.welcome_banner import banner_path, is_welcome_banner_enabled

    (tmp_path / "custom.ans").write_bytes(b"MY OWN ART")

    session = FakeSession(["s", "m", "s", "w", "f", "0", "1", "a", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Loaded and enabled." in text
    assert is_welcome_banner_enabled(db) is True
    assert banner_path(db).read_bytes() == b"MY OWN ART"

    rows = db.connection.execute(
        "SELECT actor_user_id, detail FROM moderation_log WHERE action = 'load_welcome_banner_from_file'"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["actor_user_id"] == sysop.id
    assert "custom.ans" in rows[0]["detail"]


def test_from_disk_rejects_an_oversized_file_without_loading_it(db, lane, sysop, tmp_path):
    from netbbs.net.admin_banners import MAX_BANNER_SIZE_BYTES
    from netbbs.net.welcome_banner import banner_path, is_welcome_banner_enabled

    (tmp_path / "toobig.ans").write_bytes(b"A" * (MAX_BANNER_SIZE_BYTES + 1))

    session = FakeSession(["s", "m", "s", "w", "f", "0", "1", "x", "b", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "over the" in text
    assert "byte limit -- not loading." in text
    assert is_welcome_banner_enabled(db) is False
    assert not banner_path(db).exists()


def test_welcome_banner_ctrl_h_shows_where_to_place_the_file(db, lane, sysop):
    """Dogfood report: a SysOp with shell/SFTP access had no in-app way
    to discover where a hand-authored .ans file has to go -- [F]rom disk
    only lists files already sitting in the right directory, so trying
    it with nothing there yet looked like the feature was broken."""
    from netbbs.net.welcome_banner import banner_path

    session = FakeSession(["s", "m", "s", "w", "\x08", "x", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    _assert_wrapped_token_visible(text, str(banner_path(db)), session.terminal_width - 4)
    assert "preview a sample" in text.lower()


def test_welcome_banner_ctrl_h_keeps_every_piece_of_a_long_path_visible(tmp_path):
    """An indivisible path wider than the help frame is split only as the
    unavoidable fallback; every piece remains visible inside the frame."""
    from netbbs.net.welcome_banner import banner_path

    deep = tmp_path
    for segment in ("a" * 20, "b" * 20, "c" * 20, "d" * 20):
        deep = deep / segment
    deep.mkdir(parents=True)
    db = Database(deep / "node.db")
    lane = DatabaseLane(db.path)
    sysop = create_user(db, "sysop", password="hunter2", user_level=SYSOP_LEVEL)

    session = FakeSession(["s", "m", "s", "w", "\x08", "x", "b", "b", "b", "b", "b"])

    session.terminal_height = 200  # the whole help on one page: this checks what it says
    _run(session, lane, sysop)
    text = _written_text(session)
    lane.close()
    db.close()

    _assert_wrapped_token_visible(text, str(banner_path(db)), session.terminal_width - 4)


def test_banners_and_mastheads_hub_ctrl_h_shows_generic_help(db, lane, sysop):
    """Dogfood report: the hub screen you land on first (System ->
    Mastheads & banners) had a "(Ctrl-H for...)" hint but no handler at
    all for it -- Ctrl-H silently did nothing, worse than no hint since
    every leaf screen one level down does answer it. This screen owns no
    single file, so its help points a SysOp at a specific banner/masthead
    below instead of a path."""
    session = FakeSession(["s", "m", "\x08", "x", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "on its screen says where it" in text


def test_banners_submenu_ctrl_h_shows_generic_help(db, lane, sysop):
    """Same gap, one level down: the "Banners" submenu (Welcome/Logoff/
    before/after signup) also owns no single file."""
    session = FakeSession(["s", "m", "s", "\x08", "x", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "on its screen says where it" in text


def test_mastheads_submenu_ctrl_h_shows_generic_help(db, lane, sysop):
    """Same gap, one level down: the "Mastheads" submenu (main menu/
    board list/file areas/chat channels) also owns no single file."""
    session = FakeSession(["s", "m", "m", "\x08", "x", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "on its screen says where it" in text


# -- main-menu masthead (issue #161) ---------------------------------------


def test_main_menu_masthead_subtitle_wraps_on_a_narrow_terminal(db, lane, sysop):
    """Dogfood report: unlike its sibling screens, this subtitle was
    written after `detail` via a bare `colored(...)` call rather than
    `_write_wrapped_subtitle` -- a different-enough shape (inline "\\r\\n"
    prefix instead of a leading blank write_line) that an earlier
    per-function audit for the same class of bug missed it."""
    session = FakeSession(["s", "m", "m", "m", "b", "b", "b", "b", "b"])
    session.terminal_width = 60

    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    full_sentence = "Mode: above the menu. The art is shown above the live main menu."
    assert full_sentence not in text
    assert "Mode: above the menu." in text
    for line in text.split("\n"):
        assert len(line.rstrip("\r")) <= 60


def test_board_list_masthead_subtitle_wraps_on_a_narrow_terminal(db, lane, sysop):
    """Same gap, same fix, different screen (dogfood report named this
    one specifically)."""
    session = FakeSession(["s", "m", "m", "d", "b", "b", "b", "b", "b"])
    session.terminal_width = 60

    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    full_sentence = (
        "Shown above every board-browsing view -- the top level, a category, or a "
        "Community/Uncategorized scope."
    )
    assert full_sentence not in text
    assert "Shown above every board-browsing view" in text
    for line in text.split("\n"):
        assert len(line.rstrip("\r")) <= 60


def test_masthead_enable_with_no_file_present_shows_friendly_error_and_leaves_flag_disabled(db, lane, sysop):
    from netbbs.net.main_menu_banner import is_main_menu_banner_enabled

    session = FakeSession(["s", "m", "m", "m", "e", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "No masthead file found" in _written_text(session)
    assert is_main_menu_banner_enabled(db) is False


def test_masthead_enable_with_oversized_file_shows_friendly_error_and_leaves_flag_disabled(db, lane, sysop):
    from netbbs.net.main_menu_banner import (
        MAX_MASTHEAD_SIZE_BYTES,
        is_main_menu_banner_enabled,
        main_menu_banner_path,
    )

    main_menu_banner_path(db).write_bytes(b"x" * (MAX_MASTHEAD_SIZE_BYTES + 1))
    session = FakeSession(["s", "m", "m", "m", "e", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _normalized_visible(_written_text(session))
    assert "over the" in text
    assert "byte limit" in text
    assert is_main_menu_banner_enabled(db) is False


def test_masthead_enable_with_valid_file_present_succeeds_and_sets_flag(db, lane, sysop):
    from netbbs.net.main_menu_banner import is_main_menu_banner_enabled, main_menu_banner_path

    main_menu_banner_path(db).write_bytes(b"MY CUSTOM MASTHEAD")
    session = FakeSession(["s", "m", "m", "m", "e", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Main-menu masthead enabled" in _written_text(session)
    assert is_main_menu_banner_enabled(db) is True


def test_masthead_disable_reverts_flag_without_deleting_file(db, lane, sysop):
    from netbbs.net.main_menu_banner import (
        is_main_menu_banner_enabled,
        main_menu_banner_path,
        set_main_menu_banner_enabled,
    )

    main_menu_banner_path(db).write_bytes(b"MY CUSTOM MASTHEAD")
    set_main_menu_banner_enabled(db, True)

    session = FakeSession(["s", "m", "m", "m", "d", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Masthead disabled" in _written_text(session)
    assert is_main_menu_banner_enabled(db) is False
    assert main_menu_banner_path(db).read_bytes() == b"MY CUSTOM MASTHEAD"


def test_masthead_preview_screen_renders_resolved_content(db, lane, sysop):
    from netbbs.net.main_menu_banner import main_menu_banner_path, set_main_menu_banner_enabled

    main_menu_banner_path(db).write_bytes(b"MY DISTINCTIVE MASTHEAD TEXT")
    set_main_menu_banner_enabled(db, True)

    # Trailing "x" dismisses the preview's own "Press any key to
    # continue..." wait, same fix as the welcome-banner preview above.
    session = FakeSession(["s", "m", "m", "m", "p", "x", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "MY DISTINCTIVE MASTHEAD TEXT" in text
    assert "the main menu itself renders live, unchanged" in text


def test_masthead_preview_screen_when_disabled_says_no_masthead_shown(db, lane, sysop):
    # Trailing "x" dismisses the preview's own "Press any key to
    # continue..." wait, same fix as the welcome-banner preview above.
    session = FakeSession(["s", "m", "m", "m", "p", "x", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "(Nothing saved yet: callers see no masthead.)" in text
    assert "enabled=" not in text


def test_masthead_edit_option_opens_the_ansi_editor_and_a_save_round_trips_into_banner_path(db, lane, sysop):
    from netbbs.net.main_menu_banner import main_menu_banner_path
    from netbbs.rendering.ansi_art import decode_ansi_bytes
    from netbbs.rendering.ansi_parse import parse_ansi_into_buffer
    from netbbs.rendering.screen_buffer import ScreenBuffer

    session = FakeSession(["s", "m", "m", "m", "o", "A", "CTRL+O", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Saved" in _written_text(session)

    saved = main_menu_banner_path(db)
    assert saved.exists()
    buf = ScreenBuffer(80, 24)
    parse_ansi_into_buffer(decode_ansi_bytes(saved.read_bytes()), buf)
    assert buf.get_cell(0, 0).char == "A"

    rows = db.connection.execute(
        "SELECT actor_user_id FROM moderation_log WHERE action = 'edit_main_menu_banner'"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["actor_user_id"] == sysop.id


def test_masthead_edit_then_quit_without_saving_leaves_banner_file_untouched(db, lane, sysop):
    from netbbs.net.main_menu_banner import main_menu_banner_path

    main_menu_banner_path(db).write_bytes(b"ORIGINAL")

    session = FakeSession(["s", "m", "m", "m", "o", "A", "CTRL+X", "d", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "No changes saved" in _written_text(session)
    assert main_menu_banner_path(db).read_bytes() == b"ORIGINAL"


# -- masthead gallery (issue #169) -------------------------------------------


def test_masthead_gallery_option_appears_in_the_masthead_menu(db, lane, sysop):
    session = FakeSession(["s", "m", "m", "m", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "allery" in _written_text(session)


def test_masthead_gallery_lists_bundled_masthead_presets_by_name(db, lane, sysop):
    session = FakeSession(["s", "m", "m", "m", "g", "b", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Neon Horizon Strip" in text
    assert "Nordic Ice Clean" in text


def test_masthead_gallery_applying_a_preset_writes_its_bytes_and_enables_the_masthead(db, lane, sysop):
    from netbbs.net.banner_presets import MAIN_MENU_BANNER_PRESETS, load_main_menu_banner_preset
    from netbbs.net.main_menu_banner import is_main_menu_banner_enabled, main_menu_banner_path

    session = FakeSession(["s", "m", "m", "m", "g", "0", "1", "a", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Applied and enabled." in text
    assert is_main_menu_banner_enabled(db) is True
    assert main_menu_banner_path(db).read_bytes() == load_main_menu_banner_preset(MAIN_MENU_BANNER_PRESETS[0])

    rows = db.connection.execute(
        "SELECT actor_user_id, detail FROM moderation_log WHERE action = 'apply_main_menu_banner_preset'"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["actor_user_id"] == sysop.id
    assert "neon" in rows[0]["detail"]


def test_masthead_gallery_declining_the_apply_prompt_leaves_the_masthead_disabled(db, lane, sysop):
    from netbbs.net.main_menu_banner import is_main_menu_banner_enabled

    # [B]ack from the preview returns to the gallery's own picker, so
    # exiting cleanly needs one extra "b" beyond the usual 3.
    session = FakeSession(["s", "m", "m", "m", "g", "0", "1", "b", "b", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Applied and enabled." not in _written_text(session)
    assert is_main_menu_banner_enabled(db) is False


# -- main-menu slot art (issue #929, step 4) ---------------------------------


def _slot_preset_keys():
    from netbbs.net.banner_presets import MAIN_MENU_BANNER_PRESETS

    index = next(i for i, p in enumerate(MAIN_MENU_BANNER_PRESETS, start=1) if p.mode == "slots")
    return list(f"{index:02d}"), MAIN_MENU_BANNER_PRESETS[index - 1]


def test_masthead_menu_mode_toggles_to_slots_and_back(db, lane, sysop):
    from netbbs.net.main_menu_banner import MASTHEAD_MODE, SLOTS_MODE, main_menu_art_mode

    session = FakeSession(["s", "m", "m", "m", "m", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert main_menu_art_mode(db) == SLOTS_MODE
    assert "The art is now the main menu itself." in _written_text(session)
    rows = db.connection.execute(
        "SELECT detail FROM moderation_log WHERE action = 'set_main_menu_art_mode'"
    ).fetchall()
    assert [r["detail"] for r in rows] == [SLOTS_MODE]

    session = FakeSession(["s", "m", "m", "m", "m", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert main_menu_art_mode(db) == MASTHEAD_MODE


def test_masthead_menu_check_without_art_says_so(db, lane, sysop):
    session = FakeSession(["s", "m", "m", "m", "c", " ", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "No usable art file." in _written_text(session)


def test_masthead_menu_check_lists_slots_problems_and_fit(db, lane, sysop):
    from netbbs.net.main_menu_banner import main_menu_banner_path

    main_menu_banner_path(db).write_bytes(b"{menu 74x7}\r\n\r\n\r\n\r\n\r\n\r\n\r\n{user 10} {user 10}")
    session = FakeSession(["s", "m", "m", "m", "c", " ", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "{menu 74x7} at row 1, column 1" in text
    assert "{user} at row 8, column 1, 10 wide" in text
    assert "Your menu: fits." in text
    assert "A level-0 caller's menu: fits." in text

    main_menu_banner_path(db).write_bytes(b"{menu 10x1}")
    session = FakeSession(["s", "m", "m", "m", "c", " ", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "Your menu: generated menu instead" in text
    assert "don't fit the 10x1 {menu} slot" in text

    main_menu_banner_path(db).write_bytes(b"no slots here")
    session = FakeSession(["s", "m", "m", "m", "c", " ", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Problem: no {menu WxH} slot" in _visible(_written_text(session))


def test_masthead_menu_check_reports_hand_drawn_items(db, lane, sysop):
    from netbbs.net.main_menu_banner import main_menu_banner_path

    art = (
        b"  [M]essage boards  [C]hat  [F]iles  [N]ew scan  [/] Find  [?] Help  [L]ogoff\r\n"
        b"  [S]ysOp console  [x] marks the spot  [D]irectory [P]rofile\r\n"
        b"{menu 78x4}"
    )
    main_menu_banner_path(db).write_bytes(art)
    session = FakeSession(["s", "m", "m", "m", "c", " ", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "Drawn items:" in text
    assert "[m] '[M]essage boards' at row 1, column 3" in text
    assert "'[x] marks the spot' at row 2, column 20: not a main-menu key" in text
    assert "'[D]irectory [P]rofile' holds 2 keys" in text
    assert "Your menu: fits." in text
    assert "Blanked, as this caller can't use them: [S]" in text
    assert "In the {menu} slot, as the art doesn't draw them:" in text
    assert "[E]-mail" in text


def test_slot_preview_shows_blanking_and_adds_no_rows_below_the_art(db, lane, sysop):
    from netbbs.net.main_menu_banner import SLOTS_MODE, main_menu_banner_path, set_main_menu_art_mode

    main_menu_banner_path(db).write_bytes(b"  [S]ysOp console  [L]ogoff\r\n{menu 78x6}")
    set_main_menu_art_mode(db, SLOTS_MODE)
    session = FakeSession(["s", "m", "m", "m", "p", " ", " ", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    # Check reports blanking in words; Preview only draws it, so nothing
    # but its own prompt lands in the one row budgeted below the art.
    assert "Blanked, as this caller" not in text
    assert text.count("(the main menu as a level-0 caller sees it, 2 of 2)") == 1


def test_check_counts_a_run_with_any_menu_key_as_a_menu_item(db, lane, sysop):
    from netbbs.net.main_menu_banner import main_menu_banner_path

    main_menu_banner_path(db).write_bytes(b"  [x] trade [G]ames  [L]ogoff\r\n{menu 78x6}")
    session = FakeSession(["s", "m", "m", "m", "c", " ", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "'[x] trade [G]ames' at row 1, column 3" in text
    assert "not a main-menu key" not in text


def test_a_staff_member_does_not_get_the_drawn_sysop_item(db, sysop):
    from dataclasses import replace

    from netbbs.net.main_menu import main_menu_entries, slot_menu_preview
    from netbbs.rendering.art_slots import parse_slot_art

    staff = create_user(db, "priya", password="parker51", user_level=50)
    staff = replace(staff, staff_permissions=1)
    labels = [_visible(label) for label in main_menu_entries(FakeSession(), db, staff, whos_online=True).labels]
    assert "[S]taff" in labels  # this caller's S is the staff console
    art = parse_slot_art("  [S]ysOp console  [L]ogoff\r\n{menu 78x8}")
    plan = slot_menu_preview(FakeSession(), db, staff, art)
    assert plan.text is not None
    screen = _slot_screen(plan.text)
    assert "[S]ysOp" not in screen.splitlines()[0]
    assert "[S]taff" in screen  # in the {menu} slot instead
    # A SysOp keeps the drawn item.
    screen = _slot_screen(slot_menu_preview(FakeSession(), db, sysop, art).text)
    assert "[S]ysOp console" in screen.splitlines()[0]


def test_masthead_menu_check_says_when_callers_do_not_see_the_art(db, lane, sysop):
    from netbbs.net.main_menu_banner import (
        SLOTS_MODE,
        main_menu_banner_path,
        set_main_menu_art_mode,
        set_main_menu_banner_enabled,
    )

    main_menu_banner_path(db).write_bytes(b"{menu 74x7}")
    session = FakeSession(["s", "m", "m", "m", "c", " ", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "it's switched off. Use [E]nable." in text
    assert "[M]ode changes that." in text

    set_main_menu_banner_enabled(db, True)
    set_main_menu_art_mode(db, SLOTS_MODE)
    session = FakeSession(["s", "m", "m", "m", "c", " ", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "switched off" not in text and "[M]ode changes that" not in text


def _slot_screen(text: str) -> str:
    from netbbs.rendering.ansi_parse import parse_ansi_into_buffer
    from netbbs.rendering.screen_buffer import ScreenBuffer

    buffer = ScreenBuffer(80, 24)
    parse_ansi_into_buffer(text, buffer)
    return "\n".join("".join(buffer.get_cell(r, c).char for c in range(80)) for r in range(24))


def test_slot_preview_counts_whos_online_and_ignores_the_sysops_own_mail(db, sysop):
    from netbbs.mail import send_mail
    from netbbs.net.main_menu import main_menu_entries, slot_menu_preview
    from netbbs.rendering.art_slots import parse_slot_art

    session = FakeSession()
    # The SysOp has unread mail; a level-0 caller in the preview must not.
    other = create_user(db, "harold", password="parker51", user_level=10)
    send_mail(db, sender=other, recipient=sysop, subject="hi", body="hello")
    art = parse_slot_art("{menu 78x12}")
    plan = slot_menu_preview(session, db, sysop, art, level=0)
    assert plan.text is not None
    visible = _slot_screen(plan.text)
    assert "[W]ho's online" in visible
    assert "unread" not in visible
    # Your own preview keeps your mail.
    assert "unread" in _slot_screen(slot_menu_preview(session, db, sysop, art).text)
    # A running node offers [W]ho's online; without node controls it isn't.
    assert "[W]ho's online" not in "".join(_visible(e) for e in main_menu_entries(session, db, sysop).labels)


def test_masthead_preview_in_slots_mode_says_when_the_art_is_switched_off(db, lane, sysop):
    from netbbs.net.banner_presets import load_main_menu_banner_preset
    from netbbs.net.main_menu_banner import SLOTS_MODE, main_menu_banner_path, set_main_menu_art_mode

    _keys, preset = _slot_preset_keys()
    main_menu_banner_path(db).write_bytes(load_main_menu_banner_preset(preset))
    set_main_menu_art_mode(db, SLOTS_MODE)  # enabled is still off
    session = FakeSession(["s", "m", "m", "m", "p", " ", " ", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert _visible(_written_text(session)).count("it's switched off. Use [E]nable.") == 2


def test_every_slot_sample_fits_a_sysops_longest_menu(db, sysop):
    from netbbs.net.banner_presets import MAIN_MENU_BANNER_PRESETS, load_main_menu_banner_preset
    from netbbs.net.main_menu import menu_label_key, slot_menu_preview
    from netbbs.rendering import decode_banner_bytes
    from netbbs.rendering.art_slots import layout_menu_slot, parse_slot_art

    samples = [p for p in MAIN_MENU_BANNER_PRESETS if p.mode == "slots"]
    assert len(samples) >= 2
    for preset in samples:
        art = parse_slot_art(decode_banner_bytes(load_main_menu_banner_preset(preset)))
        assert art.problems == (), preset.key
        for level in (None, 0):
            plan = slot_menu_preview(FakeSession(), db, sysop, art, level=level)
            assert plan.text is not None, (preset.key, level, plan.reason)
        # Every optional item at once, with long counts: the longest menu
        # any caller can have (main_menu_entries' full set).
        longest = [
            "[M]essage boards", "[C]hat", "[F]iles", "[G]ames", "C[o]mmunities", "[N]ew scan", "[/] Find",
            "[?] Help", "[D]irectory", "[P]rofile", "[E]-mail (999 unread)", "[H]istory", "P[r]evious callers",
            "[W]ho's online", "S[t]aff list", "[I]nvitations", "[V]erify", "[S]ysOp", "Moder[a]tion (999)",
            "[S]taff", "[L]ogoff",
        ]
        # Items the art draws itself (#929, step 5) stay out of the slot.
        drawn = {key for item in art.items for key in item.keys}
        undrawn = [label for label in longest if menu_label_key(label) not in drawn]
        assert layout_menu_slot(undrawn, art.menu.width, art.menu.height) is not None, preset.key


def test_masthead_gallery_applying_a_slot_preset_makes_it_the_menu(db, lane, sysop):
    from netbbs.net.banner_presets import load_main_menu_banner_preset
    from netbbs.net.main_menu_banner import SLOTS_MODE, main_menu_art_mode, main_menu_banner_path

    keys, preset = _slot_preset_keys()
    session = FakeSession(["s", "m", "m", "m", "g", *keys, "a", "b", "b", "b", "b", "b"])
    session.terminal_height = 60  # every preset on one page, so its number picks it
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "as the main menu" in text
    assert main_menu_art_mode(db) == SLOTS_MODE
    assert main_menu_banner_path(db).read_bytes() == load_main_menu_banner_preset(preset)


def test_masthead_preview_in_slots_mode_shows_both_menus(db, lane, sysop):
    from netbbs.net.banner_presets import load_main_menu_banner_preset
    from netbbs.net.main_menu_banner import SLOTS_MODE, main_menu_banner_path, set_main_menu_art_mode

    _keys, preset = _slot_preset_keys()
    main_menu_banner_path(db).write_bytes(load_main_menu_banner_preset(preset))
    set_main_menu_art_mode(db, SLOTS_MODE)
    session = FakeSession(["s", "m", "m", "m", "p", " ", " ", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "(the main menu as you see it, 1 of 2)" in text
    assert "(the main menu as a level-0 caller sees it, 2 of 2)" in text
    assert text.count("Signed in as") == 2
    # One row even on a terminal that lays out 79 columns (Claude review of
    # #1091): a second row would scroll the art off the top.
    for line in text.splitlines():
        if "of 2)" in line:
            assert len(line.strip()) <= 78, line


# -- masthead filesystem picker (issue #170) ---------------------------------


def test_masthead_from_disk_option_appears_in_the_masthead_menu(db, lane, sysop):
    session = FakeSession(["s", "m", "m", "m", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "rom disk" in _written_text(session)


def test_masthead_from_disk_selecting_and_confirming_loads_and_enables_it(db, lane, sysop, tmp_path):
    from netbbs.net.main_menu_banner import is_main_menu_banner_enabled, main_menu_banner_path

    (tmp_path / "custom.ans").write_bytes(b"MY OWN MASTHEAD")

    session = FakeSession(["s", "m", "m", "m", "f", "0", "1", "a", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Loaded and enabled." in text
    assert is_main_menu_banner_enabled(db) is True
    assert main_menu_banner_path(db).read_bytes() == b"MY OWN MASTHEAD"

    rows = db.connection.execute(
        "SELECT actor_user_id FROM moderation_log WHERE action = 'load_main_menu_banner_from_file'"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["actor_user_id"] == sysop.id


def test_masthead_ctrl_h_shows_where_to_place_the_file(db, lane, sysop):
    from netbbs.net.main_menu_banner import main_menu_banner_path

    session = FakeSession(["s", "m", "m", "m", "\x08", "x", "b", "b", "b", "b", "b"])

    session.terminal_height = 200  # the whole help on one page: this checks what it says
    _run(session, lane, sysop)
    text = _written_text(session)
    _assert_wrapped_token_visible(text, str(main_menu_banner_path(db)), session.terminal_width - 4)
    assert "preview a sample" in text.lower()


# -- door gallery (issue #172 follow-up) -------------------------------------
#
# Unlike the welcome-banner/masthead galleries above, there's nothing to
# "apply" on decline here -- registering a door always goes through the
# real create-door editor (`_door_screen`), so these exercise the picker
# entry point, the details-before-registering step, and one full
# select -> confirm -> save round trip through the real registry.


def test_door_gallery_option_appears_in_the_door_menu(db, lane, sysop):
    session = FakeSession(["c", "d", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "allery" in _written_text(session)


def test_door_gallery_lists_bundled_doors_by_name(db, lane, sysop):
    session = FakeSession(["c", "d", "g", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Retro Trivia" in text
    assert "Voidrunner" in text


def test_door_gallery_selecting_an_entry_shows_details_then_opens_the_editor_directly(db, lane, sysop):
    """Dogfood follow-up: selecting an entry used to show a "Register
    X with these defaults now? [Y/N]" confirmation before opening the
    editor -- copied from the banner galleries' own shape without
    noticing it doesn't fit here (confirming there directly applies the
    change; confirming here only ever opened an editor that already
    requires its own [S]ave). Selecting now goes straight to the
    prefilled editor; backing out of *that* with nothing changed
    discards nothing and loops back to the gallery, same as before."""
    from netbbs.doors import list_doors

    # item 01 on the picker's first page -- catalog order, Retro Trivia.
    # 5 b's to exit cleanly: the editor's own [B]ack (no changes made,
    # so no "discard?" confirmation), then the gallery's own pick_item,
    # then door menu, content menu, admin top.
    session = FakeSession(["c", "d", "g", "0", "1", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Retro Trivia" in text
    assert "Suggested min level: 0" in text
    assert "Interpreter (default, editable next):" in text
    assert "retro_trivia.py" in text
    assert list_doors(db) == []


def test_a_door_registered_from_the_gallery_is_announced_above_the_prompt(db, lane, sysop):
    """Issue #964: the gallery list the registration returns to drew the
    confirmation above its title, so the whole screen started a row down
    until the next redraw. It belongs directly above the prompt."""
    session = FakeSession(["c", "d", "g", "0", "1", "s", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    notice = text.index("Registered door 'Retro Trivia'.")
    # The gallery redrawn after the save: its title comes before the notice,
    # and the prompt directly after it.
    assert text.rindex("Door gallery", 0, notice) > text.rindex("Choice:", 0, notice)
    assert text[notice:].split("\n", 1)[1].startswith("Choice:")


def test_door_gallery_description_is_word_wrapped_to_terminal_width(db, lane, sysop):
    """Dogfood report: a catalog entry's description used to print as a
    single unwrapped line regardless of terminal width. Voidrunner's own
    description (224 chars) is item 02 -- well past FakeSession's 80
    columns, so it must actually be split across multiple lines, each
    of which fits."""
    session = FakeSession(["c", "d", "g", "0", "2", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    # "Voidrunner" also appears once already in the picker's own list row
    # (its name, immediately followed by pick_item's own truncated-not-
    # wrapped description preview on the same line -- a different,
    # already-correct thing) -- rsplit to land on the *last* occurrence,
    # the detail view's own name header, not that list row.
    prefix = text.split("Suggested min level:")[0]
    block = prefix.rsplit("Voidrunner", 1)[1]
    lines = [line for line in block.splitlines() if line.strip()]
    assert len(lines) > 1
    assert all(len(line) <= 80 for line in lines)


@pytest.mark.parametrize('catalog_index', [0, 2])
def test_door_gallery_selecting_and_saving_registers_it(db, lane, sysop, catalog_index):
    import sys

    from netbbs.doors import list_doors
    from netbbs.doors.bundled import BUNDLED_DOORS, resolve_bundled_door_path

    bundled_door = BUNDLED_DOORS[catalog_index]
    resolved_path = resolve_bundled_door_path(bundled_door)
    assert resolved_path is not None  # sanity: this really is installed

    # A bare "s" saves immediately -- every required field (name,
    # executable path) already arrived non-blank via the gallery's own
    # prefill, so no further field edits are needed.
    session = FakeSession(["c", "d", "g", "0", str(catalog_index + 1), "s", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert f"Registered door {bundled_door.name!r}." in text

    doors = list_doors(db)
    assert len(doors) == 1
    assert doors[0].name == bundled_door.name
    assert doors[0].description == bundled_door.description
    assert doors[0].executable_path == sys.executable
    assert doors[0].args == (resolved_path.as_posix(),)
    assert doors[0].min_play_level == bundled_door.suggested_min_play_level


def test_door_gallery_reports_no_bundled_doors_when_none_are_found_on_disk(db, lane, sysop, monkeypatch):
    monkeypatch.setattr("netbbs.net.admin_doors.available_bundled_doors", lambda: [])
    session = FakeSession(["c", "d", "g", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "No bundled doors found" in _written_text(session)


# -- door gallery: re-selecting an already-registered entry (dogfood report)
#
# `name` has a real UNIQUE constraint (registry.py), so saving without
# also renaming would already fail with "name already in use" -- but
# silently handing back the exact same default name let a SysOp stumble
# into that (or worse, into accidentally renaming while editing
# something unrelated) rather than being asked what was actually meant.
# Registering the same underlying script more than once is a legitimate
# thing to want (the same game bound to a different Community, a
# different tick rate) -- this surfaces the collision and asks.


def test_door_gallery_reselecting_a_registered_entry_offers_a_choice(db, lane, sysop):
    from netbbs.doors import create_door

    create_door(db, "Retro Trivia", "/usr/bin/python3", creator=sysop)

    session = FakeSession(["c", "d", "g", "0", "1", "b", "b", "b", "b", "b"])  # [B]ack at the name collision
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "'Retro Trivia' is already registered as a door." in text
    assert "ew instance" in text
    assert "dit the existing one" in text
    from netbbs.rendering.ansi import strip_ansi
    assert "dit the existing one  [B]ack" in strip_ansi(text)  # [B]ack, not [C]ancel (issue #1158)


def test_door_gallery_reselecting_and_cancelling_leaves_the_registry_untouched(db, lane, sysop):
    from netbbs.doors import create_door, list_doors

    create_door(db, "Retro Trivia", "/usr/bin/python3", creator=sysop)

    session = FakeSession(["c", "d", "g", "0", "1", "b", "b", "b", "b", "b"])  # [B]ack at the name collision
    _run(session, lane, sysop)
    doors = list_doors(db)
    assert len(doors) == 1
    assert doors[0].executable_path == "/usr/bin/python3"  # untouched


def test_door_gallery_reselecting_and_editing_opens_the_existing_doors_own_detail_screen(db, lane, sysop):
    from netbbs.doors import create_door

    create_door(db, "Retro Trivia", "/usr/bin/python3", creator=sysop)

    # "e" jumps straight into the existing door's own detail screen
    # (not the gallery's prefill editor) -- "b" backs out of that,
    # landing back in the gallery's own picker.
    session = FakeSession(["c", "d", "g", "0", "1", "e", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Executable path: /usr/bin/python3" in _normalized_visible(text)


def test_door_gallery_reselecting_and_choosing_new_registers_a_second_instance(db, lane, sysop):
    from netbbs.doors import create_door, list_doors

    create_door(db, "Retro Trivia", "/usr/bin/python3", creator=sysop)

    # "n" (new instance), typed name, then a bare "s" saves.
    session = FakeSession(["c", "d", "g", "0", "1", "n", "Retro Trivia (Universe 2)\r", "s", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    doors = list_doors(db)
    names = {d.name for d in doors}
    assert names == {"Retro Trivia", "Retro Trivia (Universe 2)"}


def test_door_gallery_reselecting_new_instance_with_a_blank_name_cancels(db, lane, sysop):
    from netbbs.doors import create_door, list_doors

    create_door(db, "Retro Trivia", "/usr/bin/python3", creator=sysop)

    session = FakeSession(["c", "d", "g", "0", "1", "n", "\r", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    doors = list_doors(db)
    assert len(doors) == 1  # nothing new registered


# -- door filesystem picker: a SysOp's own scripts (locked design shared
# with issue #170's welcome-banner/masthead picker, applied to
# netbbs.doors.custom_doors_dir instead) -----------------------------------


def test_door_from_disk_option_appears_in_the_door_menu(db, lane, sysop):
    session = FakeSession(["c", "d", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "rom disk" in _written_text(session)


def test_door_from_disk_with_no_directory_shows_an_empty_state_message(db, lane, sysop):
    session = FakeSession(["c", "d", "f", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "No files found in" in text
    assert "doors" in text


def test_door_from_disk_lists_files_in_the_custom_doors_directory(db, lane, sysop):
    from netbbs.doors import custom_doors_dir

    directory = custom_doors_dir(db)
    directory.mkdir(parents=True)
    (directory / "mydoor.py").write_bytes(b"# a SysOp's own door script\n")

    session = FakeSession(["c", "d", "f", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "mydoor.py" in _written_text(session)


def test_door_from_disk_selecting_and_saving_registers_it_with_the_files_stem_as_name(db, lane, sysop):
    import sys

    from netbbs.doors import custom_doors_dir, list_doors

    directory = custom_doors_dir(db)
    directory.mkdir(parents=True)
    (directory / "mydoor.py").write_bytes(b"# a SysOp's own door script\n")

    # A bare "s" saves immediately -- name (the file's own stem) and
    # executable path both already arrived non-blank via the prefill.
    session = FakeSession(["c", "d", "f", "0", "1", "s", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Registered door 'mydoor'." in text

    doors = list_doors(db)
    assert len(doors) == 1
    assert doors[0].name == "mydoor"
    assert doors[0].description is None
    assert doors[0].executable_path == sys.executable
    assert doors[0].args == ((directory / "mydoor.py").as_posix(),)
    assert doors[0].min_play_level == 0


def test_door_from_disk_reselecting_a_registered_entry_offers_a_choice(db, lane, sysop):
    """Reuses the same _resolve_door_name_collision helper the gallery
    itself uses -- see that block's own tests for full coverage of the
    three choices; this just confirms it's actually wired in here too."""
    from netbbs.doors import create_door, custom_doors_dir, list_doors

    directory = custom_doors_dir(db)
    directory.mkdir(parents=True)
    (directory / "mydoor.py").write_bytes(b"# a SysOp's own door script\n")
    create_door(db, "mydoor", "/usr/bin/python3", creator=sysop)

    session = FakeSession(["c", "d", "f", "0", "1", "b", "b", "b", "b", "b"])  # [B]ack at the name collision
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "'mydoor' is already registered as a door." in text
    assert len(list_doors(db)) == 1  # cancelled, nothing added


def test_door_detail_screen_word_wraps_a_long_description(db, lane, sysop):
    """Dogfood report: a registered door's own description used to print
    as a single unwrapped line on the detail screen too, regardless of
    terminal width."""
    from netbbs.doors import create_door

    long_description = (
        "A genuinely long, free-text description a SysOp might write about "
        "their own door, well past eighty columns on any ordinary terminal, "
        "written specifically to prove it gets wrapped instead of running "
        "off the edge of the screen as one continuous line."
    )
    create_door(db, "Longdesc", "/usr/bin/python3", description=long_description, creator=sysop)

    session = FakeSession(["c", "d", "l", "0", "1", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    block = text.split("Description:")[1].split("Executable:")[0]
    lines = [line for line in block.splitlines() if line.strip()]
    assert len(lines) > 1
    assert all(len(line) <= 80 for line in lines)


# -- node colors (issue #162) ------------------------------------------------


def test_colors_option_appears_in_the_system_submenu(db, lane, sysop):
    session = FakeSession(["s", "b", "b"])
    _run(session, lane, sysop)
    assert "olors" in _written_text(session)


# -- node name (dogfood-caught gap: set_node_display_name had zero call
# sites anywhere -- only ever reachable by calling it directly) ------------


def test_node_name_option_appears_in_the_system_submenu(db, lane, sysop):
    session = FakeSession(["s", "b", "b"])
    _run(session, lane, sysop)
    assert "ode name" in _written_text(session)


def test_node_name_screen_shows_the_current_name(db, lane, sysop):
    session = FakeSession(["s", "n", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Name: NetBBS Gradient:" in _normalized_visible(_written_text(session))


def test_node_name_screen_shows_solid_by_default(db, lane, sysop):
    session = FakeSession(["s", "n", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "solid (no gradient)" in _written_text(session)


def test_node_name_blank_entry_leaves_it_unchanged(db, lane, sysop):
    from netbbs.config import get_node_display_name

    session = FakeSession(["s", "n", "n", "", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "No change." in _written_text(session)
    assert get_node_display_name(db) == "NetBBS"


def test_node_name_setting_a_new_name_persists_it(db, lane, sysop):
    from netbbs.config import get_node_display_name

    session = FakeSession(["s", "n", "n", "My Cool BBS", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Node name set to 'My Cool BBS'." in _written_text(session)
    assert get_node_display_name(db) == "My Cool BBS"


def test_node_name_that_reads_like_a_known_node_is_set_with_a_warning(db, lane, sysop, tmp_path):
    # Issue #900: warned, not refused.
    from netbbs.config import get_node_display_name
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.protocol import LinkNode
    from netbbs.link.store import save_peer

    node = LinkNode(identity=bootstrap_node_identity(tmp_path / "outbound"))
    save_peer(db, node.handle_hello(node.build_hello(
        addresses=None, outgoing_only=True, created_at="2026-09-29T00:00:00+00:00",
        friendly_name="OutBound", canonical_dns_name="outbound.example.org",
    )))
    session = FakeSession(["s", "n", "n", "0ut Bound", "b", "b", "b"])
    _run(session, lane, sysop)
    written = _normalized_visible(_written_text(session))
    assert "Node name set to '0ut Bound', which reads like OutBound · outbound.example.org." in written
    assert get_node_display_name(db) == "0ut Bound"


def test_node_name_rejects_a_name_over_the_length_limit(db, lane, sysop):
    from netbbs.config import MAX_NODE_DISPLAY_NAME_LENGTH, get_node_display_name

    too_long = "x" * (MAX_NODE_DISPLAY_NAME_LENGTH + 1)
    session = FakeSession(["s", "n", "n", too_long, "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "cannot exceed" in text
    assert get_node_display_name(db) == "NetBBS"  # unchanged


def test_node_name_change_is_audit_logged(db, lane, sysop):
    session = FakeSession(["s", "n", "n", "My Cool BBS", "b", "b", "b"])
    _run(session, lane, sysop)

    rows = db.connection.execute(
        "SELECT actor_user_id, detail FROM moderation_log WHERE action = 'set_node_display_name'"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["actor_user_id"] == sysop.id
    assert "My Cool BBS" in rows[0]["detail"]


def test_node_name_menu_invalid_key_is_rejected(db, lane, sysop):
    session = FakeSession(["s", "n", "z", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "\b \b\a" in session.written


def test_node_name_gradient_option_appears_in_the_node_name_menu(db, lane, sysop):
    session = FakeSession(["s", "n", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "radient" in _written_text(session)


def test_node_name_gradient_lists_every_preset(db, lane, sysop):
    from netbbs.rendering.gradient import GRADIENTS

    session = FakeSession(["s", "n", "g", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "solid" in text
    for name in GRADIENTS:
        assert name in text


def test_node_name_gradient_can_be_set_and_persists(db, lane, sysop):
    from netbbs.net.node_theme import node_name_gradient_override
    from netbbs.rendering.gradient import GRADIENTS

    index = 1 + sorted(GRADIENTS).index("rainbow")
    session = FakeSession(["s", "n", "g", str(index), "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Node name gradient set to 'rainbow'." in _written_text(session)
    assert node_name_gradient_override(db) == "rainbow"


def test_node_name_gradient_can_be_cleared_back_to_solid(db, lane, sysop):
    from netbbs.net.node_theme import node_name_gradient_override, set_node_name_gradient_override

    set_node_name_gradient_override(db, "gold")
    session = FakeSession(["s", "n", "g", "0", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Node name gradient set to 'solid'." in _written_text(session)
    assert node_name_gradient_override(db) is None


def test_node_name_gradient_back_makes_no_change(db, lane, sysop):
    from netbbs.net.node_theme import node_name_gradient_override

    # The previewed list is the picker (issue #282): [B]ack leaves it.
    session = FakeSession(["s", "n", "g", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "gradient set to" not in _written_text(session)
    assert node_name_gradient_override(db) is None


def test_node_name_gradient_invalid_choice_makes_no_change(db, lane, sysop):
    from netbbs.net.node_theme import node_name_gradient_override

    # An out-of-range digit is rejected in place; [B]ack then leaves.
    session = FakeSession(["s", "n", "g", "9", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "gradient set to" not in _written_text(session)
    assert node_name_gradient_override(db) is None


def test_node_name_gradient_change_is_audit_logged(db, lane, sysop):
    from netbbs.rendering.gradient import GRADIENTS

    index = 1 + sorted(GRADIENTS).index("blue")
    session = FakeSession(["s", "n", "g", str(index), "b", "b", "b"])
    _run(session, lane, sysop)

    rows = db.connection.execute(
        "SELECT actor_user_id, detail FROM moderation_log WHERE action = 'set_node_name_gradient'"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["actor_user_id"] == sysop.id
    assert "blue" in rows[0]["detail"]


# -- banners & mastheads reorg (issue #178) ------------------------------


def test_banners_option_appears_in_the_banners_and_mastheads_menu(db, lane, sysop):
    session = FakeSession(["s", "m", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "anners" in _written_text(session)


def test_banners_menu_lists_all_four(db, lane, sysop):
    session = FakeSession(["s", "m", "s", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "elcome banner" in text
    assert "ogoff banner" in text
    assert "re-signup" in text
    assert "ter signup" in text


# -- logoff banner ------------------------------------------------------


def test_logoff_banner_enable_with_no_file_present_shows_friendly_error(db, lane, sysop):
    from netbbs.net.logoff_banner import is_logoff_banner_enabled

    session = FakeSession(["s", "m", "s", "l", "e", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "No banner file found" in _written_text(session)
    assert is_logoff_banner_enabled(db) is False


def test_logoff_banner_enable_with_oversized_file_shows_friendly_error(db, lane, sysop):
    from netbbs.net.logoff_banner import MAX_LOGOFF_BANNER_SIZE_BYTES, logoff_banner_path

    logoff_banner_path(db).write_bytes(b"x" * (MAX_LOGOFF_BANNER_SIZE_BYTES + 1))
    session = FakeSession(["s", "m", "s", "l", "e", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _normalized_visible(_written_text(session))
    assert "over the" in text and "byte limit" in text


def test_logoff_banner_enable_with_valid_file_succeeds_and_is_audit_logged(db, lane, sysop):
    from netbbs.net.logoff_banner import is_logoff_banner_enabled, logoff_banner_path

    logoff_banner_path(db).write_bytes(b"MY CUSTOM LOGOFF BANNER")
    session = FakeSession(["s", "m", "s", "l", "e", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Logoff banner enabled" in _written_text(session)
    assert is_logoff_banner_enabled(db) is True

    rows = db.connection.execute(
        "SELECT actor_user_id FROM moderation_log WHERE action = 'enable_logoff_banner'"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["actor_user_id"] == sysop.id


def test_logoff_banner_disable_reverts_flag_without_deleting_file(db, lane, sysop):
    from netbbs.net.logoff_banner import is_logoff_banner_enabled, logoff_banner_path, set_logoff_banner_enabled

    logoff_banner_path(db).write_bytes(b"MY CUSTOM LOGOFF BANNER")
    set_logoff_banner_enabled(db, True)

    session = FakeSession(["s", "m", "s", "l", "d", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "disabled" in _written_text(session).lower()
    assert is_logoff_banner_enabled(db) is False
    assert logoff_banner_path(db).read_bytes() == b"MY CUSTOM LOGOFF BANNER"


def test_logoff_banner_preview_shows_resolved_content(db, lane, sysop):
    from netbbs.net.logoff_banner import logoff_banner_path, set_logoff_banner_enabled

    logoff_banner_path(db).write_bytes(b"MY DISTINCTIVE LOGOFF TEXT")
    set_logoff_banner_enabled(db, True)

    session = FakeSession(["s", "m", "s", "l", "p", "x", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "MY DISTINCTIVE LOGOFF TEXT" in _written_text(session)


def test_logoff_banner_preview_when_disabled_says_no_banner(db, lane, sysop):
    session = FakeSession(["s", "m", "s", "l", "p", "x", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "(Nothing saved yet: callers see no banner.)" in text
    assert "enabled=" not in text


def test_logoff_banner_edit_round_trips_into_logoff_banner_path(db, lane, sysop):
    from netbbs.net.logoff_banner import logoff_banner_path
    from netbbs.rendering.ansi_art import decode_ansi_bytes
    from netbbs.rendering.ansi_parse import parse_ansi_into_buffer
    from netbbs.rendering.screen_buffer import ScreenBuffer

    session = FakeSession(["s", "m", "s", "l", "o", "A", "CTRL+O", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Saved" in _written_text(session)

    saved = logoff_banner_path(db)
    assert saved.exists()
    buf = ScreenBuffer(80, 24)
    parse_ansi_into_buffer(decode_ansi_bytes(saved.read_bytes()), buf)
    assert buf.get_cell(0, 0).char == "A"

    rows = db.connection.execute(
        "SELECT actor_user_id FROM moderation_log WHERE action = 'edit_logoff_banner'"
    ).fetchall()
    assert len(rows) == 1


def test_logoff_banner_gallery_applies_a_bundled_preset(db, lane, sysop):
    from netbbs.net.banner_presets import LOGOFF_BANNER_PRESETS, load_logoff_banner_preset
    from netbbs.net.logoff_banner import is_logoff_banner_enabled, logoff_banner_path

    session = FakeSession(["s", "m", "s", "l", "g", "0", "1", "a", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Applied and enabled." in text
    assert "Neon Sunset / Carrier Down" in text
    assert is_logoff_banner_enabled(db) is True
    assert logoff_banner_path(db).read_bytes() == load_logoff_banner_preset(LOGOFF_BANNER_PRESETS[0])


def test_logoff_banner_from_disk_loads_and_enables_a_local_file(db, lane, sysop, tmp_path):
    from netbbs.net.logoff_banner import is_logoff_banner_enabled, logoff_banner_path

    (tmp_path / "custom.ans").write_bytes(b"MY OWN LOGOFF ART")

    session = FakeSession(["s", "m", "s", "l", "f", "0", "1", "a", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Loaded and enabled." in text
    assert is_logoff_banner_enabled(db) is True
    assert logoff_banner_path(db).read_bytes() == b"MY OWN LOGOFF ART"


def test_logoff_banner_ctrl_h_shows_where_to_place_the_file(db, lane, sysop):
    from netbbs.net.logoff_banner import logoff_banner_path

    # This screen dispatches on a plain read_key() (not the structured
    # read_editor_key() path), so Ctrl-H arrives as the literal HELP_KEY
    # control character, not the "CTRL+H" sentinel string.
    session = FakeSession(["s", "m", "s", "l", "\x08", "x", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    _assert_wrapped_token_visible(text, str(logoff_banner_path(db)), session.terminal_width - 4)
    assert "preview a sample" in text.lower()


# -- new-account banner (before signup) ----------------------------------


def test_new_account_banner_before_enable_with_valid_file_succeeds(db, lane, sysop):
    from netbbs.net.new_account_banner_before import (
        is_new_account_banner_before_enabled,
        new_account_banner_before_path,
    )

    new_account_banner_before_path(db).write_bytes(b"MY CUSTOM SIGNUP BANNER")
    session = FakeSession(["s", "m", "s", "p", "e", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "New-account (before) banner enabled" in _written_text(session)
    assert is_new_account_banner_before_enabled(db) is True

    rows = db.connection.execute(
        "SELECT actor_user_id FROM moderation_log WHERE action = 'enable_new_account_banner_before'"
    ).fetchall()
    assert len(rows) == 1


def test_new_account_banner_before_disable_reverts_flag_without_deleting_file(db, lane, sysop):
    from netbbs.net.new_account_banner_before import (
        is_new_account_banner_before_enabled,
        new_account_banner_before_path,
        set_new_account_banner_before_enabled,
    )

    new_account_banner_before_path(db).write_bytes(b"MY CUSTOM SIGNUP BANNER")
    set_new_account_banner_before_enabled(db, True)

    session = FakeSession(["s", "m", "s", "p", "d", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert is_new_account_banner_before_enabled(db) is False
    assert new_account_banner_before_path(db).read_bytes() == b"MY CUSTOM SIGNUP BANNER"


def test_new_account_banner_before_preview_shows_resolved_content(db, lane, sysop):
    from netbbs.net.new_account_banner_before import (
        new_account_banner_before_path,
        set_new_account_banner_before_enabled,
    )

    new_account_banner_before_path(db).write_bytes(b"DISTINCTIVE SIGNUP TEXT")
    set_new_account_banner_before_enabled(db, True)

    session = FakeSession(["s", "m", "s", "p", "p", "x", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "DISTINCTIVE SIGNUP TEXT" in _written_text(session)


def test_new_account_banner_before_gallery_applies_a_bundled_preset(db, lane, sysop):
    from netbbs.net.banner_presets import (
        NEW_ACCOUNT_BANNER_BEFORE_PRESETS,
        load_new_account_banner_before_preset,
    )
    from netbbs.net.new_account_banner_before import (
        is_new_account_banner_before_enabled,
        new_account_banner_before_path,
    )

    session = FakeSession(["s", "m", "s", "p", "g", "0", "1", "a", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Applied and enabled." in text
    assert "Aurora Identity Gate / Violet-Emerald" in text
    assert is_new_account_banner_before_enabled(db) is True
    assert new_account_banner_before_path(db).read_bytes() == load_new_account_banner_before_preset(
        NEW_ACCOUNT_BANNER_BEFORE_PRESETS[0]
    )


def test_new_account_banner_before_from_disk_loads_and_enables_a_local_file(db, lane, sysop, tmp_path):
    from netbbs.net.new_account_banner_before import (
        is_new_account_banner_before_enabled,
        new_account_banner_before_path,
    )

    (tmp_path / "custom.ans").write_bytes(b"MY OWN SIGNUP ART")

    session = FakeSession(["s", "m", "s", "p", "f", "0", "1", "a", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Loaded and enabled." in text
    assert is_new_account_banner_before_enabled(db) is True
    assert new_account_banner_before_path(db).read_bytes() == b"MY OWN SIGNUP ART"


# -- new-account banner (after signup) -----------------------------------


def test_new_account_banner_after_enable_with_valid_file_succeeds(db, lane, sysop):
    from netbbs.net.new_account_banner_after import (
        is_new_account_banner_after_enabled,
        new_account_banner_after_path,
    )

    new_account_banner_after_path(db).write_bytes(b"MY CUSTOM WELCOME BANNER")
    session = FakeSession(["s", "m", "s", "a", "e", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "New-account (after) banner enabled" in _written_text(session)
    assert is_new_account_banner_after_enabled(db) is True

    rows = db.connection.execute(
        "SELECT actor_user_id FROM moderation_log WHERE action = 'enable_new_account_banner_after'"
    ).fetchall()
    assert len(rows) == 1


def test_new_account_banner_after_disable_reverts_flag_without_deleting_file(db, lane, sysop):
    from netbbs.net.new_account_banner_after import (
        is_new_account_banner_after_enabled,
        new_account_banner_after_path,
        set_new_account_banner_after_enabled,
    )

    new_account_banner_after_path(db).write_bytes(b"MY CUSTOM WELCOME BANNER")
    set_new_account_banner_after_enabled(db, True)

    session = FakeSession(["s", "m", "s", "a", "d", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert is_new_account_banner_after_enabled(db) is False
    assert new_account_banner_after_path(db).read_bytes() == b"MY CUSTOM WELCOME BANNER"


def test_new_account_banner_after_preview_shows_resolved_content(db, lane, sysop):
    from netbbs.net.new_account_banner_after import (
        new_account_banner_after_path,
        set_new_account_banner_after_enabled,
    )

    new_account_banner_after_path(db).write_bytes(b"DISTINCTIVE WELCOME TEXT")
    set_new_account_banner_after_enabled(db, True)

    session = FakeSession(["s", "m", "s", "a", "p", "x", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "DISTINCTIVE WELCOME TEXT" in _written_text(session)


def test_new_account_banner_after_gallery_applies_a_bundled_preset(db, lane, sysop):
    from netbbs.net.banner_presets import (
        NEW_ACCOUNT_BANNER_AFTER_PRESETS,
        load_new_account_banner_after_preset,
    )
    from netbbs.net.new_account_banner_after import (
        is_new_account_banner_after_enabled,
        new_account_banner_after_path,
    )

    session = FakeSession(["s", "m", "s", "a", "g", "0", "1", "a", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Applied and enabled." in text
    assert "Identity Ignition / Solar Gold" in text
    assert is_new_account_banner_after_enabled(db) is True
    assert new_account_banner_after_path(db).read_bytes() == load_new_account_banner_after_preset(
        NEW_ACCOUNT_BANNER_AFTER_PRESETS[0]
    )


def test_new_account_banner_after_from_disk_loads_and_enables_a_local_file(db, lane, sysop, tmp_path):
    from netbbs.net.new_account_banner_after import (
        is_new_account_banner_after_enabled,
        new_account_banner_after_path,
    )

    (tmp_path / "custom.ans").write_bytes(b"MY OWN WELCOME ART")

    session = FakeSession(["s", "m", "s", "a", "f", "0", "1", "a", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Loaded and enabled." in text
    assert is_new_account_banner_after_enabled(db) is True
    assert new_account_banner_after_path(db).read_bytes() == b"MY OWN WELCOME ART"


# -- mastheads submenu (issue #178) ---------------------------------------


def test_mastheads_option_appears_in_the_banners_and_mastheads_menu(db, lane, sysop):
    session = FakeSession(["s", "m", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "astheads" in _written_text(session)


def test_mastheads_menu_lists_all_four(db, lane, sysop):
    session = FakeSession(["s", "m", "m", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "ain menu" in text
    assert "ard list" in text
    assert "ile areas" in text
    assert "hat channels" in text


# -- board list masthead --------------------------------------------------


def test_board_list_masthead_enable_with_no_file_present_shows_friendly_error(db, lane, sysop):
    from netbbs.net.board_list_banner import is_board_list_banner_enabled

    session = FakeSession(["s", "m", "m", "d", "e", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "No masthead file found" in _written_text(session)
    assert is_board_list_banner_enabled(db) is False


def test_board_list_masthead_enable_with_oversized_file_shows_friendly_error(db, lane, sysop):
    from netbbs.net.board_list_banner import MAX_BOARD_LIST_BANNER_SIZE_BYTES, board_list_banner_path

    board_list_banner_path(db).write_bytes(b"x" * (MAX_BOARD_LIST_BANNER_SIZE_BYTES + 1))
    session = FakeSession(["s", "m", "m", "d", "e", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    normalized = _normalized_visible(text)
    assert "over the" in normalized and "byte limit" in normalized


def test_board_list_masthead_enable_with_valid_file_succeeds_and_is_audit_logged(db, lane, sysop):
    from netbbs.net.board_list_banner import board_list_banner_path, is_board_list_banner_enabled

    board_list_banner_path(db).write_bytes(b"MY CUSTOM BOARD MASTHEAD")
    session = FakeSession(["s", "m", "m", "d", "e", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Board list masthead enabled" in _written_text(session)
    assert is_board_list_banner_enabled(db) is True

    rows = db.connection.execute(
        "SELECT actor_user_id FROM moderation_log WHERE action = 'enable_board_list_banner'"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["actor_user_id"] == sysop.id


def test_board_list_masthead_disable_reverts_flag_without_deleting_file(db, lane, sysop):
    from netbbs.net.board_list_banner import (
        board_list_banner_path,
        is_board_list_banner_enabled,
        set_board_list_banner_enabled,
    )

    board_list_banner_path(db).write_bytes(b"MY CUSTOM BOARD MASTHEAD")
    set_board_list_banner_enabled(db, True)

    session = FakeSession(["s", "m", "m", "d", "d", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert is_board_list_banner_enabled(db) is False
    assert board_list_banner_path(db).read_bytes() == b"MY CUSTOM BOARD MASTHEAD"


def test_board_list_masthead_preview_shows_resolved_content(db, lane, sysop):
    from netbbs.net.board_list_banner import board_list_banner_path, set_board_list_banner_enabled

    board_list_banner_path(db).write_bytes(b"DISTINCTIVE BOARD TEXT")
    set_board_list_banner_enabled(db, True)

    session = FakeSession(["s", "m", "m", "d", "p", "x", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "DISTINCTIVE BOARD TEXT" in _written_text(session)


def test_board_list_masthead_edit_round_trips_into_board_list_banner_path(db, lane, sysop):
    from netbbs.net.board_list_banner import board_list_banner_path
    from netbbs.rendering.ansi_art import decode_ansi_bytes
    from netbbs.rendering.ansi_parse import parse_ansi_into_buffer
    from netbbs.rendering.screen_buffer import ScreenBuffer

    session = FakeSession(["s", "m", "m", "d", "o", "A", "CTRL+O", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Saved" in _written_text(session)

    saved = board_list_banner_path(db)
    assert saved.exists()
    buf = ScreenBuffer(80, 24)
    parse_ansi_into_buffer(decode_ansi_bytes(saved.read_bytes()), buf)
    assert buf.get_cell(0, 0).char == "A"

    rows = db.connection.execute(
        "SELECT actor_user_id FROM moderation_log WHERE action = 'edit_board_list_banner'"
    ).fetchall()
    assert len(rows) == 1


def test_board_list_masthead_gallery_applies_a_bundled_preset(db, lane, sysop):
    from netbbs.net.banner_presets import BOARD_LIST_MASTHEAD_PRESETS, load_board_list_masthead_preset
    from netbbs.net.board_list_banner import board_list_banner_path, is_board_list_banner_enabled

    session = FakeSession(["s", "m", "m", "d", "g", "0", "1", "a", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Applied and enabled." in text
    assert "Constellation Exchange / Violet-Emerald" in text
    assert is_board_list_banner_enabled(db) is True
    assert board_list_banner_path(db).read_bytes() == load_board_list_masthead_preset(
        BOARD_LIST_MASTHEAD_PRESETS[0]
    )


def test_board_list_masthead_from_disk_loads_and_enables_a_local_file(db, lane, sysop, tmp_path):
    from netbbs.net.board_list_banner import board_list_banner_path, is_board_list_banner_enabled

    (tmp_path / "custom.ans").write_bytes(b"MY OWN BOARD ART")

    session = FakeSession(["s", "m", "m", "d", "f", "0", "1", "a", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Loaded and enabled." in text
    assert is_board_list_banner_enabled(db) is True
    assert board_list_banner_path(db).read_bytes() == b"MY OWN BOARD ART"


def test_board_list_masthead_ctrl_h_shows_where_to_place_the_file(db, lane, sysop):
    from netbbs.net.board_list_banner import board_list_banner_path

    session = FakeSession(["s", "m", "m", "d", "\x08", "x", "b", "b", "b", "b", "b"])

    session.terminal_height = 200  # the whole help on one page: this checks what it says
    _run(session, lane, sysop)
    text = _written_text(session)
    _assert_wrapped_token_visible(text, str(board_list_banner_path(db)), session.terminal_width - 4)
    assert "preview a sample" in text.lower()


# -- file area masthead ----------------------------------------------------


def test_file_area_masthead_enable_with_valid_file_succeeds(db, lane, sysop):
    from netbbs.net.file_area_banner import file_area_banner_path, is_file_area_banner_enabled

    file_area_banner_path(db).write_bytes(b"MY CUSTOM FILE AREA MASTHEAD")
    session = FakeSession(["s", "m", "m", "f", "e", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "File area masthead enabled" in _written_text(session)
    assert is_file_area_banner_enabled(db) is True

    rows = db.connection.execute(
        "SELECT actor_user_id FROM moderation_log WHERE action = 'enable_file_area_banner'"
    ).fetchall()
    assert len(rows) == 1


def test_file_area_masthead_disable_reverts_flag_without_deleting_file(db, lane, sysop):
    from netbbs.net.file_area_banner import (
        file_area_banner_path,
        is_file_area_banner_enabled,
        set_file_area_banner_enabled,
    )

    file_area_banner_path(db).write_bytes(b"MY CUSTOM FILE AREA MASTHEAD")
    set_file_area_banner_enabled(db, True)

    session = FakeSession(["s", "m", "m", "f", "d", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert is_file_area_banner_enabled(db) is False
    assert file_area_banner_path(db).read_bytes() == b"MY CUSTOM FILE AREA MASTHEAD"


def test_file_area_masthead_preview_shows_resolved_content(db, lane, sysop):
    from netbbs.net.file_area_banner import file_area_banner_path, set_file_area_banner_enabled

    file_area_banner_path(db).write_bytes(b"DISTINCTIVE FILE AREA TEXT")
    set_file_area_banner_enabled(db, True)

    session = FakeSession(["s", "m", "m", "f", "p", "x", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "DISTINCTIVE FILE AREA TEXT" in _written_text(session)


def test_file_area_masthead_gallery_applies_a_bundled_preset(db, lane, sysop):
    from netbbs.net.banner_presets import FILE_AREA_MASTHEAD_PRESETS, load_file_area_masthead_preset
    from netbbs.net.file_area_banner import file_area_banner_path, is_file_area_banner_enabled

    session = FakeSession(["s", "m", "m", "f", "g", "0", "1", "a", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Applied and enabled." in text
    assert "Abyssal Archive / Sapphire-Teal" in text
    assert is_file_area_banner_enabled(db) is True
    assert file_area_banner_path(db).read_bytes() == load_file_area_masthead_preset(
        FILE_AREA_MASTHEAD_PRESETS[0]
    )


def test_file_area_masthead_from_disk_loads_and_enables_a_local_file(db, lane, sysop, tmp_path):
    from netbbs.net.file_area_banner import file_area_banner_path, is_file_area_banner_enabled

    (tmp_path / "custom.ans").write_bytes(b"MY OWN FILE AREA ART")

    session = FakeSession(["s", "m", "m", "f", "f", "0", "1", "a", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Loaded and enabled." in text
    assert is_file_area_banner_enabled(db) is True
    assert file_area_banner_path(db).read_bytes() == b"MY OWN FILE AREA ART"


# -- chat channel picker masthead -------------------------------------------


def test_chat_channel_picker_masthead_enable_with_valid_file_succeeds(db, lane, sysop):
    from netbbs.net.chat_channel_picker_banner import (
        chat_channel_picker_banner_path,
        is_chat_channel_picker_banner_enabled,
    )

    chat_channel_picker_banner_path(db).write_bytes(b"MY CUSTOM CHANNEL MASTHEAD")
    session = FakeSession(["s", "m", "m", "c", "e", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Chat channel picker masthead enabled" in _written_text(session)
    assert is_chat_channel_picker_banner_enabled(db) is True

    rows = db.connection.execute(
        "SELECT actor_user_id FROM moderation_log WHERE action = 'enable_chat_channel_picker_banner'"
    ).fetchall()
    assert len(rows) == 1


def test_chat_channel_picker_masthead_disable_reverts_flag_without_deleting_file(db, lane, sysop):
    from netbbs.net.chat_channel_picker_banner import (
        chat_channel_picker_banner_path,
        is_chat_channel_picker_banner_enabled,
        set_chat_channel_picker_banner_enabled,
    )

    chat_channel_picker_banner_path(db).write_bytes(b"MY CUSTOM CHANNEL MASTHEAD")
    set_chat_channel_picker_banner_enabled(db, True)

    session = FakeSession(["s", "m", "m", "c", "d", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert is_chat_channel_picker_banner_enabled(db) is False
    assert chat_channel_picker_banner_path(db).read_bytes() == b"MY CUSTOM CHANNEL MASTHEAD"


def test_chat_channel_picker_masthead_preview_shows_resolved_content(db, lane, sysop):
    from netbbs.net.chat_channel_picker_banner import (
        chat_channel_picker_banner_path,
        set_chat_channel_picker_banner_enabled,
    )

    chat_channel_picker_banner_path(db).write_bytes(b"DISTINCTIVE CHANNEL TEXT")
    set_chat_channel_picker_banner_enabled(db, True)

    session = FakeSession(["s", "m", "m", "c", "p", "x", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "DISTINCTIVE CHANNEL TEXT" in _written_text(session)


def test_chat_channel_picker_masthead_gallery_applies_a_bundled_preset(db, lane, sysop):
    from netbbs.net.banner_presets import (
        CHAT_CHANNEL_PICKER_MASTHEAD_PRESETS,
        load_chat_channel_picker_masthead_preset,
    )
    from netbbs.net.chat_channel_picker_banner import (
        chat_channel_picker_banner_path,
        is_chat_channel_picker_banner_enabled,
    )

    session = FakeSession(["s", "m", "m", "c", "g", "0", "1", "a", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Applied and enabled." in text
    assert "Neon Voiceprint / Magenta-Cyan" in text
    assert is_chat_channel_picker_banner_enabled(db) is True
    assert chat_channel_picker_banner_path(db).read_bytes() == load_chat_channel_picker_masthead_preset(
        CHAT_CHANNEL_PICKER_MASTHEAD_PRESETS[0]
    )


def test_chat_channel_picker_masthead_from_disk_loads_and_enables_a_local_file(db, lane, sysop, tmp_path):
    from netbbs.net.chat_channel_picker_banner import (
        chat_channel_picker_banner_path,
        is_chat_channel_picker_banner_enabled,
    )

    (tmp_path / "custom.ans").write_bytes(b"MY OWN CHANNEL ART")

    session = FakeSession(["s", "m", "m", "c", "f", "0", "1", "a", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Loaded and enabled." in text
    assert is_chat_channel_picker_banner_enabled(db) is True
    assert chat_channel_picker_banner_path(db).read_bytes() == b"MY OWN CHANNEL ART"


def test_chat_channel_picker_masthead_ctrl_h_shows_where_to_place_the_file(db, lane, sysop):
    from netbbs.net.chat_channel_picker_banner import chat_channel_picker_banner_path

    session = FakeSession(["s", "m", "m", "c", "\x08", "x", "b", "b", "b", "b", "b"])

    session.terminal_height = 200  # the whole help on one page: this checks what it says
    _run(session, lane, sysop)
    text = _written_text(session)
    _assert_wrapped_token_visible(
        text, str(chat_channel_picker_banner_path(db)), session.terminal_width - 4
    )
    assert "preview a sample" in text.lower()


def test_theme_colors_menu_shows_default_status_for_all_three_slots(db, lane, sysop):
    session = FakeSession(["s", "c", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))  # the editor colors each field label separately
    assert "Accent: " in text and "Header: " in text and "Clock: " in text
    # Neither backup nor update status follows the SysOp onto a nested
    # screen (issue #845, F034).
    assert "Backup: " not in text
    assert "Update: " not in text
    assert text.count("default") >= 3


def test_setting_a_color_previews_both_depths_before_asking_to_apply(db, lane, sysop):
    from netbbs.net.node_theme import accent_color_override

    # Set the accent field, then [S]ave; the editor's own preamble shows the
    # candidate at both depths before anything is written.
    session = FakeSession(["s", "c", "0", "1", "255,0,0", "s", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Truecolor: " in text
    assert "256-color: " in text
    assert "Accent color updated." in text
    assert accent_color_override(db) == (255, 0, 0)

    rows = db.connection.execute(
        "SELECT actor_user_id, detail FROM moderation_log WHERE action = 'set_accent_color_override'"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["actor_user_id"] == sysop.id
    assert rows[0]["detail"] == "255,0,0"


def test_backing_out_of_a_changed_color_leaves_the_override_unset(db, lane, sysop):
    from netbbs.net.node_theme import header_color_override

    # Change a field, then [B]ack and confirm discarding the draft.
    session = FakeSession(["s", "c", "0", "2", "0,255,0", "b", "y", "b", "b"])
    _run(session, lane, sysop)
    assert "Header: 0,255,0" in _visible(_written_text(session))  # there was a draft to discard
    assert "Discard unsaved changes?" in _visible(_written_text(session))
    assert "updated." not in _written_text(session)
    assert header_color_override(db) is None


def test_a_non_triple_rgb_input_is_rejected_with_no_change(db, lane, sysop):
    from netbbs.net.node_theme import header_color_override

    session = FakeSession(["s", "c", "0", "2", "not-a-color", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Not a valid R,G,B triple" in _written_text(session)
    assert header_color_override(db) is None


def test_an_out_of_range_rgb_component_is_rejected_with_no_change(db, lane, sysop):
    from netbbs.net.node_theme import header_color_override

    session = FakeSession(["s", "c", "0", "2", "300,0,0", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Not a valid R,G,B triple" in _written_text(session)
    assert header_color_override(db) is None


def test_blank_input_makes_no_change(db, lane, sysop):
    from netbbs.net.node_theme import accent_color_override

    session = FakeSession(["s", "c", "0", "1", "", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Accent color: R,G,B" in _visible(_written_text(session))  # the field was opened
    assert "Discard unsaved changes?" not in _visible(_written_text(session))
    assert "Not a valid" not in _written_text(session)  # blank is an answer, not a wrong one
    assert "updated." not in _written_text(session)
    assert accent_color_override(db) is None


def test_clearing_an_existing_override_reverts_to_the_default(db, lane, sysop):
    from netbbs.net.node_theme import clock_color_override, set_clock_color_override

    set_clock_color_override(db, (10, 20, 30))
    session = FakeSession(["s", "c", "0", "3", "default", "s", "b", "b"])
    _run(session, lane, sysop)
    assert "reverted to the default" in _written_text(session)
    assert clock_color_override(db) is None

    rows = db.connection.execute(
        "SELECT detail FROM moderation_log WHERE action = 'clear_clock_color_override'"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["detail"] == "10,20,30"


def test_backing_out_of_a_clear_leaves_the_override_in_place(db, lane, sysop):
    from netbbs.net.node_theme import clock_color_override, set_clock_color_override

    set_clock_color_override(db, (10, 20, 30))
    session = FakeSession(["s", "c", "0", "3", "default", "b", "y", "b", "b"])
    _run(session, lane, sysop)
    assert "Clock:  default" in _visible(_written_text(session))  # there was a draft to discard
    assert "Discard unsaved changes?" in _visible(_written_text(session))
    assert "reverted" not in _written_text(session)
    assert clock_color_override(db) == (10, 20, 30)


def test_clearing_when_already_default_makes_no_change(db, lane, sysop):
    from netbbs.net.node_theme import accent_color_override

    # The field opens on "default"; entering it again is no change at all.
    session = FakeSession(["s", "c", "0", "1", "default", "b", "b", "b"])
    _run(session, lane, sysop)
    assert accent_color_override(db) is None
    assert "Not a valid" not in _written_text(session)


def test_editor_preamble_shows_overridden_and_default_slots_side_by_side(db, lane, sysop):
    from netbbs.net.node_theme import set_accent_color_override

    set_accent_color_override(db, (200, 100, 50))
    # Trailing "x" dismisses the preview's own "Press any key to
    # continue..." wait, matching the welcome-banner preview's own
    # dismissal precedent.
    # The editor's preamble is the preview now (issue #282): no [P]review trip.
    session = FakeSession(["s", "c", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Accent color:" in text
    assert "Truecolor: " in text
    assert "256-color: " in text
    assert "Header color:" in text
    assert "Default:" in text


# -- self-service registration -----------------------------------------------


def test_list_users_shows_pending_approval_status(db, lane, sysop):
    from netbbs.auth.users import create_user

    create_user(db, "carol", password="hunter2pw", pending_approval=True)
    # carol sorts before sysop alphabetically -- item 01.
    session = FakeSession(["u", "u", "0", "1", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "pending approval" in _written_text(session)


def test_approving_a_pending_user_clears_the_gate(db, lane, sysop):
    from netbbs.auth.users import create_user, list_users

    create_user(db, "carol", password="hunter2pw", pending_approval=True)
    session = FakeSession(["u", "u", "0", "1", "a", "y", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    updated = next(u for u in list_users(db) if u.username == "carol")
    assert updated.pending_approval is False
    assert "approved" in _written_text(session)


def test_declining_the_approve_prompt_leaves_it_pending(db, lane, sysop):
    from netbbs.auth.users import create_user, list_users

    create_user(db, "carol", password="hunter2pw", pending_approval=True)
    session = FakeSession(["u", "u", "0", "1", "a", "n", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    updated = next(u for u in list_users(db) if u.username == "carol")
    assert updated.pending_approval is True


def test_detail_screen_for_a_non_pending_user_has_no_approve_prompt(db, lane, sysop):
    # sysop themselves is the sole (non-pending) user -- picking their
    # own entry must not prompt for approval at all.
    session = FakeSession(["u", "u", "0", "1", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Approve this account" not in _written_text(session)


def test_detail_screen_can_grant_verify_identity_permission(db, lane, sysop):
    from netbbs.auth.users import list_users

    create_user(db, "carol", password="hunter2pw")
    # carol sorts before sysop alphabetically -- item 01.
    session = FakeSession(["u", "u", "0", "1", "i", "y", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    updated = next(u for u in list_users(db) if u.username == "carol")
    assert updated.can_verify_identity is True
    assert "can now verify identity: yes" in _written_text(session)


def test_detail_screen_can_revoke_verify_identity_permission(db, lane, sysop):
    from netbbs.auth.users import list_users, set_can_verify_identity

    carol = create_user(db, "carol", password="hunter2pw")
    set_can_verify_identity(db, carol, True, changed_by=sysop)
    session = FakeSession(["u", "u", "0", "1", "i", "y", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    updated = next(u for u in list_users(db) if u.username == "carol")
    assert updated.can_verify_identity is False
    assert "can now verify identity: no" in _written_text(session)


def test_registration_settings_screen_defaults_to_open(db, lane, sysop):
    from netbbs.config import RegistrationMode, get_registration_mode

    assert get_registration_mode(db) is RegistrationMode.OPEN
    session = FakeSession(["u", "r", "b", "b", "b"])
    _run(session, lane, sysop)
    assert get_registration_mode(db) is RegistrationMode.OPEN
    assert "open" in _written_text(session).lower()


def test_registration_settings_screen_can_switch_to_approval_required(db, lane, sysop):
    from netbbs.config import RegistrationMode, get_registration_mode

    session = FakeSession(["u", "r", "a", "b", "b", "b"])
    _run(session, lane, sysop)
    assert get_registration_mode(db) is RegistrationMode.APPROVAL_REQUIRED
    text = _normalized_visible(_written_text(session))
    # The screen stays up: its redraw shows the new mode and the result line.
    assert "Current mode: approval required (SysOp must approve new accounts)" in text
    assert "Registration mode is now: approval required" in text
    # Issue #835: say plainly that a waiting caller can't look around.
    assert "can't log in at all until you approve it -- not even to look around" in text


def test_registration_settings_screen_sets_the_signup_question(db, lane, sysop):
    from netbbs.auth.signup_answers import get_registration_question

    session = FakeSession(["u", "r", "q", "What do you write with?", "b", "b", "b"])
    _run(session, lane, sysop)
    assert get_registration_question(db) == "What do you write with?"
    text = _normalized_visible(_written_text(session))
    assert "Signup question set." in text
    assert "Signup question: What do you write with?" in text


def test_pending_account_detail_shows_the_signup_answer(db, lane, sysop):
    from netbbs.auth.signup_answers import save_signup_answer

    pending = create_user(db, "anna_writes", password="hunter2", pending_approval=True)
    save_signup_answer(db, pending.id, question="What do you write with?", answer="A Lamy 2000.")
    session = FakeSession(["u", "d", "0", "1", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    text = " ".join(_visible(_written_text(session)).split())
    assert "Asked: What do you write with?" in text
    assert "Answer: A Lamy 2000." in text


def test_registration_settings_screen_can_switch_to_closed(db, lane, sysop):
    from netbbs.config import RegistrationMode, get_registration_mode

    session = FakeSession(["u", "r", "c", "b", "b", "b"])
    _run(session, lane, sysop)
    assert get_registration_mode(db) is RegistrationMode.CLOSED
    text = _normalized_visible(_written_text(session))
    assert "Current mode: closed (no public registration; SysOp-created accounts only)" in text
    assert "Registration mode is now: closed" in text


def test_registration_settings_screen_choosing_back_leaves_mode_unchanged(db, lane, sysop):
    from netbbs.config import RegistrationMode, get_registration_mode, set_registration_mode

    set_registration_mode(db, RegistrationMode.APPROVAL_REQUIRED)
    session = FakeSession(["u", "r", "b", "b", "b"])
    _run(session, lane, sysop)
    assert get_registration_mode(db) is RegistrationMode.APPROVAL_REQUIRED


def test_registration_settings_screen_choosing_current_mode_is_a_no_op(db, lane, sysop):
    session = FakeSession(["u", "r", "o", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Already set to that mode." in _written_text(session)


def test_registration_settings_screen_shows_pending_count(db, lane, sysop):
    from netbbs.auth.users import create_user

    create_user(db, "carol", password="hunter2pw", pending_approval=True)
    session = FakeSession(["u", "r", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Awaiting approval: 1 account(s) -- see [U]ser list" in _normalized_visible(_written_text(session))


# -- self-update (design doc §17) --------------------------------------------


def _fake_release(tag: str):
    from netbbs.selfupdate import ReleaseInfo

    return ReleaseInfo(tag_name=tag, tarball_url=f"https://example.invalid/{tag}.tar.gz", published_at="2026-01-01T00:00:00Z")


def test_update_screen_shows_no_prior_check(db, lane, sysop):
    session = FakeSession(["s", "u", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "No check has been run on this node yet." in _written_text(session)


def test_update_screen_declining_check_leaves_state_unchanged(db, lane, sysop):
    from netbbs.selfupdate import get_last_check_summary

    session = FakeSession(["s", "u", "b", "b", "b"])
    _run(session, lane, sysop)
    assert get_last_check_summary(db) == (None, None)


def test_update_screen_reports_up_to_date(db, lane, sysop, monkeypatch):
    import netbbs.net.admin_flow as admin_flow
    from netbbs import __version__
    from netbbs.selfupdate import get_last_check_summary

    async def fake_check(*, known_etag=None, known_release=None, token=None, fetch=None):
        return _fake_release(f"v{__version__}"), None

    monkeypatch.setattr(admin_maintenance, "check_latest_release", fake_check)

    session = FakeSession(["s", "u", "c", "b", "b", "b"])
    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    assert "● UP TO DATE" in text
    assert __version__ in text
    _, outcome = get_last_check_summary(db)
    assert outcome == f"up to date ({__version__})"


def test_update_screen_reports_newer_release_without_auto_applying(db, lane, sysop, monkeypatch):
    import netbbs.net.admin_flow as admin_flow
    from netbbs.selfupdate import get_last_check_summary

    async def fake_check(*, known_etag=None, known_release=None, token=None, fetch=None):
        return _fake_release("v999.0.0"), None

    monkeypatch.setattr(admin_maintenance, "check_latest_release", fake_check)

    session = FakeSession(["s", "u", "c", "b", "b", "b"])
    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    assert "● UPDATE AVAILABLE" in text
    assert "v999.0.0" in text
    # A check never installs anything by itself (issue #731). Without a live
    # node there is no [I]nstall key, so it points at where installing is.
    assert "Install it from the live node's Settings -> Update" in text
    _, outcome = get_last_check_summary(db)
    assert outcome == "newer release available: v999.0.0"


def test_update_status_contextualizes_a_release_already_installed(db, lane, sysop):
    from netbbs import __version__
    from netbbs.selfupdate import record_check_outcome, save_release_cache

    release = _fake_release(f"v{__version__}")
    save_release_cache(db, '"etag"', release)
    record_check_outcome(db, f"newer release available: {release.tag_name}")

    # Exercises all three intended status surfaces: landing dashboard,
    # Settings overview, and the dedicated Update screen.
    session = FakeSession(["s", "u", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))

    expected = f"last check found {release.tag_name}; now running {__version__}"
    assert text.count(expected) >= 3
    assert "newer release available" not in text


def test_update_screen_handles_check_failure_gracefully(db, lane, sysop, monkeypatch):
    """A real SysOp report of a transient network/TLS error traced a gap:
    a failed manual check used to leave `record_check_outcome` uncalled
    entirely, so this screen's own "Last check: ..." line never showed
    that anything had gone wrong. Now recorded the same way a success
    is."""
    import netbbs.net.admin_flow as admin_flow
    from netbbs.selfupdate import UpdateError, get_last_check_summary

    async def fake_check(*, known_etag=None, known_release=None, token=None, fetch=None):
        raise UpdateError("could not reach the release API: timed out")

    monkeypatch.setattr(admin_maintenance, "check_latest_release", fake_check)

    session = FakeSession(["s", "u", "c", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "Could not check for updates: could not reach the release API: timed out" in _written_text(session)
    checked_at, outcome = get_last_check_summary(db)
    assert checked_at is not None
    assert outcome == "check failed: could not reach the release API: timed out"


def test_update_screen_toggles_auto_check(db, lane, sysop):
    from netbbs.selfupdate import get_auto_update_check_enabled

    assert get_auto_update_check_enabled(db) is True
    session = FakeSession(["s", "u", "a", "b", "b", "b"])
    _run(session, lane, sysop)
    assert get_auto_update_check_enabled(db) is False
    assert "off" in _written_text(session)



def test_update_screen_auto_check_toggle_is_one_keystroke_each_way(db, lane, sysop):
    from netbbs.selfupdate import get_auto_update_check_enabled

    session = FakeSession(["s", "u", "a", "a", "b", "b", "b"])
    _run(session, lane, sysop)
    assert get_auto_update_check_enabled(db) is True
    text = _written_text(session)
    assert "Daily automatic check is now off." in text
    assert "Daily automatic check is now ON." in text


def test_update_screen_back_asks_nothing_and_changes_nothing(db, lane, sysop):
    # Issue #282: this screen used to chain three yes/no questions after
    # its status block, with no other way out. [B]ack is now silent.
    from netbbs.selfupdate import get_auto_update_check_enabled, get_github_pat, get_last_check_summary

    session = FakeSession(["s", "u", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "Check for a new release now?" not in text
    assert "Turn daily automatic check" not in text
    assert "[C]heck now" in text
    assert "[T]oken" in text
    assert "[A]uto-check off" in text
    assert get_auto_update_check_enabled(db) is True
    assert get_github_pat(db) is None
    assert get_last_check_summary(db) == (None, None)


def test_update_screen_shows_recent_check_history(db, lane, sysop):
    # Dogfood follow-up: "Last check" alone couldn't distinguish "runs
    # on a healthy schedule" from "happened to succeed once".
    from netbbs.selfupdate import record_check_outcome

    record_check_outcome(db, "up to date (v2.1.0)")
    record_check_outcome(db, "check failed: connection timed out")

    session = FakeSession(["s", "u", "b", "b", "b"])
    _run(session, lane, sysop)

    # The history is a table now, headed "Recent checks / Outcome",
    # newest first.
    text = _normalized_visible(_written_text(session))
    assert "Recent checks Outcome" in text
    history = text[text.index("Recent checks Outcome"):]
    assert history.index("check failed: connection timed out") < history.index("up to date (v2.1.0)")


def test_update_screen_hides_history_section_with_only_one_check(db, lane, sysop):
    from netbbs.selfupdate import record_check_outcome

    record_check_outcome(db, "up to date (v2.1.0)")

    session = FakeSession(["s", "u", "b", "b", "b"])
    _run(session, lane, sysop)

    text = _normalized_visible(_written_text(session))
    assert "Last check:" in text
    assert "Recent checks" not in text


# -- GitHub token (release-check rate-limit fix) -----------------------------


def test_update_screen_shows_token_not_set_by_default(db, lane, sysop):
    session = FakeSession(["s", "u", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "not set" in _visible(_written_text(session))


def test_update_screen_sets_a_token(db, lane, sysop):
    from netbbs.selfupdate import get_github_pat

    # [T]oken, <token text>, then back out of the update screen, Settings, and the console.
    session = FakeSession(["s", "u", "t", "ghp_testtoken1234", "b", "b", "b"])
    _run(session, lane, sysop)

    assert get_github_pat(db) == "ghp_testtoken1234"
    assert "GitHub token saved." in _written_text(session)
    # The raw token is never echoed back into the screen's own output.
    assert "ghp_testtoken1234" not in _visible(_written_text(session)).replace(
        "GitHub token saved.", ""
    )


def test_update_screen_replaces_and_shows_masked_token_on_redraw(db, lane, sysop):
    from netbbs.selfupdate import set_github_pat

    set_github_pat(db, "ghp_oldtoken0000")
    session = FakeSession(["s", "u", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "…0000" in _visible(_written_text(session))


def test_update_screen_clears_a_token_on_blank_input(db, lane, sysop):
    from netbbs.selfupdate import get_github_pat, set_github_pat

    set_github_pat(db, "ghp_oldtoken0000")
    # [T]oken, blank -> clears the existing token.
    session = FakeSession(["s", "u", "t", "", "b", "b", "b"])
    _run(session, lane, sysop)

    assert get_github_pat(db) is None
    assert "GitHub token cleared." in _written_text(session)



def test_update_screen_blank_token_with_none_set_cancels(db, lane, sysop):
    from netbbs.selfupdate import get_github_pat

    session = FakeSession(["s", "u", "t", "", "b", "b", "b"])
    _run(session, lane, sysop)
    assert get_github_pat(db) is None
    assert "Cancelled -- no change." in _written_text(session)


def test_update_screen_manual_check_forwards_the_stored_token(db, lane, sysop, monkeypatch):
    import netbbs.net.admin_flow as admin_flow
    from netbbs.selfupdate import set_github_pat

    set_github_pat(db, "ghp_testtoken1234")
    seen_tokens = []

    async def fake_check(*, known_etag=None, known_release=None, token=None, fetch=None):
        seen_tokens.append(token)
        return _fake_release("v0.0.1"), None

    monkeypatch.setattr(admin_maintenance, "check_latest_release", fake_check)

    session = FakeSession(["s", "u", "c", "b", "b", "b"])
    _run(session, lane, sysop)

    assert seen_tokens == ["ghp_testtoken1234"]


# -- Settings menu hotkeys (dogfood report) ----------------------------------


def test_settings_mastheads_hotkey_is_capitalized_despite_the_prefix(db, lane, sysop):
    """Originally: `menu_key`'s own default lowercases a prefixed hotkey
    (correct for a genuine mid-word letter), but "Banners & Mastheads"
    wasn't mid-word -- "Mastheads" was its own capitalized word right
    after a space, needing `capitalize=True` to keep the M capital.
    Superseded by commits 222042c/875b5ce, which restructured this into
    its own "Mastheads & banners" screen with a bare `menu_key("M",
    "astheads")` entry -- no prefix left to fight with, but still worth
    confirming the real Settings screen shows a capital M. The System
    menu's own hotkey into that screen also moved from "b" to "m" in
    that same restructure."""
    session = FakeSession(["s", "m", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "[\x1b[1m\x1b[38;5;46mM\x1b[0m]astheads" in _written_text(session)


def test_settings_n_reaches_node_name_not_a_hidden_node_control_shortcut(db, lane, sysop):
    """Dogfood report: Settings used to also have an undocumented "N"
    that jumped straight to Node control (sessions/shutdown/maintenance/
    drain) despite no visible menu entry for it -- confusing, and it
    meant "Node name" couldn't use its own natural hotkey and had to
    fall back to a buried mid-word "a" (`Node N[a]me`). Node control is
    already reachable from the main SysOp console and from Operations,
    so the Settings copy was removed outright rather than made visible
    (Thiesi's own call) -- "N" now belongs to Node name instead."""
    session = FakeSession(["s", "n", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Node name" in text
    assert "Sessions, shutdown" not in text


def test_settings_shows_a_current_values_panel(db, lane, sysop):
    # GitHub issue #206: Settings was the one top-level SysOp console
    # screen with no glance-able status of its own at all (Users/
    # Content/Operations/Node all already had one) -- unlike those,
    # Settings is durable config with nothing to count, so this shows
    # each setting's *current value* instead of a total/pending count.
    session = FakeSession(["s", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "CURRENT VALUES" in text
    assert "Node name:" in text
    assert "Update checks:" in text
    assert "Timestamps shown as:" in text
    assert "Trust policy:" in text
    assert "clear" in text  # no sole-authority exceptions on a fresh node


def test_settings_previous_callers_toggle_is_node_wide_and_audited(db, lane, sysop):
    from netbbs.session_history import previous_callers_enabled

    from netbbs.session_history import previous_callers_plain

    assert previous_callers_enabled(db) is True
    # Issue #841: neon, then plain, then hidden.
    session = FakeSession(["s", "r", "r", "b", "b"])
    _run(session, lane, sysop)

    assert previous_callers_enabled(db) is False
    text = _visible(_written_text(session))
    assert "Recent callers: shown after login, plain" in _normalized_visible(text)
    assert "Recent callers: hidden" in _normalized_visible(text)
    assert "ecent callers: hidden" in text
    row = db.connection.execute(
        "SELECT actor_user_id, detail FROM moderation_log "
        "WHERE action = 'set_previous_callers_enabled'"
    ).fetchone()
    assert row["actor_user_id"] == sysop.id
    assert row["detail"] == "enabled=false"

    # A third press shows it again, in the default neon style.
    session = FakeSession(["s", "r", "b", "b"])
    _run(session, lane, sysop)
    assert previous_callers_enabled(db) is True
    assert previous_callers_plain(db) is False


def test_settings_panel_reflects_a_changed_node_name(db, lane, sysop):
    # Confirms the panel is actually live data (reloaded after each
    # action, same discipline Users/Content/Operations already use), not
    # a stale snapshot computed once when Settings was first entered.
    session = FakeSession(["s", "n", "n", "Roanoke", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "Node name: Roanoke" in _normalized_visible(text)


def test_settings_panel_rows_fit_a_narrow_terminal(db, lane, sysop):
    # Code review follow-up (PR #215): double_frame explicitly does not
    # truncate or wrap oversized content -- with the default node name
    # and update-check state already close to filling a 40-column
    # frame's 36 content columns, a configured node name or a longer
    # update outcome pushed the right border past the terminal edge and
    # corrupted the box. Confirms every rendered line stays within the
    # frame's own width regardless.
    from netbbs.config import set_node_display_name

    set_node_display_name(db, "Quite Long Configured Node Name")
    session = FakeSession(["s", "b", "b"])
    session.terminal_width = 40
    _run(session, lane, sysop)
    for line in _visible(_written_text(session)).split("\r\n"):
        assert len(line) <= 40, f"line exceeded terminal width: {line!r}"


def test_settings_panel_handles_a_partial_update_check_record(db, lane, sysop):
    # Code review follow-up (PR #215): record_check_outcome persists
    # checked_at/outcome as two separate committing set_config calls --
    # a check opened mid-write, or interrupted between them, can leave
    # checked_at set with outcome still None. The old "outcome if
    # checked_at else 'never checked'" then passed None straight to
    # sanitize_text and crashed this screen with TypeError. Confirms it
    # renders instead, with an honest "in progress" state.
    from netbbs.config import set_config
    from netbbs.timeutil import utc_now_iso

    set_config(db, "selfupdate_last_check_at", utc_now_iso())  # no matching outcome key
    session = FakeSession(["s", "b", "b"])
    _run(session, lane, sysop)  # must not raise
    text = _visible(_written_text(session))
    assert "Update checks: auto -- check in progress" in _normalized_visible(text)


def test_settings_panel_sanitizes_the_timestamp_example(db, lane, sysop):
    # Code review follow-up (PR #215): is_valid_display_format only
    # checks %-directives against an allowlist -- any other literal
    # character, including a raw control byte, passes through
    # unchecked and format_for_display preserves it verbatim. Unlike
    # every other value in this panel, the formatted timestamp example
    # was concatenated without sanitize_text, letting a crafted format
    # string inject a real escape sequence into this framed output.
    # Confirms the escape byte is stripped -- the literal bracket text
    # that follows it survives (sanitize_text removes only the Cc
    # control character itself), proving this is really about
    # defusing the escape, not dropping the whole value.
    from netbbs.timeutil import set_display_format

    set_display_format(db, "\x1b[31mFAKE%H:%M")
    session = FakeSession(["s", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)  # raw, not ANSI-stripped -- checking for the raw injected escape
    assert "\x1b[31mFAKE" not in text
    assert "[31mFAKE" in text


# -- backup state lives on the dashboard, not on every screen (issue #845) ---


def test_dashboard_shows_the_backup_state(db, lane, sysop):
    session = FakeSession(["b"])
    _run(session, lane, sysop)
    assert re.search(r"BACKUP +never", _visible(_written_text(session)))


@pytest.mark.parametrize("keys", [
    ["c", "d", "b", "b", "b"],       # Content > Doors
    ["c", "m", "b", "b", "b"],       # Content > Message boards
    ["c", "t", "b", "b", "b"],       # Content > Topics (Communities)
])
def test_nested_screens_do_not_repeat_the_backup_line(db, lane, sysop, keys):
    # F034: "Backup: never" followed a first-day SysOp onto every submenu,
    # and she couldn't tell whether it was an error.
    session = FakeSession(keys)
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    nested = text[text.index("Choice:") :]  # past the dashboard's own panel
    assert "Backup:" not in nested


def test_link_status_screen_does_not_repeat_the_backup_line(db, lane, sysop):
    link_context = _link_context()
    session = FakeSession(["o", "l", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))
    text = _visible(_written_text(session))
    start = text.index("Identity, capacity, relay activity")  # the Link status screen itself
    link_screen = text[start:text.index("Choice:", start)]
    assert "Backup:" not in link_screen


def test_user_picker_page_size_reserves_a_line_for_the_condensed_status_line(lane):
    # Code review follow-up (PR #216): the condensed status line (issue
    # #206) is one more line this screen draws, and a full page on a
    # standard 24-row terminal pushed the nav/choice prompt past the
    # viewport without it being reserved for.
    #
    # It used to be reserved by a constant in a bespoke page-size
    # calculation. Issue #537 retired that screen in favour of
    # `pick_item`, where the status line is the picker's `masthead` --
    # so the claim is now that a masthead costs the page its rows, which
    # `_header_lines` is what answers.
    from netbbs.net.picker import _page_size

    session = FakeSession([])
    session.terminal_height = 24
    session.terminal_width = 80
    without = _page_size(session, None, "off", header_lines=0, width=80, height=24)
    with_status = _page_size(session, None, "off", header_lines=1, width=80, height=24)
    assert with_status == without - 1


# -- node-wide timestamp display format/timezone ----------------------------


def test_system_menu_shows_the_timestamp_format_option(db, lane, sysop):
    session = FakeSession(["s", "b", "b"])
    _run(session, lane, sysop)
    assert "imestamp format" in _written_text(session)


# Dogfood feature request, issue #160's cursor-navigation follow-up
# (item 3 of the prioritized list): rebuilt as an immediate-mode
# edit_resource_draft screen -- "f" (format)/"z" (timezone), each
# independently addressable and self-persisting, rather than the old
# forced back-to-back sequence. [B]ack never confirms (immediate mode
# has nothing pending), so leaving needs exactly one "b".


def test_timestamp_settings_screen_shows_current_format_and_timezone(db, lane, sysop):
    session = FakeSession(["s", "t", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "Format:" in text
    assert "Timezone:" in text


def test_timestamp_settings_screen_can_set_a_new_timezone(db, lane, sysop):
    # Dogfood feature request: the Timezone field opens a real,
    # searchable picker (netbbs.net.picker.pick_item) instead of a bare
    # free-text prompt -- "s" (search) + a query that matches exactly
    # one zone auto-selects it, the same single-match shortcut every
    # other pick_item screen in this module already has.
    from netbbs.timeutil import resolve_display_preferences

    session = FakeSession(["s", "t", "0", "2", "/", "Europe/Berlin", "b", "b", "b"])
    _run(session, lane, sysop)
    _, tz = resolve_display_preferences(db)
    assert tz == "Europe/Berlin"
    assert "Europe/Berlin" in _visible(_written_text(session))


def test_timestamp_settings_screen_can_set_a_new_format(db, lane, sysop):
    from netbbs.timeutil import resolve_display_preferences

    session = FakeSession(["s", "t", "0", "1", "%Y-%m-%d %H:%M", "b", "b", "b"])
    _run(session, lane, sysop)
    fmt, _ = resolve_display_preferences(db)
    assert fmt == "%Y-%m-%d %H:%M"


def test_timestamp_settings_screen_blank_leaves_both_unchanged(db, lane, sysop):
    from netbbs.timeutil import resolve_display_preferences

    before = resolve_display_preferences(db)
    # Visit both fields but decline each -- a blank format answer keeps
    # it unchanged; backing out of the timezone picker without picking
    # anything (pick_item's own "b") does the same for that field.
    session = FakeSession(["s", "t", "0", "1", "", "0", "2", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "Timestamp format (Enter saves" in text and "Timestamp display › Timezone" in text  # both were opened
    assert "invalid" not in text
    assert db.connection.execute(
        "SELECT COUNT(*) FROM moderation_log WHERE action LIKE 'set_display_%'"
    ).fetchone()[0] == 0
    assert resolve_display_preferences(db) == before


def test_timestamp_settings_screen_timezone_search_with_no_matches_leaves_it_unchanged(db, lane, sysop):
    # There's no longer a way to type an arbitrary bogus string into
    # this field at all -- pick_item only ever offers real, already-
    # valid IANA names -- so the old "rejects an invalid timezone" case
    # is replaced by its picker-shaped equivalent: a search matching
    # nothing shows "No matches." and lets the SysOp back out unchanged,
    # same pick_item behavior every other searchable screen already has.
    from netbbs.timeutil import resolve_display_preferences

    before = resolve_display_preferences(db)
    session = FakeSession(["s", "t", "0", "2", "/", "Not/A/Real/Zone", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert resolve_display_preferences(db) == before  # cancelled -- nothing changed
    assert "No matches." in _written_text(session)


def test_timestamp_settings_screen_rejects_an_invalid_format(db, lane, sysop):
    from netbbs.timeutil import resolve_display_preferences

    before = resolve_display_preferences(db)
    session = FakeSession(["s", "t", "0", "1", "%Q nonsense", "b", "b", "b"])
    _run(session, lane, sysop)
    assert resolve_display_preferences(db) == before
    assert "invalid" in _written_text(session).lower()


def test_timestamp_settings_screen_setting_a_timezone_fixes_the_chat_status_line_clock(db, lane, sysop):
    """End-to-end proof this closes the actual gap Thiesi reported: the
    chat status line's clock (`netbbs.net.chat_flow._render_chat_status_
    line`) reads the node's configured display timezone via the exact
    same `format_for_display` resolution this screen writes to."""
    from netbbs.chat.channels import create_channel
    from netbbs.chat.hub import ChatHub
    from netbbs.chat.presence import PresenceRegistry
    from netbbs.net.chat_flow import _render_chat_status_line
    from netbbs.timeutil import format_for_display, utc_now_iso

    session = FakeSession(["s", "t", "0", "2", "/", "Europe/Berlin", "b", "b", "b"])
    _run(session, lane, sysop)

    channel = create_channel(db, "lobby", creator=sysop)
    groups = _render_chat_status_line(db, ChatHub(), PresenceRegistry(), channel, sysop)
    clock_text = groups[-1][0].text
    # Europe/Berlin is never UTC+0 -- if the status line were still
    # reading the hardcoded UTC default despite this screen's write,
    # these two would be identical.
    utc_clock_text = format_for_display(utc_now_iso(), override_format="%H:%M", override_timezone="UTC")
    assert clock_text != utc_clock_text


# -- backup status (design doc §13.4, issue #60's first operational slice) --


def test_backup_status_shows_no_backup_yet_message(db, lane, sysop):
    session = FakeSession(["o", "f", "PAGE_DOWN", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "NO BACKUP RECORDED" in text
    assert "No backup has been taken on this node yet." in text


def test_backup_page_on_a_node_without_doors_says_so_in_one_line(db, lane, sysop, monkeypatch):
    monkeypatch.delenv("WAR_DIALER_DB_PATH", raising=False)
    # F066: page 1 was mostly Voidrunner, War Dialer and door-installation
    # text on a node with no doors.
    session = FakeSession(["o", "f", "PAGE_DOWN", "PAGE_DOWN", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "No doors are set up, so backups hold no door data." in text
    assert "Voidrunner" not in text
    assert "DOOR INSTALLATION DIRECTORIES" not in text
    assert "oor installations:" not in text


def test_backup_page_shows_door_data_a_removed_door_left_behind(db, lane, sysop):
    # A War Dialer world outlives its door and still goes into every backup,
    # so the page must not say there is no door data (issue #845 review).
    doors_dir = db.path.parent / (db.path.name + ".doors")
    doors_dir.mkdir()
    (doors_dir / "war-dialer.db").write_bytes(b"")
    session = FakeSession(["o", "f", "PAGE_DOWN", "PAGE_DOWN", "PAGE_DOWN", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "No doors are set up" not in text
    assert "DOOR DATA IN A BACKUP" in text


def test_backup_page_puts_the_schedule_before_door_data(db, lane, sysop, isolated_door_career_directory):
    isolated_door_career_directory.mkdir()
    session = FakeSession(["o", "f", "PAGE_DOWN", "PAGE_DOWN", "PAGE_DOWN", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "Voidrunner source:" in text
    assert text.index("SCHEDULE") < text.index("DOOR DATA IN A BACKUP")


def test_backup_status_pauses_for_a_keypress_before_returning(db, lane, sysop):
    # GitHub issue #205 (2026-08-31 ReLink dogfood report: "the Backup
    # hotkey does nothing"). Root cause: this screen's few lines of
    # output returned straight into the SysOp console's own immediate
    # redraw with no pause, unlike every other single-shot info screen
    # in this module -- easy to read as "nothing happened" in a real
    # terminal. Before the fix, "s","k","b" alone was enough to reach
    # the very end (System menu's own [B]ack immediately following);
    # confirms the fix by needing one extra keypress to get there: "b"
    # now dismisses the new pause first, so a second "b" is needed to
    # actually leave the System menu.
    #
    # The pause is the panel's own [B]ack now rather than "Press any
    # key": anything else (the space here) is refused with a bell and the
    # screen stays up. Had it returned by itself, the last "b" would be
    # left unread.
    session = FakeSession(["o", "f", " ", "PAGE_DOWN", "PAGE_DOWN", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    backup = text[text.index("Operations › Backup"):]
    assert backup.index("\a") < backup.index("SysOp › Operations")
    assert "Press any key to continue..." not in backup
    # Standalone admin: status only, and the last page says why.
    assert "CREATING A BACKUP" in backup
    assert "This console runs outside the node, so it can't make a backup itself." in _normalized_visible(backup)
    assert "[C]reate backup now" not in backup
    assert text.count("NetBBS › SysOp operations console") == 2  # and back out to the console
    assert session._inputs == []


def test_backup_status_shows_last_backup_summary(db, lane, sysop):
    from netbbs.backup import create_backup

    identity_dir = db.path.parent / "netbbs_identity"
    destination = db.path.parent / "backup1"
    create_backup(db_path=db.path, identity_dir=identity_dir, destination=destination)

    session = FakeSession(["o", "f", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "BACKED UP" in _visible(text)
    assert "Last backup:" in _visible(text)
    assert "Location:" in _visible(text)
    _assert_wrapped_token_visible(text, str(destination), session.terminal_width)


def test_backup_status_shows_recent_backup_history(db, lane, sysop):
    # Dogfood follow-up: "Last backup" alone couldn't distinguish "runs
    # on a healthy schedule" from "happened to succeed once".
    from netbbs.backup import create_backup

    identity_dir = db.path.parent / "netbbs_identity"
    create_backup(db_path=db.path, identity_dir=identity_dir, destination=db.path.parent / "backup1")
    create_backup(db_path=db.path, identity_dir=identity_dir, destination=db.path.parent / "backup2")

    session = FakeSession(["o", "f", "b", "b", "b"])
    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    assert "RECENT BACKUPS" in text
    assert text.count("succeeded") == 2


def test_backup_status_hides_history_section_with_only_one_backup(db, lane, sysop):
    from netbbs.backup import create_backup

    identity_dir = db.path.parent / "netbbs_identity"
    create_backup(db_path=db.path, identity_dir=identity_dir, destination=db.path.parent / "backup1")

    # Every page of the panel is turned, so the section is absent from
    # all of it rather than just from the first page.
    session = FakeSession(["o", "f", "PAGE_DOWN", "PAGE_DOWN", "PAGE_DOWN", "b", "b", "b"])
    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    assert "LAST BACKUP" in text and "DOORS" in text
    assert "RECENT BACKUPS" not in text


def test_live_backup_screen_creates_a_complete_backup_with_configured_identity(
    db, lane, sysop, isolated_door_career_directory,
):
    isolated_door_career_directory.mkdir()
    (isolated_door_career_directory / "77.json").write_bytes(b"retained career")
    identity_dir = db.path.parent / "custom-identity"
    identity_dir.mkdir()
    (identity_dir / "identity-marker").write_text("configured identity")
    controls = _node_controls(backup_identity_dir=identity_dir)
    session = FakeSession(["o", "f", "c", "y", "b", "b", "b"])

    asyncio.run(admin_menu(session, lane, sysop, node_controls=controls))

    destinations = list((db.path.parent / f"{db.path.stem}_backups").iterdir())
    assert len(destinations) == 1
    destination = destinations[0]
    assert (destination / db.path.name).exists()
    assert (destination / "identity" / "identity-marker").read_text() == "configured identity"
    assert (destination / "voidrunner" / "77.json").read_bytes() == b"retained career"
    assert (destination / "manifest.json").exists()
    assert "BACKUP COMPLETE" in _visible(_written_text(session))
    assert "This is a local backup" in _written_text(session)


def test_live_backup_screen_names_files_the_backup_is_without(db, lane, sysop):
    from pathlib import Path

    from netbbs.files.areas import create_file_area
    from netbbs.files.entries import upload_file

    area = create_file_area(db, "Games", creator=sysop)
    for number in range(5):
        entry = upload_file(db, area, sysop, f"game{number}.zip", b"game %d" % number)
        Path(entry.storage_path).unlink()
    identity_dir = db.path.parent / "identity"
    identity_dir.mkdir()
    session = FakeSession(["o", "f", "c", "y", "b", "b", "b"])

    asyncio.run(admin_menu(session, lane, sysop, node_controls=_node_controls(backup_identity_dir=identity_dir)))

    text = _normalized_visible(_written_text(session))
    assert "BACKUP COMPLETE" in text
    assert "5 stored files are missing or damaged" in text
    assert '"game2.zip" in file area "Games": missing' in text
    assert "game3.zip" not in text and "...and 2 more: python -m netbbs.backup verify" in text


def test_dashboard_refreshes_its_backup_summary_after_quick_action(
    db, lane, sysop,
):
    identity_dir = db.path.parent / "identity"
    identity_dir.mkdir()
    controls = _node_controls(backup_identity_dir=identity_dir)
    session = FakeSession(["f", "c", "y", "b", "b"])

    asyncio.run(admin_menu(session, lane, sysop, node_controls=controls))

    # The landing page's own backup row: "BACKUP  <when>" in the compact
    # panel a 24-row terminal gets.
    backup_lines = [
        " ".join(line.split())
        for line in _visible(_written_text(session)).split("\r\n")
        if re.search(r"^\W*BACKUP +(?:never|\d)", line)
    ]
    assert len(backup_lines) == 2  # the landing page, before and after
    assert "BACKUP never" in backup_lines[0]
    assert re.search(r"BACKUP \d{2}\.\d{2}\.\d{4} \d{2}:\d{2}", backup_lines[-1]), backup_lines[-1]


def test_live_backup_screen_surfaces_a_backup_failure(db, lane, sysop, monkeypatch):

    def fail_backup(**kwargs):
        raise admin_doors.BackupError("disk is full")

    monkeypatch.setattr(admin_maintenance, "create_backup", fail_backup)
    identity_dir = db.path.parent / "identity"
    identity_dir.mkdir()
    controls = _node_controls(backup_identity_dir=identity_dir)
    session = FakeSession(["f", "c", "y", "b", "b"])

    asyncio.run(admin_menu(session, lane, sysop, node_controls=controls))

    text = _visible(_written_text(session))
    assert "BACKUP FAILED" in text
    assert "disk is full" in text


def test_live_backup_screen_uses_the_width_aware_choice_prompt(
    db, lane, sysop, monkeypatch,
):
    # The Backup panel is drawn by `show_detail`, which owns its prompt --
    # and is the only `show_detail` screen this script visits.
    from netbbs.net import detail_view

    prompts = []
    original_write_prompt = detail_view.write_prompt

    async def recording_write_prompt(session, text):
        prompts.append(text)
        await original_write_prompt(session, text)

    monkeypatch.setattr(detail_view, "write_prompt", recording_write_prompt)
    controls = _node_controls(backup_identity_dir=db.path.parent / "identity")
    session = FakeSession(["f", "b", "b"])

    asyncio.run(admin_menu(session, lane, sysop, node_controls=controls))

    assert "Choice: " in prompts


def test_live_backup_screen_refuses_a_missing_configured_identity(
    db, lane, sysop,
):
    identity_dir = db.path.parent / "missing-identity"
    controls = _node_controls(backup_identity_dir=identity_dir)
    session = FakeSession(["f", "c", "y", "b", "b"])

    asyncio.run(admin_menu(session, lane, sysop, node_controls=controls))

    text = _visible(_written_text(session))
    assert "BACKUP FAILED" in text
    assert "configured identity directory is unavailable" in text
    assert not (db.path.parent / f"{db.path.stem}_backups").exists()


def test_live_backup_remains_owned_until_its_worker_finishes_after_cancellation(
    db, lane, sysop, monkeypatch,
):

    started = threading.Event()
    release = threading.Event()

    def slow_backup(**kwargs):
        started.set()
        assert release.wait(timeout=5)
        return kwargs["destination"]

    monkeypatch.setattr(admin_maintenance, "create_backup", slow_backup)
    identity_dir = db.path.parent / "identity"
    identity_dir.mkdir()
    controls = _node_controls(backup_identity_dir=identity_dir)
    session = FakeSession(["f", "c", "y"])

    async def scenario():
        task = asyncio.create_task(
            admin_menu(session, lane, sysop, node_controls=controls)
        )
        for _ in range(100):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()

        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()

        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


def test_live_backup_reports_success_when_audit_logging_fails(
    db, lane, sysop, monkeypatch,
):
    from netbbs.net import admin_maintenance

    def fail_audit(*args, **kwargs):
        raise admin_maintenance.sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(admin_maintenance, "record_action", fail_audit)
    identity_dir = db.path.parent / "identity"
    identity_dir.mkdir()
    controls = _node_controls(backup_identity_dir=identity_dir)
    session = FakeSession(["f", "c", "y", "b", "b"])

    asyncio.run(admin_menu(session, lane, sysop, node_controls=controls))

    text = _visible(_written_text(session))
    assert "BACKUP COMPLETE" in text
    assert "audit entry could not be recorded" in text
    assert len(list((db.path.parent / f"{db.path.stem}_backups").iterdir())) == 1


# -- managed DNS status (design doc §16, issue #201) -----------------------


def test_managed_dns_status_shows_undecided_by_default(db, lane, sysop):
    session = FakeSession(["d", "b", "b"])
    _run(session, lane, sysop)
    text = _normalized_visible(_written_text(session))
    assert "REGISTRATION Status: ● NOT YET DECIDED" in text
    assert "hasn't answered) the managed-DNS opt-in prompt yet." in text


def test_managed_dns_status_shows_declined(db, lane, sysop):
    from netbbs.managed_dns.state import OptIn, set_opt_in

    set_opt_in(db, OptIn.DECLINED)
    session = FakeSession(["d", "b", "b"])
    _run(session, lane, sysop)
    text = _normalized_visible(_written_text(session))
    assert "REGISTRATION Status: ● DECLINED" in text
    assert "This node has no active managed-DNS registration." in text


def test_managed_dns_status_shows_a_pending_registration(db, lane, sysop):
    from netbbs.managed_dns.state import OptIn, RegistrationStatus, set_opt_in, set_registered_name, set_registration_status

    set_opt_in(db, OptIn.ACCEPTED)
    set_registered_name(db, "myboard")
    set_registration_status(db, RegistrationStatus.PENDING)

    session = FakeSession(["d", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "PENDING" in text
    assert "myboard.netbbs.org" in text


def test_managed_dns_status_shows_a_live_matured_registration(db, lane, sysop):
    from netbbs.managed_dns.state import (
        OptIn, RegistrationStatus, set_opt_in, set_published, set_registered_name, set_registration_status,
    )

    set_opt_in(db, OptIn.ACCEPTED)
    set_registered_name(db, "myboard")
    set_registration_status(db, RegistrationStatus.MATURED)
    set_published(db, True)

    session = FakeSession(["d", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "LIVE" in text
    assert "NOT YET PUBLISHED" not in text


def test_managed_dns_status_does_not_claim_live_before_a_record_is_confirmed(db, lane, sysop):
    """`matured` is the service's age gate passing, not a record in DNS:
    the service matures a registration before its first provider upsert
    and a failed upsert leaves it matured with nothing published. The
    badge used to say LIVE on `matured` alone, which is a claim a SysOp
    would repeat to callers."""
    from netbbs.managed_dns.state import OptIn, RegistrationStatus, set_opt_in, set_registered_name, set_registration_status

    set_opt_in(db, OptIn.ACCEPTED)
    set_registered_name(db, "myboard")
    set_registration_status(db, RegistrationStatus.MATURED)  # published flag left at its False default

    session = FakeSession(["d", "b", "b"])
    _run(session, lane, sysop)
    text = " ".join(_visible(_written_text(session)).split())  # wrapped at 80 columns
    assert "NOT YET PUBLISHED" in text
    assert "LIVE" not in text
    assert "has not confirmed a published DNS record yet" in text


def test_managed_dns_status_explains_pending_and_states_the_ports_convention(db, lane, sysop):
    """Issue #603: after registering, the status screen is where a SysOp
    looks, and it said nothing about ports at all. It now states design
    doc §16 Decision 6's convention against the listeners this node
    recorded at startup, and every state carries a sentence saying what
    it means."""
    from netbbs.managed_dns.state import (
        ListenerFacts, OptIn, RegistrationStatus, set_local_listeners, set_opt_in, set_registered_name,
        set_registration_status,
    )

    set_opt_in(db, OptIn.ACCEPTED)
    set_registered_name(db, "myboard")
    set_registration_status(db, RegistrationStatus.PENDING)
    set_local_listeners(db, ListenerFacts(telnet_port=None, ssh_port=2222, web_port=None, web_public_url=None))

    session = FakeSession(["d", "b", "b"])
    _run(session, lane, sysop)
    text = " ".join(_visible(_written_text(session)).split())  # wrapped at 80 columns
    assert "goes live once this node has stayed in contact" in text
    assert "standard ports: SSH 22, Telnet 23, HTTPS 443" in text
    assert "is configured for 2222, so a caller dialling 22 needs a" in text


def test_managed_dns_status_shows_a_registration_the_service_has_never_heard_from(db, lane, sysop):
    """Issue #640: two nodes registered, were told to wait, and never
    reached the service again. For the week until the names were swept
    this screen showed PENDING, no "Last contact" row at all, and
    "Nothing to do." It now says never, says why, and drops the
    reassurance."""
    from netbbs.managed_dns.state import (
        ContactProblem, OptIn, RegistrationStatus, set_contact_problem, set_opt_in, set_registered_name,
        set_registration_status,
    )

    set_opt_in(db, OptIn.ACCEPTED)
    set_registered_name(db, "myboard")
    set_registration_status(db, RegistrationStatus.PENDING)
    set_contact_problem(db, ContactProblem(
        at="2026-09-18T18:24:50+00:00",
        text="could not reach https://dns.netbbs.org/heartbeat: Connection refused. Check-ins connect to "
        "the service directly, never through an HTTP proxy",
    ))

    session = FakeSession(["d", "b", "b"])
    _run(session, lane, sysop)
    text = " ".join(_visible(_written_text(session)).split())
    assert "Last contact: never" in text
    assert "check-ins are not reaching the service" in text
    assert "Last check-in attempt" in text and "Connection refused" in text
    assert "never through an HTTP proxy" in text
    assert "Nothing to do" not in text


def test_managed_dns_status_says_never_contacted_without_inventing_a_problem(db, lane, sysop):
    """Registered a moment ago, first pass not yet run: "never" is a
    fact worth a row, and nothing else has changed."""
    from netbbs.managed_dns.state import OptIn, RegistrationStatus, set_opt_in, set_registered_name, set_registration_status

    set_opt_in(db, OptIn.ACCEPTED)
    set_registered_name(db, "myboard")
    set_registration_status(db, RegistrationStatus.PENDING)

    session = FakeSession(["d", "b", "b"])
    _run(session, lane, sysop)
    text = " ".join(_visible(_written_text(session)).split())
    assert "Last contact: never" in text
    assert "Last check-in attempt" not in text
    assert "goes live once this node has stayed in contact" in text


def test_managed_dns_status_keeps_a_stale_contact_problem_off_a_released_name(db, lane, sysop):
    from netbbs.managed_dns.state import (
        ContactProblem, OptIn, RegistrationStatus, set_contact_problem, set_opt_in, set_registered_name,
        set_registration_status,
    )

    set_opt_in(db, OptIn.ACCEPTED)
    set_registered_name(db, "myboard")
    set_registration_status(db, RegistrationStatus.RELEASED)
    set_contact_problem(db, ContactProblem(at="2026-09-18T18:24:50+00:00", text="Connection refused"))

    session = FakeSession(["d", "b", "b"])
    _run(session, lane, sysop)
    assert "Last check-in attempt" not in _visible(_written_text(session))


def test_managed_dns_status_explains_abandonment_and_the_last_automatic_attempt(db, lane, sysop):
    """Design doc §16 Decision 10 (issue #600): an ABANDONED badge over a
    name the node is quietly trying to get back every pass told the
    SysOp nothing. The screen now says what happened, that the node is
    retrying, and how the last automatic attempt went."""
    from netbbs.managed_dns.state import (
        OptIn, RecoveryNote, RegistrationStatus, set_opt_in, set_recovery_note, set_registered_name,
        set_registration_status,
    )

    set_opt_in(db, OptIn.ACCEPTED)
    set_registered_name(db, "myboard")
    set_registration_status(db, RegistrationStatus.ABANDONED)
    set_recovery_note(db, RecoveryNote(
        at="2026-09-16T10:00:00+00:00",
        text="registration of 'myboard' failed: 'myboard' is not held for reclaim by this credential",
        final=True,
    ))

    session = FakeSession(["d", "b", "b"])
    _run(session, lane, sysop)
    text = " ".join(_visible(_written_text(session)).split())  # wrapped at 80 columns
    assert "ABANDONED" in text
    # A refused attempt means the service may no longer hold the name:
    # the screen must not claim it does (Codex review of PR #608).
    assert "automatic reclaim was refused (below)" in text
    assert "will not be retried" in text
    assert "registers the name afresh if it is still free" in text
    assert "held for this node" not in text
    assert "Last automatic attempt (" in text
    assert "not held for reclaim by this credential" in text
    # Not a claim an inactive name can make.
    assert "standard ports" not in text


def test_managed_dns_status_explains_a_revocation_and_names_the_contact(db, lane, sysop):
    """Design doc §16 Decision 4: the registrant is told that, and where
    to write -- not why, and not as an ABANDONED badge over a cooldown
    refusal."""
    from netbbs.managed_dns.state import OptIn, set_opt_in, set_registered_name, set_revoked_state

    set_opt_in(db, OptIn.ACCEPTED)
    set_registered_name(db, "badname")
    set_revoked_state(db, name="badname", contact="abuse@example.org")

    session = FakeSession(["d", "b", "b"])
    _run(session, lane, sysop)
    text = " ".join(_visible(_written_text(session)).split())
    assert "REVOKED" in text
    assert "The service operator revoked this name" in text
    assert "To dispute it, contact abuse@example.org" in text
    assert "[R]egister" in text
    assert "[G]ive up name" not in text and "[N]ew name" not in text


def test_managed_dns_status_offers_service_administration_only_with_a_token(db, lane, sysop, monkeypatch):
    from netbbs.managed_dns import state
    from netbbs.managed_dns.state import set_admin_token

    # No service address: the shipped default names a live instance, and
    # a test must not dial it. With none, the console explains instead.
    monkeypatch.setattr(state, "DEFAULT_SERVICE_URL", None)
    session = FakeSession(["d", "a", "b", "b"])  # "a" is rejected without a token
    _run(session, lane, sysop)
    assert "[A]dminister service" not in _visible(_written_text(session))

    set_admin_token(db, "s3cret")
    session = FakeSession(["d", "a", "b", "b"])  # "a" now opens the screen, which says the service is unset
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "[A]dminister service" in text
    assert "admin_token" in text  # no service address on this node: the screen explains rather than dials


def test_managed_dns_status_says_the_name_is_held_while_no_reclaim_has_been_refused(db, lane, sysop):
    from netbbs.managed_dns.state import OptIn, RegistrationStatus, set_opt_in, set_registered_name, set_registration_status

    set_opt_in(db, OptIn.ACCEPTED)
    set_registered_name(db, "myboard")
    set_registration_status(db, RegistrationStatus.ABANDONED)

    session = FakeSession(["d", "b", "b"])
    _run(session, lane, sysop)
    text = " ".join(_visible(_written_text(session)).split())
    assert "The name is held for this node, which reclaims it by itself" in text
    assert "Last automatic attempt" not in text


def test_managed_dns_status_offers_register_when_not_active(db, lane, sysop):
    session = FakeSession(["d", "b", "b"])
    _run(session, lane, sysop)
    # _visible() strips SGR codes, but the "[R]" bracket itself still
    # sits between the hotkey letter and the rest of the word (e.g.
    # "[R]egister"), so "Register" is never a literal contiguous
    # substring -- check the actual rendered bracketed form instead.
    text = _visible(_written_text(session))
    assert "[R]egister" in text
    assert "[L] Release" not in text


def test_managed_dns_status_offers_release_when_active(db, lane, sysop):
    from netbbs.managed_dns.state import OptIn, RegistrationStatus, set_opt_in, set_registered_name, set_registration_status

    set_opt_in(db, OptIn.ACCEPTED)
    set_registered_name(db, "myboard")
    set_registration_status(db, RegistrationStatus.PENDING)

    session = FakeSession(["d", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "[G]ive up name" in text
    assert "[N]ew name" in text
    assert "[R]egister" in text


def test_managed_dns_pending_rename_offers_cancel_change_without_hotkey_collisions(db, lane, sysop):
    from netbbs.managed_dns.state import (
        OptIn,
        RegistrationStatus,
        set_opt_in,
        set_previous_name,
        set_registered_name,
        set_registration_status,
    )

    set_opt_in(db, OptIn.ACCEPTED)
    set_registered_name(db, "newboard")
    set_previous_name(db, "oldboard")
    set_registration_status(db, RegistrationStatus.PENDING)

    session = FakeSession(["d", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "[C]ancel change" in text
    assert "[N]ew name" not in text
    assert "[G]ive up name" not in text


def test_managed_dns_abandoned_replacement_still_offers_cancel_change(
    db, lane, sysop, monkeypatch,
):
    from netbbs.managed_dns.state import (
        OptIn,
        RegistrationStatus,
        set_opt_in,
        set_previous_name,
        set_registered_name,
        set_registration_status,
    )

    set_opt_in(db, OptIn.ACCEPTED)
    set_registered_name(db, "newboard")
    set_previous_name(db, "oldboard")
    set_registration_status(db, RegistrationStatus.ABANDONED)

    cancelled = []

    async def fake_cancel(_session, _lane, _actor=None):
        cancelled.append(True)

    monkeypatch.setattr("netbbs.net.admin_system.cancel_registration_rename", fake_cancel)
    session = FakeSession(["d", "c", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "The new name is inactive" in text
    assert "[C]ancel change" in text
    assert "[N]ew name" not in text
    assert "[G]ive up name" not in text
    assert cancelled == [True]


def test_managed_dns_status_allows_recovery_registration_when_cached_status_is_active(
    db, lane, sysop, monkeypatch
):
    from netbbs.managed_dns import state
    from netbbs.managed_dns.state import OptIn, RegistrationStatus, set_opt_in, set_registered_name, set_registration_status

    # No service address at all -- the reverted-constant case now that
    # the shipped default names a deployed instance -- so the flow
    # reports why instead of opening an editor over nothing.
    monkeypatch.setattr(state, "DEFAULT_SERVICE_URL", None)
    set_opt_in(db, OptIn.ACCEPTED)
    set_registered_name(db, "myboard")
    set_registration_status(db, RegistrationStatus.PENDING)

    session = FakeSession(["d", "r", "b", "b"])
    _run(session, lane, sysop)
    # [R]egister was offered and reached the flow; with no service
    # address on this node it reports why rather than opening an editor
    # (issue #583).
    assert "isn't running yet" in _visible(_written_text(session))


def test_managed_dns_status_pauses_after_register_message_before_redraw(db, lane, sysop, monkeypatch):
    from netbbs.managed_dns import state

    monkeypatch.setattr(state, "DEFAULT_SERVICE_URL", None)
    session = FakeSession(["d", "r", "b", "b"])

    _run(session, lane, sysop)

    # No pause any more, and none needed: the register flow's outcome is
    # held and drawn on the *redrawn* status screen, directly above its
    # prompt, rather than under the clear that redraw starts with.
    text = _visible(_written_text(session))
    # [D] is the console's own shortcut, so the path is the one taken.
    redraw = text[text.rindex("SysOp › Managed DNS"):]
    assert text.count("SysOp › Managed DNS") == 2
    assert redraw.index("[R]egister") < redraw.index("isn't running yet") < redraw.index("Choice: ")
    assert "isn't running yet" not in text[: text.rindex("SysOp › Managed DNS")]


def test_managed_dns_status_rejects_the_release_hotkey_when_not_active(db, lane, sysop):
    session = FakeSession(["d", "g", "b", "b"])  # "g" is rejected -- no confirmation prompt follows
    _run(session, lane, sysop)


def test_managed_dns_status_register_hotkey_registers_end_to_end(db, lane, sysop):
    from netbbs.managed_dns.state import get_registered_name, set_node_fingerprint, set_service_url
    from services.managed_dns.server import ManagedDnsServer
    from services.managed_dns.store import Database as ManagedDnsServerDatabase

    async def scenario():
        backend_db = ManagedDnsServerDatabase(db.path.parent / "managed_dns_backend.db")
        server = ManagedDnsServer("127.0.0.1", 0, backend_db)
        await server.start()
        try:
            set_service_url(db, f"http://127.0.0.1:{server.port}")
            set_node_fingerprint(db, "fp-1")
            # admin_menu awaited directly, not via _run (which does its
            # own asyncio.run) -- the server above needs to keep running
            # in *this* coroutine's own event loop while the admin
            # screen dials it.
            session = FakeSession(["d", "r", "0", "1", "myboard", "0", "2", "r", "b", "b"])
            await admin_menu(session, lane, sysop)
        finally:
            await server.stop()
            backend_db.close()

    asyncio.run(scenario())
    assert get_registered_name(db) == "myboard"


def test_managed_dns_status_release_hotkey_releases_end_to_end(db, lane, sysop):
    from netbbs.managed_dns.state import RegistrationStatus, get_registration_status, set_node_fingerprint, set_service_url
    from services.managed_dns.server import ManagedDnsServer
    from services.managed_dns.store import Database as ManagedDnsServerDatabase

    async def scenario():
        backend_db = ManagedDnsServerDatabase(db.path.parent / "managed_dns_backend.db")
        server = ManagedDnsServer("127.0.0.1", 0, backend_db)
        await server.start()
        try:
            set_service_url(db, f"http://127.0.0.1:{server.port}")
            set_node_fingerprint(db, "fp-1")
            # Register first (outside the admin screen, to set up state),
            # then exercise the screen's own [G]ive up name hotkey.
            await admin_menu(FakeSession(["d", "r", "0", "1", "myboard", "0", "2", "r", "b", "b"]), lane, sysop)
            await admin_menu(FakeSession(["d", "g", "y", "b", "b"]), lane, sysop)
        finally:
            await server.stop()
            backend_db.close()

    asyncio.run(scenario())
    assert get_registration_status(db) is RegistrationStatus.RELEASED


def test_managed_dns_status_register_back_returns_straight_to_the_status(db, lane, sysop):
    """Codex review on #292: [B]ack out of the registration editor wrote
    no outcome, so the status screen must not hold a 'Press any key'
    pause for it."""
    from netbbs.managed_dns.state import get_registered_name, set_node_fingerprint, set_service_url

    set_service_url(db, "http://127.0.0.1:1")
    set_node_fingerprint(db, "fp-1")
    session = FakeSession(["d", "r", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "Managed DNS registration" in text
    assert text.count("Press any key to continue...") == 0
    assert get_registered_name(db) is None


# -- outbox: work-item inspection/replay/cancel (design doc §13.7) ----------


def test_outbox_option_hidden_without_link_context(db, lane, sysop):
    session = FakeSession(["o", "o", "b", "b"])
    _run(session, lane, sysop)  # _run's admin_menu call passes no link_context
    bell_index = session.written.index("\b \b\a")
    assert session.written[bell_index] == "\b \b\a"


def test_outbox_shows_no_items_yet_message(db, lane, sysop):
    link_context = _link_context()
    # A held status screen; with nothing recorded it offers only [B]ack.
    session = FakeSession(["o", "o", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))
    text = _visible(_written_text(session))
    assert "WORK ITEMS BY STATUS" in text
    assert "No outbound work items recorded yet." in text
    assert "[I]tems needing attention" not in text


def test_outbox_replays_a_dead_lettered_item(db, lane, sysop):
    from netbbs.link.work_items import KIND_LINK_MAIL_DELIVERY, _MAX_ATTEMPTS, enqueue_work_item_without_commit, record_failure

    item = enqueue_work_item_without_commit(db, kind=KIND_LINK_MAIL_DELIVERY, reference_id="msg1", target_fingerprint="fp1")
    for _ in range(_MAX_ATTEMPTS):
        item = record_failure(db, item, error="unreachable")
    assert item.status == "dead_lettered"

    from netbbs.link.work_items import list_work_items

    link_context = _link_context()
    # Status screen -> [I]tems -> the item -> its own detail screen, where
    # [R]eplay now is an offered action rather than a yes/no -> back on
    # the status screen, which shows the result.
    session = FakeSession(["o", "o", "i", "0", "1", "r", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _normalized_visible(_written_text(session))
    assert "Dead lettered: 1" in text
    assert "dead_lettered, 10 attempt(s)" in text  # the picker row
    assert "Status: dead lettered, 10 attempt(s) Last error: unreachable" in text  # the detail screen
    assert "[R]eplay now [D]elete [B]ack" in text
    assert "Replayed -- status is now 'pending'." in text
    assert [entry.status for entry in list_work_items(db)] == ["pending"]


def test_outbox_deletes_a_dead_lettered_item(db, lane, sysop):
    # Issue #1245: a recipient gone for good fails every replay; Delete
    # clears the item, and with it the dead-letter count.
    from netbbs.link.work_items import KIND_LINK_MAIL_DELIVERY, _MAX_ATTEMPTS, enqueue_work_item_without_commit, record_failure

    item = enqueue_work_item_without_commit(db, kind=KIND_LINK_MAIL_DELIVERY, reference_id="msg1", target_fingerprint="fp1")
    for _ in range(_MAX_ATTEMPTS):
        item = record_failure(db, item, error="unreachable")

    from netbbs.link.work_items import list_work_items

    link_context = _link_context()
    session = FakeSession(["o", "o", "i", "0", "1", "d", "y", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _normalized_visible(_written_text(session))
    assert "Delete this work item for good? The letter stays expired." in text
    assert "Deleted the link_mail_delivery to " in text
    assert "No outbound work items recorded yet." in text
    assert list_work_items(db) == []


def test_outbox_keeps_a_dead_lettered_item_when_delete_is_declined(db, lane, sysop):
    from netbbs.link.work_items import KIND_LINK_MAIL_DELIVERY, _MAX_ATTEMPTS, enqueue_work_item_without_commit, record_failure

    item = enqueue_work_item_without_commit(db, kind=KIND_LINK_MAIL_DELIVERY, reference_id="msg1", target_fingerprint="fp1")
    for _ in range(_MAX_ATTEMPTS):
        item = record_failure(db, item, error="unreachable")

    from netbbs.link.work_items import list_work_items

    session = FakeSession(["o", "o", "i", "0", "1", "d", "n", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=_link_context()))

    assert "Kept -- nothing was deleted." in _normalized_visible(_written_text(session))
    assert [entry.status for entry in list_work_items(db)] == ["dead_lettered"]


def test_outbox_cancels_a_retrying_item(db, lane, sysop):
    from netbbs.link.work_items import KIND_LINK_MAIL_ACK, enqueue_work_item_without_commit, record_failure

    item = enqueue_work_item_without_commit(db, kind=KIND_LINK_MAIL_ACK, reference_id="ack1", target_fingerprint="fp1")
    record_failure(db, item, error="connection refused")

    from netbbs.link.work_items import list_work_items

    link_context = _link_context()
    session = FakeSession(["o", "o", "i", "0", "1", "c", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _normalized_visible(_written_text(session))
    assert "Retrying: 1" in text
    assert "[C]ancel (stop retrying) [B]ack" in text
    assert "Cancelled -- status is now 'cancelled'." in text
    assert [entry.status for entry in list_work_items(db)] == ["cancelled"]


def _cancelled_work_item(db, sysop):
    from netbbs.link.work_items import KIND_LINK_MAIL_DELIVERY, cancel_work_item, enqueue_work_item_without_commit, record_failure

    item = enqueue_work_item_without_commit(db, kind=KIND_LINK_MAIL_DELIVERY, reference_id="msg1", target_fingerprint="fp1")
    record_failure(db, item, error="connection refused")
    return cancel_work_item(db, item.id, cancelled_by=sysop)


def test_outbox_replays_a_cancelled_item(db, lane, sysop):
    # Issue #1529: a SysOp who cancelled an item by mistake gets it back
    # from the console. The outcome shows on the Outbox's next redraw and
    # the replay is audited like any other.
    from netbbs.link.work_items import list_work_items
    from netbbs.moderation.log import list_actions_for_object

    item = _cancelled_work_item(db, sysop)
    session = FakeSession(["o", "o", "i", "0", "1", "r", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=_link_context()))

    text = _normalized_visible(_written_text(session))
    assert "Cancelled: 1" in text
    assert "[I]tems needing attention" in text
    assert "cancelled, 1 attempt(s)" in text  # the picker row
    assert "[R]eplay now [D]elete [B]ack" in text
    assert "[C]ancel (stop retrying)" not in text
    assert "Replayed -- status is now 'pending'." in text
    assert "Press any key" not in text
    assert [entry.status for entry in list_work_items(db)] == ["pending"]
    assert [e.action for e in list_actions_for_object(db, "link_work_item", item.id)][-1] == "replay_link_work_item"


def test_outbox_deletes_a_cancelled_item(db, lane, sysop):
    from netbbs.link.work_items import list_work_items

    _cancelled_work_item(db, sysop)
    session = FakeSession(["o", "o", "i", "0", "1", "d", "y", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=_link_context()))

    text = _normalized_visible(_written_text(session))
    assert "Delete this work item for good? The letter stays expired." in text
    assert "Deleted the link_mail_delivery to " in text
    assert list_work_items(db) == []


def test_outbox_cancelled_item_help_names_replay_and_delete(db, lane, sysop):
    from netbbs.net.char_input import HELP_KEY

    _cancelled_work_item(db, sysop)
    session = FakeSession(["o", "o", "i", "0", "1", HELP_KEY, " ", "b", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=_link_context()))

    text = _normalized_visible(_written_text(session))
    assert "Retry from scratch; un-expires its letter" in text
    assert "Forget it; its letter stays expired" in text
    assert "Stop retrying; its letter expires" not in text


def test_outbox_offers_no_items_for_pending_or_pushed_work(db, lane, sysop):
    # Pending goes out on its own next sync pass and pushed already went:
    # neither is listed, so neither can be replayed from the console.
    from netbbs.link.work_items import KIND_LINK_MAIL_ACK, KIND_LINK_MAIL_DELIVERY, enqueue_work_item_without_commit, record_success

    enqueue_work_item_without_commit(db, kind=KIND_LINK_MAIL_DELIVERY, reference_id="msg1", target_fingerprint="fp1")
    pushed = enqueue_work_item_without_commit(db, kind=KIND_LINK_MAIL_ACK, reference_id="ack1", target_fingerprint="fp1")
    record_success(db, pushed)

    session = FakeSession(["o", "o", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=_link_context()))

    text = _normalized_visible(_written_text(session))
    assert "Pending: 1" in text
    assert "Pushed: 1" in text
    assert "Nothing currently retrying, dead-lettered or cancelled." in text
    assert "[I]tems needing attention" not in text
    assert "[R]eplay now" not in text


# -- Link status (issue #60, narrow scope) -----------------------------------


def test_link_status_option_hidden_without_link_context(db, lane, sysop):
    session = FakeSession(["o", "l", "b", "b"])
    _run(session, lane, sysop)  # _run's admin_menu call passes no link_context
    bell_index = session.written.index("\b \b\a")
    assert session.written[bell_index] == "\b \b\a"


def test_link_status_screen_shows_summary_counts(db, lane, sysop):
    import dataclasses

    from netbbs.link.boards import LinkConfigSnapshot

    link_context = _link_context()
    link_context = dataclasses.replace(
        link_context,
        link_config=LinkConfigSnapshot(
            outgoing_only=True,
            advertised_host=None,
            advertised_port=None,
            seeds=("http://seed.example:7862",),
            sync_interval_seconds=300.0,
            relay_serving_enabled=True,
            max_relay_clients=20,
            max_peers=1000,
            max_carried_boards=500,
            max_carried_channels=500,
        ),
    )
    link_context.link_node.boards["board-1"] = object()
    link_context.link_node.known_event_ids.add("event-1")

    # Two pages on an 80x24 terminal: relays and content are a page on.
    session = FakeSession(["o", "l", "PAGE_DOWN", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _normalized_visible(_written_text(session))
    assert "IDENTITY Node: NetBBS" in text
    assert f"Technical identity: {link_context.node_identity.fingerprint}" in text
    assert "Mode: [OUTGOING ONLY]" in text
    assert "Advertised address" not in text  # outgoing-only nodes advertise none
    assert "Verified peers: 0/1000" in text
    assert "Configured seeds: 1" in text
    assert "Relay-serving: on (0/20 slots in use)" in text
    assert "Linked boards: 1" in text
    assert "Known events: 1" in text
    assert "[P]eers" not in text  # no node on the map to pick from


def test_link_status_screen_lists_relay_mail_per_recipient_with_its_oldest_deposit(db, lane, sysop):
    """Issue #891: the relay view shows, per recipient, how much this node
    holds for it and how long the oldest envelope has waited -- the only way
    a SysOp can see a recipient that is not coming back before its mail is
    dropped."""
    from datetime import datetime, timedelta, timezone

    from netbbs.link.events import build_link_message
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.relay_mailbox import deposit_relay_mailbox_envelope

    sender = bootstrap_node_identity("sender")
    recipient = "f" * 64

    def _message(user):
        return build_link_message(
            signing_identity=sender.signing_key, home_node_fingerprint=sender.fingerprint,
            local_user_id=user, recipient_home_node_fingerprint=recipient,
            recipient_local_user_id="someone", confidentiality_tier="tier1_home_node_key",
            ciphertext=b"opaque", created_at="2026-01-01T00:00:00+00:00",
        )

    oldest = _message("first")
    deposit_relay_mailbox_envelope(db, recipient, oldest)
    deposit_relay_mailbox_envelope(db, recipient, _message("second"))
    twelve_days_ago = datetime.now(timezone.utc) - timedelta(days=12, hours=1)
    db.connection.execute(
        "UPDATE link_relay_mailbox SET received_at = ? WHERE content_id = ?",
        (twelve_days_ago.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), oldest.content_id),
    )
    db.connection.commit()

    session = FakeSession(["o", "l", "PAGE_DOWN", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=_link_context()))

    text = _normalized_visible(_written_text(session))
    assert "Relay mailbox: 2 envelope(s) held for 1 recipient(s), each kept up to 30 days" in text
    assert "Held for Envelopes Oldest" in text
    assert "Unknown node ffffff 2/50 12 days ago" in text


def test_link_status_screen_reads_the_current_node_name(db, lane, sysop):
    from netbbs.config import set_node_display_name

    session = FakeSession(["o", "l", "b", "b", "b"])
    assert session.node_display_name == "NetBBS"
    set_node_display_name(db, "Renamed While Connected")

    asyncio.run(admin_menu(session, lane, sysop, link_context=_link_context()))

    assert "Node: Renamed While Connected" in _normalized_visible(_written_text(session))


def test_link_status_screen_can_acknowledge_identity_change_notices(db, lane, sysop):
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.node_profiles import list_identity_observations
    from netbbs.link.protocol import LinkNode
    from netbbs.link.store import save_peer

    link_context = _link_context()
    peer_identity = bootstrap_node_identity("renamed-peer")
    peer_node = LinkNode(identity=peer_identity)
    first = peer_node.handle_hello(peer_node.build_hello(
        addresses=None, outgoing_only=True, created_at="2026-09-03T12:00:00+00:00",
        friendly_name="Old Name",
    ))
    save_peer(db, first)
    for index in range(6):
        changed = peer_node.handle_hello(peer_node.build_hello(
            addresses=None, outgoing_only=True,
            created_at=f"2026-09-03T13:0{index}:00+00:00",
            friendly_name=f"New Name {index}",
        ))
        save_peer(db, changed)
    link_context.link_node.peers[changed.fingerprint] = changed

    session = FakeSession(["o", "l", "a", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    assert "Identity changes acknowledged." in _written_text(session)
    remaining = list_identity_observations(db)
    assert len(remaining) == 1
    assert remaining[0].previous_friendly_name == "Old Name"


def test_link_status_screen_prioritizes_a_cryptographic_identity_warning(
    db, lane, sysop,
):
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.protocol import LinkNode
    from netbbs.link.store import save_peer

    link_context = _link_context()

    def descriptor(node, *, name, minute):
        return node.handle_hello(node.build_hello(
            addresses=None,
            outgoing_only=True,
            created_at=f"2026-09-03T13:{minute:02d}:00+00:00",
            friendly_name=name,
        ))

    familiar = LinkNode(identity=bootstrap_node_identity("familiar-warning"))
    changed = LinkNode(identity=bootstrap_node_identity("changed-warning"))
    save_peer(db, descriptor(familiar, name="Familiar Warning", minute=0))
    current = descriptor(changed, name="Familiar Warning", minute=1)
    save_peer(db, current)
    for index in range(6):
        current = descriptor(changed, name=f"Benign Rename {index}", minute=index + 2)
        save_peer(db, current)
    link_context.link_node.peers[current.fingerprint] = current

    # The notices are their own section of the paged panel, a page on
    # from the node's identity.
    session = FakeSession(["o", "l", "PAGE_DOWN", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _normalized_visible(_written_text(session))
    assert "IDENTITY CHANGES Identity changes observed: 7 (1 cryptographic)" in text
    assert "cryptographic identity presented as Familiar Warning changed" in text
    assert "could indicate impersonation" in text


def test_link_status_identity_changes_say_when_each_was_seen(db, lane, sysop):
    """Issue #1043: without a time a SysOp could not tell a change seen this
    morning from one weeks old. Each change shows when it was observed, in
    the node's display format, newest first."""
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.protocol import LinkNode
    from netbbs.link.store import save_peer
    from netbbs.timeutil import format_for_display, resolve_display_preferences

    link_context = _link_context()
    node = LinkNode(identity=bootstrap_node_identity("renamed-node"))
    for minute, name in ((0, "Old Name"), (1, "Middle Name"), (2, "New Name")):
        record = node.handle_hello(node.build_hello(
            addresses=None, outgoing_only=True,
            created_at=f"2026-09-03T13:{minute:02d}:00+00:00", friendly_name=name,
        ))
        save_peer(db, record)
    link_context.link_node.peers[record.fingerprint] = record
    rows = db.connection.execute(
        "SELECT id FROM link_node_identity_observations WHERE kind <> 'first_seen' ORDER BY id"
    ).fetchall()
    assert len(rows) == 2
    stamps = ["2026-08-01T09:15:00.000000Z", "2026-09-30T21:40:00.000000Z"]
    for row, stamp in zip(rows, stamps):
        db.connection.execute(
            "UPDATE link_node_identity_observations SET observed_at = ? WHERE id = ?", (stamp, row["id"])
        )
    db.connection.commit()
    display_format, display_timezone = resolve_display_preferences(db)
    older, newer = (
        format_for_display(stamp, override_format=display_format, override_timezone=display_timezone)
        for stamp in stamps
    )

    session = FakeSession(["o", "l", "PAGE_DOWN", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _normalized_visible(_written_text(session))
    section = text[text.index("IDENTITY CHANGES"):]
    assert "When" in section and "Change" in section
    assert newer in section and older in section
    assert section.index(newer) < section.index(older), "newest first"


def test_repair_carried_posts_screen_reports_nothing_to_do_when_caught_up(db, lane, sysop):
    link_context = _link_context()

    # The outcome is a held screen of its own, left with [B]ack.
    session = FakeSession(["o", "r", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _normalized_visible(_written_text(session))
    assert "Operations › Repair carried posts" in text
    assert "Result: nothing to do" in text
    assert session._inputs == []


def test_repair_carried_posts_screen_materializes_a_missing_gap(db, lane, sysop):
    import json

    from netbbs.boards.boards import create_board
    from netbbs.link.boards import link_board
    from netbbs.link.events import build_board_post

    link_context = _link_context()
    board = create_board(db, "General", creator=sysop)
    link_board(db, board, node_identity=link_context.node_identity)

    post = build_board_post(
        signing_identity=link_context.node_identity.signing_key,
        home_node_fingerprint=link_context.node_identity.fingerprint,
        local_user_id="wanderer",
        board_id=board.board_id,
        subject="hello",
        body="world",
        created_at="2026-01-01T00:00:00Z",
    )
    # Simulate the pre-materialization-feature gap directly (this
    # screen's own job is exercising rebuild_carried_post_materialization
    # through the UI, not proving that function's own logic -- see
    # tests/test_link_boards.py for that).
    db.connection.execute(
        "INSERT INTO link_events (content_id, sender_fingerprint, object_type, envelope_json, received_at) "
        "VALUES (?, ?, 'board_post', ?, ?)",
        (post.content_id, "some-peer-fingerprint", json.dumps(post.to_dict()), "2026-01-01T00:00:00Z"),
    )
    db.connection.commit()

    session = FakeSession(["o", "r", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _normalized_visible(_written_text(session))
    assert "Result: materialized 1 missing row(s)" in text
    row = db.connection.execute("SELECT subject FROM posts WHERE post_id = ?", (post.content_id,)).fetchone()
    assert row["subject"] == "hello"


def test_diagnostic_log_screen_reports_nothing_logged_yet(db, lane, sysop):
    link_context = _link_context()

    # A held, titled screen (no "Diagnostic log:" heading line), left with [B]ack.
    session = FakeSession(["o", "d", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _visible(_written_text(session))
    assert "Operations › Diagnostic log" in text
    assert "Nothing logged yet." in text
    assert session._inputs == []


def test_diagnostic_log_screen_lists_and_shows_entry_detail(db, lane, sysop):
    link_context = _link_context()
    db.connection.execute(
        "INSERT INTO link_diagnostic_log (level, logger_name, message, created_at) "
        "VALUES ('WARNING', 'netbbs.link.sync', 'could not complete hello with seed X', '2026-01-01T00:00:00Z')"
    )
    db.connection.commit()

    # Entry detail is a screen of its own; [B]ack returns to the picker,
    # so one more "b" leaves that.
    session = FakeSession(["o", "d", "0", "1", "b", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    visible = _visible(_written_text(session))
    detail = visible[visible.index("Diagnostic log › Diagnostic entry"):]
    detail = _normalized_visible(detail[: detail.index("Choice: ")])
    assert re.search(r"When: \d{2}\.\d{2}\.\d{4} \d{2}:\d{2} Level: WARNING Logger: netbbs\.link\.sync ", detail), detail
    assert "Message: could not complete hello with seed X" in detail


def test_diagnostic_log_screen_order_toggle_reverses_display_order(db, lane, sysop):
    """Issue #101a's order toggle, now the picker's own [O]rder key
    (issue #282): one press flips the newest-first default to oldest
    first, with nothing asked on entry."""
    link_context = _link_context()
    for i in range(2):
        db.connection.execute(
            "INSERT INTO link_diagnostic_log (level, logger_name, message, created_at) "
            "VALUES ('WARNING', 'netbbs.link.sync', ?, ?)",
            (f"failure {i}", f"2026-01-0{i + 1}T00:00:00Z"),
        )
    db.connection.commit()

    session = FakeSession(["o", "d", "o", "b", "b", "b"])  # "o" -> oldest first
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _visible(_written_text(session))
    assert "Show newest first?" not in text
    # Newest-first on entry, nothing asked: the first render's rows
    # (everything before its own "Sort: newest first" trailer) show the
    # newest entry ("failure 1") first ...
    first_trailer = text.index("Sort: newest first")
    first_render = text[:first_trailer]
    assert first_render.index("failure 1") < first_render.index("failure 0")
    # ... then after [O]rder the redrawn rows show the oldest entry
    # ("failure 0") first -- proves the toggle actually reordered the
    # displayed rows, not just relabeled them.
    second_render = text[first_trailer:]
    assert "Sort: oldest first" in second_render
    assert second_render.index("failure 0") < second_render.index("failure 1")


def test_diagnostic_log_screen_colors_level_by_severity(db, lane, sysop):
    """Issue #101c: the detail view's Level field is colorized, and an
    ERROR entry reads as more urgent (ALERT_COLOR) than a WARNING one
    (WARNING_COLOR) -- not both flattened to the same color."""
    from netbbs.rendering import ALERT_COLOR

    link_context = _link_context()
    db.connection.execute(
        "INSERT INTO link_diagnostic_log (level, logger_name, message, created_at) "
        "VALUES ('ERROR', 'netbbs.link.sync', 'dial failed', '2026-01-01T00:00:00Z')"
    )
    db.connection.commit()

    session = FakeSession(["o", "d", "0", "1", "b", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _written_text(session)
    # The label is its own coloured run now, padded out to the value column.
    level_value = colored("ERROR", fg_color=ALERT_COLOR, bold=True)
    assert re.search(r"Level:(?:\x1b\[[0-9;]*m)* +" + re.escape(level_value), text)


def test_diagnostic_log_tail_screen_shows_seeded_entries_and_stops_on_any_key(db, lane, sysop):
    """Issue #101b: entering [F]ollow shows the existing log immediately
    (the "seed"), and any keystroke ends the tail and returns to the
    System menu -- doesn't require a specific stop key."""
    link_context = _link_context()
    db.connection.execute(
        "INSERT INTO link_diagnostic_log (level, logger_name, message, created_at) "
        "VALUES ('WARNING', 'netbbs.link.sync', 'seeded entry', '2026-01-01T00:00:00Z')"
    )
    db.connection.commit()

    session = FakeSession(["o", "w", "x", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _visible(_written_text(session))
    assert "Diagnostic log (live)" in text
    assert "seeded entry" in text
    assert "Observe the running node" in text.split("Diagnostic log (live)")[-1]  # back at Operations -- tail actually ended


def test_diagnostic_log_tail_screen_appends_entries_written_while_watching(db, lane, monkeypatch):
    """The actual "live" property: an entry written *after* the tail
    screen is already open shows up without backing out and reopening
    it. Drives `_diagnostic_log_tail_screen` directly (not through the
    full scripted admin_menu) since this needs real concurrency --
    inserting a row *while* the tail loop's poll is in flight -- that a
    single ordered FakeSession input queue can't express."""

    poll_interval = 0.02
    monkeypatch.setattr(admin_maintenance, "_DIAGNOSTIC_TAIL_POLL_INTERVAL_SECONDS", poll_interval)

    db.connection.execute(
        "INSERT INTO link_diagnostic_log (level, logger_name, message, created_at) "
        "VALUES ('WARNING', 'netbbs.link.sync', 'seeded entry', '2026-01-01T00:00:00Z')"
    )
    db.connection.commit()

    class _SlowKeySession(FakeSession):
        # Long enough for several 0.02s poll ticks to fire first -- the
        # whole point is to observe the tail loop pick up a row inserted
        # *after* it started, not just its initial seed.
        async def read_key(self, echo: bool = True) -> str:
            await asyncio.sleep(poll_interval * 5)
            return await super().read_key(echo=echo)

    session = _SlowKeySession(["x"])

    async def scenario():
        task = asyncio.create_task(admin_maintenance._diagnostic_log_tail_screen(session, lane))
        await asyncio.sleep(poll_interval * 2)
        db.connection.execute(
            "INSERT INTO link_diagnostic_log (level, logger_name, message, created_at) "
            "VALUES ('ERROR', 'netbbs.link.sync', 'new failure while watching', '2026-01-01T00:00:01Z')"
        )
        db.connection.commit()
        await asyncio.wait_for(task, timeout=5.0)

    asyncio.run(scenario())

    text = _written_text(session)
    assert "seeded entry" in text
    assert "new failure while watching" in text


def test_link_status_screen_lists_and_shows_peer_detail(db, lane, sysop):
    """Issue #777: `[P]eers` opens the node map, which replaced the
    verified-peer list and keeps everything that list showed a SysOp."""
    from netbbs.link.events import build_endpoint_descriptor
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.protocol import PeerRecord
    from netbbs.link.store import save_peer

    link_context = _link_context()
    peer_identity = bootstrap_node_identity("elsewhere")
    descriptor = build_endpoint_descriptor(
        signing_identity=peer_identity.signing_key,
        subject_fingerprint=peer_identity.fingerprint,
        addresses=[{"protocol": "tcp", "address": "203.0.113.5", "port": 7862}],
        outgoing_only=False,
        created_at="2026-01-01T00:00:00+00:00",
    )
    peer = PeerRecord(
        fingerprint=peer_identity.fingerprint,
        root_public_key=bytes(peer_identity.root.verify_key),
        transitions=peer_identity.transitions,
        descriptor=descriptor,
    )
    save_peer(db, peer)
    link_context.link_node.peers[peer.fingerprint] = peer

    # [P]eers -> the node map -> the peer's own detail screen, left with
    # [B]ack (the stray "x" is refused, not taken as "any key") -> the map
    # -> Link status.
    session = FakeSession(["o", "l", "p", "0", "1", "x", "b", "b", "b", "b", "b"])
    session.terminal_height = 60  # the whole detail on one page
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    visible = _visible(_written_text(session))
    assert "Link status › Nodes known to NetBBS" in visible
    text = _normalized_visible(visible)
    detail = text[text.index("Name: Unnamed linked node"):]
    detail = detail[: detail.index("Choice: ")]
    assert f"Technical identity: {peer.fingerprint}" in detail
    assert "Known: direct" in detail
    assert "Kind: full peer" in detail
    assert "Reliability: 0.50" in detail
    assert "Last heard:" in detail
    assert "Address: tcp://203.0.113.5:7862" in detail
    assert "We relay for it: no" in detail and "It relays for us: no" in detail
    assert "Identity trust: probationary" in detail
    assert "Press any key" not in visible


def test_link_status_screen_draws_the_whole_panel_before_offering_to_acknowledge(db, lane, sysop):
    """Issue #282: the acknowledge question used to sit mid-render, so
    on a node with a security notice the mode/peer half of the panel
    was only drawn after answering it. [B]ack must leave the notices
    exactly as they were."""
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.node_profiles import list_identity_observations
    from netbbs.link.protocol import LinkNode
    from netbbs.link.store import save_peer

    link_context = _link_context()
    peer_identity = bootstrap_node_identity("renamed-peer")
    peer_node = LinkNode(identity=peer_identity)
    first = peer_node.handle_hello(peer_node.build_hello(
        addresses=None, outgoing_only=True, created_at="2026-09-03T12:00:00+00:00",
        friendly_name="Old Name",
    ))
    save_peer(db, first)
    changed = peer_node.handle_hello(peer_node.build_hello(
        addresses=None, outgoing_only=True, created_at="2026-09-03T13:00:00+00:00",
        friendly_name="New Name",
    ))
    save_peer(db, changed)
    link_context.link_node.peers[changed.fingerprint] = changed
    before = len(list_identity_observations(db))
    assert before >= 1

    # The panel is paged now, so "the whole panel" is every page of it:
    # the script turns the page ([>] rather than [N], since [P]eers owns
    # "p" here) through all three and then leaves, and never answers
    # anything. (Issue #777's dial-in row made it three pages.)
    session = FakeSession(["o", "l", ">", ">", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _visible(_written_text(session))
    assert "Acknowledge these identity changes" not in text
    # Acknowledging is an action-bar hotkey, offered on the very first
    # page beside [P]eers, not a question in the middle of the panel.
    panel = text[text.index("Operations › Link status"):]
    first_page = panel[: panel.index("Choice: ")]
    assert "[P]eers" in first_page and "[A]cknowledge identity changes" in first_page
    assert "[>] Next" in first_page
    # The rest of the panel was drawn without answering anything first.
    assert panel.index("Identity changes observed") < panel.index("Known events:")
    assert "Identity changes acknowledged." not in panel
    assert len(list_identity_observations(db)) == before


def test_drain_prelude_back_leaves_the_schedule_untouched(db, lane, sysop):
    """Issue #282: checking the countdown on an already-scheduled drain
    used to require answering "Cancel it?" and then landed in the
    scheduling editor anyway. [B]ack now leaves it exactly as it was."""
    async def scenario():
        node_controls = _node_controls()
        loop = asyncio.get_running_loop()
        first_task = asyncio.create_task(asyncio.Event().wait())
        node_controls.drain_scheduler.schedule(first_task, deadline=loop.time() + 60.0, message=None)

        admin_session = FakeSession(["n", "d", "b", "b", "b", "b"])
        await admin_menu(admin_session, lane, sysop, node_controls=node_controls)

        text = _visible(_written_text(admin_session))
        assert "already scheduled" in text
        assert "Cancel it?" not in text
        assert "[C]ancel it" in text and "[R]eplace it" in text
        assert "Schedule drain" not in text  # the editor was never entered
        assert node_controls.drain_scheduler.is_scheduled() is True
        assert not first_task.cancelled()

        first_task.cancel()
        await asyncio.gather(first_task, return_exceptions=True)

    asyncio.run(scenario())


def test_gc_screen_back_leaves_reclaimable_blobs_alone(db, lane, sysop):
    import os
    import time

    from netbbs.files.areas import create_file_area
    from netbbs.files.entries import delete_file, upload_file
    from netbbs.files.storage import storage_path_for

    area = create_file_area(db, "Docs", creator=sysop)
    entry = upload_file(db, area, sysop, "file.txt", b"hello")
    blob_path = storage_path_for(db, entry.sha256)
    delete_file(db, entry, deleted_by=sysop)
    backdated = time.time() - 7200
    os.utime(blob_path, (backdated, backdated))

    session = FakeSession(["m", "f", "g", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "Reclaim this space now?" not in text
    assert "[R]eclaim now" in text
    assert blob_path.exists()


# -- redraw-in-place (dogfood feature request, issue #160's rollout follow-up) --


def test_redraw_in_place_off_by_default_never_clears(db, lane, sysop):
    """Off by default -- every screen this session touches (console,
    Users, Operations) renders byte-for-byte as before, no clear_screen()
    anywhere, exactly matching the pilot's own default behavior."""
    from netbbs.rendering import clear_screen

    session = FakeSession(["u", "b", "o", "b", "b"])
    _run(session, lane, sysop)
    assert clear_screen() not in _written_text(session)


def test_redraw_in_place_clears_the_dict_based_dashboard(db, lane, sysop):
    """The SysOp console itself uses a `state` dict, not the plain
    `description_level`-style parameter threading every other screen in
    this file uses -- verified separately since it's a different code
    shape. `[R]efresh` redraws the same screen in place."""
    from netbbs.net.redraw_preference import set_redraw_in_place_enabled
    from netbbs.rendering import clear_screen

    set_redraw_in_place_enabled(db, sysop, True)
    session = FakeSession(["r", "b"])
    _run(session, lane, sysop)
    # Entered once (first draw) + redrawn once more after [R]efresh.
    assert _written_text(session).count(clear_screen()) == 2


def test_redraw_in_place_clears_a_dispatcher_and_draw_function_screen(db, lane, sysop):
    """Most screens in this file follow the "top-level entry resolves
    once, a separate _draw_X function renders" shape (e.g. Users) --
    verified here since it's the majority pattern across this sweep."""
    from netbbs.net.redraw_preference import set_redraw_in_place_enabled
    from netbbs.rendering import clear_screen

    set_redraw_in_place_enabled(db, sysop, True)
    session = FakeSession(["u", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Users" in text
    assert clear_screen() in text


def test_redraw_in_place_clears_a_direct_render_loop_screen(db, lane, sysop):
    """A minority of screens in this file render directly inside their
    own `while True:` loop instead of delegating to a separate _draw_X
    function (e.g. Operations) -- verified here as the other distinct
    shape this sweep had to handle."""
    from netbbs.net.redraw_preference import set_redraw_in_place_enabled
    from netbbs.rendering import clear_screen

    set_redraw_in_place_enabled(db, sysop, True)
    session = FakeSession(["o", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Operations" in text
    assert clear_screen() in text


def test_sysop_console_shows_active_session_count_without_a_fake_capacity_gauge(db, lane, sysop):
    """SysOp console shows the live active-session count as a bare number
    (PR #197 review, finding #2): no configured session-capacity limit
    exists anywhere in this codebase, and the gauge this used to render
    was denominated by `max(10, active_sessions)` -- a placeholder that
    made the bar permanently 100%-full and red for any count above 10,
    an identical "at capacity" alarm for 11 sessions and 10,000. An
    unbounded count has no natural gauge, so it stands alone instead."""
    node_controls = _node_controls()

    async def _test():
        s1 = FakeSession()
        node_controls.session_registry.enter(s1)
        session = FakeSession(["b"])
        await admin_menu(session, lane, sysop, node_controls=node_controls)
        return _visible(_written_text(session))

    text = asyncio.run(_test())
    assert "Active sessions: 1" in text
    assert "█░░░░░░░░░" not in text


def test_users_menu_shows_consistent_dashboard_frame_and_telemetry(db, lane, sysop):
    """Users sub-console shares clean double_frame panel with accounts telemetry (Issue #187)."""
    session = FakeSession(["u", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "╔" in text and "╚" in text
    assert "ACCOUNTS" in text
    assert "Total users:" in text
    assert "Active ratio: [" in text


def test_content_menu_shows_consistent_dashboard_frame_and_telemetry(db, lane, sysop):
    """Content sub-console shares clean double_frame panel with content telemetry (Issue #187)."""
    session = FakeSession(["c", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "╔" in text and "╚" in text
    assert "CONTENT" in text
    assert "Message boards:" in text
    assert "MODERATION QUEUE" in text
    assert "Pending review: 0" in text
    assert "All clear" in text


def test_operations_menu_shows_consistent_dashboard_frame_and_telemetry(db, lane, sysop):
    """Operations sub-console shares clean double_frame panel with operations telemetry (Issue #187)."""
    node_controls = _node_controls()
    session = FakeSession(["o", "b", "b"])
    asyncio.run(
        admin_menu(session, lane, sysop, node_controls=node_controls)
    )
    text = _visible(_written_text(session))
    assert "╔" in text and "╚" in text
    assert "NODE HEALTH" in text
    assert "LINK OPERATIONS" in text
    assert "Active sessions: 0" in text
    # No fake-capacity gauge for an unbounded session count (PR #197
    # review, finding #2) -- see the sibling test on the landing page.
    assert "░░░░░░░░░░" not in text


def test_sysop_subconsoles_ascii_fallback(db, lane, sysop):
    """When unicode_style is False, sub-consoles degrade to unboxed ASCII telemetry cleanly."""
    from netbbs.net.unicode_style_preference import set_unicode_style_enabled
    set_unicode_style_enabled(db, sysop, False)

    session = FakeSession(["u", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "╔" not in text
    assert "╚" not in text
    assert "ACCOUNTS" in text
    assert "Total users:" in text
    assert "[##" in text or "[.." in text


def test_subconsoles_adapt_to_40x24_terminal(db, lane, sysop):
    """On a 40x24 terminal, sub-consoles compact telemetry panels and collapse descriptions (PR #197 review)."""
    # Content sub-console
    content_session = FakeSession(["c", "b", "b"])
    content_session.terminal_width = 40
    content_session.terminal_height = 24
    _run(content_session, lane, sysop)
    content_text = _visible(_written_text(content_session))
    assert "CONTENT:" in content_text
    assert "MODERATION QUEUE:" in content_text
    assert "Choice: " in content_text

    # Operations sub-console with full Link context and node controls
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.protocol import LinkNode
    from netbbs.link.boards import LinkContext

    identity = bootstrap_node_identity("testnode")
    node = LinkNode(identity=identity)
    link_context = LinkContext(link_node=node)
    node_controls = _node_controls()

    ops_session = FakeSession(["o", "b", "b"])
    ops_session.terminal_width = 40
    ops_session.terminal_height = 24
    asyncio.run(
        admin_menu(ops_session, lane, sysop, node_controls=node_controls, link_context=link_context)
    )
    ops_text = _visible(_written_text(ops_session))
    assert "NODE HEALTH:" in ops_text
    assert "LINK OPERATIONS:" in ops_text
    assert "Choice: " in ops_text


def test_very_short_terminal_omits_dashboard_panel(db, lane, sysop):
    """When terminal height is < 18, dashboard panel is suppressed so menus still fit."""
    session = FakeSession(["c", "b", "b"])
    session.terminal_height = 14
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "MODERATION QUEUE" not in text
    assert "Choice: " in text


# -- PR #197 review follow-up: box overflow, capacity-gauge, and stale-
# snapshot findings (both the Codex bot's inline review comments and an
# independent /code-review pass) -----------------------------------------


def _assert_double_frame_rows_match_border(text: str, label: str) -> None:
    """`double_frame` pads every content row to its own declared `width`
    -- but nothing upstream of it ever enforced that a caller's content
    actually fit that width first (its own docstring: callers own
    truncating/wrapping their own content). A caller passing a row wider
    than the frame budget silently pushed that one row's right border
    past where every other row's border sits. Mirrors the identical
    checker Voidrunner's own suite already uses for that
    module's own unrelated `╭│╰`-style boxes."""
    lines = [_ANSI_RE.sub("", line) for line in text.split("\r\n")]
    border_widths = {len(l) for l in lines if l.strip().startswith(("╔", "╚"))}
    assert len(border_widths) <= 1, f"{label}: inconsistent frame widths {border_widths}"
    if not border_widths:
        return
    (border_width,) = border_widths
    for line in lines:
        if line.strip().startswith("║"):
            assert line.rstrip().endswith("║"), f"{label}: right border missing: {line!r}"
            assert len(line) == border_width, (
                f"{label}: content row width {len(line)} != frame width {border_width}: {line!r}"
            )


def test_compact_subconsole_panels_fit_the_frame_at_40x24(db, lane, sysop):
    """Every compact-mode telemetry row must fit inside its own
    `double_frame` at the narrowest terminal these sub-consoles branch
    on (PR #197 review, finding #3): `counts_row`/`telemetry_gauge`
    output has no notion of a target width, and `double_frame` never
    truncates or wraps its input, so a compact panel with several
    fields silently ran the box's right border open at 40 columns."""
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.protocol import LinkNode
    from netbbs.link.boards import LinkContext

    identity = bootstrap_node_identity("testnode")
    link_context = LinkContext(link_node=LinkNode(identity=identity))
    node_controls = _node_controls()

    for choice, label in (("u", "users"), ("c", "content"), ("o", "operations")):
        session = FakeSession([choice, "b", "b"])
        session.terminal_width = 40
        session.terminal_height = 24
        asyncio.run(
            admin_menu(session, lane, sysop, node_controls=node_controls, link_context=link_context)
        )
        text = _written_text(session)
        _assert_double_frame_rows_match_border(text, label)


def test_subconsole_panel_survives_a_pathologically_narrow_terminal(db, lane, sysop):
    """A client can legitimately report `terminal_width` as low as 1
    (`netbbs.net.session.clamp_terminal_size` only floors it there) --
    `double_frame` itself raises `ValueError` below width 4, and the
    compact-panel code gated rendering only on `terminal_height >= 18`,
    never on width, so this used to crash the SysOp console outright
    (PR #197 review, finding #4)."""
    for width in (1, 2, 3):
        session = FakeSession(["u", "b", "b"])
        session.terminal_width = width
        session.terminal_height = 20
        _run(session, lane, sysop)  # must not raise
        # The prompt is width-aware now, so on a terminal narrower than
        # itself it arrives wrapped, a few characters to a row.
        assert "Choice:" in re.sub(r"\s", "", _visible(_written_text(session)))


def test_sysop_count_excludes_disabled_sysops(db, lane, sysop):
    """The Users sub-console's `SysOps` telemetry must use the same
    "usable SysOp" definition `count_sysops` already establishes
    elsewhere (PR #197 review, finding #5) -- not a bare `user_level >=
    SYSOP_LEVEL` filter, which still counted a disabled SysOp-level
    account as able to administer the node."""
    from netbbs.auth.users import set_user_disabled

    other = create_user(db, "other-sysop", password="hunter2", user_level=SYSOP_LEVEL)
    set_user_disabled(db, other, True, changed_by=sysop)

    session = FakeSession(["u", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "SysOps: 1" in text
    assert "SysOps: 2" not in text


def test_operations_compact_panel_omits_diagnostics_without_link_context(db, lane, sysop):
    """Without a `link_context`, `_load_ops` deliberately never queries
    the diagnostic log -- the compact panel used to render a bare
    'Recent errors: 0  warnings: 0' anyway, claiming a check that never
    happened (PR #197 review, finding #7)."""
    node_controls = _node_controls()
    session = FakeSession(["o", "b", "b"])
    session.terminal_width = 40
    session.terminal_height = 24
    asyncio.run(admin_menu(session, lane, sysop, node_controls=node_controls))
    text = _visible(_written_text(session))
    assert "NODE HEALTH:" in text
    assert "Recent errors" not in text


def test_operations_compact_panel_keeps_standalone_warning(db, lane, sysop):
    """Compact mode must keep the same "the node isn't running"
    explanation the non-compact layout already
    shows when `node_controls` is `None` (PR #197 review, finding #6) --
    it used to render only the bare NODE HEALTH badge with no
    explanation at a narrow terminal. At this width the full sentence no
    longer fits one boxed line, so it's word-wrapped across two (a
    follow-up Codex finding on top of #6 itself: the first fix restored
    the message but let it overflow its own frame) -- check both halves
    landed and the box border still fits, rather than the old one-line
    substring check."""
    session = FakeSession(["o", "b", "b"])
    session.terminal_width = 40
    session.terminal_height = 24
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "The node isn't running, so there" in text
    assert "node to get them." in text
    _assert_double_frame_rows_match_border(text, "operations_compact_standalone_warning")


def test_offline_console_says_whether_the_node_is_running(db, lane, sysop, monkeypatch):
    """Issue #834 (F013): "Live node controls unavailable in standalone
    mode" read as "because I declined Link". The console says what is
    actually the case: the node is not running, or this console is not
    the node."""
    from netbbs.net import admin_flow as admin_flow_module

    session = FakeSession(["b"])
    _run(session, lane, sysop)
    stopped = _normalized_visible(_written_text(session))
    assert "The node isn't running, so there are no live controls." in stopped
    assert "get them." in stopped
    assert "standalone" not in stopped

    monkeypatch.setattr(admin_flow_module, "running_node_pid", lambda path: 4242)
    for keys in (["b"], ["o", "b", "b"]):
        session = FakeSession(keys)
        _run(session, lane, sysop)
        running = _normalized_visible(_written_text(session))
        assert "This console runs outside the node." in running
        assert "open the SysOp menu there." in running
        assert "isn't running" not in running


def test_users_compact_panel_surfaces_pending_registration_warning(db, lane, sysop):
    """Compact mode dropped the pending-registration warning outright --
    not just its `⚠` glyph (finding #9, a separate fix) -- since the
    `if stats["pending"] > 0:` block that builds it lived only inside
    the non-compact panel branch. A SysOp on the classic 80x24 terminal
    (still `compact` here, since compact triggers below height 28) or
    the 40x24 floor never saw the signal at all (Codex follow-up on top
    of the PR #197 review's original 10 findings)."""
    create_user(db, "pending-one", password="hunter2", pending_approval=True)

    session = FakeSession(["u", "b", "b"])
    session.terminal_width = 40
    session.terminal_height = 24
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "registration" in text and "awaiting review" in text
    _assert_double_frame_rows_match_border(text, "users_compact_pending_warning")


def test_menu_shows_notice_when_a_telemetry_panel_forces_descriptions_off(db, lane, sysop):
    """`_degrade_description_level` can force `description_level` to
    `"off"` on its own (a telemetry panel's height budget leaving no
    room for descriptions) before `menu_grid` -- which has its own,
    separate "Descriptions hidden" notice -- ever runs; `menu_row`
    takes the `action_bar` branch once the level is already `"off"`, so
    `menu_grid`'s notice logic was unreachable and a SysOp who asked for
    descriptions saw them silently vanish with no explanation (Codex
    follow-up on top of the PR #197 review's original 10 findings)."""
    from netbbs.net.menu_description_preference import set_menu_description_level
    set_menu_description_level(db, sysop, "detailed")

    # At 24 rows Operations has room for one-line descriptions (issue #840), and
    # only the landing page's own note was ever found here: 18 rows is where its
    # panel does force them off, so look at its screen alone.
    session = FakeSession(["o", "b", "b"])
    session.terminal_width = 40
    session.terminal_height = 18
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    text = text[text.index("Observe the running node"):]
    text = text[:text.index("Choice: ")]
    # Word-wrapped at this width, same as menu_grid's own equivalent
    # notice would be -- check both halves landed rather than the full
    # sentence as one unbroken substring.
    assert "Descriptions hidden --" in text
    assert "terminal too" in text
    assert "short to show them." in text


def test_empty_moderation_queue_gauge_reads_as_healthy_not_error(db, lane, sysop):
    """An empty moderation queue's gauge used to render with `tone=
    "health"`, which colors a zero ratio as an error (red) -- directly
    beside a green "All clear" label (PR #197 review, finding #8). The
    non-empty branch already uses `tone="capacity"`, under which a zero
    ratio reads as success; the empty branch must match it."""
    session = FakeSession(["c", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "All clear" in _visible(text)
    assert "\x1b[38;5;196m" not in text  # ERROR_COLOR must not appear at all on this screen
    assert "\x1b[38;5;82m" in text  # SUCCESS_COLOR: the gauge's own fill color


def test_users_menu_ascii_mode_pending_warning_has_no_unicode_glyph(db, lane, sysop):
    """The pending-registration warning's `⚠` glyph must be conditional
    on `unicode_style`, matching every other unicode/ASCII branch point
    in this module -- it used to be hardcoded, leaking a Unicode
    character into the otherwise-unboxed ASCII fallback (PR #197
    review, finding #9)."""
    from netbbs.net.unicode_style_preference import set_unicode_style_enabled
    set_unicode_style_enabled(db, sysop, False)
    create_user(db, "pending-one", password="hunter2", pending_approval=True)

    # The pending-registration warning only exists in the non-compact
    # panel layout (a separate, pre-existing gap -- compact mode never
    # surfaces it at all -- not this finding's concern), so a tall
    # enough terminal is needed to actually reach the branch being
    # fixed here. FakeSession's own default height (24) is compact.
    session = FakeSession(["u", "b", "b"])
    session.terminal_height = 30
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "registration" in text and "awaiting review" in text
    assert "⚠" not in text


def test_operations_menu_does_not_reload_after_returning_from_node_controls(db, lane, sysop, monkeypatch):
    """Returning from `[N]ode` must reuse the existing snapshot, not
    re-run `_load_ops`'s DB-lane query (PR #197 review, finding #1/P1):
    the previous shape reloaded unconditionally at the top of every
    redraw of the Operations loop, reintroducing a cancellable DB-lane
    wait right after a SysOp schedules an immediate shutdown/drain from
    the node-control screen. Two calls are expected and correct here --
    one for the landing page's own initial load, one for Operations'
    own initial load -- a third would mean the node-menu return
    triggered an unwanted reload."""
    import netbbs.net.admin_flow as admin_flow_module

    calls = []
    real_backup_summary = admin_flow_module.get_last_backup_summary

    def _counting_backup_summary(db_arg):
        calls.append(1)
        return real_backup_summary(db_arg)

    monkeypatch.setattr(admin_flow_module, "get_last_backup_summary", _counting_backup_summary)

    async def _fake_node_menu(session, lane, actor, node_controls):
        return None

    monkeypatch.setattr(admin_flow_module, "_node_menu", _fake_node_menu)

    node_controls = _node_controls()
    session = FakeSession(["o", "n", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, node_controls=node_controls))

    assert len(calls) == 2


def test_operations_menu_reloads_after_outbox_action(db, lane, sysop, monkeypatch):
    """Unlike the node-menu case above, returning from `[O]utbox` must
    reload -- replaying/cancelling a dead-lettered item there can
    actually change `dead_letters`, the one Outbox action that moves
    this screen's own numbers."""
    import netbbs.net.admin_flow as admin_flow_module

    calls = []
    real_backup_summary = admin_flow_module.get_last_backup_summary

    def _counting_backup_summary(db_arg):
        calls.append(1)
        return real_backup_summary(db_arg)

    monkeypatch.setattr(admin_flow_module, "get_last_backup_summary", _counting_backup_summary)

    async def _fake_outbox_screen(session, lane, actor):
        return None

    monkeypatch.setattr(admin_flow_module, "_outbox_screen", _fake_outbox_screen)

    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.protocol import LinkNode
    from netbbs.link.boards import LinkContext

    identity = bootstrap_node_identity("testnode")
    link_context = LinkContext(link_node=LinkNode(identity=identity))

    session = FakeSession(["o", "o", "b", "b"])
    asyncio.run(
        admin_menu(session, lane, sysop, node_controls=None, link_context=link_context)
    )

    assert len(calls) == 3


def test_operations_menu_reloads_after_diagnostic_and_follow_log_screens(db, lane, sysop, monkeypatch):
    """Only Outbox reloaded after the P1 snapshot-reuse fix's first cut
    -- but Follow Log live-tails the diagnostic log while the SysOp
    watches it, and Diagnostics can simply be open for a while, so
    returning from either with new entries having landed left the
    Operations screen's own "Recent errors/warnings" counts stale until
    the SysOp happened to also visit Outbox (Codex follow-up, PR #197
    review: unlike `[N]ode`, neither of these shares the shutdown-path
    time-sensitivity the original fix was scoped around)."""
    import netbbs.net.admin_flow as admin_flow_module

    calls = []
    real_backup_summary = admin_flow_module.get_last_backup_summary

    def _counting_backup_summary(db_arg):
        calls.append(1)
        return real_backup_summary(db_arg)

    monkeypatch.setattr(admin_flow_module, "get_last_backup_summary", _counting_backup_summary)

    async def _fake_diagnostic_log_screen(session, lane, actor):
        return None

    async def _fake_diagnostic_log_tail_screen(session, lane):
        return None

    monkeypatch.setattr(admin_flow_module, "_diagnostic_log_screen", _fake_diagnostic_log_screen)
    monkeypatch.setattr(admin_flow_module, "_diagnostic_log_tail_screen", _fake_diagnostic_log_tail_screen)

    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.protocol import LinkNode
    from netbbs.link.boards import LinkContext

    identity = bootstrap_node_identity("testnode")
    link_context = LinkContext(link_node=LinkNode(identity=identity))

    # landing (1) -> operations initial (2) -> [d] reload (3) -> [w] reload (4)
    session = FakeSession(["o", "d", "w", "b", "b"])
    asyncio.run(
        admin_menu(session, lane, sysop, node_controls=None, link_context=link_context)
    )

    assert len(calls) == 4


def test_diagnostics_open_without_link_from_operations(db, lane, sysop, monkeypatch):
    """Issue #732: a live node running MRC without Link writes the
    diagnostic log too, and Operations offers [D]iagnostics/[W]atch log
    without Link. (Settings' hidden d/f aliases, which once required Link,
    are gone since issue #1158: a renamed key is a clean switch.)"""
    import netbbs.net.admin_flow as admin_flow_module

    opened = []

    async def _fake_diagnostic_log_screen(session, lane, actor):
        opened.append("diagnostics")

    async def _fake_diagnostic_log_tail_screen(session, lane):
        opened.append("follow")

    monkeypatch.setattr(admin_flow_module, "_diagnostic_log_screen", _fake_diagnostic_log_screen)
    monkeypatch.setattr(admin_flow_module, "_diagnostic_log_tail_screen", _fake_diagnostic_log_tail_screen)

    session = FakeSession(["o", "d", "w", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, node_controls=_node_controls(), link_context=None))

    assert opened == ["diagnostics", "follow"]


# -- follow-up: the moderation-queue gauges had the same fake-capacity
# bug as the active-session gauge (PR #197 review, finding #2) -- a
# `max(10, pending_total)` denominator meant the bar was permanently
# "full" past 10 pending items. Fixed by dropping the gauge for a
# non-empty queue, same as the session count; the empty-queue gauge
# (already covered by test_empty_moderation_queue_gauge_reads_as_
# healthy_not_error) is unaffected since its denominator was never
# derived from the current value.


def _pending_post(db, sysop):
    from netbbs.boards.boards import create_board
    from netbbs.boards.posts import create_post

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    board = create_board(db, "General", creator=sysop, moderated=True)
    return create_post(db, board, alice, "Hello", "Body text")


def test_landing_page_attention_panel_has_no_fake_capacity_gauge_when_pending(db, lane, sysop):
    post = _pending_post(db, sysop)
    assert post.status == "pending"

    session = FakeSession(["b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "Moderation: 1 pending" in text
    assert "█" not in text and "░" not in text and "#" not in text


def test_content_menu_moderation_queue_has_no_fake_capacity_gauge_when_pending(db, lane, sysop):
    post = _pending_post(db, sysop)
    assert post.status == "pending"

    session = FakeSession(["c", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "Pending review: 1" in text
    assert "█" not in text and "░" not in text and "#" not in text


def test_link_shows_disabled_badge_only_when_actually_observed_in_bbs(db, lane, sysop):
    """"DISABLED" is only accurate for the in-BBS SysOp session, which
    has real `node_controls` for the live node process it's running
    inside -- see test_sysop_lands_on_an_operations_overview for the
    standalone-CLI case, which cannot observe this and must not claim
    it either way (Codex follow-up, PR #197 review)."""
    node_controls = _node_controls()
    session = FakeSession(["b"])
    asyncio.run(admin_menu(session, lane, sysop, node_controls=node_controls))
    text = _visible(_written_text(session))
    assert "● DISABLED" in text
    assert "● UNAVAILABLE" not in text


def test_operations_compact_panel_fits_a_real_backup_timestamp(db, lane, sysop):
    """`backup_at` is a full ISO timestamp (~27 columns) once a backup
    has actually run -- `_wrap_counts_panel` only ever wraps/omits its
    `pairs`, never its own label, so this alone (before Link's own
    `Recent errors`/`warnings` pairs are even added) was wide enough to
    overflow the 36-column-inner compact frame at the 40-column floor,
    worst of all when `backup_pairs` is empty (no Link context) and
    `_wrap_counts_panel` has nothing to test the label's width against
    at all (Codex follow-up, PR #197 review)."""
    from netbbs.backup import create_backup

    identity_dir = db.path.parent / "netbbs_identity"
    create_backup(db_path=db.path, identity_dir=identity_dir, destination=db.path.parent / "backup1")

    node_controls = _node_controls()
    session = FakeSession(["o", "b", "b"])
    session.terminal_width = 40
    session.terminal_height = 24
    asyncio.run(admin_menu(session, lane, sysop, node_controls=node_controls))
    text = _visible(_written_text(session))
    assert "Backup:" in text
    _assert_double_frame_rows_match_border(text, "operations_compact_backup_timestamp")


def test_content_compact_panel_fits_a_triple_digit_moderation_backlog():
    """The compact MODERATION QUEUE row's non-empty branch was a bare
    `panel.append`, never routed through the width-aware wrapping every
    other row in this panel already uses -- fine at single-digit counts,
    but a caller-driven backlog of 100+ pending items is wide enough to
    overflow the 36-column-inner compact frame on its own (Codex
    follow-up, PR #197 review). Calls `_draw_content_menu` directly with
    a hand-built `stats` dict -- it's a pure render function once given
    one, no DB needed."""
    from netbbs.net.admin_flow import _draw_content_menu

    stats = {
        "total_boards": 1, "total_posts": 0, "total_areas": 1, "total_files": 0,
        "total_channels": 0, "total_doors": 0, "total_communities": 0,
        "pending_posts": 100, "pending_files": 0,
        "description_level": "off", "unicode_style": True,
        "collapsed": False, "redraw_in_place": False, "header_color": 51,
    }
    session = FakeSession()
    session.terminal_width = 40
    session.terminal_height = 24
    asyncio.run(_draw_content_menu(session, stats=stats))
    text = _visible(_written_text(session))
    assert "Pending review: 100" in text
    _assert_double_frame_rows_match_border(text, "content_compact_triple_digit_backlog")


def test_users_compact_panel_fits_four_digit_account_counts():
    """`telemetry_gauge`'s own ` current/total` ratio suffix grows with
    this node's real account counts, unlike the gauge's fixed-width bar
    -- at a fixed 10-cell bar, a 4-digit-vs-4-digit ratio
    ("1000/1000") already overflows this 36-column-inner compact frame
    once the "Active ratio: " label is added (Codex follow-up, PR #197
    review); the bar was narrowed to 6 cells specifically for the
    compact branch to keep real headroom."""
    from netbbs.net.admin_users import _draw_users_menu

    stats = {
        "total": 1000, "active": 1000, "pending": 0, "disabled": 0, "sysops": 1,
        "description_level": "off", "unicode_style": True,
        "collapsed": False, "redraw_in_place": False, "header_color": 51,
    }
    session = FakeSession()
    session.terminal_width = 40
    session.terminal_height = 24
    asyncio.run(_draw_users_menu(session, stats=stats))
    text = _visible(_written_text(session))
    assert "1000/1000" in text
    _assert_double_frame_rows_match_border(text, "users_compact_four_digit_accounts")


# -- Settings > Join NetBBS Link (design doc §16, issue #219) -----------------


def test_join_link_option_appears_in_the_settings_submenu(db, lane, sysop):
    session = FakeSession(["s", "b", "b"])
    _run(session, lane, sysop)
    assert "oin NetBBS Link" in _written_text(session)


def test_join_link_screen_shows_the_decision_and_the_built_in_roster(db, lane, sysop):
    session = FakeSession(["s", "j", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _visible(_written_text(session))
    assert "Participation:" in text and "UNDECIDED" in text
    assert "Reliable nodes: 1 (built-in list)" in text
    assert "Reliable Link  http://ReLink.NetBBS.org:7862" in text
    assert "unknown until this node has started once" in text


def test_join_link_accept_is_refused_under_the_placeholder_name(db, lane, sysop):
    from netbbs.link.onboarding import Participation, get_participation

    session = FakeSession(["s", "j", "a", "b", "b", "b"])
    _run(session, lane, sysop)
    assert get_participation(db) is Participation.UNDECIDED
    assert "Set a node name first" in _written_text(session)


def test_join_link_accept_persists_and_is_audited(db, lane, sysop):
    from netbbs.config import set_node_display_name
    from netbbs.link.onboarding import Participation, get_participation, set_configured_link_enabled

    set_node_display_name(db, "Named Node")
    set_configured_link_enabled(db, None)
    session = FakeSession(["s", "j", "a", "b", "b", "b"])
    _run(session, lane, sysop)
    assert get_participation(db) is Participation.ACCEPTED
    text = _written_text(session)
    assert "Reliable-node participation accepted." in text
    assert "this answer decides" in text
    rows = db.connection.execute(
        "SELECT action, detail FROM moderation_log WHERE action = 'set_link_participation'"
    ).fetchall()
    assert [tuple(row) for row in rows] == [("set_link_participation", "accepted")]


def test_join_link_accept_key_is_inert_once_already_accepted(db, lane, sysop):
    """Code review (PR #267): the hidden [A] must not write a second audit
    row when the decision is already accepted."""
    from netbbs.config import set_node_display_name
    from netbbs.link.onboarding import Participation, set_participation

    set_node_display_name(db, "Named Node")
    set_participation(db, Participation.ACCEPTED)
    session = FakeSession(["s", "j", "a", "b", "b", "b"])
    _run(session, lane, sysop)
    rows = db.connection.execute(
        "SELECT COUNT(*) FROM moderation_log WHERE action = 'set_link_participation'"
    ).fetchone()
    assert rows[0] == 0


def test_join_link_decline_persists(db, lane, sysop):
    from netbbs.link.onboarding import Participation, get_participation

    session = FakeSession(["s", "j", "d", "b", "b", "b"])
    _run(session, lane, sysop)
    assert get_participation(db) is Participation.DECLINED
    assert "Reliable-node participation declined." in _written_text(session)


def test_renaming_an_occupied_channel_is_refused_until_it_empties(db, lane, sysop):
    """Issue #277: ChatHub keys live membership by channel name, so a
    rename while callers are inside would cut them off from everyone who
    joins afterwards. With the running node in reach the rename is
    refused with the occupant count; once the channel empties it goes
    through."""
    from netbbs.chat.channels import create_channel, list_channels
    from netbbs.chat.hub import ChatHub, ParticipantId

    create_channel(db, "Lobby", creator=sysop)
    hub = ChatHub()
    hub.join("Lobby", ParticipantId("alice", 1))
    controls = NodeControls(
        session_registry=ActiveSessionRegistry(), maintenance=MaintenanceMode(),
        shutdown_event=asyncio.Event(), graceful_delay_seconds=60.0, chat_hub=hub,
    )

    # list -> pick(01): its own screen, the cursor on Name -> rename -> [S]ave
    # is refused -> put the name back (nothing left to save) -> back out.
    inputs = ["m", "l", "l", "0", "1", "ENTER", "Lobby2", "s", "ENTER", "Lobby", "s", "b", "b", "b", "b"]
    session = FakeSession(inputs)
    asyncio.run(admin_menu(session, lane, sysop, node_controls=controls))
    text = _written_text(session)
    assert "'Lobby' cannot be renamed while 1 caller(s) are in it" in text
    assert "Updated 'Lobby2'" not in text
    assert [c.name for c in list_channels(db)] == ["Lobby"]

    hub.leave("Lobby", ParticipantId("alice", 1))
    session = FakeSession(["m", "l", "l", "0", "1", "ENTER", "Lobby2", "s", "b", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, node_controls=controls))
    assert "Updated 'Lobby2'" in _written_text(session)
    assert [c.name for c in list_channels(db)] == ["Lobby2"]


def test_standalone_rename_says_what_happens_to_callers_inside(db, lane, sysop):
    """Issue #277: without a running node in reach (the standalone admin
    CLI) occupancy is unknown, so the rename goes through with a note."""
    from netbbs.chat.channels import create_channel

    create_channel(db, "Lobby", creator=sysop)
    session = FakeSession(["m", "l", "l", "0", "1", "ENTER", "Lobby2", "s", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    text = _written_text(session)
    assert "Updated 'Lobby2'" in text
    assert "they keep the old name until they leave and rejoin" in _normalized_visible(text)


def test_rename_refusal_sanitizes_a_hostile_channel_name(db, lane, sysop):
    """Review of #278: a carried Link channel's name comes from a remote
    signed genesis and may carry terminal controls; the refusal styles
    the name, so it must be sanitized first."""
    from netbbs.chat.channels import create_channel
    from netbbs.chat.hub import ChatHub, ParticipantId

    channel = create_channel(db, "Lobby", creator=sysop)
    hostile = "Lob[31mby"
    db.connection.execute("UPDATE channels SET name = ? WHERE id = ?", (hostile, channel.id))
    db.connection.commit()
    hub = ChatHub()
    hub.join(hostile, ParticipantId("alice", 1))
    controls = NodeControls(
        session_registry=ActiveSessionRegistry(), maintenance=MaintenanceMode(),
        shutdown_event=asyncio.Event(), graceful_delay_seconds=60.0, chat_hub=hub,
    )
    session = FakeSession(["m", "l", "l", "0", "1", "ENTER", "Lobby2", "s", "ENTER", hostile, "s", "b", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, node_controls=controls))
    refusal = next(line for line in session.written if "cannot be renamed" in line)
    # The escape byte is gone (the styling wrapper adds its own, well-formed
    # sequences around the text, never inside the name); the visible
    # remainder of the hostile name is harmless.
    assert "[31m" not in refusal
    assert "cannot be renamed while 1 caller(s) are in it" in refusal


# -- door outbound hook (issue #520) ----------------------------------------


def _door_outbound_keys(*keys):
    """Reach a single registered door's outbound screen, then unwind."""
    return ["c", "d", "l", "0", "1", "o", *keys, "b", "b", "b", "b", "b"]


def test_a_door_offers_outbound_and_starts_with_it_off(db, lane, sysop):
    from netbbs.doors import create_door

    create_door(db, "Blacksite", "/usr/bin/python3", creator=sysop)

    session = FakeSession(_door_outbound_keys())
    _run(session, lane, sysop)
    text = _written_text(session)

    assert "utbound" in text, "the door screen must offer the hook"
    assert "OUTBOUND HOOK Outbound: ● OFF This door cannot post anything." in _normalized_visible(text)


def test_turning_outbound_on_shows_the_name_its_posts_will_carry(db, lane, sysop):
    """The minted label is never a surprise: the SysOp sees it immediately,
    which is what makes silent disambiguation safe."""
    from netbbs.doors import create_door
    from netbbs.doors.outbound import outbound_config

    door = create_door(db, "Blacksite", "/usr/bin/python3", creator=sysop)

    session = FakeSession(_door_outbound_keys("t"))
    _run(session, lane, sysop)
    text = _written_text(session)

    assert "Blacksite.door" in text
    assert outbound_config(db, door.id) is not None


def test_outbound_says_plainly_that_it_can_post_nowhere_yet(db, lane, sysop):
    """Switched on with no board allowed is a real state a SysOp can stop in,
    and it looks identical to a broken door unless the screen says so."""
    from netbbs.doors import create_door

    create_door(db, "Blacksite", "/usr/bin/python3", creator=sysop)

    session = FakeSession(_door_outbound_keys("t"))
    _run(session, lane, sysop)

    assert "it can post nowhere until you allow one" in _written_text(session)


def test_a_lapsed_hook_can_be_vouched_for_without_losing_its_configuration(db, lane, sysop):
    """The screen told the SysOp to switch it on again, but with a
    configuration present the only available action was [T]urn off -- which
    releases the label and the entire allowlist. The instruction and the
    available action disagreed, and the action was the destructive one."""
    from netbbs.boards.boards import create_board
    from netbbs.doors import create_door
    from netbbs.doors.outbound import allow_target, enable_outbound, outbound_config, targets

    door = create_door(db, "Blacksite", "/usr/bin/python3", creator=sysop)
    board = create_board(db, "Chronicle", creator=sysop)
    enable_outbound(db, door, enabled_by=sysop)
    allow_target(db, door, board, allowed_by=sysop)
    label = outbound_config(db, door.id).label
    db.connection.execute(
        "UPDATE door_outbound SET enabled_by_user_id = NULL WHERE door_id = ?", (door.id,))
    db.connection.commit()

    session = FakeSession(_door_outbound_keys("v"))
    _run(session, lane, sysop)

    config = outbound_config(db, door.id)
    assert config.enabled_by_user_id == sysop.id, "vouching must restore the authority"
    assert config.label == label, "and must not mint a new posting identity"
    assert [b.name for b in targets(db, door.id)] == ["Chronicle"], "nor drop the allowlist"


def test_vouching_is_offered_only_when_the_authority_has_lapsed(db, lane, sysop):
    from netbbs.doors import create_door
    from netbbs.doors.outbound import enable_outbound

    door = create_door(db, "Blacksite", "/usr/bin/python3", creator=sysop)
    enable_outbound(db, door, enabled_by=sysop)

    session = FakeSession(_door_outbound_keys())
    _run(session, lane, sysop)

    assert "ouch" not in _written_text(session)


def test_a_remote_door_is_told_outbound_cannot_work_for_it(db, lane, sysop):
    """An rlogin registration launches no local process and shares no
    filesystem, so it can never write a request. Offering the switch would let
    a SysOp turn on something that silently does nothing forever."""
    from netbbs.doors import create_door
    from netbbs.doors.outbound import outbound_config
    from netbbs.doors.profiles import DoorProfile

    door = create_door(
        db, "Elsewhere", "/usr/bin/python3", creator=sysop,
        profile=DoorProfile(adapter="rlogin",
                            options={"service_name": "bbslink", "host": "127.0.0.1",
                                     "port": 513, "allowed_destinations": ["127.0.0.1:513"]}),
    )

    session = FakeSession(_door_outbound_keys("t"))
    _run(session, lane, sysop)

    assert "has no way to hand anything back" in _written_text(session)
    assert outbound_config(db, door.id) is None, "the switch must not be reachable at all"


def test_a_door_can_be_let_into_a_local_channel_without_a_question(db, lane, sysop):
    from netbbs.chat.channels import create_channel
    from netbbs.doors import create_door
    from netbbs.doors.outbound import channel_targets, enable_outbound

    door = create_door(db, "Blacksite", "/usr/bin/python3", creator=sysop)
    create_channel(db, "lobby", creator=sysop)
    enable_outbound(db, door, enabled_by=sysop)

    session = FakeSession(_door_outbound_keys("l", "0", "1"))
    _run(session, lane, sysop)

    assert [t.channel.name for t in channel_targets(db, door.id)] == ["lobby"]
    assert "#lobby allowed." in _written_text(session)


def test_a_linked_channel_asks_first_because_its_lines_cannot_be_taken_back(db, lane, sysop):
    from netbbs.chat.channels import create_channel
    from netbbs.doors import create_door
    from netbbs.doors.outbound import channel_targets, enable_outbound
    from netbbs.link.channels import link_channel
    from netbbs.link.node_identity import bootstrap_node_identity

    door = create_door(db, "Blacksite", "/usr/bin/python3", creator=sysop)
    channel = create_channel(db, "lobby", creator=sysop)
    link_channel(db, channel, node_identity=bootstrap_node_identity("thisnode"))
    enable_outbound(db, door, enabled_by=sysop)

    declined = FakeSession(_door_outbound_keys("l", "0", "1", "n"))
    _run(declined, lane, sysop)
    assert "cannot be taken back" in _written_text(declined)
    assert channel_targets(db, door.id) == [], "declining allows nothing"

    accepted = FakeSession(_door_outbound_keys("l", "0", "1", "y"))
    _run(accepted, lane, sysop)
    assert [t.channel.name for t in channel_targets(db, door.id)] == ["lobby"]


def test_an_mrc_bridged_channel_is_never_offered_to_a_door(db, lane, sysop):
    from netbbs.chat.channels import create_channel
    from netbbs.doors import create_door
    from netbbs.doors.outbound import enable_outbound
    from netbbs.mrc.settings import set_mrc_room

    door = create_door(db, "Blacksite", "/usr/bin/python3", creator=sysop)
    set_mrc_room(db, create_channel(db, "bridged", creator=sysop), "bridged")
    enable_outbound(db, door, enabled_by=sysop)

    session = FakeSession(_door_outbound_keys("l"))
    _run(session, lane, sysop)

    assert "MRC-bridged ones never can" in _written_text(session)


def test_the_outbound_screen_shows_a_moderators_mute(db, lane, sysop):
    from netbbs.chat.channels import create_channel
    from netbbs.doors import create_door
    from netbbs.doors.outbound import allow_channel, enable_outbound, suspend_channel

    door = create_door(db, "Blacksite", "/usr/bin/python3", creator=sysop)
    channel = create_channel(db, "lobby", creator=sysop)
    enable_outbound(db, door, enabled_by=sysop)
    allow_channel(db, door, channel, allowed_by=sysop)
    suspend_channel(db, door, channel, duration=None, reason=None, suspended_by=sysop)

    session = FakeSession(_door_outbound_keys())
    _run(session, lane, sysop)

    assert "#lobby (muted by sysop)" in _normalized_visible(_written_text(session))


def test_the_outbound_screen_says_why_a_gated_door_reaches_no_one(db, lane, sysop):
    """Issue #1401: a door whose level was raised after its channel was
    allowed keeps the allowlist but is refused every line, and nothing else
    on the screen would tell the SysOp why."""
    from netbbs.chat.channels import create_channel
    from netbbs.doors import create_door
    from netbbs.doors.outbound import allow_channel, channel_targets, enable_outbound

    door = create_door(db, "Blacksite", "/usr/bin/python3", creator=sysop)
    channel = create_channel(db, "lobby", creator=sysop)
    create_channel(db, "games", creator=sysop)
    enable_outbound(db, door, enabled_by=sysop)
    allow_channel(db, door, channel, allowed_by=sysop)
    db.connection.execute("UPDATE doors SET min_play_level = 10 WHERE id = ?", (door.id,))
    db.connection.commit()

    session = FakeSession(_door_outbound_keys("l"))
    _run(session, lane, sysop)
    text = _normalized_visible(_written_text(session))

    assert "Nothing it sends reaches anyone: this door is limited to callers at level 10 or above" in text
    assert "This door is limited to callers at level 10 or above" in text, "[L] is refused with the reason"
    assert "Which channel may it speak in?" not in text, "and without a picker first"
    assert [t.channel.name for t in channel_targets(db, door.id)] == ["lobby"]


def test_the_chat_ceiling_is_set_on_its_own(db, lane, sysop):
    from netbbs.doors import create_door
    from netbbs.doors.outbound import enable_outbound, outbound_config

    door = create_door(db, "Blacksite", "/usr/bin/python3", creator=sysop)
    enable_outbound(db, door, enabled_by=sysop)

    session = FakeSession(_door_outbound_keys("h", "12"))
    _run(session, lane, sysop)

    config = outbound_config(db, door.id)
    assert (config.chat_lines_per_hour, config.posts_per_hour) == (12, 6)
    assert "Chat ceiling is now 12 lines per hour." in _written_text(session)


def test_game_events_are_a_switch_of_their_own_with_their_own_ceiling(db, lane, sysop):
    """Issue #1408: [E] toggles game events, off by default, without touching
    posting; [G] sets their own hourly ceiling."""
    from netbbs.doors import create_door
    from netbbs.doors.outbound import enable_outbound, outbound_config

    door = create_door(db, "Blacksite", "/usr/bin/python3", creator=sysop)
    enable_outbound(db, door, enabled_by=sysop)
    assert not outbound_config(db, door.id).events_enabled

    session = FakeSession(_door_outbound_keys("e", "g", "20"))
    _run(session, lane, sysop)

    config = outbound_config(db, door.id)
    assert config.events_enabled and config.events_per_hour == 20
    assert (config.posts_per_hour, config.chat_lines_per_hour) == (6, 30)
    text = _normalized_visible(_written_text(session))
    assert "Game events on." in text and "Events ceiling is now 20 events per hour." in text
    assert "[E]vents off" in text

    session = FakeSession(_door_outbound_keys("e"))
    _run(session, lane, sysop)
    assert not outbound_config(db, door.id).events_enabled


def _war_dialer_world_keys(*keys):
    """Reach a single registered door's War Dialer world screen, then unwind."""
    return ["c", "d", "l", "0", "1", "w", *keys, "b", "b", "b", "b", "b"]


def _war_dialer_door(db, sysop):
    import sys
    from netbbs.doors import create_door

    return create_door(db, "War Dialer", sys.executable, args=("-m", "netbbs.doors.bundled.war_dialer"),
                       creator=sysop)


def _war_dialer_world(db):
    """A played world bound to this node, where the door above looks for it."""
    from netbbs.config import set_config
    from netbbs.doors.bundled import war_dialer as wd

    owner = "b" * 32
    set_config(db, "war_dialer_owner", owner)
    pilot = create_user(db, "WarPilot", password="hunter2", user_level=10)
    path = db.path.parent / (db.path.name + ".doors") / "war-dialer.db"
    conn = wd.connect(path)
    try:
        wd.ensure_schema(conn)
        wd.bind_world_owner(conn, owner)
        now = wd.now_utc()
        wd.get_or_create_season_anchor(conn, now)
        wd.ensure_exchanges_seeded(conn, 1, now)
        wd.load_or_create_player(conn, pilot.id, pilot.username, now, 1)
    finally:
        conn.close()
    return path


def test_only_a_war_dialer_door_offers_its_world(db, lane, sysop):
    from netbbs.doors import create_door

    create_door(db, "Blacksite", "/usr/bin/python3", creator=sysop)

    session = FakeSession(["c", "d", "l", "0", "1", "w", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    assert "orld" not in _visible(_written_text(session))


def test_a_war_dialer_door_that_nobody_played_says_its_world_comes_later(db, lane, sysop):
    _war_dialer_door(db, sysop)

    session = FakeSession(_war_dialer_world_keys())
    _run(session, lane, sysop)
    text = _normalized_visible(_written_text(session))

    assert "No world yet. It is created the first time someone plays." in text
    assert "aintenance on" not in text, "there is no world to close"


def test_a_legacy_war_dialer_world_is_reported_not_called_unplayed(db, lane, sysop, tmp_path, monkeypatch):
    """The launcher refuses to create the new default while a legacy world
    waits to be migrated; the world screen must say so, not promise play."""
    import os

    home = tmp_path / "legacy-home"
    (home / ".netbbs").mkdir(parents=True)
    (home / ".netbbs" / "wardialer.db").write_bytes(b"legacy")
    monkeypatch.setenv("USERPROFILE" if os.name == "nt" else "HOME", str(home))
    monkeypatch.delenv("WAR_DIALER_DB_PATH", raising=False)
    _war_dialer_door(db, sysop)

    session = FakeSession(_war_dialer_world_keys())
    _run(session, lane, sysop)
    text = _normalized_visible(_written_text(session))

    assert "Legacy War Dialer world found" in text
    assert "No world yet" not in text


def test_the_war_dialer_world_screen_shows_status_and_switches_maintenance(db, lane, sysop):
    """Issue #726: what `war_dialer_admin status` shows, and maintenance, in-BBS.
    The world's own audit names the SysOp account, not the OS user."""
    from netbbs.doors.war_dialer_admin import world_status
    from netbbs.moderation.log import list_recent_actions

    door = _war_dialer_door(db, sysop)
    path = _war_dialer_world(db)

    session = FakeSession(_war_dialer_world_keys("m"))
    _run(session, lane, sysop)
    text = _normalized_visible(_written_text(session))

    assert "Players: 1" in text
    assert "Owner: " + "b" * 32 in text
    assert "Maintenance on. New callers are told the world is closed." in text
    status = world_status(db.path, path)
    assert status["maintenance"] == "on"
    assert status["recent_operations"][-1]["action"] == "maintenance on"
    assert status["recent_operations"][-1]["operator"] == "sysop"
    entry = list_recent_actions(db, limit=1)[0]
    assert (entry.action, entry.object_type, entry.object_id) == ("war_dialer_maintenance", "door", door.id)

    session = FakeSession(_war_dialer_world_keys("m"))
    _run(session, lane, sysop)

    assert "Maintenance off. The world is open to callers again." in _normalized_visible(_written_text(session))
    assert world_status(db.path, path)["maintenance"] == "off"


def test_war_dialer_maintenance_refuses_while_a_caller_is_inside(db, lane, sysop):
    from netbbs.doors.bundled import war_dialer as wd
    from netbbs.doors.war_dialer_admin import world_status

    _war_dialer_door(db, sysop)
    path = _war_dialer_world(db)

    session = FakeSession(_war_dialer_world_keys("m"))
    with wd.world_session(path):
        _run(session, lane, sysop)
    text = _normalized_visible(_written_text(session))

    assert "Could not switch maintenance on:" in text
    assert world_status(db.path, path)["maintenance"] == "off"


def test_user_picker_keeps_an_active_search_across_a_sort(db, lane, sysop):
    """A re-sort or a filter replaces the backing set, and used to throw
    the search away with it -- so a SysOp who found three accounts and
    pressed [L] to order them by level got the whole roster back. The
    screen this replaced reapplied its query after every such change
    (issue #537, Codex review)."""
    for name in ("alice", "alina", "bob"):
        create_user(db, name, password="hunter2", user_level=10)

    # Search "ali" (matches alice and alina, not bob), then re-sort.
    session = FakeSession(["u", "u", "/", "ali", "l", "b", "b", "b"])
    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    marker = "Sorted by: Level"
    assert marker in text
    after = _last_render(text, marker)
    assert "alice" in after and "alina" in after
    assert "bob" not in after, "the search survived the re-sort"


def test_user_picker_forgets_a_search_that_found_nothing(db, lane, sysop):
    """Recording the query before checking for matches meant a search
    that found nothing still became the "active" one -- and the next
    re-sort applied it and emptied a list the SysOp had never narrowed
    (issue #537, Codex review)."""
    for name in ("alice", "bob"):
        create_user(db, name, password="hunter2", user_level=10)

    # Search for something absent, then re-sort by level.
    session = FakeSession(["u", "u", "s", "zzz", "l", "b", "b", "b"])
    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    after = _last_render(text, "Sorted by: Level")
    assert "alice" in after and "bob" in after, "the roster is still there"


def test_user_picker_refresh_clears_a_remembered_search(db, lane, sysop):
    """Ctrl-R's contract, and its help text, is that it clears an active
    search -- so the remembered query has to go with it, or the next
    sort resurrects a search the SysOp was just told was gone."""
    for name in ("alice", "alina", "bob"):
        create_user(db, name, password="hunter2", user_level=10)

    # Narrow to ali*, refresh, then re-sort: bob must be back.
    session = FakeSession(["u", "u", "s", "ali", "CTRL+r", "l", "b", "b", "b"])
    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    after = _last_render(text, "Sorted by: Level")
    assert "bob" in after, "refresh cleared the search, so the sort kept it clear"


def test_user_picker_filtered_to_empty_still_offers_the_way_back(db, lane, sysop):
    """A search followed by a visibility change can empty the page while
    the roster still has selectable accounts -- and the empty screen
    advertised only the live keys and Back, though [/] Find (blank
    clears) and Ctrl-H still work. Hiding them made the way out
    undiscoverable rather than unavailable (issue #537, Codex review)."""
    from netbbs.auth.users import set_user_disabled

    for name in ("alice", "alina"):
        create_user(db, name, password="hunter2", user_level=10)
    bob = create_user(db, "bob", password="hunter2", user_level=10)
    set_user_disabled(db, bob, True, changed_by=sysop)

    # Narrow to ali*, then switch to disabled-only: no ali* is disabled.
    session = FakeSession(["u", "u", "/", "ali", "v", "v", "b", "b", "b"])
    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    # The empty screen writes its standing state and *then* its keys, so
    # the slice runs from the message to the end rather than up to the
    # label the way a populated page's does.
    after = text[text.rindex("No users match that view."):]
    assert "Showing: Disabled users only" in after, "it says which filter emptied it"
    assert "[/] Find" in after, "and offers the key that clears the search"
    assert "[G]oto" not in after  # issue #838


# -- published identity: what this node asserts about its own users ---------
# -- (issue #584 follow-up) -------------------------------------------------


def _shared_attestation(db, *, sysop, attribute="name", value="Alice Example"):
    """One caller who has opted in to sharing a verified attribute."""
    alice = create_user(db, "alice", password="hunter2")
    if attribute == "name":
        attest_name(db, alice, value, verifier=sysop)
    else:
        attest_age(db, alice, date(1990, 4, 1), verifier=sysop)
    set_attestation_link_visible(db, alice, attribute, True)
    return alice


def _publish(db):
    """Sign what consent currently allows, exactly as a sync pass would."""
    identity = Identity(
        kind=IdentityKind.NODE, label="node",
        signing_key=nacl.signing.SigningKey(b"\x11" * 32),
        created_at="2026-09-15T12:00:00.000000Z",
    )
    reconcile_issued_attestations(db, identity, home_node_fingerprint="home-node")


def test_published_identity_screen_says_so_when_nothing_is_shared(db, lane, sysop):
    session = FakeSession(["s", "p", "p", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    assert "Policy trust › Published identity" in text
    assert "What this node asserts over Link about its own users." in text
    assert "PUBLISHED ATTESTATIONS" in text
    assert "No caller has opted in to sharing a verified age or name over Link." in text


def test_published_identity_screen_lists_what_the_node_asserts(db, lane, sysop):
    _shared_attestation(db, sysop=sysop)
    _publish(db)
    session = FakeSession(["s", "p", "p", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    assert "alice" in text
    assert "published" in text
    # Never the value itself: a listing of everything the node publishes is
    # exactly the screen design doc §5.5 keeps a verified real name off.
    assert "Alice Example" not in text


def test_published_identity_screen_marks_a_pending_revocation(db, lane, sysop):
    alice = _shared_attestation(db, sysop=sysop)
    _publish(db)
    set_attestation_link_visible(db, alice, "name", False)
    session = FakeSession(["s", "p", "p", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    assert "withdrawing" in text
    assert "Awaiting revocation: 1 on the next Link sync pass" in _normalized_visible(text)


def test_published_identity_screen_hides_history_until_asked(db, lane, sysop):
    alice = _shared_attestation(db, sysop=sysop)
    _publish(db)
    set_attestation_link_visible(db, alice, "name", False)
    _publish(db)  # signs the revocation
    session = FakeSession(["s", "p", "p", "b", "b", "b", "b"])

    _run(session, lane, sysop)
    default_view = _visible(_written_text(session))
    assert "revoked" not in default_view
    assert "This node has never published an attestation." not in default_view

    session = FakeSession(["s", "p", "p", "s", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert "revoked" in _visible(_written_text(session))


def test_sysop_can_withdraw_a_published_attestation(db, lane, sysop):
    alice = _shared_attestation(db, sysop=sysop)
    _publish(db)
    session = FakeSession(["s", "p", "p", "w", "0", "1", "y", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    assert "Sharing withdrawn" in text
    assert get_attestation(db, alice, "name").link_visible is False
    # No LinkContext in this harness, so the revocation is honestly deferred
    # rather than claimed.
    assert "The signed revocation goes out when Link next runs." in text
    assert "Link is not running here" in text


def test_withdrawing_does_not_delete_the_verification_itself(db, lane, sysop):
    """Stopping the node asserting something is not un-verifying it: the
    caller keeps their verified badge and every local gate still passes."""
    alice = _shared_attestation(db, sysop=sysop)
    _publish(db)
    session = FakeSession(["s", "p", "p", "w", "0", "1", "y", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    attestation = get_attestation(db, alice, "name")
    assert attestation is not None
    assert attestation.attested_value == "Alice Example"


def test_published_identity_screen_offers_no_way_to_publish(db, lane, sysop):
    """Design doc §5.5 makes propagation conditional on the subject's own
    opt-in, so a SysOp may stop an assertion here but never start one."""
    _shared_attestation(db, sysop=sysop)
    session = FakeSession(["s", "p", "p", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    # [W]ithdraw is only on the bar while something is live, and nothing
    # is signed yet here, so the bar is found by its standing [R]ecipients.
    bar = [line for line in text.splitlines() if "[R]ecipients" in line]
    assert bar, text
    assert "[B]ack" in bar[-1]
    assert "ublish" not in bar[-1]
    assert "hare" not in bar[-1]


def test_published_identity_picker_holds_when_there_is_nothing_to_withdraw(db, lane, sysop):
    """The empty picker has to stay on an interactive prompt: without
    `refresh` it returns silently, and this screen's own redraw wipes the
    message before a SysOp can read it -- the same dogfood report the Subjects
    picker already carries.

    The listing no longer opens that picker at all when nothing is live:
    [W]ithdraw is only offered while there is something to withdraw, so the
    "w" here is refused with a bell and the listing itself -- which already
    says nothing is published -- is what holds until [B]ack."""
    session = FakeSession(["s", "p", "p", "w", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    listing = text[text.index("Policy trust › Published identity"):]
    assert "[W]ithdraw" not in listing
    assert "Stop publishing which attestation?" not in listing
    assert "Nothing. No caller has opted in" in listing
    assert listing.index("\a") < listing.index("Inspect policy, explain restrictions")
    assert session._inputs == []


def test_a_revoked_row_is_dated_by_its_revocation_not_its_expiry(db, lane, sysop):
    """A revoked object still carries the expiry it was signed with, so showing
    that unconditionally reads as though it were still counting down."""
    alice = _shared_attestation(db, sysop=sysop)
    _publish(db)
    set_attestation_link_visible(db, alice, "name", False)
    _publish(db)
    session = FakeSession(["s", "p", "p", "s", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    assert "revoked" in text
    rows = [line for line in text.splitlines() if line.strip().startswith("alice ")]
    assert rows, text
    assert "expires" not in rows[-1]
    assert re.search(r"revoked +revoked \d{4}-\d{2}-\d{2}$", rows[-1]), rows[-1]


# -- attestation recipients: which nodes any of it goes to (issue #596) ------


def test_published_identity_screen_warns_that_nothing_leaves_with_no_recipients(db, lane, sysop):
    """A list of published objects beside an empty recipient list publishes
    nothing, and the SysOp should not have to infer that."""
    _shared_attestation(db, sysop=sysop)
    _publish(db)
    session = FakeSession(["s", "p", "p", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    text = " ".join(_visible(_written_text(session)).split())
    assert "No recipient nodes are named, so none of this leaves the node." in text


def test_published_identity_screen_counts_its_recipients(db, lane, sysop):
    configure_attestation_recipient(db, "a" * 32, reason="first")
    configure_attestation_recipient(db, "b" * 32, reason="second")
    session = FakeSession(["s", "p", "p", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    text = _normalized_visible(_written_text(session))
    assert "Given to: 2 recipient nodes" in text
    assert "No recipient nodes are named" not in text


def test_sysop_can_name_an_attestation_recipient(db, lane, sysop):
    recipient_node = "abcdefghijklmnopqrstuvwxyz234567"
    # Published identity -> [R]ecipients -> [A]dd/update -> Node (01) -> "(type
    # it)" -> the fingerprint -> Reason (02) -> [S]ave.
    session = FakeSession(
        [
            "s", "p", "p", "r", "a", "0", "1", "0", "1", recipient_node,
            "0", "2", "their SysOp asked at the meet", "s", "b", "b", "b", "b", "b",
        ]
    )

    _run(session, lane, sysop)

    recipients = list_attestation_recipients(db)
    assert [(r.fingerprint, r.reason) for r in recipients] == [
        (recipient_node, "their SysOp asked at the meet")
    ]
    text = _visible(_written_text(session))
    assert "Attestation recipient changed and audited." in text
    # The screen is reached without answering anything, and says what an
    # empty list means before it is changed.
    assert "No verified age or name leaves this node" in " ".join(text.split())
    # A recipient is a node: there is no attribute scope to set (Decision 2).
    assert "]ttributes" not in text.split("Attestation recipient")[1].split("changed and audited")[0]


def test_sysop_can_stop_sharing_with_a_recipient_and_is_told_what_that_does(db, lane, sysop):
    recipient_node = "abcdefghijklmnopqrstuvwxyz234567"
    configure_attestation_recipient(db, recipient_node, reason="asked")
    session = FakeSession(["s", "p", "p", "r", "r", "0", "1", "y", "b", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    assert list_attestation_recipients(db) == []
    text = " ".join(_visible(_written_text(session)).split())
    assert "Attestation recipient removed and audited." in text
    assert "a node running NetBBS then forgets everything it holds from this one" in text


def test_declining_the_confirm_keeps_the_recipient(db, lane, sysop):
    recipient_node = "abcdefghijklmnopqrstuvwxyz234567"
    configure_attestation_recipient(db, recipient_node, reason="asked")
    session = FakeSession(["s", "p", "p", "r", "r", "0", "1", "n", "b", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    assert [r.fingerprint for r in list_attestation_recipients(db)] == [recipient_node]


def test_recipients_screen_can_be_left_without_writing_anything(db, lane, sysop):
    session = FakeSession(["s", "p", "p", "r", "b", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    assert list_attestation_recipients(db) == []


# -- retired usernames: a deleted account's name on a Link node (issue #594) --


def _retire(db, sysop, username="alice"):
    from netbbs.auth.users import delete_user
    from netbbs.link.onboarding import mark_link_has_run

    mark_link_has_run(db)
    delete_user(db, create_user(db, username, password="hunter2"), deleted_by=sysop)


def test_delete_warning_says_the_name_stays_retired_on_a_link_node(db, lane, sysop):
    from netbbs.link.onboarding import mark_link_has_run

    mark_link_has_run(db)
    create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "d", "0", "1", "d", "not-alice", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    text = " ".join(_visible(_written_text(session)).split())
    assert "the username 'alice' stays retired afterwards" in text
    assert "Held names releases it" in text


def test_declining_a_registration_holds_no_name_and_skips_the_delete_ritual(db, lane, sysop):
    """A pending account gets [D]ecline, not [D]elete (issue #835): a yes/no,
    not the permanent-delete warning and typed name. The name is not held,
    by the same predicate `delete_user` asks."""
    from netbbs.auth.users import list_retired_usernames
    from netbbs.link.onboarding import mark_link_has_run
    from netbbs.moderation.log import list_recent_actions

    mark_link_has_run(db)
    create_user(db, "alice", password="hunter2", user_level=10, pending_approval=True)
    session = FakeSession(["u", "d", "0", "1", "d", "y", "b", "b", "b"])

    _run(session, lane, sysop)

    text = " ".join(_visible(_written_text(session)).split())
    assert "[D]ecline" in text
    assert "stays retired" not in text
    assert "permanently deletes" not in text
    assert "'alice''s signup declined." in text
    assert not any(u.username == "alice" for u in list_users(db))
    assert list_retired_usernames(db) == []
    assert any(entry.action == "decline_registration" for entry in list_recent_actions(db))


def test_delete_warning_says_nothing_about_retirement_on_a_standalone_node(db, lane, sysop):
    create_user(db, "alice", password="hunter2", user_level=10)
    session = FakeSession(["u", "d", "0", "1", "d", "not-alice", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    assert "stays retired" not in " ".join(_visible(_written_text(session)).split())


def test_creating_a_retired_name_tells_the_sysop_why_and_keeps_the_draft(db, lane, sysop):
    _retire(db, sysop)
    # [U]sers -> [C]reate -> Username (01) alice -> Password (02) -> [C]reate is
    # refused; the draft survives, so [B]ack asks before discarding it.
    session = FakeSession(["u", "c", "0", "1", "alice", "0", "2", "hunter2", "hunter2", "c", "b", "y", "b", "b"])

    _run(session, lane, sysop)

    text = " ".join(_visible(_written_text(session)).split())
    assert not any(u.username == "alice" for u in list_users(db))
    assert "belonged to a deleted account" in text
    assert "Retired names" in text
    assert "Created 'alice'" not in text
    # The draft survived the refusal: leaving it asks before discarding.
    assert "Discard unsaved changes?" in text


def test_retired_names_screen_lists_and_can_be_left_without_writing(db, lane, sysop):
    from netbbs.auth.users import list_retired_usernames

    _retire(db, sysop)
    session = FakeSession(["u", "h", "b", "b", "b"])

    _run(session, lane, sysop)

    text = " ".join(_visible(_written_text(session)).split())
    assert "Users › Held names" in text
    assert re.search(r"HELD USERNAMES Username Retired Held for ─+ alice \d{4}-\d{2}-\d{2} deleted account ", text), text
    assert "a username is the account's identity" in text
    assert "[R]elease [B]ack" in text
    assert [entry.username for entry in list_retired_usernames(db)] == ["alice"]


def test_retired_names_screen_says_so_on_a_node_that_never_ran_link(db, lane, sysop):
    session = FakeSession(["u", "h", "b", "b", "b"])

    _run(session, lane, sysop)

    text = " ".join(_visible(_written_text(session)).split())
    assert "This node has never run NetBBS Link" in text


def test_sysop_can_release_a_retired_name_behind_one_confirm(db, lane, sysop):
    from netbbs.auth.users import list_retired_usernames

    _retire(db, sysop)
    session = FakeSession(["u", "h", "r", "0", "1", "y", "b", "b", "b"])

    _run(session, lane, sysop)

    text = " ".join(_visible(_written_text(session)).split())
    assert "takes over the deleted account's identity on the Link" in text
    assert "'alice' released and audited." in text
    assert list_retired_usernames(db) == []
    assert create_user(db, "alice", password="hunter2").username == "alice"


def test_declining_the_release_confirm_keeps_the_name_held(db, lane, sysop):
    from netbbs.auth.users import is_username_retired

    _retire(db, sysop)
    session = FakeSession(["u", "h", "r", "0", "1", "n", "b", "b", "b"])

    _run(session, lane, sysop)

    assert is_username_retired(db, "alice")


# -- vouching for an identity to the rest of the Link (issue #589, slice 1) ---


def _vouchable_subject(db):
    from netbbs.link.trust import TrustSubject, register_subject

    subject = TrustSubject.node("abcdefghijklmnopqrstuvwxyz234567")
    register_subject(db, subject, first_accepted_at="2026-08-01T00:00:00.000000Z")
    return subject


def _standing_intents(db):
    from netbbs.link.trust_issuance import list_vouch_intents

    return list_vouch_intents(db, home_node_fingerprint=None)


def test_vouch_screen_explains_itself_and_can_be_left_without_writing(db, lane, sysop):
    _vouchable_subject(db)
    # Settings -> Policy trust -> Subjects -> the subject -> [V]ouch -> Back.
    session = FakeSession(["s", "p", "s", "0", "1", "v", "b", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    text = " ".join(_visible(_written_text(session)).split())
    assert "A vouch is a signed statement that you know this identity and stand behind it." in text
    assert "It changes nothing on this node" in text
    assert "WHERE IT STANDS This node: does not vouch for this identity" in text
    assert _standing_intents(db) == []


def test_sysop_can_vouch_for_a_subject_behind_one_confirm(db, lane, sysop):
    subject = _vouchable_subject(db)
    session = FakeSession(
        ["s", "p", "s", "0", "1", "v", "i", "met them at the 2026 meet", "y", "b", "b", "b", "b", "b"]
    )

    _run(session, lane, sysop)

    [intent] = _standing_intents(db)
    assert intent.subject == subject and intent.explanation == "met them at the 2026 meet"
    text = " ".join(_visible(_written_text(session)).split())
    assert "published with the vouch" in text
    assert "to the nodes that subscribe to this one?" in text
    # No LinkContext in this harness, so signing is honestly deferred.
    assert "Vouch recorded. Link is not running here, so it is signed when Link next runs." in text
    # The status is a badge now, with where it stands as the note under it.
    assert (
        "This node: ● pending signed on the next Link sync pass "
        "Published reason: met them at the 2026 meet"
    ) in text


def test_a_blank_reason_or_a_declined_confirm_records_nothing(db, lane, sysop):
    _vouchable_subject(db)
    session = FakeSession(["s", "p", "s", "0", "1", "v", "i", "", "i", "a reason", "n", "b", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    assert _standing_intents(db) == []
    assert "Cancelled -- nothing recorded." in _visible(_written_text(session))


def test_vouching_for_an_identity_blocked_here_is_refused_in_words(db, lane, sysop):
    from netbbs.link.trust import TrustDimension, TrustState, set_trust_override

    subject = _vouchable_subject(db)
    set_trust_override(
        db, subject, TrustDimension.RESOURCE_BEHAVIOR, TrustState.BLOCKED,
        reason="flooding", actor_user_id=sysop.id,
    )
    session = FakeSession(["s", "p", "s", "0", "1", "v", "i", "a reason", "y", "b", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    assert _standing_intents(db) == []
    text = " ".join(_visible(_written_text(session)).split())
    assert "Not recorded: this node has that identity quarantined or blocked" in text


def test_sysop_can_withdraw_a_vouch_from_the_subject_screen(db, lane, sysop):
    from netbbs.link.trust_issuance import record_vouch_intent

    record_vouch_intent(db, _vouchable_subject(db), explanation="known operator")
    session = FakeSession(["s", "p", "s", "0", "1", "v", "w", "y", "b", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    assert _standing_intents(db) == []
    assert "Vouch withdrawn." in _visible(_written_text(session))


def test_the_subject_screen_says_when_this_node_vouches_for_it(db, lane, sysop):
    from netbbs.link.trust_issuance import record_vouch_intent

    record_vouch_intent(db, _vouchable_subject(db), explanation="known operator")
    # The subject panel is paged on an 80x24 terminal: identity, then the
    # trust state, then this node's vouch.
    session = FakeSession(["s", "p", "s", "0", "1", "PAGE_DOWN", "PAGE_DOWN", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    text = _normalized_visible(_written_text(session))
    assert "THIS NODE'S VOUCH Vouches for it: ● pending signed on the next Link sync pass" in text


def test_vouches_listing_shows_everything_and_withdraws(db, lane, sysop):
    from netbbs.link.trust_issuance import record_vouch_intent

    record_vouch_intent(db, _vouchable_subject(db), explanation="known operator")
    # Settings -> Policy trust -> [V]ouches -> [W]ithdraw -> pick -> yes.
    session = FakeSession(["s", "p", "v", "w", "0", "1", "y", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    text = " ".join(_visible(_written_text(session)).split())
    assert "Policy trust › Vouches Identities this node vouches for" in text
    assert "node:abcdefghijklmnopqrstuvwxyz234567 pending signed on the next Link sync pass -- known operator" in text
    # The result is carried onto the redrawn, now empty, listing.
    assert text.index("None. Open an identity under [S]ubjects") < text.index("Vouch withdrawn.")
    assert _standing_intents(db) == []


def test_vouches_listing_says_where_to_issue_one_when_empty(db, lane, sysop):
    session = FakeSession(["s", "p", "v", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    text = " ".join(_visible(_written_text(session)).split())
    assert "None. Open an identity under [S]ubjects and choose [V]ouch to issue one." in text



def test_trust_history_shows_vouches_recorded_and_withdrawn(db, lane, sysop):
    from netbbs.link.trust_issuance import record_vouch_intent, withdraw_vouch_intent

    subject = _vouchable_subject(db)
    record_vouch_intent(db, subject, explanation="known operator", actor_user_id=sysop.id)
    withdraw_vouch_intent(db, subject, actor_user_id=sysop.id)
    # Settings -> Policy trust -> [H]istory, a held table left with [B]ack.
    session = FakeSession(["s", "p", "h", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    text = " ".join(_visible(_written_text(session)).split())
    assert "When Kind Action Details" in text
    # Kind, action and details are columns now. (No order asserted between
    # the two rows: recorded and withdrawn back to back, they can share a
    # timestamp.)
    assert "vouch recorded node:abcdefghijklmnopqrstuvwxyz234567: known operator" in text
    assert "vouch withdrawn node:abcdefghijklmnopqrstuvwxyz234567" in text


def test_the_console_signs_a_vouch_at_once_when_it_runs_inside_a_link_node(db, lane, sysop):
    """The path the design document advertises and no other test here reaches:
    with a `LinkContext` the console runs the sync pass's own reconcile."""
    from netbbs.link.trust_wire import load_trust_object_page

    subject = _vouchable_subject(db)
    link_context = _link_context()
    session = FakeSession(
        ["s", "p", "s", "0", "1", "v", "i", "met them at the 2026 meet", "y", "w", "y", "b", "b", "b", "b", "b"]
    )

    asyncio.run(admin_menu(session, lane, sysop, node_controls=None, link_context=link_context))

    text = " ".join(_visible(_written_text(session)).split())
    assert "Vouch recorded. Signed; subscribers pick it up on their next pull." in text
    assert "This node: ● published signed and served until" in text
    assert "Vouch withdrawn. Signed; subscribers pick it up on their next pull." in text
    served, _ = load_trust_object_page(db, issuer_fingerprint=link_context.node_identity.fingerprint)
    assert [item["envelope"]["object_type"] for item in served] == ["trust_vouch", "trust_vouch_revocation"]
    assert served[0]["envelope"]["payload"]["subject"]["node_fingerprint"] == subject.node_fingerprint


def test_withdrawing_a_vouch_that_was_never_signed_does_not_claim_a_signature(db, lane, sysop):
    from netbbs.link.trust_issuance import record_vouch_intent

    record_vouch_intent(db, _vouchable_subject(db), explanation="known operator")
    session = FakeSession(["s", "p", "s", "0", "1", "v", "w", "y", "b", "b", "b", "b", "b"])

    asyncio.run(admin_menu(session, lane, sysop, node_controls=None, link_context=_link_context()))

    text = " ".join(_visible(_written_text(session)).split())
    assert "Vouch withdrawn. Nothing needed signing." in text


def test_recording_the_reason_a_published_vouch_already_carries_does_not_claim_a_signature(db, lane, sysop):
    from netbbs.link.trust_issuance import reconcile_issued_vouches, record_vouch_intent

    subject = _vouchable_subject(db)
    link_context = _link_context()
    record_vouch_intent(db, subject, explanation="known operator")
    reconcile_issued_vouches(
        db, link_context.node_identity.signing_key,
        home_node_fingerprint=link_context.node_identity.fingerprint,
    )
    session = FakeSession(["s", "p", "s", "0", "1", "v", "i", "known operator", "y", "b", "b", "b", "b", "b"])

    asyncio.run(admin_menu(session, lane, sysop, node_controls=None, link_context=link_context))

    text = " ".join(_visible(_written_text(session)).split())
    assert "Vouch recorded. Nothing needed signing." in text
    assert "Vouch recorded. Signed" not in text


def test_the_console_reports_on_the_identity_it_acted_on_not_on_the_whole_pass(db, lane, sysop):
    """The reconcile brings *every* intent up to date. A vouch it signs for
    some other identity in the same run is not a signature for this one."""
    from netbbs.link.trust import TrustSubject, register_subject
    from netbbs.link.trust_issuance import reconcile_issued_vouches, record_vouch_intent

    subject = _vouchable_subject(db)
    link_context = _link_context()
    record_vouch_intent(db, subject, explanation="known operator")
    reconcile_issued_vouches(
        db, link_context.node_identity.signing_key,
        home_node_fingerprint=link_context.node_identity.fingerprint,
    )
    other = TrustSubject.node("zyxwvutsrqponmlkjihgfedcba765432")
    register_subject(db, other, first_accepted_at="2026-08-01T00:00:00.000000Z")
    record_vouch_intent(db, other, explanation="still pending when the console runs")
    # Subjects sort by fingerprint, so the published one is the first entry.
    session = FakeSession(["s", "p", "s", "0", "1", "v", "i", "known operator", "y", "b", "b", "b", "b", "b"])

    asyncio.run(admin_menu(session, lane, sysop, node_controls=None, link_context=link_context))

    text = " ".join(_visible(_written_text(session)).split())
    assert "Vouch recorded. Nothing needed signing." in text
    assert "Vouch recorded. Signed" not in text
    # ...and the other identity's vouch was signed by that same run.
    assert db.connection.execute(
        "SELECT COUNT(*) FROM link_trust_wire_objects WHERE object_type = 'trust_vouch'"
    ).fetchone()[0] == 2


# -- an identity learned from a carrier, never met (issue #630) ----------------


def test_the_subject_screen_says_when_a_node_was_learned_from_a_carrier(db, lane, sysop):
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.protocol import LinkNode
    from netbbs.link.store import save_introduced_identity, save_peer

    receiver = LinkNode(identity=bootstrap_node_identity("receiver"))
    carrier = LinkNode(identity=bootstrap_node_identity("carrier"))
    author = LinkNode(identity=bootstrap_node_identity("author"))

    def _hello(node, name):
        return node.build_hello(
            addresses=None, outgoing_only=True, created_at="2026-01-01T00:00:00+00:00",
            friendly_name=name,
        )

    save_peer(db, receiver.handle_hello(_hello(carrier, "Carrier Node")))
    save_introduced_identity(
        db, receiver.handle_introduction(_hello(author, "Author Node")),
        introduced_by=carrier.identity.fingerprint,
    )
    # Introducing the node is what lists it: it is the only subject here.
    session = FakeSession(["s", "p", "s", "0", "1", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    text = " ".join(_visible(_written_text(session)).split())
    assert "Author Node" in text
    assert "has never exchanged a hello with that one" in text
    assert "learned from Carrier Node" in text
    assert "identity integrity and its resource behavior to established with [O]verride" in text


def test_the_subject_screen_says_how_far_remote_reports_are_from_quarantine(db, lane, sysop):
    """Issue #752: one report against a node, below the two-domain threshold.
    The SysOp sees, in words, how close one more report would bring it."""
    from datetime import datetime, timedelta, timezone

    from netbbs.link.trust import (
        EvidenceClass, configure_trust_domain, configure_trusted_reporter, record_trust_signal,
    )

    now = datetime.now(timezone.utc)

    def stamp(value):
        return value.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    subject = TrustSubject.node("reported-node")
    register_subject(db, subject, first_accepted_at=stamp(now - timedelta(days=40)), now_iso=stamp(now))
    configure_trust_domain(db, "domain-a", display_name="Domain A", now_iso=stamp(now))
    configure_trusted_reporter(
        db, "reporter-a", domain_id="domain-a",
        scopes=[(TrustDimension.IDENTITY_INTEGRITY, "signed_equivocation")], now_iso=stamp(now),
    )
    record_trust_signal(
        db, content_id="signal-1", issuer_fingerprint="reporter-a", subject=subject,
        dimension=TrustDimension.IDENTITY_INTEGRITY, category="signed_equivocation",
        evidence_class=EvidenceClass.SELF_VERIFYING,
        observed_at=stamp(now - timedelta(hours=2)), issued_at=stamp(now - timedelta(hours=1)),
        expires_at=stamp(now + timedelta(days=30)), now_iso=stamp(now),
        # Issue #1036: only a signal whose evidence reproduced here counts.
        evidence_verified_at=stamp(now),
    )
    session = FakeSession(["s", "p", "s", "0", "1", "b", "b", "b", "b"])

    _run(session, lane, sysop)

    text = " ".join(_visible(_written_text(session)).split())
    assert "Remote reports toward quarantine: 1 of 2 domains, weight 1.0 of 2.0" in text


def test_a_trust_decision_about_a_node_stops_holding_back_what_it_sent(db, lane, sysop):
    """Issue #630: content refused by policy is set aside for an hour. A SysOp
    who has just established its author must not have to wait that hour out."""
    subject = TrustSubject.node("remote-node")
    register_subject(db, subject, first_accepted_at="2026-08-01T00:00:00.000000Z")
    link_context = _link_context()
    held = link_context.link_node.deferred_events
    held.entries["c" * 64] = ("boards", "a" * 64, "remote-node", 9e12, None, None)
    held.entries["d" * 64] = ("boards", "a" * 64, "some-other-node", 9e12, None, None)
    session = FakeSession(
        [
            "s", "p", "s", "0", "1",
            "o", "0", "1", "r", "0", "2", "e", "0", "3", "known operator", "s", "y",
            "b", "b", "b", "b",
        ]
    )

    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    assert list(held.entries) == ["d" * 64]


# -- what a node nobody can dial publishes (issue #627) --------------------------


def _vouch_screen_text(db, lane, sysop, *, link_context=None):
    _vouchable_subject(db)
    session = FakeSession(["s", "p", "s", "0", "1", "v", "b", "b", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))
    return " ".join(_visible(_written_text(session)).split())


def test_the_vouch_screen_says_nothing_more_on_a_node_that_can_be_dialed(db, lane, sysop):
    from netbbs.link.onboarding import record_link_reachability

    record_link_reachability(db, outgoing_only=False)

    assert "Nobody can dial this node" not in _vouch_screen_text(db, lane, sysop)


def test_the_vouch_screen_says_how_a_vouch_leaves_a_node_nobody_can_dial(db, lane, sysop):
    from netbbs.link.onboarding import record_link_reachability

    record_link_reachability(db, outgoing_only=True)
    link_context = _link_context()
    link_context.link_node.relays_serving_me["a-relay"] = "2026-09-18T12:00:00+00:00"

    text = _vouch_screen_text(db, lane, sysop, link_context=link_context)

    assert "handed to the 1 node that relays for it, and fetched from there" in text


def test_the_vouch_screen_warns_when_nothing_relays_for_a_node_nobody_can_dial(db, lane, sysop):
    from netbbs.link.onboarding import record_link_reachability

    record_link_reachability(db, outgoing_only=True)

    text = _vouch_screen_text(db, lane, sysop, link_context=_link_context())

    assert "no node relays for it yet, so a vouch issued now reaches nobody until one does" in text


def test_published_identity_says_per_recipient_what_was_delivered(db, lane, sysop):
    """Issue #632: "given to" never reads as "received by". Each recipient
    has a row saying how it was last reached and whether that was the current
    snapshot, why the last attempt failed, and that a removed one is being
    sent its retraction."""
    from netbbs.link.attestation_delivery import (
        plan_attestation_deliveries,
        record_attestation_delivery,
        record_attestation_delivery_failure,
    )
    from netbbs.link.remote_attestation import configure_attestation_recipient, remove_attestation_recipient

    _shared_attestation(db, sysop=sysop)
    _publish(db)
    configure_attestation_recipient(db, "a" * 32, reason="a friend")
    configure_attestation_recipient(db, "b" * 32, reason="another")
    configure_attestation_recipient(db, "c" * 32, reason="a third")

    def screen():
        session = FakeSession(["s", "p", "p", "b", "b", "b", "b"])
        _run(session, lane, sysop)
        return " ".join(_visible(_written_text(session)).split())

    text = screen()
    assert "Given to: 3 recipient nodes" in text
    assert "Recipient" in text and "Route" in text and "none yet" in text
    assert "Nobody can dial this node" not in text

    plans = {plan.recipient_fingerprint: plan for plan in plan_attestation_deliveries(db)}
    record_attestation_delivery(
        db, "a" * 32, digest=plans["a" * 32].digest, route="relay", final=False,
        content_ids=plans["a" * 32].content_ids,
    )
    record_attestation_delivery_failure(db, "b" * 32, "the recipient cannot be dialed and names no relay")
    remove_attestation_recipient(db, "c" * 32)
    # Issue #1046: a recipient on an older NetBBS receives nothing, and says so.
    configure_attestation_recipient(db, "d" * 32, reason="older node")
    plan_attestation_deliveries(db)
    record_attestation_delivery_failure(db, "d" * 32, "needs a newer NetBBS to receive this")
    text = screen()
    assert "holds everything published" in text and "relay" in text
    assert "the recipient cannot be dialed and names no relay" in text
    assert "retracting" in text  # the row may wrap onto the next page
    # The fourth row is on the next page; its state, as the table shows it.
    from netbbs.link.attestation_delivery import list_attestation_delivery_status
    from netbbs.net.admin_trust import _delivery_state
    [older] = [s for s in list_attestation_delivery_status(db) if s.recipient_fingerprint == "d" * 32]
    assert older.route is None and not older.current
    assert _delivery_state(older)[0] == "needs a newer NetBBS to receive this"


def test_the_vouch_screen_says_when_a_relay_did_not_take_this_nodes_vouches(db, lane, sysop):
    from netbbs.link.onboarding import record_link_reachability
    from netbbs.link.trust_carriage import record_trust_deposit_refusal

    record_link_reachability(db, outgoing_only=True)
    link_context = _link_context()
    for relay in ("a-relay", "another-relay"):
        link_context.link_node.relays_serving_me[relay] = "2026-09-18T12:00:00+00:00"
    record_trust_deposit_refusal(db, "a-relay", "trust deposit failed: HTTP 404")

    text = _vouch_screen_text(db, lane, sysop, link_context=link_context)

    assert "handed to the 2 nodes that relay for it" in text
    assert "1 of them did not take them at the last attempt; the Link log says why." in text


def test_link_status_offers_an_uncarried_board_and_accepting_it_carries_it(db, lane, sysop):
    """Issue #683: past the cap a board is offered, not declined; the SysOp
    sees it under [O]ffered with its origin and why, and [A]ccept carries it."""
    from netbbs.boards.boards import get_board_by_name
    from netbbs.link.carry import accept_genesis, carry_decision_counts
    from netbbs.link.events import build_board_genesis
    from netbbs.link.node_identity import bootstrap_node_identity

    remote = bootstrap_node_identity("offering-origin")
    genesis = build_board_genesis(
        signing_identity=remote.signing_key, origin_fingerprint=remote.fingerprint,
        board_id="d" * 64, name="Retro Hardware", created_at="2026-01-01T00:00:00Z",
    )
    accept_genesis(
        db, kind="boards", envelope=genesis.to_dict(), sender_fingerprint=remote.fingerprint,
        content_id=genesis.content_id, own_fingerprint="own", cap=0,
    )

    # The Content section is on the status screen's second page.
    session = FakeSession(["o", "l", "PAGE_DOWN", "o", "0", "1", "a", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=_link_context()))

    text = _normalized_visible(_written_text(session))
    assert "Offered: 1 waiting to be accepted" in text
    assert "Name: Retro Hardware" in text
    assert "Why: arrived when this node was already at its carry cap" in text
    assert "'Retro Hardware' is carried now" in text
    assert "Nothing here." not in text
    assert get_board_by_name(db, "Retro Hardware").board_id == "d" * 64
    assert carry_decision_counts(db) == {}


def test_an_offered_resource_name_from_a_peer_is_sanitized_before_it_is_styled(db, lane, sysop):
    """The name is the remote node's to choose; a control sequence in it must
    not reach the SysOp's terminal."""
    from netbbs.link.carry import accept_genesis
    from netbbs.link.events import build_board_genesis
    from netbbs.link.node_identity import bootstrap_node_identity

    remote = bootstrap_node_identity("hostile-origin")
    genesis = build_board_genesis(
        signing_identity=remote.signing_key, origin_fingerprint=remote.fingerprint,
        board_id="f" * 64, name="Evil\x1b[2J\x1b[HBoard", created_at="2026-01-01T00:00:00Z",
    )
    accept_genesis(
        db, kind="boards", envelope=genesis.to_dict(), sender_fingerprint=remote.fingerprint,
        content_id=genesis.content_id, own_fingerprint="own", cap=0,
    )

    session = FakeSession(["o", "l", "o", "0", "1", "b", "b", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=_link_context()))

    assert "\x1b[2J" not in _written_text(session)
def test_link_status_screen_shows_the_live_proxy_outcome(db, lane, sysop, monkeypatch):
    """Issue #628: the anchor connector swallows dial failures and callers see
    a reason-free message, so a refused tunnel is visible here or nowhere."""
    from netbbs.link.realtime_proxy import REALTIME_PROXY_STATUS, ProxyEndpoint

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    REALTIME_PROXY_STATUS.reset()
    try:
        REALTIME_PROXY_STATUS.record(
            ProxyEndpoint("squid.example", 3128, "Basic c2VjcmV0"),
            "tunnel refused: 407 Proxy Authentication Required", ok=False,
        )
        session = FakeSession(["o", "l", "b", "b", "b"])
        asyncio.run(admin_menu(session, lane, sysop, link_context=_link_context()))
    finally:
        REALTIME_PROXY_STATUS.reset()

    text = _normalized_visible(_written_text(session))
    assert "Live proxy: squid.example:3128 -- tunnel refused: 407 Proxy Authentication Required" in text


def test_link_status_screen_names_a_configured_proxy_without_its_credentials(db, lane, sysop, monkeypatch):
    from netbbs.link.realtime_proxy import REALTIME_PROXY_STATUS

    for name in ("HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://carrier:hunter2@squid.example:3128")
    REALTIME_PROXY_STATUS.reset()
    session = FakeSession(["o", "l", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=_link_context()))

    text = _normalized_visible(_written_text(session))
    assert "Live proxy: http://squid.example:3128 -- configured, not used by a live connection yet" in text
    assert "hunter2" not in text and "carrier" not in text


def test_link_status_screen_has_no_proxy_line_without_a_proxy(db, lane, sysop, monkeypatch):
    from netbbs.link import realtime_proxy

    monkeypatch.setattr(realtime_proxy.urllib.request, "getproxies", lambda: {})
    realtime_proxy.REALTIME_PROXY_STATUS.reset()
    session = FakeSession(["o", "l", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=_link_context()))

    assert "Live proxy" not in _normalized_visible(_written_text(session))
# -- issue #676: approving something no longer pending reports, not crashes --


class _ActsBeforeKey(FakeSession):
    """Runs `before` just as the scripted `key` is read: models another
    moderator acting while this one has the pending item on screen."""

    def __init__(self, inputs, *, key, before):
        super().__init__(inputs)
        self._key = key
        self._before = before

    def _maybe_act(self) -> None:
        if self._inputs and self._inputs[0] == self._key and self._before is not None:
            before, self._before = self._before, None
            before()

    async def read_key(self, echo: bool = True) -> str:
        self._maybe_act()
        return await super().read_key(echo)

    async def read_editor_key(self, *args, **kwargs):
        # The pending-post screen reads through `show_detail` (issue #679).
        self._maybe_act()
        return await super().read_editor_key(*args, **kwargs)


def test_approving_a_post_approved_meanwhile_reports_it_and_stays_on_screen(db, lane, sysop):
    from netbbs.boards.boards import create_board
    from netbbs.boards.posts import approve_post, create_post, get_post

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    board = create_board(db, "General", creator=sysop, moderated=True)
    post = create_post(db, board, alice, "Hello", "Body text")

    session = _ActsBeforeKey(
        ["m", "m", "l", "0", "1", "p", "0", "1", "a", "b", "b", "b", "b", "b", "b"],
        key="a", before=lambda: approve_post(db, post, approved_by=sysop),
    )
    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    assert "no longer waiting for approval" in text
    assert get_post(db, post.post_id).status == "approved"


def test_approving_a_file_approved_meanwhile_reports_it_and_stays_on_screen(db, lane, sysop):
    from netbbs.files.areas import create_file_area
    from netbbs.files.entries import approve_file, get_file, upload_file

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    area = create_file_area(db, "Docs", creator=sysop, moderated=True)
    entry = upload_file(db, area, alice, "readme.txt", b"hello")

    session = _ActsBeforeKey(
        ["m", "f", "l", "0", "1", "p", "0", "1", "a", "b", "b", "b", "b", "b", "b"],
        key="a", before=lambda: approve_file(db, entry, approved_by=sysop),
    )
    _run(session, lane, sysop)

    text = _visible(_written_text(session))
    assert "no longer waiting for approval" in text
    assert get_file(db, entry.file_id).status == "approved"


def test_deleting_a_carried_board_from_elsewhere_hides_it_and_excluded_restores_it(db, lane, sysop):
    """Issue #683: the delete screen of a carried board whose origin is
    another node hides it (data kept); Link status -> Excluded restores it."""
    from netbbs.boards.boards import BoardError, get_board_by_name
    from netbbs.link.carry import accept_genesis, carry_decision_counts
    from netbbs.link.events import build_board_genesis
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.net.admin_boards import _delete_board_screen

    remote = bootstrap_node_identity("hiding-origin")
    genesis = build_board_genesis(
        signing_identity=remote.signing_key, origin_fingerprint=remote.fingerprint,
        board_id="e" * 64, name="Retro Hardware", created_at="2026-01-01T00:00:00Z",
    )
    accept_genesis(
        db, kind="boards", envelope=genesis.to_dict(), sender_fingerprint=remote.fingerprint,
        content_id=genesis.content_id, own_fingerprint="own", cap=None,
    )
    board = get_board_by_name(db, "Retro Hardware")

    session = FakeSession(["Retro Hardware"])
    assert asyncio.run(_delete_board_screen(session, lane, sysop, board, own_fingerprint="own")) is True
    assert "carried from another node" in _normalized_visible(_written_text(session))
    with pytest.raises(BoardError):
        get_board_by_name(db, "Retro Hardware")
    assert db.connection.execute("SELECT COUNT(*) FROM boards").fetchone()[0] == 1

    session = FakeSession(["o", "l", "PAGE_DOWN", "e", "0", "1", "r", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=_link_context()))
    text = _normalized_visible(_written_text(session))
    assert "'Retro Hardware' restored" in text
    assert get_board_by_name(db, "Retro Hardware").board_id == "e" * 64
    assert carry_decision_counts(db) == {}


def test_a_closed_boards_detail_shows_the_closure_reason(db, lane, sysop):
    """Issue #680: the reason is part of the signed closure, and the board
    detail screen -- the one place a SysOp looks at a closed board -- never
    showed it."""
    from netbbs.boards.boards import create_board
    from netbbs.link.boards import close_board_if_linked, link_board

    board = create_board(db, "General", creator=sysop)
    link_context = _link_context()
    link_board(db, board, node_identity=link_context.node_identity)
    closure = close_board_if_linked(db, board, node_identity=link_context.node_identity, reason="archived")
    link_context.link_node.board_closures[board.board_id] = closure

    session = FakeSession(["m", "m", "l", "0", "1", "PAGE_UP", "b", "b", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    assert "Closure reason: archived" in _normalized_visible(_written_text(session))


def test_a_pending_post_is_shown_in_color_where_its_board_allows_it(db, lane, sysop):
    """The moderator sees the post as its readers will (issue #711)."""
    from netbbs.boards.boards import create_board
    from netbbs.boards.posts import create_post

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    board = create_board(db, "General", creator=sysop, moderated=True, allow_color=True)
    create_post(db, board, alice, "Hello", "|12Red body\x1b[2J")

    inputs = ["m", "m", "l", "0", "1", "p", "0", "1", "b"] + ["b"] * 8
    session = FakeSession(inputs)
    _run(session, lane, sysop)

    assert "\x1b[38;5;9m" in _written_text(session)
    assert "Red body" in _visible(_written_text(session))


def test_color_in_posts_toggles_without_a_prompt(db, lane, sysop):
    """A toggle toggles (AGENTS.md; Codex review on #750)."""
    from netbbs.boards.boards import get_board_by_name
    from netbbs.net.admin_boards import _board_screen

    # Name, then Down ten to "Color in posts" (the eleventh field), Enter toggles it.
    session = FakeSession(["ENTER", "Colorful", *(["DOWN"] * 10), "ENTER", "s"])
    asyncio.run(_board_screen(session, lane, sysop, existing=None))

    assert get_board_by_name(db, "Colorful").allow_color is True
    assert "Allow color in posts?" not in _written_text(session)


def test_a_pending_post_keeps_the_readers_layout_with_colors_off(db, lane, sysop):
    from netbbs.boards.boards import create_board
    from netbbs.boards.posts import create_post
    from netbbs.net.post_color_preference import set_post_colors_enabled

    alice = create_user(db, "alice", password="hunter2", user_level=10)
    board = create_board(db, "General", creator=sysop, moderated=True, allow_color=True)
    create_post(db, board, alice, "Hello", "> |12quoted\nthe reply")
    set_post_colors_enabled(db, sysop, False)

    session = FakeSession(["m", "m", "l", "0", "1", "p", "0", "1", "b"] + ["b"] * 8)
    _run(session, lane, sysop)

    lines = [line.strip() for line in _visible(_written_text(session)).splitlines()]
    assert "> quoted" in lines and "the reply" in lines


# -- paced art speed (issue #929, step 6) ------------------------------------


def test_welcome_banner_speed_cycles_through_the_offered_speeds(db, lane, sysop):
    from netbbs.net.art_pacing import WELCOME_ART, art_speed

    session = FakeSession(["s", "m", "s", "w", "s", "s", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert art_speed(db, WELCOME_ART) == 9600
    assert "Plays at 9600 bps" in _written_text(session)
    rows = db.connection.execute(
        "SELECT detail FROM moderation_log WHERE action = 'set_art_speed' ORDER BY id"
    ).fetchall()
    assert [r["detail"] for r in rows] == ["welcome=2400", "welcome=9600"]


def test_main_menu_masthead_speed_wraps_back_to_off(db, lane, sysop):
    from netbbs.net.art_pacing import MAIN_MENU_ART, art_speed

    session = FakeSession(["s", "m", "m", "m", "s", "s", "s", "s", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert art_speed(db, MAIN_MENU_ART) == 0
    assert "Drawn at once" in _written_text(session)


@pytest.mark.parametrize(("screen_key", "kind"), [
    ("d", "board_list"),
    ("f", "file_area"),
    ("c", "chat_channel_picker"),
])
def test_each_list_masthead_has_its_own_speed(db, lane, sysop, screen_key, kind):
    from netbbs.net.art_pacing import MAIN_MENU_ART, art_speed

    session = FakeSession(["s", "m", "m", screen_key, "s", "s", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert art_speed(db, kind) == 9600
    assert art_speed(db, MAIN_MENU_ART) == 0
    assert "Plays at 9600 bps" in _written_text(session)
    rows = db.connection.execute(
        "SELECT detail FROM moderation_log WHERE action = 'set_art_speed' ORDER BY id"
    ).fetchall()
    assert [r["detail"] for r in rows] == [f"{kind}=2400", f"{kind}=9600"]


# -- paced art time limit ------------------------------------------------------


@pytest.mark.parametrize(("path", "kind"), [
    (["s", "m", "s", "w"], "welcome"),
    (["s", "m", "m", "m"], "main_menu"),
    (["s", "m", "m", "d"], "board_list"),
    (["s", "m", "m", "f"], "file_area"),
    (["s", "m", "m", "c"], "chat_channel_picker"),
])
def test_each_art_screen_cycles_its_own_time_limit(db, lane, sysop, path, kind):
    """[T]ime limit steps off -> 10 -> 30 -> 60 -> off, audited each time,
    and the toggle shows its state."""
    from netbbs.net.art_pacing import art_time_limit

    session = FakeSession([*path, "t", "t", "t", "t", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)
    assert art_time_limit(db, kind) == 0
    text = _visible(_written_text(session))
    for state in ("off", "10 s", "30 s", "60 s"):
        assert f"[T]ime limit: {state}" in text
    rows = db.connection.execute(
        "SELECT detail FROM moderation_log WHERE action = 'set_art_time_limit' ORDER BY id"
    ).fetchall()
    assert [r["detail"] for r in rows] == [f"{kind}={limit}" for limit in (10, 30, 60, 0)]


def test_who_posts_steps_through_the_modes_on_an_originated_board(db, lane, sysop):
    """Issue #993: [W]ho posts on a Linked board this node originated signs a
    board_posting and steps anyone -> origin starts threads -> origin only."""
    from netbbs.boards.boards import create_board
    from netbbs.link.boards import board_posting_mode, link_board

    board = create_board(db, "General", creator=sysop)
    link_context = _link_context()
    link_board(db, board, node_identity=link_context.node_identity)

    session = FakeSession(["m", "m", "l", "0", "1", "w", "w", "b", "b", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))

    text = _visible(_written_text(session))
    assert board_posting_mode(db, board) == "origin_only"
    assert "Who posts on 'General': the origin's callers only." in text
    assert len([event for event in link_context.link_node.events.values()
                if event["envelope"]["object_type"] == "board_posting"]) == 2



# -- the hour-long Link waits (issue #700) -----------------------------------------------


def _waiting_link_context(db):
    import time

    from netbbs.link.protocol import REPORTER_REFRESH, PeerExchange
    from netbbs.link.trust_carriage import record_trust_deposit_refusal

    link_context = _link_context()
    node = link_context.link_node
    soon = time.time() + 1800
    node.deferred_events.entries["1" * 64] = ("boards", "b", None, soon, "remote-node", "Pen Talk")
    node.deferred_events.entries["2" * 64] = ("boards", "b", "stranger-node", soon, None, None)
    node.peer_exchange["peer-node"] = PeerExchange(
        set_aside={"3" * 64: ("link_policy_user_probationary_approval_required", soon)}
    )
    node.unanswered_identities[("carrier-node", "who-node")] = soon
    node.unanswered_identities[(REPORTER_REFRESH, "reporter-node")] = soon
    record_trust_deposit_refusal(db, "relay-node", "HTTP 403: not established")
    return link_context


def _link_status_pages(session) -> str:
    return " ".join(_visible(_written_text(session)).split())


def test_link_status_lists_every_hour_long_wait_with_its_next_try(db, lane, sysop):
    """Issue #700: an operator who fixed the cause could not tell whether they
    had, or when the node would next try, and waited the full hour to be safe."""
    link_context = _waiting_link_context(db)
    session = FakeSession(["o", "l", "PAGE_DOWN", "PAGE_DOWN", "PAGE_DOWN", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))
    text = _link_status_pages(session)

    assert "WAITING Wait What Next try" in text
    # Cell text wraps inside its column, so each is checked up to its first break.
    for what in (
        "Set aside 1 event(s) from Unknown node remote, held",
        "Set aside 1 event(s) signed by Unknown node strang, a",
        "Refused there 1 of yours at Unknown node peer-n: their",
        "Introduction Unknown node who-no: no carrier could say who",
        "Introduction Unknown node report: reporter looked up again",
        "Trust deposit refused by Unknown node relay-",
    ):
        assert what in text, what
    assert "author is on probation there" in text
    assert "These are waits, not failures" in text
    assert "[R]etry now" in text


def test_link_status_leaves_the_waiting_section_out_when_nothing_waits(db, lane, sysop):
    session = FakeSession(["o", "l", "PAGE_DOWN", "PAGE_DOWN", "PAGE_DOWN", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=_link_context()))
    assert "WAITING" not in _link_status_pages(session)


def test_retry_now_ends_every_wait_and_starts_a_pass(db, lane, sysop):
    from netbbs.link.trust_carriage import relays_refusing_trust_deposits, trust_deposits_waiting

    link_context = _waiting_link_context(db)
    node = link_context.link_node
    session = FakeSession(["o", "l", "r", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))
    text = _link_status_pages(session)

    assert (
        "Released 2 set-aside event(s), 1 event(s) refused at peers, 2 introduction wait(s), "
        "1 trust-deposit wait(s). A sync pass is starting now." in text
    )
    assert node.deferred_events.entries == {}
    assert node.peer_exchange["peer-node"].set_aside == {}
    assert node.unanswered_identities == {}
    assert trust_deposits_waiting(db) == []
    assert relays_refusing_trust_deposits(db, ["relay-node"]) == ["relay-node"], "what it said is kept"
    assert node.sync_wake.is_set()


def test_retry_now_with_nothing_waiting_still_starts_a_pass(db, lane, sysop):
    link_context = _link_context()
    session = FakeSession(["o", "l", "r", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))
    assert "Nothing was waiting. A sync pass is starting now." in _link_status_pages(session)
    assert link_context.link_node.sync_wake.is_set()


def test_naming_a_trusted_reporter_retries_everything_set_aside(db, lane, sysop):
    """Issue #700: only a Subjects override used to release held-back content.
    A reporter change can change how any of it is judged."""
    from netbbs.link.trust import configure_trust_domain

    configure_trust_domain(db, "emergency", display_name="Emergency operator")
    link_context = _link_context()
    held = link_context.link_node.deferred_events
    held.entries["c" * 64] = ("boards", "a" * 64, "some-node", 9e12, None, None)
    reporter = "abcdefghijklmnopqrstuvwxyz234567"
    session = FakeSession([
        "s", "p",
        "r", "a", "0", "1", "0", "1", reporter, "0", "2", "emergency", "0", "3", "identity_integrity:signed_equivocation", "s", "b",
        "b", "b", "b",
    ])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))
    assert held.entries == {}
    assert link_context.link_node.sync_wake.is_set()


def test_leaving_reporters_unchanged_keeps_what_is_set_aside(db, lane, sysop):
    link_context = _link_context()
    held = link_context.link_node.deferred_events
    held.entries["c" * 64] = ("boards", "a" * 64, "some-node", 9e12, None, None)
    session = FakeSession(["s", "p", "r", "b", "b", "b", "b"])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))
    assert list(held.entries) == ["c" * 64]
    assert not link_context.link_node.sync_wake.is_set()


def test_a_trust_decision_about_a_node_starts_a_pass_at_once(db, lane, sysop):
    subject = TrustSubject.node("remote-node")
    register_subject(db, subject, first_accepted_at="2026-08-01T00:00:00.000000Z")
    link_context = _link_context()
    session = FakeSession([
        "s", "p", "s", "0", "1",
        "o", "0", "1", "r", "0", "2", "e", "0", "3", "known operator", "s", "y",
        "b", "b", "b", "b",
    ])
    asyncio.run(admin_menu(session, lane, sysop, link_context=link_context))
    assert link_context.link_node.sync_wake.is_set()


# -- automatic equivocation signals (issue #589) -------------------------------


def test_the_signals_screen_turns_automatic_signals_off(db, lane, sysop):
    from netbbs.link.trust_issuance import automatic_signals_enabled

    assert automatic_signals_enabled(db)
    session = FakeSession(["s", "p", "c", "t", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    assert not automatic_signals_enabled(db)
    text = " ".join(_visible(_written_text(session)).split())
    assert "Automatic signals" in text
    assert "Automatic signals are off. Published ones are revoked on the next Link sync pass." in text


def test_a_sysop_clears_observed_equivocation_from_the_subject_screen(db, lane, sysop):
    """§12.9: equivocation recovers only once a SysOp has looked, and this is
    where they clear it."""
    from netbbs.link.node_identity import bootstrap_node_identity
    from netbbs.link.protocol import LinkNode
    from netbbs.link.trust import list_local_observations
    from netbbs.link.trust_issuance import record_observed_equivocation
    from tests.test_link_equivocation_signals import forked_edits

    author = LinkNode(identity=bootstrap_node_identity("forker"))
    observer = LinkNode(identity=bootstrap_node_identity("observer"))
    forked_edits(author, observer)
    [(subject_fingerprint, evidence)] = observer.observed_equivocations
    record_observed_equivocation(db, subject_fingerprint, evidence)
    subject = TrustSubject.node(subject_fingerprint)
    assert len(list_local_observations(db, subject)) == 1

    # [>] Next: the subject screen pages, and what was observed is on page 2.
    session = FakeSession(["s", "p", "s", "0", "1", ">", "r", "y", "b", "b", "b", "b", "b", "b"])
    _run(session, lane, sysop)

    assert list_local_observations(db, subject) == []
    text = " ".join(_visible(_written_text(session)).split())
    assert "OBSERVED HERE" in text.upper()
    assert "Evidence cleared." in text
