"""Another connection acting between a check and the write that rests on it
(issue #1627, design doc §13). The console, the admin tool and each lane have
their own connection.

`meanwhile` runs the other connection's action from inside the first one's
check, and gives it time to finish. Where the check already holds the write
lock, the action waits and sees the finished result instead."""

from __future__ import annotations

import datetime
import importlib
import threading

import pytest

from netbbs import mail
from netbbs.auth.users import SYSOP_LEVEL, create_user
from netbbs.boards import categories as board_categories
from netbbs.boards.boards import create_board
from netbbs.boards.polls import PollError, PollSpec, cast_vote, close_poll, get_poll, tally, update_poll, user_vote
from netbbs.boards.posts import create_post
from netbbs.chat import categories as channel_categories
from netbbs.communities import create_community, delete_community
from netbbs.files import categories as file_categories
from netbbs.guest import set_guest_user
from netbbs.mail_groups import LetterRecipient, send_letter
from netbbs.moderation.roles import (
    BoardPermission,
    ChannelPermission,
    get_grant,
    grant_everywhere,
    grant_permissions,
    revoke_permissions,
)
from netbbs.storage.database import Database
from netbbs.timeutil import utc_iso


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "node.db")
    yield database
    database.close()


@pytest.fixture
def sysop(db):
    return create_user(db, "Carrier", password="hunter2", user_level=SYSOP_LEVEL)


@pytest.fixture
def alice(db):
    return create_user(db, "alice", password="hunter2", user_level=10)


@pytest.fixture
def bob(db):
    return create_user(db, "bob", password="hunter2", user_level=10)


@pytest.fixture
def meanwhile(db, monkeypatch):
    """`meanwhile(where, action)`: when the function `where` ("module:name")
    next returns, `action(other_db)` runs on another connection. Returns a
    function giving what the action returned or raised, once it is done."""
    threads = []

    def arrange(where: str, action):
        module, name = where.split(":")
        module = importlib.import_module(module)
        original = getattr(module, name)
        outcome = []

        def act():
            other = Database(db.path)
            try:
                outcome.append(action(other))
            except Exception as exc:  # the test looks at it
                outcome.append(exc)
            finally:
                other.close()

        def wrapped(*args, **kwargs):
            result = original(*args, **kwargs)
            monkeypatch.setattr(module, name, original)
            thread = threading.Thread(target=act)
            threads.append(thread)
            thread.start()
            thread.join(timeout=0.5)  # long enough for an action nothing holds up
            return result

        monkeypatch.setattr(module, name, wrapped)

        def result():
            threads[-1].join(timeout=10)
            assert outcome, "the other connection never finished"
            return outcome[0]

        return result

    yield arrange
    for thread in threads:
        thread.join(timeout=10)


# -- votes --------------------------------------------------------------------


@pytest.fixture
def poll(db, sysop):
    board = create_board(db, "General", creator=sysop)
    closes = utc_iso(datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=3))
    post = create_post(db, board, sysop, "Close it?", "Vote", poll=PollSpec(("Yes", "No"), 1, closes))
    return board, get_poll(db, post.root_post_id)


def _swap_answers(sysop, board, poll):
    swapped = PollSpec(("No", "Yes"), 1, poll.closes_at)
    return lambda other: update_poll(other, poll, sysop.id, board, swapped, changed_by=sysop)


def test_a_vote_on_answers_changed_since_they_were_shown_is_refused(db, sysop, alice, poll):
    board, seen = poll
    _swap_answers(sysop, board, seen)(db)
    with pytest.raises(PollError, match="changed the answers"):
        cast_vote(db, seen, board, alice, [0])
    now = get_poll(db, seen.root_post_id)
    assert user_vote(db, now, alice) is None
    assert cast_vote(db, now, board, alice, [1]) == (1,)


def test_answers_changed_while_a_vote_is_stored_keep_the_vote(db, sysop, alice, poll, meanwhile):
    board, seen = poll
    changed = meanwhile("netbbs.boards.polls:poll_closed", _swap_answers(sysop, board, seen))
    cast_vote(db, seen, board, alice, [0])

    assert isinstance(changed(), PollError)  # someone has voted, so the answers are fixed
    now = get_poll(db, seen.root_post_id)
    assert now.options == ("Yes", "No") and tally(db, now).counts == (1, 0)


