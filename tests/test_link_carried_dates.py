"""The date of a post or file from another node is remote input (issue #1631).

A signed post whose `created_at` was not a date used to be accepted, and the
board page it was on then failed for every caller. One with a time-zone offset
was stored as sent and compared as text, so it expired hours early or late.

Such content is refused on arrival, what is taken in
is stored in UTC while the signed event keeps its own text, and a row stored
before either was true still shows and still expires on time.
"""

from __future__ import annotations

import asyncio
import datetime
import json

import pytest

from netbbs.auth.users import create_user
from netbbs.boards.boards import create_board, get_board_by_id, list_boards
from netbbs.boards.posts import (
    count_listed_posts,
    create_post,
    edit_post,
    get_post,
    list_posts_page,
    tombstone_post,
)
from netbbs.config import set_config
from netbbs.file_refs import AVAILABLE, GONE, open_ref, ref_for_entry
from netbbs.files.areas import create_file_area
from netbbs.files.entries import (
    count_listed_files,
    expired_file_purge_at,
    list_files_page,
    upload_file,
)
from netbbs.link.boards import (
    materialize_carried_board_post_moderator_edit,
    materialize_carried_board_post_tombstone,
    materialize_carried_post,
    materialize_carried_post_edit,
)
from netbbs.link.events import (
    build_board_genesis,
    build_board_poll_vote,
    build_board_post,
    build_board_post_edit,
    build_board_post_moderator_edit,
    build_board_post_tombstone,
    build_file_area_genesis,
    build_file_descriptor,
)
from netbbs.link.files import materialize_carried_file_descriptor
from netbbs.link.node_identity import bootstrap_node_identity
from netbbs.link.protocol import LinkNode, LinkProtocolError
from netbbs.net.board_flow import _show_board
from netbbs.net.file_flow import _show_area
from netbbs.search import search_files, search_posts
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane
from netbbs.timeutil import DISPLAY_TIMEZONE_CONFIG_KEY, UNKNOWN_DATE, content_date_for_display
from tests.test_admin_flow import FakeSession as ConsoleSession, _normalized_visible, _run, _written_text
from tests.test_board_list_and_reader import FakeSession
from tests.test_file_columnar_and_shortcuts import FakeSession as FileListSession
from tests.test_link_boards import _carried_board, _remote_edit, _remote_post
from tests.test_link_files import _carried_area, _remote_descriptor

WHEN = "2026-01-01T00:00:00+00:00"
UNREADABLE = [
    "not a date", "", "2026-13-45T99:99:99Z", None, 1767225600,
    # Parses, then runs off the calendar on the way to UTC.
    "0001-01-01T00:00:00+23:59",
]


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "node.db")
    yield database
    database.close()


@pytest.fixture
def lane(db):
    opened = DatabaseLane(db.path)
    yield opened
    opened.close()


@pytest.fixture
def sysop(db):
    return create_user(db, "sysop", password="hunter2", user_level=255)


@pytest.fixture
def elsewhere():
    return bootstrap_node_identity("elsewhere")


# -- on arrival --------------------------------------------------------------


@pytest.fixture
def received(elsewhere):
    """A node that has met `elsewhere` and carries a board of its, with one
    post, and a file area of its."""
    node = LinkNode(identity=bootstrap_node_identity("here"))
    node.handle_hello(LinkNode(identity=elsewhere).build_hello(addresses=None, outgoing_only=True, created_at=WHEN))
    board = build_board_genesis(
        signing_identity=elsewhere.signing_key, origin_fingerprint=elsewhere.fingerprint,
        board_id="board", name="general", created_at=WHEN,
    )
    area = build_file_area_genesis(
        signing_identity=elsewhere.signing_key, origin_fingerprint=elsewhere.fingerprint,
        area_id="area", name="files", created_at=WHEN,
    )
    post = _post(elsewhere, WHEN)
    node.handle_events(elsewhere.fingerprint, [event.to_dict() for event in (board, area, post)])
    return node, post


def _post(author, created_at, **kwargs):
    return build_board_post(
        signing_identity=author.signing_key, home_node_fingerprint=author.fingerprint, local_user_id="alice",
        board_id="board", subject="hello", body="hi", created_at=created_at, **kwargs,
    )


def _vote(author, root, created_at):
    return build_board_poll_vote(
        signing_identity=author.signing_key, home_node_fingerprint=author.fingerprint, local_user_id="alice",
        board_id="board", root_post_id=root.content_id, choices=[0], created_at=created_at,
    )


