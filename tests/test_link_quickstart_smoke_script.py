"""Keeps `scripts/link_quickstart_smoke_test.py` runnable between releases.

The script starts real nodes and is run by hand before a release, so nothing
noticed when it stopped working (issue #1637). These tests start no node: they
check what went stale then -- its imports, its node configuration and the menu
labels it follows -- and the guard that keeps its nodes on loopback.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from netbbs.config import get_node_display_name
from netbbs.link.onboarding import Participation, get_participation
from netbbs.managed_dns.state import OptIn, get_opt_in
from netbbs.net.nodeconfig import load_config
from netbbs.selfupdate import get_auto_update_check_enabled
from netbbs.storage.database import Database
from scripts import link_quickstart_smoke_test as smoke

NET = smoke.SRC / "netbbs" / "net"


def _calls(tree: ast.AST, name: str):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
            if called == name:
                yield node


def _leading_text(node: ast.AST) -> str:
    """A string literal, or an f-string up to its first placeholder."""
    if isinstance(node, ast.JoinedStr):
        node = node.values[0]
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def _node(tmp_path: Path) -> smoke.Node:
    return smoke.Node(
        tmp_path / "node", label="node-a", sysop="alice", telnet=50001, link=50002, realtime=50003, peer_link=50004,
    )


def test_every_menu_label_the_script_chooses_exists():
    chosen = {
        text for call in _calls(ast.parse(Path(smoke.__file__).read_text("utf-8")), "choose")
        if (text := _leading_text(call.args[0])).startswith("[")
    }
    labels = {
        f"[{key}]{_leading_text(call.args[1])}"
        for path in NET.glob("*.py") for call in _calls(ast.parse(path.read_text("utf-8")), "menu_key")
        if len(call.args) > 1 and (key := _leading_text(call.args[0]))
    }
    assert len(chosen) > 10  # the scan still finds the walk
    assert {label for label in chosen if not any(known.startswith(label) for known in labels)} == set()


def test_node_config_is_accepted_and_stays_on_loopback(tmp_path):
    node = _node(tmp_path)
    config = load_config(["--config", str(node.dir / "netbbs.toml")])
    assert config.link.enabled and config.telnet.enabled
    assert not config.ssh.enabled and not config.web.enabled
    assert (config.telnet.host, config.link.host, config.link.advertised_host) == ("127.0.0.1",) * 3
    assert list(config.link.seeds) == ["http://127.0.0.1:50004"]


def test_prepared_node_calls_nobody(tmp_path):
    node = _node(tmp_path)
    smoke.prepare(node, public_name="Alpha")
    db = Database(node.db)
    try:
        assert get_node_display_name(db) == "Alpha"
        assert get_participation(db) is Participation.DECLINED
        assert get_opt_in(db) is OptIn.DECLINED
        assert not get_auto_update_check_enabled(db)
    finally:
        db.close()


def test_guard_refuses_every_way_out(tmp_path):
    smoke.check_guard(tmp_path)
    log = (tmp_path / "guard-probe.log").read_text("utf-8")
    assert log.splitlines()[0] == smoke.ARMED
    assert smoke.REFUSED in log


def test_the_probe_does_not_blame_the_guard_for_a_machine_without_ipv6(tmp_path):
    """The socket can't be made there, so there is nothing to refuse."""
    without_ipv6 = f"""
import errno, socket, sys
real = socket.socket
class NoIPv6(real):
    def __init__(self, family=-1, *args, **kwargs):
        if family == socket.AF_INET6:
            raise OSError(errno.EAFNOSUPPORT, "Address family not supported by protocol")
        super().__init__(family, *args, **kwargs)
socket.socket = NoIPv6
sys.path.insert(0, {str(smoke.SRC.parent)!r})
from scripts import link_quickstart_smoke_test as smoke
smoke.guarded_main(["probe"])
"""
    result = subprocess.run(
        [sys.executable, "-c", without_ipv6], cwd=tmp_path, env=smoke.child_env(tmp_path / "probe.log"),
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["probed", "11"]


def test_a_refused_attempt_fails_the_run_and_a_declined_child_does_not(tmp_path):
    node = _node(tmp_path)
    node.guard_log.write_text(f"{smoke.ARMED}\n{smoke.DECLINED} subprocess.Popen 'cmd'\n", "utf-8")
    node.check()
    node.guard_log.write_text(f"{smoke.ARMED}\n{smoke.REFUSED} socket.getaddrinfo 'example.invalid'\n", "utf-8")
    with pytest.raises(smoke.SmokeFailure, match="example.invalid"):
        node.check()


def test_a_node_that_cannot_be_killed_does_not_keep_the_other_running(tmp_path):
    """`stop` reports it. Raising would end the clean-up before the next node."""
    class Stuck:
        returncode = None

        def poll(self):
            return None

        def send_signal(self, _):
            pass

        def kill(self):
            pass

        def wait(self, timeout):
            raise subprocess.TimeoutExpired("node", timeout)

    node = _node(tmp_path)
    node.process = Stuck()
    assert node.stop() is False


def test_caller_answers_telnet_negotiation_split_anywhere():
    stream = b"Hi\xff\xfd\x1f\xff\xfb\x01\xff\xfa\x18\x01\xff\xf0\xff\xff!"
    answers = b"\xff\xfb\x1f\xff\xfa\x1f\x00\x64\x00\x32\xff\xf0\xff\xfd\x01\xff\xfa\x18\x00xterm-256color\xff\xf0"
    for cut in range(len(stream) + 1):
        caller = smoke.Caller.__new__(smoke.Caller)
        caller.received = caller._pending = b""
        assert caller.feed(stream[:cut]) + caller.feed(stream[cut:]) == answers
        assert caller.received == b"Hi\xff!"