def test_a_vote_while_the_answers_change_is_not_moved_to_another_answer(db, sysop, alice, poll, meanwhile):
    board, seen = poll
    voted = meanwhile("netbbs.boards.polls:answers_locked", lambda other: cast_vote(other, seen, board, alice, [0]))
    _swap_answers(sysop, board, seen)(db)

    assert isinstance(voted(), PollError)
    assert tally(db, get_poll(db, seen.root_post_id)).voters == 0


@pytest.mark.parametrize("change", ["answers", "close"])
def test_a_right_taken_away_while_a_poll_changes_waits_for_the_change(db, sysop, alice, poll, meanwhile, change):
    """Between the check and the lock it used to go through, and the caller
    changed the poll without the right to."""
    board, seen = poll
    grant_permissions(db, alice, object_type="board", object_id=board.id, permissions=BoardPermission.EDIT,
                      granted_by=sysop)
    stored_when_revoked = []

    def revoke(other):
        revoke_permissions(other, alice, object_type="board", object_id=board.id, permissions=BoardPermission.EDIT,
                           revoked_by=sysop)
        now = get_poll(other, seen.root_post_id)
        stored_when_revoked.append(now.closed_at is not None if change == "close" else now.options == ("No", "Yes"))

    revoked = meanwhile("netbbs.boards.polls:may_manage_poll", revoke)
    if change == "close":
        close_poll(db, seen, sysop.id, board, closed_by=alice)
    else:
        update_poll(db, seen, sysop.id, board, PollSpec(("No", "Yes"), 1, seen.closes_at), changed_by=alice)

    assert revoked() is None
    assert stored_when_revoked == [True]


# -- mailboxes ----------------------------------------------------------------


def _read(db, user, letter):
    return mail.mark_read(db, user, letter)


def test_two_letters_at_once_do_not_exceed_the_mailbox_limit(db, alice, bob, meanwhile, monkeypatch):
    monkeypatch.setattr(mail, "MAX_MAIL_PER_RECIPIENT", 3)
    for number in range(2):
        mail.send_mail(db, bob, alice, f"Letter {number}", "x")
    second = meanwhile("netbbs.mail:inbox_count", lambda other: mail.send_mail(other, bob, alice, "Second", "x"))
    mail.send_mail(db, bob, alice, "First", "x")

    assert isinstance(second(), mail.MailboxFullError)
    assert mail.inbox_count(db, alice) == 3


def test_a_letter_kept_while_another_arrives_is_not_removed(db, alice, bob, meanwhile, monkeypatch):
    monkeypatch.setattr(mail, "MAX_MAIL_PER_RECIPIENT", 2)
    first, second = (_read(db, alice, mail.send_mail(db, bob, alice, f"Letter {n}", "x")) for n in range(2))
    kept = meanwhile("netbbs.mail:inbox_count", lambda other: mail.set_kept(other, alice, [first.id], kept=True))
    mail.send_mail(db, bob, alice, "New", "x")

    # Either the letter went before it could be kept, and Keep said so, or it stays.
    left = {letter.subject for letter in mail.list_inbox(db, alice)}
    assert kept() == 0 and left == {"Letter 1", "New"}


def test_keeping_from_two_places_does_not_exceed_the_kept_limit(db, alice, bob, meanwhile, monkeypatch):
    monkeypatch.setattr(mail, "MAX_KEPT_PER_RECIPIENT", 1)
    one, two = (mail.send_mail(db, bob, alice, f"Letter {n}", "x") for n in range(2))
    other = meanwhile("netbbs.mail:kept_count", lambda other: mail.set_kept(other, alice, [two.id], kept=True))
    assert mail.set_kept(db, alice, [one.id], kept=True) == 1

    assert isinstance(other(), mail.KeptFullError)
    assert mail.kept_count(db, alice) == 1


def test_a_full_mailbox_leaves_no_transaction_open(db, alice, bob, monkeypatch):
    monkeypatch.setattr(mail, "MAX_MAIL_PER_RECIPIENT", 1)
    monkeypatch.setattr(mail, "MAX_KEPT_PER_RECIPIENT", 0)
    letter = mail.send_mail(db, bob, alice, "Unread", "x")
    with pytest.raises(mail.MailboxFullError):
        mail.send_mail(db, bob, alice, "One more", "x")
    assert not db.connection.in_transaction
    with pytest.raises(mail.KeptFullError):
        mail.set_kept(db, alice, [letter.id], kept=True)
    assert not db.connection.in_transaction