def _event(kind, author, root, created_at):
    """A signed event of `kind`, valid but for whatever `created_at` is."""
    revision = {
        "signing_identity": author.signing_key, "board_id": "board", "root_post_id": root.content_id,
        "previous_event_id": root.content_id, "subject": "hello", "body": "hi again", "created_at": created_at,
    }
    if kind == "board_post":
        return _post(author, created_at)
    if kind == "board_poll_vote":
        return _vote(author, root, created_at)
    if kind == "board_post_edit":
        return build_board_post_edit(author=root.payload["author"], **revision)
    if kind == "board_post_moderator_edit":
        return build_board_post_moderator_edit(**revision)
    if kind == "board_post_tombstone":
        return build_board_post_tombstone(reason="off-topic", **revision)
    return build_file_descriptor(
        signing_identity=author.signing_key, area_id="area", file_id="file", filename="game.zip",
        size_bytes=1, sha256="a" * 64, created_at=created_at,
    )


KINDS = [
    "board_post", "board_post_edit", "board_post_moderator_edit", "board_post_tombstone", "file_descriptor",
]


@pytest.mark.parametrize("created_at", UNREADABLE)
@pytest.mark.parametrize("kind", KINDS)
def test_content_with_an_unreadable_date_is_refused(received, elsewhere, kind, created_at):
    node, root = received
    event = _event(kind, elsewhere, root, created_at)

    with pytest.raises(LinkProtocolError, match=f"sent a {kind} with an unreadable date"):
        node.handle_events(elsewhere.fingerprint, [event.to_dict()])

    assert event.content_id not in node.known_event_ids
    assert node.board_events.edit_chain(root.content_id) == ()


@pytest.mark.parametrize("created_at", [
    "2026-01-01T12:00:00.000000Z", "2026-01-01T12:00:00Z", "2026-01-01T12:00:00+00:00",
    "2026-01-01T12:00:00.5+05:30", "2026-01-01T12:00:00-08:00", "2026-01-01T12:00:00",
])
@pytest.mark.parametrize("kind", KINDS)
def test_every_spelling_of_a_real_date_is_still_accepted(received, elsewhere, kind, created_at):
    node, root = received
    event = _event(kind, elsewhere, root, created_at)

    assert node.handle_events(elsewhere.fingerprint, [event.to_dict()]) == [event.content_id]
    assert node.events[event.content_id]["envelope"]["payload"]["created_at"] == created_at


def test_a_carrier_that_still_serves_such_an_event_does_not_hold_up_the_rest(received, elsewhere):
    """A node from before the check kept it and offers it again on every pass:
    ending the response there would keep everything behind it away for good."""
    node, root = received
    bad = _post(elsewhere, "not a date")
    bad_vote = _vote(elsewhere, root, "not a date")
    good = _post(elsewhere, WHEN)

    outcome = node.handle_events_tolerantly(
        elsewhere.fingerprint, [bad.to_dict(), bad_vote.to_dict(), good.to_dict()]
    )

    assert outcome.accepted == [good.content_id]
    assert outcome.skipped == (bad.content_id, bad_vote.content_id)
    assert outcome.refusal is None and outcome.deferred == []


def test_what_builds_on_such_an_event_does_not_hold_up_the_rest_either(received, elsewhere):
    node, root = received
    bad_edit = _event("board_post_edit", elsewhere, root, "not a date")
    next_edit = _remote_edit(elsewhere, root, previous=bad_edit.content_id, created_at=WHEN)
    third_edit = _remote_edit(elsewhere, root, previous=next_edit.content_id, created_at=WHEN)
    bad_post = _post(elsewhere, "not a date")
    its_edit = _event("board_post_edit", elsewhere, bad_post, WHEN)
    good = _post(elsewhere, WHEN, parent_post_id=root.content_id)
    served = [bad_edit, next_edit, third_edit, bad_post, its_edit, good]

    outcome = node.handle_events_tolerantly(elsewhere.fingerprint, [event.to_dict() for event in served])

    assert outcome.accepted == [good.content_id]
    assert outcome.skipped == tuple(event.content_id for event in served[:-1])
    assert outcome.refusal is None and outcome.deferred == []


