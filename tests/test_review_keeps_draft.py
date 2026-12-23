"""A finished text is still a draft while its author reviews it (issue #1624).

Finishing in the editor used to delete the draft, so a line dropped on the
review screen lost the whole text. It is now deleted once it is posted, sent
or discarded, and it carries what review changed: subject, body and recipient.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from netbbs.auth.users import create_user
from netbbs.boards.boards import create_board
from netbbs.boards.posts import create_post, list_posts_page
from netbbs.mail import list_inbox, send_mail
from netbbs.net import board_flow
from netbbs.net.composition import edit_line_body
from netbbs.net.draft_storage import draft_under_review, drafts_directory, save_draft
from netbbs.net.editor_preference import set_fullscreen_editor_enabled
from netbbs.net.mail_flow import _compose_mail, _letter_draft_path, _reply_key, browse_mail
from netbbs.net.session import SessionClosedError
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane
from tests.test_login_flow_fullscreen_editor import FakeSession, _type, _visible


class Caller(FakeSession):
    """Types its script, then the line drops. A callable in the script runs
    at that point: something that happens elsewhere on the node."""

    def _next(self) -> None:
        while self._inputs and callable(self._inputs[0]):
            self._inputs.pop(0)()
        if not self._inputs:
            raise SessionClosedError("line dropped")

    async def read_line(self, echo=True, history=None, completer=None, **kwargs):
        self._next()
        return await super().read_line(echo)

    async def read_key(self, echo=True):
        self._next()
        return await super().read_key(echo)

    async def read_editor_key(self, **kwargs):
        self._next()
        return await super().read_editor_key()


@pytest.fixture
def node(tmp_path):
    db = Database(tmp_path / "node.db")
    lane = DatabaseLane(tmp_path / "node.db")
    alice = create_user(db, "alice", password="hunter2pw", user_level=10)
    bob = create_user(db, "bob", password="hunter2pw", user_level=10)
    yield db, lane, alice, bob
    lane.close()
    db.close()


@pytest.fixture(params=["line", "fullscreen"])
def write(request, node):
    """The keys that write `text` and finish, in each editor."""
    db, _, alice, _ = node
    if request.param == "line":
        return lambda text: [*([text] if text else []), "/done"]
    set_fullscreen_editor_enabled(db, alice, True)
    return lambda text: [*_type(text), "CTRL+O"]


def _visit(node, board, script):
    """Show `board` to alice until she leaves or the line drops."""
    db, _, alice, _ = node
    session = Caller(script)
    try:
        asyncio.run(board_flow._show_board(session, db, board, alice))
    except SessionClosedError:
        session.dropped = True
    return session


def _read_mail(node, script):
    _, lane, alice, _ = node
    session = Caller(script)
    try:
        asyncio.run(browse_mail(session, lane, alice))
    except SessionClosedError:
        session.dropped = True
    return session


def _drafts(db) -> dict[str, str]:
    """Every draft on disk by its kind (the first word of its name)."""
    return {
        path.name.split("_")[0]: path.read_text(encoding="utf-8") for path in drafts_directory(db).glob("*.draft")
    }


def _files(db) -> list[str]:
    return sorted(path.name for path in drafts_directory(db).iterdir())


def _subject(db) -> str:
    [fields] = drafts_directory(db).glob("*.fields")
    return json.loads(fields.read_text(encoding="utf-8"))["subject"]


def _close(db, board):
    db.connection.execute("UPDATE boards SET link_closed_at = '2026-01-01' WHERE id = ?", (board.id,))
    db.connection.commit()


# -- the line drops on the review screen ----------------------------------------


def test_a_new_post_survives_a_line_dropped_on_review(node, write):
    db, _, alice, _ = node
    board = create_board(db, "general", creator=alice)

    session = _visit(node, board, ["p", "Hello", *write("The whole text")])

    assert session.dropped
    assert _drafts(db) == {"new": "The whole text"}
    assert _subject(db) == "Hello"
    # Back on the board it is offered, with its subject, and can be posted.
    _visit(node, board, ["d", "r", "", *write(""), "p", "b"])
    [post] = list_posts_page(db, board, alice).posts
    assert (post.subject, post.body) == ("Hello", "The whole text")
    assert _files(db) == []


def test_a_reply_survives_a_line_dropped_on_review(node, write):
    db, _, alice, bob = node
    board = create_board(db, "general", creator=alice)
    create_post(db, board, bob, "Lunch?", "")
    _visit(node, board, ["0", "1", "r", "Yes", *write("Count me in")])

    assert _drafts(db)["reply"].strip().endswith("Count me in")
    assert _subject(db) == "Yes"


def test_an_edit_survives_a_line_dropped_on_review(node, write):
    db, _, alice, _ = node
    board = create_board(db, "general", creator=alice)
    create_post(db, board, alice, "News", "Old")
    _visit(node, board, ["0", "1", "e", "Newer", *write("Added")])

    assert "Added" in _drafts(db)["edit"]
    assert _subject(db) == "Newer"
    assert list_posts_page(db, board, alice).posts[0].body == "Old"


def test_a_letter_survives_a_line_dropped_on_review(node, write):
    db, lane, alice, bob = node

    session = _read_mail(node, ["c", "bob", "Lunch?", *write("Friday at noon")])

    assert session.dropped
    assert _letter_draft_path(lane, alice).read_text(encoding="utf-8") == "Friday at noon"
    assert _subject(db) == "Lunch?"
    assert list_inbox(db, bob) == []


def test_a_mail_reply_survives_a_line_dropped_on_review(node, write):
    db, lane, alice, bob = node
    letter = send_mail(db, bob, alice, "Hi", "Are you there?")
    with pytest.raises(SessionClosedError):
        asyncio.run(_compose_mail(
            Caller(["", *write("I am")]), lane, alice,
            prefill_recipient=bob, prefill_subject="Re: Hi", reply_key=_reply_key(letter),
        ))
    assert _letter_draft_path(lane, alice, _reply_key(letter)).read_text(encoding="utf-8").strip() == "I am"


def test_a_drawing_survives_a_line_dropped_on_review(node):
    db, _, alice, _ = node
    board = create_board(db, "art", creator=alice, allow_color=True)
    _visit(node, board, ["a", "Sunset", *_type("###"), "CTRL+O"])
    assert "###" in _drafts(db)["art"]
    assert _subject(db) == "Sunset"


# -- what review changed goes with it -------------------------------------------


def test_the_subject_and_body_changed_on_review_are_kept(node, write):
    db, _, alice, _ = node
    board = create_board(db, "general", creator=alice)
    _visit(node, board, ["p", "Hello", *write("One"), "u", "Hello all", "e", *write("Two")])
    assert "One" in _drafts(db)["new"] and "Two" in _drafts(db)["new"]
    assert _subject(db) == "Hello all"


def test_the_recipient_and_subject_changed_on_review_are_kept(node, write):
    db, lane, alice, _ = node
    create_user(db, "carol", password="hunter2pw", user_level=10)
    _read_mail(node, ["c", "bob", "Lunch?", *write("Friday"), "t", "carol", "u", "Dinner?"])
    fields = json.loads(_letter_draft_path(lane, alice).with_suffix(".fields").read_text(encoding="utf-8"))
    assert (fields["to"], fields["subject"]) == ("carol", "Dinner?")


def test_a_reply_kept_on_review_reopens_on_its_own_subject(node):
    db, _, alice, bob = node
    board = create_board(db, "general", creator=alice)
    create_post(db, board, bob, "Lunch?", "Anyone?")
    _visit(node, board, ["0", "1", "r", "", "Count me in", "/done", "u", "Friday"])

    # [R]eply again: the draft is offered first, then its subject (Enter).
    session = _visit(node, board, ["0", "1", "r", "y", "", "/done", "p", "b", "b"])

    assert "draft" in _visible(session)
    [reply] = [p for p in list_posts_page(db, board, alice).posts if p.parent_post_id is not None]
    assert reply.subject == "Friday"
    assert reply.body.endswith("Count me in")
    assert _files(db) == []


def test_cancelling_a_revision_goes_back_to_review_with_the_draft_kept(node):
    db, _, alice, _ = node
    board = create_board(db, "general", creator=alice)
    session = _visit(node, board, ["p", "Hello", "The text", "/done", "e", "scrap this", "/cancel"])
    assert session.dropped  # on review again
    assert _drafts(db) == {"new": "The text"}


def test_leaving_the_fullscreen_editor_unchanged_goes_back_to_review(node):
    db, _, alice, _ = node
    set_fullscreen_editor_enabled(db, alice, True)
    board = create_board(db, "general", creator=alice)
    _visit(node, board, ["p", "Hello", *_type("Text"), "CTRL+O", "e", "CTRL+X", "p", "b"])
    assert [p.body for p in list_posts_page(db, board, alice).posts] == ["Text"]
    assert _files(db) == []


# -- a refusal ------------------------------------------------------------------


def test_a_refused_post_keeps_its_draft(node, write):
    db, _, alice, _ = node
    board = create_board(db, "general", creator=alice)

    session = _visit(node, board, ["p", "Hello", *write("The text"), lambda: _close(db, board), "p"])

    assert "Could not create post" in _visible(session)
    assert session.dropped
    assert _drafts(db) == {"new": "The text"}
    assert list_posts_page(db, board, alice).posts == []


def test_a_refused_reply_keeps_its_draft(node, write):
    db, _, alice, bob = node
    board = create_board(db, "general", creator=alice)
    create_post(db, board, bob, "Lunch?", "")
    _visit(node, board, ["0", "1", "r", "", *write("Yes"), lambda: _close(db, board), "p"])
    assert _drafts(db)["reply"].strip().endswith("Yes")
    assert len(list_posts_page(db, board, alice).posts) == 1


def test_a_refused_letter_keeps_its_draft(node, write):
    from netbbs.auth.users import delete_user

    db, lane, alice, bob = node
    sysop = create_user(db, "sysop", password="hunter2pw", user_level=255)

    session = _read_mail(
        node, ["c", "bob", "Lunch?", *write("Friday"), lambda: delete_user(db, bob, deleted_by=sysop), "s"]
    )

    assert "Could not send" in _visible(session)
    assert _letter_draft_path(lane, alice).read_text(encoding="utf-8") == "Friday"


# -- posted, sent or discarded --------------------------------------------------


def test_a_posted_text_leaves_no_draft(node, write):
    db, _, alice, _ = node
    board = create_board(db, "general", creator=alice)
    _visit(node, board, ["p", "Hello", *write("The text"), "p", "b"])
    assert len(list_posts_page(db, board, alice).posts) == 1
    assert _files(db) == []


def test_a_sent_letter_leaves_no_draft(node, write):
    db, _, _, bob = node
    _read_mail(node, ["c", "bob", "Lunch?", *write("Friday"), "s", "b"])
    assert len(list_inbox(db, bob)) == 1
    assert _files(db) == []


def test_a_discarded_post_leaves_no_draft(node, write):
    db, _, alice, _ = node
    board = create_board(db, "general", creator=alice)
    session = _visit(node, board, ["p", "Hello", *write("The text"), "b", "y", "b"])
    assert "Post cancelled." in _visible(session)
    assert _files(db) == []


def test_a_discarded_letter_leaves_no_draft(node, write):
    db, _, _, bob = node
    _read_mail(node, ["c", "bob", "Lunch?", *write("Friday"), "b", "y", "b"])
    assert list_inbox(db, bob) == []
    assert _files(db) == []


# -- the pieces -----------------------------------------------------------------


def test_an_editor_whose_text_is_not_reviewed_still_deletes_its_draft(node, tmp_path):
    draft = tmp_path / "bio.draft"
    body = asyncio.run(edit_line_body(Caller(["text", "/done"]), initial_text=None, max_lines=10, max_bytes=100, draft_path=draft))
    assert body == "text"
    assert not draft.exists()


def test_a_draft_under_review_is_put_back_only_if_it_was_deleted(tmp_path):
    draft = tmp_path / "new.draft"
    save_draft(draft, "kept")
    with draft_under_review(draft):
        draft.unlink()
    assert draft.read_text(encoding="utf-8") == "kept"
    with draft_under_review(draft):
        save_draft(draft, "revised")
    assert draft.read_text(encoding="utf-8") == "revised"