def test_a_letter_to_several_people_sent_from_two_places_goes_once(db, sysop, alice, bob, meanwhile):
    recipients = [LetterRecipient(user=alice), LetterRecipient(user=bob)]

    def send(database):
        return send_letter(database, sysop, recipients, "Party", "Tonight", group_id="g1")

    again = meanwhile("netbbs.mail_groups:letter_already_sent", send)
    assert send(db) == 2
    assert isinstance(again(), mail.MailError)
    assert [letter.subject for letter in mail.list_inbox(db, alice)] == ["Party"]


def test_a_letter_to_all_callers_sent_from_two_places_goes_once(db, sysop, alice, bob, meanwhile):
    def send(database):
        return mail.send_to_all_callers(database, "Notice", "Hi", group_id="g2", sender=None)

    again = meanwhile("netbbs.mail:letter_already_sent", send)
    assert "alice" in send(db).sent_to
    assert isinstance(again(), mail.MailError)
    assert [letter.subject for letter in mail.list_inbox(db, alice)] == ["Notice"]


# -- grants -------------------------------------------------------------------


def _change(change, target, board, permission, by):
    who = "granted_by" if change is grant_permissions else "revoked_by"
    return lambda database: change(
        database, target, object_type="board", object_id=board.id, permissions=permission, **{who: by}
    )


@pytest.mark.parametrize("first, second, left", [
    (grant_permissions, grant_permissions, BoardPermission.EDIT | BoardPermission.DELETE | BoardPermission.APPROVE),
    (grant_permissions, revoke_permissions, BoardPermission.DELETE),
    (revoke_permissions, grant_permissions, BoardPermission.APPROVE),
])
def test_two_grant_changes_at_once_both_count(db, sysop, alice, meanwhile, first, second, left):
    board = create_board(db, "General", creator=sysop)
    _change(grant_permissions, alice, board, BoardPermission.EDIT, sysop)(db)
    other = BoardPermission.EDIT if second is revoke_permissions else BoardPermission.APPROVE
    own = BoardPermission.EDIT if first is revoke_permissions else BoardPermission.DELETE
    result = meanwhile("netbbs.moderation.roles:_get_grant_row", _change(second, alice, board, other, sysop))
    _change(first, alice, board, own, sysop)(db)

    assert not isinstance(result(), Exception)
    assert get_grant(db, alice, object_type="board", object_id=board.id).permissions == left


@pytest.mark.parametrize("everywhere", [False, True])
def test_an_account_made_the_guest_while_it_is_granted_a_right_has_it_first(db, sysop, alice, meanwhile, everywhere):
    """The other order is refused: the guest account may not moderate."""
    board = create_board(db, "General", creator=sysop)
    rights_when_made_guest = []

    def make_guest(other):
        set_guest_user(other, alice)
        rights_when_made_guest.append(other.connection.execute("SELECT COUNT(*) FROM moderator_grants").fetchone()[0])

    done = meanwhile("netbbs.moderation.roles:_refuse_guest_moderator", make_guest)
    if everywhere:
        grant_everywhere(db, alice, board_permissions=BoardPermission.EDIT, channel_permissions=ChannelPermission.MODERATE,
                         granted_by=sysop)
    else:
        _change(grant_permissions, alice, board, BoardPermission.EDIT, sysop)(db)

    assert done() is None
    assert rights_when_made_guest != [0]


# -- deletions and their log entries --------------------------------------------


@pytest.mark.parametrize("module", [board_categories, file_categories, channel_categories, None])
def test_a_deletion_that_fails_is_not_logged_as_done(db, sysop, module):
    if module is None:
        table, thing, delete = "communities", create_community(db, "Pens", creator=sysop), delete_community
    else:
        table = {board_categories: "board_categories", file_categories: "file_area_categories",
                 channel_categories: "channel_categories"}[module]
        thing, delete = module.create_category(db, "Pens", created_by=sysop), module.delete_category
    db.connection.execute(
        f"CREATE TRIGGER power_cut BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT, 'power cut'); END"
    )
    with pytest.raises(Exception, match="power cut"):
        delete(db, thing, deleted_by=sysop)

    assert not db.connection.in_transaction
    logged = [row[0] for row in db.connection.execute("SELECT action FROM moderation_log WHERE action LIKE 'delete%'")]
    assert logged == []