@pytest.mark.parametrize("malformed", [
    "text", {}, {"envelope": None}, {"envelope": {"payload": []}},
    {"envelope": {"object_type": "board_post_edit", "payload": {"root_post_id": ["x"], "previous_event_id": 1.5}}},
])
def test_a_malformed_event_behind_one_left_out_ends_the_response_without_an_error(received, elsewhere, malformed):
    node, _ = received
    bad = _post(elsewhere, "not a date")

    outcome = node.handle_events_tolerantly(elsewhere.fingerprint, [bad.to_dict(), malformed])

    assert outcome.skipped == (bad.content_id,) and outcome.refusal is not None


@pytest.mark.parametrize("kind", ["board_post_edit", "board_post_moderator_edit", "board_post_tombstone"])
def test_an_unreadable_date_does_not_hide_a_fork(received, elsewhere, kind):
    """The second revision of one head is evidence against its signer,
    whatever its date says (design doc §12.5)."""
    node, root = received
    node.handle_events(elsewhere.fingerprint, [_event(kind, elsewhere, root, WHEN).to_dict()])
    forked = _event(kind, elsewhere, root, "not a date")

    with pytest.raises(LinkProtocolError, match="tombstoned" if kind.endswith("tombstone") else "extend"):
        node.handle_events(elsewhere.fingerprint, [forked.to_dict()])

    # After a removal every further revision is refused before its place in
    # the chain is looked at, with a good date too.
    assert len(node.observed_equivocations) == (0 if kind.endswith("tombstone") else 1)


@pytest.mark.parametrize("kind", [*KINDS, "board_poll_vote"])
def test_a_forged_event_is_refused_for_its_signature_not_skipped_for_its_date(received, elsewhere, kind):
    node, root = received
    raw = _event(kind, elsewhere, root, "not a date").to_dict()
    raw["envelope"]["payload"]["forged"] = True

    outcome = node.handle_events_tolerantly(elsewhere.fingerprint, [raw])

    assert outcome.skipped == () and "does not verify" in str(outcome.refusal)


# -- what is stored ----------------------------------------------------------

WITH_OFFSET, IN_UTC = "2026-03-01T01:30:00+05:30", "2026-02-28T20:00:00.000000Z"


def _signed_date(db, content_id):
    row = db.connection.execute("SELECT envelope_json FROM link_events WHERE content_id = ?", (content_id,)).fetchone()
    return json.loads(row["envelope_json"])["envelope"]["payload"]["created_at"]


def test_a_carried_post_and_its_edit_are_stored_in_utc_beside_the_untouched_event(db, elsewhere):
    board_id = _carried_board(db, elsewhere)
    root = _remote_post(elsewhere, board_id=board_id, created_at=WITH_OFFSET)
    edit = _remote_edit(elsewhere, root, body="corrected", created_at=WITH_OFFSET)

    stored = [
        materialize_carried_post(db, root, sender_fingerprint=elsewhere.fingerprint),
        materialize_carried_post_edit(db, edit, sender_fingerprint=elsewhere.fingerprint),
    ]

    assert [post.created_at for post in stored] == [IN_UTC, IN_UTC]
    assert _signed_date(db, root.content_id) == _signed_date(db, edit.content_id) == WITH_OFFSET


@pytest.mark.parametrize(("build", "materialize", "extra"), [
    (build_board_post_moderator_edit, materialize_carried_board_post_moderator_edit, {}),
    (build_board_post_tombstone, materialize_carried_board_post_tombstone, {"reason": "off-topic"}),
])
def test_a_carried_moderation_revision_is_stored_in_utc(db, elsewhere, build, materialize, extra):
    board_id = _carried_board(db, elsewhere)
    root = _remote_post(elsewhere, board_id=board_id)
    materialize_carried_post(db, root, sender_fingerprint=elsewhere.fingerprint)
    revision = build(
        signing_identity=elsewhere.signing_key, board_id=board_id, root_post_id=root.content_id,
        previous_event_id=root.content_id, subject="hello", body="moderated", created_at=WITH_OFFSET, **extra,
    )

    stored = materialize(db, revision, sender_fingerprint=elsewhere.fingerprint)

    assert stored.created_at == IN_UTC
    assert stored.tombstoned_at == (IN_UTC if extra else None)
    assert _signed_date(db, revision.content_id) == WITH_OFFSET


def test_a_carried_file_entry_is_stored_in_utc_beside_the_untouched_event(db, elsewhere):
    _carried_area(db, elsewhere)
    entry = _remote_descriptor(elsewhere, created_at=WITH_OFFSET)

    stored = materialize_carried_file_descriptor(db, entry, sender_fingerprint=elsewhere.fingerprint)

    assert stored.created_at == IN_UTC
    assert _signed_date(db, entry.content_id) == WITH_OFFSET


