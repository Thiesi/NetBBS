"""
Tests for `netbbs.admin.__main__`'s actor-resolution and bootstrap
logic: `_resolve_actor`,
`_bootstrap_first_sysop`, `run_admin_session`. Driven with the same
scripted `FakeSession` `tests/test_admin_flow.py` already defines
(single ordered input queue serving both `read_key`/`read_line`).
`main()` itself (argument parsing, real terminal wiring) is
deliberately not exercised here, with one narrow exception: the
database-open failure path, which raises `SystemExit` before ever
touching a real terminal or `asyncio.run` -- see that module's
docstring for why credential-based auth is intentionally absent from
the rest of this whole path.
"""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from netbbs.admin.__main__ import _bootstrap_first_sysop, _resolve_actor, main, run_admin_session
from netbbs.auth.users import SYSOP_LEVEL, authenticate_password, create_user, list_users
from netbbs.moderation.log import list_actions_for_target_user
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane
from tests.test_admin_flow import FakeSession, _visible, _written_text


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


# -- bootstrap: zero SysOps exist -----------------------------------------


def test_bootstrap_creates_the_first_sysop(db, lane):
    # "p" picks a password-only credential (issue #282: the kind is chosen
    # up front, no redundant public-key prompt afterwards). Trailing "n",
    # "n": declines reliable-node participation (issue #219) and then the
    # managed-DNS opt-in prompt (issue #201) on the first-run screen, which
    # fires right after account creation.
    session = FakeSession(["sysop", "p", "hunter2pw", "hunter2pw", "n", "n"])
    user = asyncio.run(_bootstrap_first_sysop(session, lane))
    assert user.username == "sysop"
    assert user.user_level == SYSOP_LEVEL


def test_the_first_sysops_password_meets_the_callers_minimum(db, lane):
    """Issue #1640: a slip asks again, and Enter goes back to the choice."""
    session = FakeSession(
        ["sysop", "p", "short", "hunter2pw", "differs", "", "p", "hunter2pw", "hunter2pw", "n", "n"])
    user = asyncio.run(_bootstrap_first_sysop(session, lane))
    text = _written_text(session)
    assert text.count("Password must be at least 8 characters.") == 1
    assert text.count("Passwords did not match.") == 1
    assert authenticate_password(db, "sysop", "hunter2pw").id == user.id


def test_bootstrap_self_attributes_the_audit_entry(db, lane):
    session = FakeSession(["sysop", "p", "hunter2pw", "hunter2pw", "n", "n"])
    user = asyncio.run(_bootstrap_first_sysop(session, lane))
    entries = list_actions_for_target_user(db, user.id)
    bootstrap_entries = [e for e in entries if e.action == "bootstrap_create_sysop"]
    assert len(bootstrap_entries) == 1
    assert bootstrap_entries[0].actor_user_id == user.id


def test_resolve_actor_bootstraps_when_no_sysop_exists(db, lane):
    session = FakeSession(["sysop", "p", "hunter2pw", "hunter2pw", "n", "n"])
    actor = asyncio.run(_resolve_actor(session, lane, None))
    assert actor.username == "sysop"


def test_run_admin_session_bootstraps_then_opens_the_menu(db):
    session = FakeSession(["sysop", "p", "hunter2pw", "hunter2pw", "n", "n", "b"])
    asyncio.run(run_admin_session(session, db, None))
    assert any(u.username == "sysop" and u.user_level == SYSOP_LEVEL for u in list_users(db))
    assert "Attributed to 'sysop'" in _written_text(session)


def test_esc_at_the_first_sysops_credential_choice_chooses_nothing(db):
    """Issue #1158: Esc reads as `b`, Back, and this once-only question has
    nothing to go back to. It used to be `[B]oth`, so Esc would have run the
    SysOp through both prompts; now it is refused and the question stays."""
    session = FakeSession(["sysop", "b", "p", "hunter2pw", "hunter2pw", "n", "n", "b"])
    asyncio.run(run_admin_session(session, db, None))
    # Chosen as Both, the "n" answers after the password would have been read
    # as a public key, and the account would not have been made.
    assert any(u.username == "sysop" for u in list_users(db))
    assert "Both were selected" not in _written_text(session)


def test_bootstrap_accepting_managed_dns_on_a_node_that_never_started_defers_the_name(db):
    """Issue #634. The accept used to dead-end on "identity isn't ready
    yet -- try again after a restart" at the one moment this tool exists
    to serve. It is recorded, the SysOp is told what happens next, and
    the console opens as usual."""
    from netbbs.managed_dns.state import OptIn, get_opt_in, get_registration_deferred

    # decline Link, accept managed DNS (no editor can open), [B]ack out of the console
    session = FakeSession(["sysop", "p", "hunter2pw", "hunter2pw", "n", "y", "b"])
    asyncio.run(run_admin_session(session, db, None))

    text = " ".join(_visible(_written_text(session)).split())
    assert get_opt_in(db) is OptIn.ACCEPTED
    assert get_registration_deferred(db)
    assert "once this node has started for the first time" in text
    assert "restart" not in text


