"""How long a door gets to exit before it is killed.

The grace was a fixed 0.5 s: long enough for a process which exits on SIGTERM,
far too short for one which flushes anything first. A DOS game writing its
scores through the emulator is the case that matters, and it is reached on
every caller disconnect, not only at shutdown.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

import pytest

from netbbs.doors import create_door
from netbbs.doors.profiles import DoorProfile, ProfileError
from netbbs.doors.runtime import DOOR_STOP_GRACE_SECONDS, _stop_process, run_door
from tests.test_doors_runtime import FakeSession, _write_script, db, lane, player  # noqa: F401 -- fixtures


def test_the_default_replaces_the_old_fixed_half_second():
    assert DoorProfile().stop_grace_seconds == DOOR_STOP_GRACE_SECONDS == 5


def test_a_profile_saved_before_this_existed_picks_up_the_new_default(tmp_path):
    """The upgrade property: an already-registered door is fixed by upgrading,
    without a SysOp opening and re-saving its Compatibility screen."""
    stored = json.dumps({"version": 1, "adapter": "dosbox", "endpoint": "socketpair",
                         "encoding": "cp437", "install_dir": str(tmp_path),
                         "width": 80, "height": 25, "options": {"command": "GAME.EXE"}})

    assert "stop_grace_seconds" not in stored
    assert DoorProfile.from_json(stored).stop_grace_seconds == 5


def test_the_grace_is_bounded_at_both_ends():
    DoorProfile(stop_grace_seconds=1).validate()
    DoorProfile(stop_grace_seconds=60).validate()
    for bad in (0, 61):
        with pytest.raises(ProfileError, match="stop_grace_seconds"):
            DoorProfile(stop_grace_seconds=bad).validate()


def test_it_survives_a_json_round_trip():
    profile = DoorProfile(stop_grace_seconds=20).validate()
    assert DoorProfile.from_json(profile.to_json()).stop_grace_seconds == 20


def _spawn(body):
    return asyncio.create_subprocess_exec(
        sys.executable, "-c", body,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        **({"start_new_session": True} if os.name == "posix" else {}))


def test_a_door_which_exits_promptly_never_waits_out_the_grace():
    """Why raising the default is safe: the wait ends when the door does.

    Only a door which refuses to exit pays for a longer grace, and that is
    exactly the door the longer grace exists for.
    """
    async def scenario():
        proc = await _spawn("pass")
        while proc.returncode is None:
            await asyncio.sleep(0.01)

        started = time.monotonic()
        await _stop_process(proc, grace=30)
        return time.monotonic() - started

    elapsed = asyncio.run(scenario())
    assert elapsed < 5, f"stopping an already-exited door took {elapsed:.1f}s of a 30s grace"


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal handling")
def test_a_door_which_ignores_sigterm_is_given_its_grace_then_killed():
    async def scenario():
        proc = await _spawn(
            "import signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "time.sleep(300)\n")
        await asyncio.sleep(0.3)  # let the handler be installed

        started = time.monotonic()
        await _stop_process(proc, grace=2)
        elapsed = time.monotonic() - started
        return proc.returncode, elapsed

    returncode, elapsed = asyncio.run(scenario())
    assert returncode is not None, "SIGKILL did not follow the grace"
    assert elapsed >= 1.5, f"killed after {elapsed:.1f}s -- the grace was not honoured"
    assert elapsed < 12, f"took {elapsed:.1f}s for a 2s grace"


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal handling")
def test_a_door_which_flushes_on_sigterm_gets_time_to_finish(tmp_path):
    """The case this exists for: 0.5 s was not enough to write anything."""
    marker = tmp_path / "scores.saved"

    async def scenario():
        proc = await _spawn(
            "import signal, sys, time\n"
            "def flush(*unused):\n"
            "    time.sleep(1.5)\n"
            f"    open({str(marker)!r}, 'w').write('saved')\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, flush)\n"
            "time.sleep(300)\n")
        await asyncio.sleep(0.3)
        await _stop_process(proc, grace=10)

    asyncio.run(scenario())

    assert marker.exists(), "the door was killed before it could write its game data"


def test_only_a_door_on_a_terminal_is_hung_up_before_sigterm(monkeypatch):
    """Issue #1692. SIGTERM comes only to a door still there after the grace."""
    from netbbs.doors import runtime

    def signals(*, hang_up, exits_on):
        sent = []
        monkeypatch.setattr(runtime, "_signal_door", lambda proc, kill=False, hang_up=False: sent.append(
            "KILL" if kill else "HUP" if hang_up else "TERM"))

        async def seen_exit(proc, seconds):
            return sent[-1] in (exits_on, "KILL")

        monkeypatch.setattr(runtime, "_seen_exit", seen_exit)
        asyncio.run(_stop_process(None, grace=1, hang_up=hang_up))
        return sent

    assert signals(hang_up=True, exits_on="HUP") == ["HUP", "KILL"]
    assert signals(hang_up=True, exits_on="TERM") == ["HUP", "TERM", "KILL"]
    assert signals(hang_up=False, exits_on="TERM") == ["TERM", "KILL"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX terminals and signals")
@pytest.mark.parametrize("end", ["disconnect", "timeout", "cancel"])
@pytest.mark.parametrize("endpoint, handled, ignored, bundled", [
    ("pty", "SIGHUP", None, False), ("pty", "SIGTERM", "SIGHUP", False),
    ("pty", "SIGTERM", None, True), ("stdio", "SIGTERM", None, False)])
def test_a_door_signs_off_when_its_session_ends(endpoint, handled, ignored, bundled, end,
                                                db, lane, player, tmp_path, monkeypatch):
    """It also draws more than a terminal's buffer holds before it saves, with
    nobody left to read it. SIGTERM is not handled in the first case, as in
    OpenDoors games, and would end it before it has saved."""
    monkeypatch.setattr("netbbs.doors.runtime._is_bundled", lambda door: bundled)
    saved = tmp_path / "saved"
    script = _write_script(tmp_path, "signs_off.py", f"""
        import os, signal, sys, time
        def sign_off(*unused):
            os.write(1, b'x')
            left = 200_000
            while left > 0:
                left -= os.write(1, b'.' * 1000)
            time.sleep(0.5)
            open({str(saved)!r}, 'w').write('saved')
            os._exit(0)
        if {ignored!r}:
            signal.signal(getattr(signal, {ignored!r} or 'SIGHUP'), signal.SIG_IGN)
        signal.signal(signal.{handled}, sign_off)
        os.write(1, b'READY')
        while True:
            time.sleep(1)
    """)
    door = create_door(db, "Signs off", sys.executable, args=(str(script),), creator=player,
                       profile=DoorProfile(endpoint=endpoint, install_dir=str(tmp_path), width=80, height=24,
                                           stop_grace_seconds=3))

    async def scenario():
        session = FakeSession()
        task = asyncio.create_task(run_door(session, lane, door, player,
                                            wall_time_limit_seconds=4 if end == "timeout" else 60))
        async with asyncio.timeout(45):
            while b"READY" not in session.written:
                if task.done():
                    pytest.fail(str(task.result()))
                await asyncio.sleep(0.01)
            if end == "disconnect":
                session.disconnect()
            elif end == "cancel":
                task.cancel()
            (result,) = await asyncio.gather(task, return_exceptions=True)
        if end == "cancel":
            assert isinstance(result, asyncio.CancelledError)
        else:
            assert result.reason == {"disconnect": "caller_disconnected", "timeout": "timed_out"}[end], result

    asyncio.run(scenario())
    assert saved.exists(), "the door was stopped before it had saved"