# -- expiry ------------------------------------------------------------------

MAX_AGE_DAYS = 30


def _just(side, offset_hours):
    """A date one hour before or after the age limit, written with an offset
    that makes its text sort on the other side of it."""
    limit = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=MAX_AGE_DAYS)
    moment = limit + datetime.timedelta(hours=1 if side == "inside" else -1)
    return moment.astimezone(datetime.timezone(datetime.timedelta(hours=offset_hours))).isoformat()


SIDES = [("inside", -10), ("inside", 10), ("past", -10), ("past", 10)]


@pytest.mark.parametrize("stored_before", [False, True])
@pytest.mark.parametrize(("side", "offset_hours"), SIDES)
def test_a_carried_post_with_an_offset_expires_on_time(db, sysop, elsewhere, side, offset_hours, stored_before):
    board_id = _carried_board(db, elsewhere)
    db.connection.execute("UPDATE boards SET max_post_age_days = ?", (MAX_AGE_DAYS,))
    date = _just(side, offset_hours)
    post = _remote_post(elsewhere, board_id=board_id, created_at=date)
    materialize_carried_post(db, post, sender_fingerprint=elsewhere.fingerprint)
    if stored_before:
        db.connection.execute("UPDATE posts SET created_at = ?", (date,))
        db.connection.commit()
    board = get_board_by_id(db, 1)
    listed = 1 if side == "inside" else 0

    assert count_listed_posts(db, board)[0] == listed
    assert len(list_posts_page(db, board, requesting_user=sysop, limit=5).posts) == listed


@pytest.mark.parametrize(("side", "offset_hours"), SIDES)
def test_a_file_stored_with_an_offset_expires_on_time(db, sysop, side, offset_hours):
    area = create_file_area(db, "files", creator=sysop, max_file_age_days=MAX_AGE_DAYS)
    ref = ref_for_entry(upload_file(db, area, sysop, "game.zip", b"x"), area)
    db.connection.execute("UPDATE files SET created_at = ?", (_just(side, offset_hours),))
    db.connection.commit()
    listed = 1 if side == "inside" else 0

    # Asked first, while no listing has swept the area yet.
    assert open_ref(db, sysop, ref).state == (AVAILABLE if listed else GONE)
    assert count_listed_files(db, area)[0] == listed
    assert len(list_files_page(db, area, requesting_user=sysop, limit=5).entries) == listed


@pytest.mark.parametrize(("side", "offset_hours"), SIDES)
def test_search_counts_the_age_of_a_row_with_an_offset_as_its_page_does(db, sysop, side, offset_hours):
    board = create_board(db, "general", creator=sysop, max_post_age_days=MAX_AGE_DAYS)
    create_post(db, board, sysop, "zebra", "x")
    area = create_file_area(db, "files", creator=sysop, max_file_age_days=MAX_AGE_DAYS)
    upload_file(db, area, sysop, "zebra.zip", b"x")
    for table in ("posts", "files"):
        db.connection.execute(f"UPDATE {table} SET created_at = ?", (_just(side, offset_hours),))
    db.connection.commit()
    found = 1 if side == "inside" else 0

    assert len(search_posts(db, sysop, "zebra")) == found
    assert len(search_files(db, sysop, "zebra")) == found


def test_a_row_whose_date_cannot_be_read_does_not_expire_and_every_count_agrees(db, sysop):
    board = create_board(db, "general", creator=sysop, max_post_age_days=MAX_AGE_DAYS)
    create_board(db, "Empty", creator=sysop)
    create_post(db, board, sysop, "odd", "x")
    area = create_file_area(db, "files", creator=sysop, max_file_age_days=MAX_AGE_DAYS)
    entry = upload_file(db, area, sysop, "game.zip", b"x")
    db.connection.execute("UPDATE posts SET created_at = '0 is not a date'")
    db.connection.execute("UPDATE files SET created_at = '0 is not a date'")
    db.connection.commit()

    assert count_listed_posts(db, board)[0] == 1
    assert list_boards(db, order_by="volume")[0].name == "general"
    assert [post.subject for post in list_posts_page(db, board, requesting_user=sysop, limit=5).posts] == ["odd"]
    assert count_listed_files(db, area)[0] == 1
    assert open_ref(db, sysop, ref_for_entry(entry, area)).state == AVAILABLE
    [listed] = list_files_page(db, area, requesting_user=sysop, limit=5).entries
    assert expired_file_purge_at(db, area, listed) is None
    assert len(search_posts(db, sysop, "odd")) == len(search_files(db, sysop, "game")) == 1