def test_running_the_tool_again_after_the_first_start_offers_the_deferred_name(db):
    """The headless deployment the bootstrap anchor exists for never
    signs in over the network; this tool is its only interactive
    surface, so it is where the owed registration is offered."""
    from netbbs.managed_dns.state import (
        OptIn, get_registration_deferred, set_node_fingerprint, set_opt_in, set_registration_deferred,
        set_service_url,
    )

    create_user(db, "sysop", password="hunter2", user_level=SYSOP_LEVEL)
    set_opt_in(db, OptIn.ACCEPTED)
    set_registration_deferred(db, True)
    set_service_url(db, "http://127.0.0.1:1")
    set_node_fingerprint(db, "fp-1")  # cached by the node's first start

    session = FakeSession(["b", "b"])  # back out of the editor, then of the console
    asyncio.run(run_admin_session(session, db, None))

    assert "Managed DNS registration" in _written_text(session)
    assert not get_registration_deferred(db)


def test_the_deferred_registration_from_the_tool_is_attributed_to_its_sysop(db, monkeypatch):
    """Issue #1505 (review of #1510): the registration this tool offers
    runs as the SysOp the session is attributed to, so its audit entry
    names them rather than "(system)"."""
    from netbbs.managed_dns.state import (
        OptIn, set_node_fingerprint, set_opt_in, set_registration_deferred, set_service_url,
    )

    sysop = create_user(db, "sysop", password="hunter2", user_level=SYSOP_LEVEL)
    set_opt_in(db, OptIn.ACCEPTED)
    set_registration_deferred(db, True)
    set_service_url(db, "http://127.0.0.1:1")
    set_node_fingerprint(db, "fp-1")
    seen = []

    async def registration(session, lane, *, actor=None):
        seen.append(actor)
        return True

    monkeypatch.setattr("netbbs.net.managed_dns_flow.register_via_prompt", registration)
    asyncio.run(run_admin_session(FakeSession(["b"]), db, None))
    assert [actor.id for actor in seen] == [sysop.id]


def test_bootstrap_rejects_an_unknown_credential_choice_and_retries(db, lane):
    session = FakeSession(["sysop", "z", "p", "hunter2pw", "hunter2pw", "n", "n"])
    user = asyncio.run(_bootstrap_first_sysop(session, lane))
    assert user.username == "sysop"
    assert "Public key" not in _written_text(session)  # never asked for a key on the password path


def test_bootstrap_both_requires_both_credentials(db, lane):
    """Codex review on #292: [T]wo (formerly [B]oth) with only a password accepted (blank
    key) starts the choice over instead of creating a password-only
    account."""
    session = FakeSession(["sysop", "t", "hunter2pw", "hunter2pw", "", "p", "hunter2pw", "hunter2pw", "n", "n"])
    user = asyncio.run(_bootstrap_first_sysop(session, lane))
    assert user.username == "sysop"
    assert "Both were selected, but only one was accepted." in _written_text(session)


# -- resolution: exactly one active SysOp --------------------------------


def test_resolve_actor_auto_selects_the_sole_sysop(db, lane):
    create_user(db, "sysop", password="hunter2", user_level=SYSOP_LEVEL)
    session = FakeSession([])  # no input needed -- auto-selected
    actor = asyncio.run(_resolve_actor(session, lane, None))
    assert actor.username == "sysop"


# -- resolution: --as ---------------------------------------------------


def test_resolve_actor_honors_as_flag(db, lane):
    create_user(db, "sysop", password="hunter2", user_level=SYSOP_LEVEL)
    create_user(db, "root", password="hunter2", user_level=SYSOP_LEVEL)
    session = FakeSession([])
    actor = asyncio.run(_resolve_actor(session, lane, "root"))
    assert actor.username == "root"


def test_resolve_actor_rejects_an_invalid_as_flag(db, lane):
    create_user(db, "sysop", password="hunter2", user_level=SYSOP_LEVEL)
    session = FakeSession([])
    with pytest.raises(SystemExit):
        asyncio.run(_resolve_actor(session, lane, "nosuchuser"))


def test_resolve_actor_as_flag_excludes_disabled_sysops(db, lane):
    from netbbs.auth.users import set_user_disabled

    sysop = create_user(db, "sysop", password="hunter2", user_level=SYSOP_LEVEL)
    root = create_user(db, "root", password="hunter2", user_level=SYSOP_LEVEL)
    set_user_disabled(db, root, True, changed_by=sysop)
    session = FakeSession([])
    with pytest.raises(SystemExit):
        asyncio.run(_resolve_actor(session, lane, "root"))


# -- resolution: multiple active SysOps, no --as -> picker -----------------


def test_resolve_actor_shows_a_picker_with_multiple_sysops(db, lane):
    create_user(db, "root", password="hunter2", user_level=SYSOP_LEVEL)
    create_user(db, "sysop", password="hunter2", user_level=SYSOP_LEVEL)
    # "root" sorts before "sysop" alphabetically -- item 01.
    session = FakeSession(["0", "1"])
    actor = asyncio.run(_resolve_actor(session, lane, None))
    assert actor.username == "root"


# -- main(): database-open failure path ---------------------------------------


def test_main_exits_cleanly_on_a_database_from_a_newer_build(tmp_path, capsys):
    """The concrete scenario this closes: pointing --db at a database
    file that doesn't match this build (e.g. switching between
    checkouts for a before/after comparison and grabbing the wrong
    one). Without this, `Database._apply_migrations`' own version-
    mismatch `RuntimeError` propagated straight out of `main()` as a
    raw traceback instead of a clean, actionable exit."""
    db_path = tmp_path / "node.db"
    Database(db_path).close()  # create it at the current, real version
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA user_version = 999999")
    conn.close()

    with pytest.raises(SystemExit, match="could not open the database"):
        main(["--db", str(db_path)])