@pytest.mark.parametrize(("first", "edited", "withdrawn"), [
    ("not a date", 100, 90),  # the post never expires, so what withdrew it doesn't either
    (100, 10, 90),  # stamped by a clock far behind the edit's
    (100, 10, "not a date"),
    ("not a date", 10, "not a date"),
])
def test_withdrawn_text_never_comes_back_because_the_withdrawal_expired(db, sysop, first, edited, withdrawn):
    board = create_board(db, "general", creator=sysop, max_post_age_days=MAX_AGE_DAYS)
    post = create_post(db, board, sysop, "secret", "secret first")
    edit_post(db, post, board=board, edited_by=sysop, subject="secret", body="secret edited")
    tombstone_post(db, get_post(db, post.post_id), board=board, tombstoned_by=sysop)
    now = datetime.datetime.now(datetime.timezone.utc)
    for number, date in enumerate((first, edited, withdrawn), start=1):
        stored = date if isinstance(date, str) else (now - datetime.timedelta(days=date)).isoformat()
        db.connection.execute("UPDATE posts SET created_at = ? WHERE id = ?", (stored, number))
    db.connection.commit()

    shown = list_posts_page(db, board, requesting_user=sysop, limit=5).posts

    assert [post.tombstoned_at is not None for post in shown] == [True]
    assert "secret" not in shown[0].body
    assert count_listed_posts(db, board)[0] == 1
    assert search_posts(db, sysop, "secret") == []


def _set_dates(db, *days_ago):
    now = datetime.datetime.now(datetime.timezone.utc)
    for number, days in enumerate(days_ago, start=1):
        db.connection.execute(
            "UPDATE posts SET created_at = ? WHERE id = ?", ((now - datetime.timedelta(days=days)).isoformat(), number)
        )
    db.connection.commit()


def test_a_held_edit_approved_after_a_withdrawal_does_not_bring_the_text_back(db, sysop):
    board = create_board(db, "general", creator=sysop, max_post_age_days=MAX_AGE_DAYS)
    post = create_post(db, board, sysop, "secret", "secret first")
    edit_post(db, post, board=board, edited_by=sysop, subject="secret", body="secret edited")
    tombstone_post(db, get_post(db, post.post_id), board=board, tombstoned_by=sysop)
    db.connection.execute("UPDATE posts SET status = 'pending' WHERE id = 2")
    _set_dates(db, 100, 10, 90)

    list_posts_page(db, board, requesting_user=sysop, limit=5)
    db.connection.execute("UPDATE posts SET status = 'approved' WHERE id = 2")
    db.connection.commit()

    shown = list_posts_page(db, board, requesting_user=sysop, limit=5).posts
    assert [post.tombstoned_at is not None for post in shown] == [True]


def test_opening_a_board_reads_a_much_edited_post_once(db, sysop):
    """Every edit used to read all edits before it: four times the work for
    twice the edits. The database is held up meanwhile."""
    board = create_board(db, "general", creator=sysop, max_post_age_days=MAX_AGE_DAYS)
    post = create_post(db, board, sysop, "log", "x")
    columns = [row[1] for row in db.connection.execute("PRAGMA table_info(posts)")][1:]
    steps = []

    def work_with(edits):
        for number in range(edits):
            db.connection.execute(
                f"INSERT INTO posts ({', '.join(columns)}) SELECT "
                + ", ".join("?" if column == "post_id" else column for column in columns) + " FROM posts WHERE id = 1",
                (f"edit {len(steps)} {number}",),
            )
        db.connection.commit()
        steps.append(0)

        def count():
            steps[-1] += 1

        db.connection.set_progress_handler(count, 100)
        try:
            list_posts_page(db, board, requesting_user=sysop, limit=5)
            count_listed_posts(db, board)
            list_boards(db, order_by="volume")
            list_boards(db, order_by="activity")
        finally:
            db.connection.set_progress_handler(None, 0)

    work_with(400)
    work_with(400)

    assert get_post(db, post.post_id).post_id == post.post_id
    assert steps[1] < 3 * steps[0]


# -- what is shown -----------------------------------------------------------


def _spoil(db, table):
    db.connection.execute(f"UPDATE {table} SET created_at = 'not a date' WHERE id = 2")
    db.connection.commit()


def test_a_board_page_with_an_unreadable_date_still_opens(db, sysop):
    """The audit's finding F10: one such post made the page fail for every
    caller."""
    board = create_board(db, "general", creator=sysop)
    create_post(db, board, sysop, "fine", "x")
    create_post(db, board, sysop, "odd", "the odd one's text")
    _spoil(db, "posts")
    session = FakeSession(["0", "2", "b", "b"])

    asyncio.run(_show_board(session, db, board, sysop))

    shown = session.visible()
    assert "fine" in shown and "odd" in shown
    assert UNKNOWN_DATE in shown
    assert "the odd one's text" in shown, "the reader opens the post too"


def test_a_file_list_with_an_unreadable_date_still_opens(db, lane, sysop):
    area = create_file_area(db, "files", creator=sysop)
    upload_file(db, area, sysop, "fine.zip", b"x")
    upload_file(db, area, sysop, "odd.zip", b"y")
    _spoil(db, "files")
    session = FileListSession(["b"])

    asyncio.run(_show_area(session, lane, area, sysop))

    assert "fine.zip" in session.visible_output and "odd.zip" in session.visible_output
    assert UNKNOWN_DATE in session.visible_output


@pytest.mark.parametrize(("keys", "line"), [
    (["m", "m", "l", "0", "1", *"bbbbb"], f"2 posts (last post {UNKNOWN_DATE})"),
    (["m", "f", "l", "0", "1", *"bbbbb"], f"2 files (last upload {UNKNOWN_DATE})"),
])
def test_the_sysops_board_and_file_area_details_open_with_an_unreadable_date(db, lane, sysop, keys, line):
    board = create_board(db, "general", creator=sysop)
    area = create_file_area(db, "files", creator=sysop)
    for number in range(2):
        create_post(db, board, sysop, f"post {number}", "x")
        upload_file(db, area, sysop, f"{number}.zip", b"x")
    _spoil(db, "posts")
    _spoil(db, "files")
    session = ConsoleSession(keys)

    _run(session, lane, sysop)

    assert line in _normalized_visible(_written_text(session))


def test_the_sysops_expired_file_screen_opens_with_an_unreadable_date(db, lane, sysop):
    """Such a row could expire while ages were compared as text."""
    area = create_file_area(db, "files", creator=sysop, max_file_age_days=MAX_AGE_DAYS)
    upload_file(db, area, sysop, "old.zip", b"x")
    db.connection.execute("UPDATE files SET created_at = '0 is not a date', status = 'expired'")
    db.connection.commit()
    session = ConsoleSession(["m", "f", "l", "0", "1", "e", "0", "1", *"bbbbbbb"])

    _run(session, lane, sysop)

    shown = _normalized_visible(_written_text(session))
    assert f"Uploaded: {UNKNOWN_DATE}" in shown
    assert "Purge date: not scheduled" in shown


def test_a_date_no_timezone_can_show_is_unknown_and_a_good_one_is_shown(db):
    """`9999-12-31` is a date, so a peer may send it; the node's own timezone
    is what runs off the calendar."""
    set_config(db, DISPLAY_TIMEZONE_CONFIG_KEY, "Pacific/Kiritimati")

    assert content_date_for_display("9999-12-31T23:59:59.000000Z", db) == UNKNOWN_DATE
    assert content_date_for_display("2026-01-01T12:34:00.000000Z", db) == "02.01.2026 02:34"


@pytest.mark.parametrize("module", ["netbbs.qwk.offline", "netbbs.qwknet.exchange"])
@pytest.mark.parametrize("stored", ["not a date", "9999-12-31T23:59:59.000000Z"])
def test_a_qwk_packet_is_still_built_around_such_a_date(db, module, stored):
    import importlib

    set_config(db, DISPLAY_TIMEZONE_CONFIG_KEY, "Pacific/Kiritimati")

    assert importlib.import_module(module)._local_time(db, stored) == datetime.datetime(1980, 1, 1)


def test_a_poll_closing_on_a_date_no_timezone_can_show_does_not_fail_its_post(db):
    """A poll's closing date comes with its post."""
    from netbbs.net.poll_view import _closing_text

    set_config(db, DISPLAY_TIMEZONE_CONFIG_KEY, "Pacific/Kiritimati")

    assert _closing_text(db, "9999-12-31T23:59:59.000000Z").startswith(UNKNOWN_DATE)
