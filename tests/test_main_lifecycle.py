"""
Tests for netbbs.__main__'s configuration-driven startup and graceful
shutdown (issue #15).

`run()` is deliberately structured to be testable without real OS
signals or a real subprocess: it takes an injectable `shutdown_event`
and returns once that's set, after stopping every listener and closing
the database -- see its docstring. These tests exercise that directly,
plus real socket connections to confirm configured listeners are
actually reachable and that a partial-start failure doesn't leave a
listener behind.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sqlite3
import sys

import pytest

from tests.ports import port

from netbbs.__main__ import (
    StartupError,
    _build_own_hello_provider,
    _create_log_file_handler,
    _install_signal_handlers,
    run,
)
from netbbs.net.shutdown import SequenceScheduler
from netbbs.auth.users import SYSOP_LEVEL, create_user
from netbbs.config import get_node_display_name, set_config, set_node_display_name
from netbbs.link.onboarding import Participation, set_participation
from netbbs.link.enforcement import ensure_node_subject
from netbbs.link.node_identity import bootstrap_node_identity
from netbbs.link.node_profiles import list_identity_observations
from netbbs.link.protocol import LinkNode, RealtimeFrame
from netbbs.link.store import save_peer
from netbbs.link.transport import (
    dial_hello,
    establish_noise_xx_initiator,
    read_realtime_record,
    write_realtime_record,
)
from netbbs.link.trust import TrustDimension, TrustState, TrustSubject, set_trust_override
from netbbs.net.maintenance import MaintenanceMode
from netbbs.net.nodeconfig import (
    LinkConfig, ManagedDnsConfig, NodeConfig, ShutdownConfig, TransportConfig,
)
from netbbs.net.session_registry import ActiveSessionRegistry
from netbbs.managed_dns.state import get_admin_token, get_local_listeners, get_service_url, set_node_fingerprint
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane
from tests.test_telnet import skip_initial_negotiation
from tests.eventually import eventually


def _config(tmp_path, *, seed_sysop: bool = True, **overrides) -> NodeConfig:
    """
    `seed_sysop=True` by default: `run()` refuses to start at all with
    zero SysOp-level accounts (design doc §4.3),
    and every test in this file except the one that specifically
    exercises that refusal wants a normally-startable node -- seeding
    here once, centrally, avoids repeating a create_user call at every
    call site.
    """
    defaults = dict(
        db_path=tmp_path / "node.db",
        identity_dir=tmp_path / "netbbs_identity",
        telnet=TransportConfig(True, "127.0.0.1", 0),
        ssh=TransportConfig(False, "127.0.0.1", 0),
        web=TransportConfig(False, "127.0.0.1", 0),
    )
    defaults.update(overrides)
    config = NodeConfig(**defaults)
    if seed_sysop:
        db = Database(config.db_path)
        create_user(db, "sysop", password="hunter2", user_level=SYSOP_LEVEL)
        # Design doc §16, issue #219 Decision 6: a Link-enabled node
        # refuses to start under the placeholder display name, and most
        # tests here enable Link -- name the node once, centrally, the
        # same way the SysOp is seeded. The one test exercising that
        # refusal resets the name itself.
        set_node_display_name(db, "Lifecycle Test Node")
        db.close()
    return config


async def _run_until_ready_then_shut_down(config, ready_delay=0.1):
    """Runs `run()` in the background, gives listeners a moment to bind,
    then signals shutdown and waits for run() to return."""
    shutdown_event = asyncio.Event()
    task = asyncio.create_task(run(config, shutdown_event=shutdown_event))
    await asyncio.sleep(ready_delay)
    shutdown_event.set()
    await task


def test_own_hello_provider_primes_local_dns_before_any_peer_is_saved(tmp_path):
    db = Database(tmp_path / "claims.db")
    set_node_display_name(db, "Local Node")
    local_identity = bootstrap_node_identity("local-claims")
    set_node_fingerprint(db, local_identity.fingerprint)
    local_node = LinkNode(identity=local_identity)
    provider = _build_own_hello_provider(
        local_node,
        LinkConfig(
            enabled=True, outgoing_only=False,
            advertised_host="local.example.org",
        ),
        db,
    )

    remote_node = LinkNode(identity=bootstrap_node_identity("dns-impostor"))
    peer = local_node.handle_hello(remote_node.build_hello(
        addresses=None,
        outgoing_only=True,
        created_at="2026-09-04T00:00:00+00:00",
        friendly_name="Different Friendly Name",
        canonical_dns_name="local.example.org",
    ))
    save_peer(db, peer)

    notice = list_identity_observations(db)[0]
    assert notice.kind == "cryptographic_identity_changed"
    assert notice.previous_fingerprint == local_identity.fingerprint
    assert provider().descriptor.payload["canonical_dns_name"] == "local.example.org"
    db.close()


def test_own_hello_provider_refreshes_through_lane_and_builds_without_database_io(tmp_path):
    db = Database(tmp_path / "provider-cache.db")
    set_node_display_name(db, "Old Name")
    node = LinkNode(identity=bootstrap_node_identity("provider-cache"))
    provider = _build_own_hello_provider(node, LinkConfig(enabled=True), db)
    lane = DatabaseLane(db.path)
    try:
        set_node_display_name(db, "New Name")
        asyncio.run(provider.refresh(lane))
    finally:
        lane.close()
        db.close()

    # The synchronous handshake call must remain usable with no open DB.
    assert provider().descriptor.payload["friendly_name"] == "New Name"


async def _open_connection_when_ready(host: str, port: int, *, timeout: float = 5.0):
    """
    Repeatedly attempts a connection instead of assuming a fixed delay is
    enough to have started it.

    `run()` opens the database and applies every migration synchronously,
    with no `await` in between (see `Database.__init__`/
    `_apply_migrations`), before a listener ever gets a chance to bind --
    real disk I/O for that can legitimately take longer than a guessed
    sleep on some hardware. A fixed `asyncio.sleep(0.1)`-then-connect here
    previously passed reliably on the Windows dev sandbox but failed with
    `ConnectionRefusedError` on real NetBSD hardware. Treating a refused
    connection as "not listening yet, try again" rather than picking a
    bigger fixed delay avoids just moving the same race to whatever
    machine is slower next.
    """
    deadline = asyncio.get_event_loop().time() + timeout
    while True:
        try:
            return await asyncio.open_connection(host, port)
        except (ConnectionRefusedError, OSError):
            if asyncio.get_event_loop().time() >= deadline:
                raise
            await asyncio.sleep(0.02)


# -- node Link identity bootstrap --------------------------------------------


def test_run_bootstraps_node_identity_on_first_startup(tmp_path):
    config = _config(tmp_path, telnet=TransportConfig(True, "127.0.0.1", port(12401)))
    assert not config.identity_dir.exists()

    asyncio.run(_run_until_ready_then_shut_down(config))

    assert (config.identity_dir / "root.identity").exists()
    assert (config.identity_dir / "signing.identity").exists()
    assert (config.identity_dir / "transport.identity").exists()
    assert (config.identity_dir / "transitions.json").exists()


def test_run_reuses_existing_node_identity_on_second_startup(tmp_path):
    from netbbs.link.node_identity import NodeIdentity

    config = _config(tmp_path, telnet=TransportConfig(True, "127.0.0.1", port(12402)))
    asyncio.run(_run_until_ready_then_shut_down(config))
    first_fingerprint = NodeIdentity.load(config.identity_dir).fingerprint

    asyncio.run(_run_until_ready_then_shut_down(config))
    second_fingerprint = NodeIdentity.load(config.identity_dir).fingerprint

    assert first_fingerprint == second_fingerprint


def test_run_logs_node_identity_fingerprint(tmp_path, caplog):
    """Issue #834: the line names the display name callers see, and says the
    `[node] name` only labels key files -- the label alone made a SysOp think
    the name she chose at onboarding had not taken."""
    from netbbs.config import set_node_display_name
    from netbbs.link.node_identity import NodeIdentity

    config = _config(tmp_path, telnet=TransportConfig(True, "127.0.0.1", port(12403)))
    seed = Database(config.db_path)
    set_node_display_name(seed, "The Nib & Quill")
    seed.close()
    with caplog.at_level(logging.INFO, logger="netbbs.__main__"):
        asyncio.run(_run_until_ready_then_shut_down(config))
    fingerprint = NodeIdentity.load(config.identity_dir).fingerprint
    assert (
        f"node Link identity for 'The Nib & Quill': fingerprint {fingerprint} "
        f"([node] name {config.node_name!r} only labels the key files)"
    ) in [record.getMessage() for record in caplog.records]


def test_startup_fails_cleanly_on_corrupted_node_identity(tmp_path):
    from netbbs.link.node_identity import load_or_bootstrap_node_identity

    config = _config(tmp_path, telnet=TransportConfig(True, "127.0.0.1", port(12404)))
    load_or_bootstrap_node_identity(config.identity_dir, label=config.node_name)
    # Corrupt the transition history so loading it fails on next startup.
    (config.identity_dir / "transitions.json").write_text("not valid json")

    async def scenario():
        shutdown_event = asyncio.Event()
        with pytest.raises(StartupError, match="Link identity"):
            await run(config, shutdown_event=shutdown_event)

    asyncio.run(scenario())


def test_startup_fails_cleanly_on_a_database_from_a_newer_build(tmp_path):
    """The concrete scenario this closes: pairing a database file with
    the wrong build/version of NetBBS (e.g. switching between checkouts
    for a before/after comparison and grabbing the wrong db). Without
    this, `Database._apply_migrations`' own version-mismatch `RuntimeError`
    propagated straight out of `run()` as a raw traceback -- now it's
    wrapped into the one exception type `main()` already knows how to
    report cleanly."""
    config = _config(tmp_path, telnet=TransportConfig(True, "127.0.0.1", port(12405)))
    conn = sqlite3.connect(str(config.db_path))
    conn.execute("PRAGMA user_version = 999999")
    conn.close()

    async def scenario():
        shutdown_event = asyncio.Event()
        with pytest.raises(StartupError, match="could not open the database"):
            await run(config, shutdown_event=shutdown_event)

    asyncio.run(scenario())


def test_startup_fails_cleanly_on_a_corrupted_database(tmp_path):
    """Design doc §13.11, issue #60: a corrupted database must be
    refused loudly at startup, not left to surface later as a
    confusing raw error the first time some unlucky query touches the
    damaged page."""
    config = _config(tmp_path, telnet=TransportConfig(True, "127.0.0.1", port(12406)))

    # Enough real rows, spread across several pages, that a late-offset
    # corruption lands in table data rather than the header/schema page
    # -- same technique as tests/test_storage.py's own integrity-check
    # coverage, see that test for why the offset matters.
    conn = sqlite3.connect(str(config.db_path))
    for i in range(500):
        conn.execute(
            "INSERT INTO node_config (key, value) VALUES (?, ?)", (f"key-{i}", "x" * 200)
        )
    conn.commit()
    conn.close()
    with config.db_path.open("r+b") as handle:
        handle.seek(0, 2)
        file_size = handle.tell()
        handle.seek(file_size - 500)
        handle.write(b"\xff" * 200)

    async def scenario():
        shutdown_event = asyncio.Event()
        with pytest.raises(StartupError, match="failed integrity check"):
            await run(config, shutdown_event=shutdown_event)

    asyncio.run(scenario())

    # The database connection was closed on the way out, not leaked --
    # a fresh, unrelated connection can still open the (still-corrupt,
    # but not locked) file immediately afterward.
    conn = sqlite3.connect(str(config.db_path))
    conn.close()


# -- listeners actually start and are reachable ------------------------------


def test_configured_telnet_listener_on_known_port_accepts_connections(tmp_path):
    async def scenario():
        config = _config(tmp_path, telnet=TransportConfig(True, "127.0.0.1", port(12399)))
        shutdown_event = asyncio.Event()
        task = asyncio.create_task(run(config, shutdown_event=shutdown_event))
        try:
            reader, writer = await _open_connection_when_ready("127.0.0.1", port(12399))
            data = await reader.readexactly(1)  # first byte of Telnet negotiation
            assert data == b"\xff"  # IAC
            writer.close()
            await writer.wait_closed()
        finally:
            shutdown_event.set()
            await task

    asyncio.run(scenario())


def test_configured_link_listener_completes_a_real_hello(tmp_path):
    """A real running node's Link listener actually answers a genuine
    dial_hello -- not just "something is listening" (test_configured_
    telnet_listener above), but a verified, signed handshake against
    the node's own real, loaded NodeIdentity."""
    import aiohttp

    async def scenario():
        config = _config(
            tmp_path,
            telnet=TransportConfig(True, "127.0.0.1", port(12401)),
            link=LinkConfig(enabled=True, host="127.0.0.1", port=port(12402)),
        )
        shutdown_event = asyncio.Event()
        task = asyncio.create_task(run(config, shutdown_event=shutdown_event))
        try:
            await _open_connection_when_ready("127.0.0.1", port(12401))  # node fully up

            dialer = LinkNode(identity=bootstrap_node_identity("dialer"))
            dialer_hello = dialer.build_hello(
                addresses=None, outgoing_only=True, created_at="2026-01-01T00:00:00+00:00"
            )
            dialer_db = Database(tmp_path / "dialer.db")
            dialer_lane = DatabaseLane(dialer_db.path)
            try:
                async with aiohttp.ClientSession() as session:
                    record = await dial_hello(dialer, session, f"http://127.0.0.1:{port(12402)}", dialer_hello, dialer_lane)
            finally:
                dialer_lane.close()
                dialer_db.close()

            from netbbs.link.node_identity import load_or_bootstrap_node_identity

            real_identity = load_or_bootstrap_node_identity(
                config.identity_dir, label=config.node_name
            )
            assert record.fingerprint == real_identity.fingerprint
        finally:
            shutdown_event.set()
            await task

    asyncio.run(scenario())


def test_configured_link_realtime_listener_accepts_a_real_noise_session(tmp_path):
    """The real-time (Noise) listener design doc §8.10/issue #148 adds
    alongside the HTTP one actually starts as part of a real running
    node and completes a genuine XX handshake -- the same "not just
    something is listening" bar `test_configured_link_listener_
    completes_a_real_hello` above already sets for the HTTP listener."""
    async def scenario():
        config = _config(
            tmp_path,
            telnet=TransportConfig(True, "127.0.0.1", port(12403)),
            link=LinkConfig(
                enabled=True, host="127.0.0.1", port=port(12404), realtime_port=port(12405),
            ),
        )
        shutdown_event = asyncio.Event()
        task = asyncio.create_task(run(config, shutdown_event=shutdown_event))
        try:
            await _open_connection_when_ready("127.0.0.1", port(12403))  # node fully up

            from netbbs.link.node_identity import load_or_bootstrap_node_identity

            real_identity = load_or_bootstrap_node_identity(config.identity_dir, label=config.node_name)
            dialer_identity = bootstrap_node_identity("realtime-dialer")

            # Telnet starts first, this listener a moment later.
            reader, writer = await _open_connection_when_ready("127.0.0.1", port(12405))
            try:
                remote, ciphers = await establish_noise_xx_initiator(reader, writer, dialer_identity)
            finally:
                writer.close()
                await writer.wait_closed()

            assert remote.root_fingerprint == real_identity.fingerprint
            assert ciphers.handshake_hash
        finally:
            shutdown_event.set()
            await task

    asyncio.run(scenario())


def test_a_live_realtime_session_is_owned_and_gathered_cleanly_on_node_shutdown(tmp_path):
    """`run()`'s shutdown path (`netbbs/__main__.py`) calls
    `link_realtime_registry.close_all(reason="node_shutdown")`, which in
    turn cancels and gathers every reader/writer/heartbeat task
    `LinkRealtimeSession.close()` owns (design doc §8.10.1: "reader,
    writer, heartbeat, and reconnect tasks are owned by one
    session/supervisor object"). The sibling test above only proves the
    *listener* stops accepting -- it closes its own connection right
    after the handshake, before a session is genuinely live. This proves
    the stronger claim: shutdown with an *already-admitted, still-open*
    session completes promptly (no hang waiting on a task that was never
    cancelled) and that session's peer actually observes its connection
    closed, not merely abandoned."""
    async def scenario():
        config = _config(
            tmp_path,
            telnet=TransportConfig(True, "127.0.0.1", port(12420)),
            link=LinkConfig(
                enabled=True, host="127.0.0.1", port=port(12421), realtime_port=port(12422),
            ),
        )
        # `run()` always enforces trust policy on the real-time listener
        # (`netbbs/__main__.py`'s `enforce_trust_policy=True`); a freshly-
        # seen node subject defaults to `PROBATIONARY`, which `LinkPolicy
        # Action.REALTIME` never allows (same setup `test_link_realtime_
        # channels.py`'s own `_establish_trust` needs). Seeded via a
        # throwaway connection to the same db file, closed before `run()`
        # opens its own -- the same "seed, then close" shape `_config`
        # already uses for the SysOp account above.
        dialer_identity = bootstrap_node_identity("shutdown-dialer")
        seed_db = Database(config.db_path)
        ensure_node_subject(seed_db, dialer_identity.fingerprint)
        subject = TrustSubject.node(dialer_identity.fingerprint)
        for dimension in (TrustDimension.IDENTITY_INTEGRITY, TrustDimension.RESOURCE_BEHAVIOR):
            set_trust_override(
                seed_db, subject, dimension, TrustState.ESTABLISHED,
                reason="pre-established for test", now_iso="2026-08-14T12:00:00+00:00",
            )
        seed_db.close()

        shutdown_event = asyncio.Event()
        task = asyncio.create_task(run(config, shutdown_event=shutdown_event))
        try:
            await _open_connection_when_ready("127.0.0.1", port(12420))  # node fully up

            reader, writer = await _open_connection_when_ready("127.0.0.1", port(12422))
            remote, ciphers = await establish_noise_xx_initiator(reader, writer, dialer_identity)

            # Prove this is a genuinely live, still-open session (not just
            # a completed handshake whose socket the client already
            # abandoned) before touching shutdown at all.
            ping = RealtimeFrame(type="ping", message_id="shutdown-ping", payload={})
            await write_realtime_record(writer, ciphers.sending.encrypt_with_ad(b"", ping.to_json_bytes()))
            pong_ciphertext = await asyncio.wait_for(read_realtime_record(reader), timeout=2.0)
            pong = RealtimeFrame.from_json_bytes(ciphers.receiving.decrypt_with_ad(b"", pong_ciphertext))
            assert pong.type == "pong"
        finally:
            shutdown_event.set()
            # Bounded: if the session's own tasks were never cancelled,
            # `close_all`'s gather would hang and this `run()` call would
            # never return -- the whole point of this test.
            await asyncio.wait_for(task, timeout=5.0)

        # The server side actively closed its end of the still-open
        # session as part of shutdown, not merely stopped accepting new
        # ones. `close_all(reason="node_shutdown")` sends a courtesy close
        # frame before tearing the socket down (`LinkRealtimeSession.
        # close(..., send_close_frame=True)`), so the peer sees that frame
        # first, then a real EOF -- not a connection left dangling.
        close_ciphertext = await asyncio.wait_for(read_realtime_record(reader), timeout=2.0)
        close_frame = RealtimeFrame.from_json_bytes(ciphers.receiving.decrypt_with_ad(b"", close_ciphertext))
        assert close_frame.type == "close"
        assert close_frame.payload.get("reason") == "node_shutdown"
        trailing = await asyncio.wait_for(reader.read(1), timeout=2.0)
        assert trailing == b""
        writer.close()

    asyncio.run(scenario())


def test_configured_link_seed_is_dialed_by_a_real_running_node(tmp_path):
    """A real running node with [link] seeds configured actually
    *originates* a hello to that seed on its own,
    unprompted -- not just answering one (the test above). Drives a
    bare LinkServer as the "seed" (not a second full netbbs node --
    tests/test_link_sync.py already covers the sync loop's own
    behavior in isolation; this test's job is only confirming run()
    actually wires it up and starts it for real)."""
    from netbbs.link.transport import LinkServer

    async def scenario():
        seed_node = LinkNode(identity=bootstrap_node_identity("seed"))
        seed_db = Database(tmp_path / "seed.db")
        seed_lane = DatabaseLane(seed_db.path)
        seed_server = LinkServer(
            host="127.0.0.1", port=0, node=seed_node,
            own_hello_provider=lambda: seed_node.build_hello(
                addresses=None, outgoing_only=True, created_at="2026-01-01T00:00:00+00:00"
            ),
            lane=seed_lane,
        )
        await seed_server.start()

        config = _config(
            tmp_path,
            telnet=TransportConfig(True, "127.0.0.1", port(12403)),
            link=LinkConfig(
                enabled=True, host="127.0.0.1", port=port(12404),
                seeds=[f"http://127.0.0.1:{seed_server.port}"], sync_interval_seconds=60.0,
            ),
        )
        shutdown_event = asyncio.Event()
        task = asyncio.create_task(run(config, shutdown_event=shutdown_event))
        try:
            await _open_connection_when_ready("127.0.0.1", port(12403))  # node fully up

            deadline = asyncio.get_event_loop().time() + 30.0
            while not seed_node.peers:
                if asyncio.get_event_loop().time() >= deadline:
                    raise AssertionError("the running node's sync task never dialed the seed")
                await asyncio.sleep(0.05)

            from netbbs.link.node_identity import load_or_bootstrap_node_identity

            real_identity = load_or_bootstrap_node_identity(
                config.identity_dir, label=config.node_name
            )
            assert real_identity.fingerprint in seed_node.peers
        finally:
            shutdown_event.set()
            await task
            await seed_server.stop()
            seed_lane.close()
            seed_db.close()

    asyncio.run(scenario())


def test_link_sync_failures_reach_the_bounded_diagnostic_log(tmp_path):
    """Design doc §13.11, issue #60: LinkDiagnosticLogHandler is
    actually attached during a real run() -- not just unit-tested in
    isolation (tests/test_link_diagnostics.py) -- confirmed here against
    a genuine dial failure a real running node produces on its own."""
    async def scenario():
        # A closed port -- nothing is listening, so every dial attempt
        # fails immediately with a real connection error, exactly the
        # sync.py call site (`_logger.warning("Link sync: could not
        # complete hello with seed %s: %s", ...)`) this test means to
        # exercise.
        config = _config(
            tmp_path,
            telnet=TransportConfig(True, "127.0.0.1", port(12407)),
            link=LinkConfig(
                enabled=True, host="127.0.0.1", port=port(12408),
                seeds=["http://127.0.0.1:1"], sync_interval_seconds=60.0,
            ),
        )
        shutdown_event = asyncio.Event()
        task = asyncio.create_task(run(config, shutdown_event=shutdown_event))
        try:
            await _open_connection_when_ready("127.0.0.1", port(12407))

            # Other Link background tasks (e.g. the scheduled reliable-nodes
            # refresh, which also logs a warning trying to reach its own
            # real endpoint) can legitimately write to the same log
            # concurrently -- poll for the *specific* sync.py dial
            # failure this test means to exercise, not just "any row."
            deadline = asyncio.get_event_loop().time() + 30.0
            matching_row = None
            while matching_row is None:
                if asyncio.get_event_loop().time() >= deadline:
                    raise AssertionError("no diagnostic log entry appeared for the failed dial")
                conn = sqlite3.connect(str(config.db_path))
                try:
                    rows = conn.execute(
                        "SELECT level, logger_name, message FROM link_diagnostic_log"
                    ).fetchall()
                finally:
                    conn.close()
                matching_row = next((row for row in rows if row[1] == "netbbs.link.sync"), None)
                if matching_row is None:
                    await asyncio.sleep(0.05)
        finally:
            shutdown_event.set()
            await task

        assert matching_row[0] == "WARNING"
        assert "could not complete hello" in matching_row[2]

    asyncio.run(scenario())


def test_link_sync_session_honors_forward_proxy_env_vars(tmp_path, monkeypatch):
    """Corporate-firewall dogfood node (2026-08-17): a node whose only
    outbound path is a forward proxy (e.g. a Squid array) needs aiohttp
    to honor HTTP_PROXY/HTTPS_PROXY/NO_PROXY, which it only does with
    trust_env=True -- the default is False. Confirms the real
    ClientSession run() actually constructs for Link sync is built with
    trust_env=True, not just that the setting exists somewhere in
    isolation."""
    import aiohttp

    captured_kwargs: dict = {}
    real_client_session = aiohttp.ClientSession

    def _tracking_client_session(*args, **kwargs):
        captured_kwargs.update(kwargs)
        return real_client_session(*args, **kwargs)

    monkeypatch.setattr(aiohttp, "ClientSession", _tracking_client_session)

    async def scenario():
        config = _config(
            tmp_path,
            telnet=TransportConfig(True, "127.0.0.1", port(12413)),
            link=LinkConfig(
                enabled=True, host="127.0.0.1", port=port(12414),
                seeds=[], sync_interval_seconds=60.0,
            ),
        )
        shutdown_event = asyncio.Event()
        task = asyncio.create_task(run(config, shutdown_event=shutdown_event))
        try:
            await _open_connection_when_ready("127.0.0.1", port(12413))

            deadline = asyncio.get_event_loop().time() + 30.0
            while "trust_env" not in captured_kwargs:
                if asyncio.get_event_loop().time() >= deadline:
                    raise AssertionError(
                        "Link sync never constructed a ClientSession"
                    )
                await asyncio.sleep(0.05)
        finally:
            shutdown_event.set()
            await task

    asyncio.run(scenario())
    assert captured_kwargs.get("trust_env") is True


def test_link_sync_task_is_drained_promptly_on_shutdown_even_mid_sleep(tmp_path):
    """Design doc §13.11, issue #60's graceful-drain piece: proves the
    fix through a real run(), not just the run_link_sync-level unit
    test (tests/test_link_sync.py) -- a first version of this feature
    only interrupted the loop's *top-of-pass* check, leaving the
    trailing `asyncio.sleep(sync_interval_seconds)` to run to
    completion regardless, which meant shutdown would silently wait out
    however much of a five-minute default interval remained (routinely
    longer than `background_task_drain_seconds` itself) before ever
    falling back to a hard cancel. `sync_interval_seconds` here is
    deliberately far longer than `background_task_drain_seconds` -- if
    shutdown were still waiting out that sleep, this test's own
    generous ceiling below would catch it.

    Code review follow-up: a real-world report traced shutdown taking
    about nine minutes to the drain bound reusing `graceful_delay_
    seconds` (60s, meant for "how long does a human get to notice a
    shutdown warning," not this) instead of its own dedicated,
    deliberately short `background_task_drain_seconds` -- this test
    (and its hard-cancel sibling below) now configures that field
    instead, the same behavior it always meant to prove, just pointed
    at the field that's actually read."""
    async def scenario():
        config = _config(
            tmp_path,
            telnet=TransportConfig(True, "127.0.0.1", port(12409)),
            link=LinkConfig(
                enabled=True, host="127.0.0.1", port=port(12410),
                seeds=["http://127.0.0.1:1"], sync_interval_seconds=120.0,
            ),
            shutdown=ShutdownConfig(background_task_drain_seconds=20.0),
        )
        shutdown_event = asyncio.Event()
        task = asyncio.create_task(run(config, shutdown_event=shutdown_event))
        try:
            await _open_connection_when_ready("127.0.0.1", port(12409))
            # Let the first pass finish and the sync task settle into its
            # (long) trailing sleep before signalling shutdown.
            await asyncio.sleep(0.3)

            start = asyncio.get_event_loop().time()
            shutdown_event.set()
            await asyncio.wait_for(task, timeout=5.0)
            elapsed = asyncio.get_event_loop().time() - start
        finally:
            if not task.done():
                shutdown_event.set()
                await task

        # Well under both background_task_drain_seconds (20s) and
        # sync_interval_seconds (120s) -- the sleep was woken early, not
        # waited out.
        assert elapsed < 2.0

    asyncio.run(scenario())


def test_link_sync_task_is_hard_cancelled_if_a_pass_hangs_past_the_grace_period(tmp_path, monkeypatch):
    """The fallback half of the same graceful-drain piece: a pass that
    never returns on its own (a wedged dial) must still not hang
    shutdown forever -- past `background_task_drain_seconds`, today's
    unconditional hard `.cancel()` remains the backstop."""
    import netbbs.link.sync as sync_module

    async def _hang_forever(*args, **kwargs):
        await asyncio.sleep(999)

    monkeypatch.setattr(sync_module, "_sync_one_seed", _hang_forever)

    async def scenario():
        config = _config(
            tmp_path,
            telnet=TransportConfig(True, "127.0.0.1", port(12411)),
            link=LinkConfig(
                enabled=True, host="127.0.0.1", port=port(12412),
                seeds=["http://127.0.0.1:1"], sync_interval_seconds=120.0,
            ),
            shutdown=ShutdownConfig(background_task_drain_seconds=0.3),
        )
        shutdown_event = asyncio.Event()
        task = asyncio.create_task(run(config, shutdown_event=shutdown_event))
        try:
            await _open_connection_when_ready("127.0.0.1", port(12411))
            await asyncio.sleep(0.1)  # into the now-hanging first pass

            start = asyncio.get_event_loop().time()
            shutdown_event.set()
            await asyncio.wait_for(task, timeout=10.0)
            elapsed = asyncio.get_event_loop().time() - start
        finally:
            if not task.done():
                shutdown_event.set()
                await task

        # Waited out roughly the configured grace period (not an
        # instant cancel) before the hard-cancel fallback took over, and
        # didn't hang indefinitely on the wedged pass. The lower bound
        # tolerates a few milliseconds under the nominal 0.3s: real
        # asyncio timers (wait_for/call_later) are not perfectly
        # precise, and prior awaits before this node's own wait_for
        # starts its countdown add a small, variable amount of slack in
        # both directions -- confirmed flaky at the exact 0.3 threshold
        # (observed 0.297 in one run) before this tolerance was added.
        # The point of the lower bound is only "not an instant cancel,"
        # not pinning down sub-10ms scheduler jitter.
        assert 0.3 - 0.05 <= elapsed < 8.0

    asyncio.run(scenario())


def test_reliable_nodes_refresh_task_hard_cancelled_if_its_fetch_hangs_past_the_grace_period(tmp_path, monkeypatch):
    """Code review follow-up: `daybreak_task`/`update_check_task`/
    `reliable_nodes_refresh_task` used to be cancelled and awaited with *no*
    bound at all in `run()`'s own teardown -- unlike `link_sync_task`
    above, which at least had one (the wrong one, fixed separately).
    Two of the three reach a blocking `urllib.request.urlopen` call via
    `asyncio.to_thread`, where cancelling the *awaiting* coroutine does
    not stop the underlying worker thread -- an unbounded await on that
    coroutine was a real, not hypothetical, way for one of these to hang
    shutdown indefinitely. `reliable_nodes_refresh_task` stands in for both (the
    other, `update_check_task`, shares the identical `_default_fetch`-
    via-`to_thread` shape in a different module) -- same real-run,
    real-hang-simulation approach as `link_sync_task`'s own hard-cancel
    test above, not just a unit test of the drain logic in isolation."""
    import netbbs.link.reliable_nodes as reliable_nodes_module

    async def _hang_forever(*args, **kwargs):
        await asyncio.sleep(999)

    monkeypatch.setattr(reliable_nodes_module, "fetch_reliable_nodes", _hang_forever)

    async def scenario():
        config = _config(
            tmp_path,
            telnet=TransportConfig(True, "127.0.0.1", port(12413)),
            link=LinkConfig(
                enabled=True, host="127.0.0.1", port=port(12414),
                seeds=["http://127.0.0.1:1"], sync_interval_seconds=120.0,
            ),
            shutdown=ShutdownConfig(background_task_drain_seconds=0.3),
        )
        shutdown_event = asyncio.Event()
        task = asyncio.create_task(run(config, shutdown_event=shutdown_event))
        try:
            await _open_connection_when_ready("127.0.0.1", port(12413))
            await asyncio.sleep(0.1)  # into the now-hanging seed-refresh fetch

            start = asyncio.get_event_loop().time()
            shutdown_event.set()
            await asyncio.wait_for(task, timeout=10.0)
            elapsed = asyncio.get_event_loop().time() - start
        finally:
            if not task.done():
                shutdown_event.set()
                await task

        # Bounded by background_task_drain_seconds (0.3s), not left to
        # hang on the wedged fetch indefinitely -- the generous upper
        # bound (well under the old, unbounded behavior this replaces)
        # is what actually distinguishes "bounded" from "unbounded" here.
        assert elapsed < 8.0

    asyncio.run(scenario())


def test_link_alone_does_not_count_as_an_interactive_listener(tmp_path):
    """A node configured with only Link enabled (no telnet/ssh/web) has
    nothing a *user* can connect to -- must still raise StartupError,
    even though the Link listener itself would start fine. Confirms
    any_interactive_started tracking is genuinely separate from the
    servers list Link also participates in."""

    async def scenario():
        config = _config(
            tmp_path,
            telnet=TransportConfig(False, "127.0.0.1", 0),
            ssh=TransportConfig(False, "127.0.0.1", 0),
            web=TransportConfig(False, "127.0.0.1", 0),
            # Issue #536: an explicit realtime port. `effective_realtime_port`
            # derives one as `port + 1000`, so `port=0` lands on exactly 1000 --
            # which an unprivileged process cannot bind on a POSIX host. The
            # listener then failed to start before this test reached what it is
            # actually about; it only passed on Windows, which has no
            # privileged-port rule.
            link=LinkConfig(enabled=True, host="127.0.0.1", port=0, realtime_port=0),
        )
        with pytest.raises(StartupError, match="no interactive listener actually started"):
            await run(config)

    asyncio.run(scenario())


def test_shutdown_event_and_graceful_delay_reach_handle_session(tmp_path, monkeypatch):
    """
    Confirms `run()`'s `session_handler` closure actually threads its
    real `shutdown_event`/`config.shutdown.graceful_delay_seconds` all
    the way into `handle_session` (design doc §13.8)
    -- not just that `handle_session`'s own signature accepts them.

    Monkeypatches `_run_authenticated_session` to a spy that captures
    the `node_controls` it receives and returns immediately, rather
    than driving a real login over the socket -- `handle_session`
    itself (the part actually under test here) already constructs
    `node_controls` before calling that function.
    """
    from netbbs.net import login_flow

    captured: dict = {}

    async def spy(
        session, db, hub, presence, mailbox, throttle, throttle_config,
        *, node_controls=None, lane=None, link_context=None, direct_invites=None,
    ):
        captured["node_controls"] = node_controls

    monkeypatch.setattr(login_flow, "_run_authenticated_session", spy)

    async def scenario():
        config = _config(
            tmp_path, telnet=TransportConfig(True, "127.0.0.1", port(12391)),
            shutdown=ShutdownConfig(graceful_delay_seconds=42.0),
        )
        shutdown_event = asyncio.Event()
        task = asyncio.create_task(run(config, shutdown_event=shutdown_event))
        try:
            reader, writer = await _open_connection_when_ready("127.0.0.1", port(12391))
            await skip_initial_negotiation(reader, writer)

            deadline = asyncio.get_event_loop().time() + 30.0
            while "node_controls" not in captured:
                if asyncio.get_event_loop().time() >= deadline:
                    raise AssertionError("handle_session's spy was never reached")
                await asyncio.sleep(0.01)

            node_controls = captured["node_controls"]
            assert node_controls is not None
            assert node_controls.shutdown_event is shutdown_event
            assert node_controls.graceful_delay_seconds == 42.0
            assert node_controls.backup_identity_dir == config.identity_dir

            writer.close()
            await writer.wait_closed()
        finally:
            shutdown_event.set()
            await task

    asyncio.run(scenario())


# -- GitHub issue #34 (reopened a third time): startup staging purge --------


def test_run_purges_stale_incoming_staging_files_before_accepting_sessions(tmp_path):
    """A file left under .incoming from a previous run that was
    killed/crashed/lost power mid-upload must be gone by the time
    run() actually starts accepting connections -- confirms the purge
    wired into run() itself, not just netbbs.files.storage.
    purge_incoming_staging in isolation (already covered in
    test_file_storage.py)."""
    from netbbs.files.storage import new_incoming_temp_path

    config = _config(tmp_path)
    setup_db = Database(config.db_path)
    stray = new_incoming_temp_path(setup_db)
    stray.write_bytes(b"leftover from a crashed upload")
    setup_db.close()
    assert stray.exists()

    asyncio.run(_run_until_ready_then_shut_down(config))

    assert not stray.exists()


def test_run_reconciles_interrupted_sessions_before_accepting_new_ones(tmp_path):
    """Issue #110: a session_history row left open (disconnected_at
    still NULL) by a previous, crashed/killed process instance must be
    reconciled by the time run() actually starts accepting connections --
    confirms the reconciliation wired into run() itself, not just
    netbbs.session_history.reconcile_interrupted_sessions in isolation
    (already covered in test_session_history.py), and mirrors
    test_run_purges_stale_incoming_staging_files_before_accepting_
    sessions above for the same class of "previous run" cleanup."""
    from netbbs.auth.users import create_user
    from netbbs.session_history import list_recent_sessions, record_session_start

    config = _config(tmp_path)
    setup_db = Database(config.db_path)
    stray_user = create_user(setup_db, "alice", password="hunter2", user_level=10)
    record_session_start(setup_db, stray_user)  # never ended -- simulates a crashed process
    setup_db.close()

    asyncio.run(_run_until_ready_then_shut_down(config))

    check_db = Database(config.db_path)
    try:
        entry = list_recent_sessions(check_db)[0]
        assert entry.disconnected_at is None  # never claim this was a real disconnect moment
        assert entry.interrupted_at is not None
    finally:
        check_db.close()


# -- graceful shutdown --------------------------------------------------------


def test_shutdown_stops_listeners_and_closes_database(tmp_path):
    async def scenario():
        config = _config(tmp_path, telnet=TransportConfig(True, "127.0.0.1", port(12398)))
        shutdown_event = asyncio.Event()
        task = asyncio.create_task(run(config, shutdown_event=shutdown_event))

        # Confirm it's actually up before shutting down, so a false
        # "shutdown worked" isn't just "it was never listening at all".
        reader, writer = await _open_connection_when_ready("127.0.0.1", port(12398))
        writer.close()
        await writer.wait_closed()

        shutdown_event.set()
        await asyncio.wait_for(task, timeout=5.0)

        # Listener is really gone -- a fresh connection attempt fails.
        with pytest.raises((ConnectionRefusedError, OSError)):
            await asyncio.open_connection("127.0.0.1", port(12398))

    asyncio.run(scenario())


def test_shutdown_closes_the_database(tmp_path):
    captured_db_path = tmp_path / "node.db"

    async def scenario():
        config = _config(tmp_path, db_path=captured_db_path)
        await _run_until_ready_then_shut_down(config)

    asyncio.run(scenario())

    # The file exists (Database.__init__ created it) and is closed
    # cleanly enough that a fresh, unrelated connection can open it
    # immediately afterward with no lingering lock (WAL mode would
    # leave -wal/-shm files behind if uncleanly closed mid-write, but
    # a plain open+immediate-query is enough to prove nothing is
    # holding an exclusive lock from run()'s own connection).
    conn = sqlite3.connect(str(captured_db_path))
    try:
        conn.execute("SELECT 1")
    finally:
        conn.close()


def test_run_writes_and_removes_its_own_pid_file(tmp_path):
    """Design doc §13.10, issue #75: netbbs.backup.restore_backup's
    liveness check depends on this existing across every real node
    lifetime and being gone again on a clean exit -- proven here
    against a real run(), not just the write_pid_file/remove_pid_file
    unit round trip in tests/test_backup.py."""
    captured_db_path = tmp_path / "node.db"
    pid_path = tmp_path / "node.pid"

    async def scenario():
        config = _config(tmp_path, db_path=captured_db_path)
        shutdown_event = asyncio.Event()
        task = asyncio.create_task(run(config, shutdown_event=shutdown_event))
        # Waited for, not slept for (issue #999): startup can take longer
        # than 0.1 s on a loaded machine.
        assert await eventually(lambda: pid_path.exists() or task.done())
        assert not task.done(), "the node stopped before writing its pid file"
        assert int(pid_path.read_text().strip()) == os.getpid()  # this test process is what's actually running

        shutdown_event.set()
        await task

        assert not pid_path.exists()

    asyncio.run(scenario())


# -- zero-SysOp startup refusal (design doc §4.3) ------


def test_zero_sysops_raises_startup_error(tmp_path):
    """A node with no SysOp-level account could never be administered
    once it's running -- run() must refuse to start at all, before any
    listener binds, rather than starting degraded."""

    async def scenario():
        config = _config(tmp_path, seed_sysop=False)
        with pytest.raises(StartupError, match="no SysOp-level account"):
            await run(config)

    asyncio.run(scenario())


def test_zero_sysops_still_closes_the_database(tmp_path):
    captured_db_path = tmp_path / "node.db"

    async def scenario():
        config = _config(tmp_path, db_path=captured_db_path, seed_sysop=False)
        with pytest.raises(StartupError, match="no SysOp-level account"):
            await run(config)

    asyncio.run(scenario())

    conn = sqlite3.connect(str(captured_db_path))
    try:
        conn.execute("SELECT 1")
    finally:
        conn.close()


def test_a_disabled_sysop_does_not_count_and_still_raises_startup_error(tmp_path):
    config = _config(tmp_path, seed_sysop=False)
    db = Database(config.db_path)
    sysop = create_user(db, "sysop", password="hunter2", user_level=SYSOP_LEVEL)
    # Raw SQL, not set_user_disabled: disabling the sole active SysOp
    # through the normal API is exactly what that function's own
    # lockout guard refuses -- this test needs the resulting state
    # (a disabled SysOp, zero *active* ones) to exist regardless of how
    # it came about, to confirm run()'s own check treats it correctly.
    db.connection.execute("UPDATE users SET disabled_at = ? WHERE id = ?", ("2026-01-01T00:00:00+00:00", sysop.id))
    db.connection.commit()
    db.close()

    async def scenario():
        with pytest.raises(StartupError, match="no SysOp-level account"):
            await run(config)

    asyncio.run(scenario())


def test_a_pending_approval_sysop_does_not_count_and_still_raises_startup_error(tmp_path):
    """GitHub issue #44: a self-registered account sitting at SysOp
    level while still `pending_approval` can't actually log in through
    any auth path, so it must not satisfy the startup guard any more
    than a disabled one does (see the sibling
    `test_a_disabled_sysop_does_not_count...` above)."""
    config = _config(tmp_path, seed_sysop=False)
    db = Database(config.db_path)
    create_user(
        db, "pending", password="hunter2", user_level=SYSOP_LEVEL, pending_approval=True
    )
    db.close()

    async def scenario():
        with pytest.raises(StartupError, match="no SysOp-level account"):
            await run(config)

    asyncio.run(scenario())


# -- partial-start failure cleanup --------------------------------------------


def test_partial_start_failure_stops_already_started_listeners(tmp_path):
    """Telnet and web both enabled; web's port is already occupied by
    another socket, so its start() fails. Telnet, which starts first,
    must be stopped again rather than left running."""

    async def scenario():
        # Occupy a port so the web listener's bind fails.
        blocker = await asyncio.start_server(lambda r, w: None, "127.0.0.1", port(12397))
        try:
            config = _config(
                tmp_path,
                telnet=TransportConfig(True, "127.0.0.1", port(12396)),
                web=TransportConfig(True, "127.0.0.1", port(12397)),
            )
            with pytest.raises(StartupError, match="web listener failed to start"):
                await run(config)

            # Telnet must have been stopped again, not left running.
            with pytest.raises((ConnectionRefusedError, OSError)):
                await asyncio.open_connection("127.0.0.1", port(12396))
        finally:
            blocker.close()
            await blocker.wait_closed()

    asyncio.run(scenario())


def test_no_listener_started_raises_startup_error(tmp_path, monkeypatch):
    """Every enabled transport unavailable (here: SSH configured but
    asyncssh 'not installed') must fail clearly, not silently run with
    nothing listening."""
    monkeypatch.setitem(sys.modules, "asyncssh", None)

    async def scenario():
        config = _config(
            tmp_path,
            telnet=TransportConfig(False, "127.0.0.1", 0),
            ssh=TransportConfig(True, "127.0.0.1", 0),
            web=TransportConfig(False, "127.0.0.1", 0),
        )
        with pytest.raises(StartupError, match="no interactive listener actually started"):
            await run(config)

    asyncio.run(scenario())


@pytest.mark.parametrize("broken, said", [
    (None, "asyncssh is not installed (pip install netbbs[ssh])"),
    ('Shared object "libssl.so.3" not found', 'asyncssh can\'t be loaded: '
     'Shared object "libssl.so.3" not found (on NetBSD, set LD_LIBRARY_PATH=/usr/pkg/lib'),
])
def test_ssh_that_cannot_be_loaded_says_why(tmp_path, monkeypatch, caplog, broken, said):
    """Issue #1664: a library path missing on NetBSD read as a missing package."""
    monkeypatch.delitem(sys.modules, "asyncssh", raising=False)
    if broken is None:
        monkeypatch.setitem(sys.modules, "asyncssh", None)
    else:
        (tmp_path / "asyncssh.py").write_text(f"raise ImportError({broken!r})", encoding="utf-8")
        monkeypatch.syspath_prepend(str(tmp_path))
    config = _config(tmp_path, telnet=TransportConfig(False, "127.0.0.1", 0),
                     ssh=TransportConfig(True, "127.0.0.1", 0), web=TransportConfig(False, "127.0.0.1", 0))
    with pytest.raises(StartupError, match="no interactive listener actually started"):
        asyncio.run(run(config))
    assert f"SSH is enabled in configuration but {said}" in caplog.text


def test_ssh_import_failure_other_than_missing_asyncssh_propagates(tmp_path, monkeypatch):
    """asyncssh present but `netbbs.net.ssh` itself fails to import (e.g. an
    asyncssh/cryptography version mismatch) must surface as a real error,
    not get misreported as 'asyncssh is not installed' (regression: a node
    with asyncssh installed saw exactly that misleading message, with the
    actual ImportError silently swallowed)."""
    monkeypatch.setitem(sys.modules, "netbbs.net.ssh", None)

    async def scenario():
        config = _config(
            tmp_path,
            telnet=TransportConfig(False, "127.0.0.1", 0),
            ssh=TransportConfig(True, "127.0.0.1", 0),
            web=TransportConfig(False, "127.0.0.1", 0),
        )
        with pytest.raises(ModuleNotFoundError):
            await run(config)

    asyncio.run(scenario())


def test_startup_failure_still_closes_the_database(tmp_path):
    captured_db_path = tmp_path / "node.db"

    async def scenario():
        blocker = await asyncio.start_server(lambda r, w: None, "127.0.0.1", port(12395))
        try:
            config = _config(
                tmp_path, db_path=captured_db_path, telnet=TransportConfig(True, "127.0.0.1", port(12395))
            )
            with pytest.raises(StartupError, match="telnet listener failed to start"):
                await run(config)
        finally:
            blocker.close()
            await blocker.wait_closed()

    asyncio.run(scenario())

    conn = sqlite3.connect(str(captured_db_path))
    try:
        conn.execute("SELECT 1")
    finally:
        conn.close()


# -- daybreak task failure resilience (GitHub issue #48) --------------------


def test_failed_daybreak_task_is_logged(tmp_path, monkeypatch, caplog):
    """An unexpected exception in the daybreak announcer must be
    observed (logged), not silently leave the feature dead with no
    trace -- the original defect this issue reports."""

    async def failing_announcer(db, hub):
        raise RuntimeError("boom")

    monkeypatch.setattr("netbbs.__main__.run_daybreak_announcer", failing_announcer)

    async def scenario():
        config = _config(tmp_path)
        shutdown_event = asyncio.Event()
        task = asyncio.create_task(run(config, shutdown_event=shutdown_event))
        await asyncio.sleep(0.1)
        shutdown_event.set()
        await task

    with caplog.at_level(logging.ERROR, logger="netbbs.__main__"):
        asyncio.run(scenario())

    assert any(
        "daybreak announcer task failed" in record.message and record.exc_info
        for record in caplog.records
    )


def test_failed_daybreak_task_does_not_prevent_listener_and_db_cleanup(tmp_path, monkeypatch):
    """The core defect: awaiting an already-failed (non-cancelled) task
    in the shutdown `finally` block used to re-raise its exception and
    skip stopping listeners / closing the database entirely."""

    async def failing_announcer(db, hub):
        raise RuntimeError("boom")

    monkeypatch.setattr("netbbs.__main__.run_daybreak_announcer", failing_announcer)

    captured_db_path = tmp_path / "node.db"

    async def scenario():
        config = _config(
            tmp_path, db_path=captured_db_path, telnet=TransportConfig(True, "127.0.0.1", port(12394))
        )
        shutdown_event = asyncio.Event()
        task = asyncio.create_task(run(config, shutdown_event=shutdown_event))
        reader, writer = await _open_connection_when_ready("127.0.0.1", port(12394))
        writer.close()
        await writer.wait_closed()

        shutdown_event.set()
        # Must return cleanly -- not re-raise the daybreak task's
        # RuntimeError -- and must actually finish stopping listeners
        # and closing the database before doing so.
        await asyncio.wait_for(task, timeout=5.0)

        with pytest.raises((ConnectionRefusedError, OSError)):
            await asyncio.open_connection("127.0.0.1", port(12394))

    asyncio.run(scenario())

    conn = sqlite3.connect(str(captured_db_path))
    try:
        conn.execute("SELECT 1")
    finally:
        conn.close()


def test_daybreak_task_cancellation_on_normal_shutdown_is_unaffected(tmp_path):
    """Sibling coverage for the untouched, already-correct path: a
    daybreak task that's still happily sleeping when shutdown happens
    is cancelled cleanly, same as before this fix."""
    asyncio.run(_run_until_ready_then_shut_down(_config(tmp_path)))


# -- signal handling -----------------------------------------------------


def test_signal_handler_registration_triggers_shutdown_event():
    """
    Sends a real signal via `signal.raise_signal` -- a genuine C-level
    `raise()`, not a manual Python-level invocation -- and confirms
    `shutdown_event` ends up set, regardless of which branch
    `_install_signal_handlers` actually took to get there.

    That "regardless of which branch" is the point, and the reason this
    version replaced an earlier one: on POSIX, `_install_signal_handlers`
    uses `loop.add_signal_handler`, which installs asyncio's own
    low-level no-op C handler and dispatches the real callback later via
    an internal self-pipe -- `signal.getsignal(SIGTERM)` in that case
    returns *asyncio's* placeholder, not this module's `_request_shutdown`,
    so manually invoking whatever `getsignal` returns (the previous
    version of this test) silently tested the wrong thing and always
    passed vacuously on Windows (where the `signal.signal` fallback
    really is installed directly) while doing nothing useful on real
    POSIX targets -- caught by an actual NetBSD pytest run, not by
    reasoning about it, which is exactly the "actually run it" lesson
    CLAUDE.md already calls out elsewhere in this project's history.

    `signal.raise_signal` was chosen over `os.kill(os.getpid(), sig)`
    specifically because `os.kill` with a real (non-zero) pid on Windows
    calls `TerminateProcess` instead of delivering a real, Python-
    handleable signal (confirmed by hand in this project's Windows dev
    sandbox) -- it would kill the test process outright rather than
    exercise the fallback branch. `raise_signal` goes through the actual
    C-level signal-raising mechanism on both platforms, so it correctly
    reaches whichever dispatch mechanism is actually installed.
    """
    shutdown_event = asyncio.Event()

    async def scenario():
        loop = asyncio.get_running_loop()
        _install_signal_handlers(
            loop,
            shutdown_event=shutdown_event,
            session_registry=ActiveSessionRegistry(),
            maintenance=MaintenanceMode(),
            shutdown_scheduler=SequenceScheduler(),
            # A tiny delay, not 0 -- confirms the graceful/SIGTERM path's
            # `asyncio.sleep` actually runs (not skipped entirely) without
            # this test waiting anywhere near the real default.
            graceful_delay_seconds=0.01,
        )
        signal.raise_signal(signal.SIGTERM)
        await asyncio.wait_for(shutdown_event.wait(), timeout=2.0)

    asyncio.run(scenario())


def test_signal_triggered_shutdown_is_registered_as_non_cancellable():
    """Issue #108, closing the loop end to end: a real raised SIGTERM,
    through the actual `_install_signal_handlers` dispatch (not a
    hand-constructed `SequenceScheduler.schedule()` call, which
    `test_shutdown.py`'s own unit tests already cover), must show up
    tracked as non-cancellable -- and `cancel()` must actually refuse
    it, exactly as `netbbs.net.admin_sessions._shutdown_screen` relies on."""
    shutdown_event = asyncio.Event()
    shutdown_scheduler = SequenceScheduler()

    class _Connected:
        pinned_notice_hook = None
        node_name_gradient = None

        async def write(self, text: str = "") -> None:
            pass

        async def write_line(self, text: str = "") -> None:
            pass

    async def _stay_connected(registry: ActiveSessionRegistry) -> None:
        registry.enter(_Connected())
        await asyncio.Event().wait()

    async def scenario():
        loop = asyncio.get_running_loop()
        # Someone must be connected: with nobody on, a graceful shutdown no
        # longer waits (issue #845), and there would be nothing to observe.
        registry = ActiveSessionRegistry()
        connected = asyncio.create_task(_stay_connected(registry))
        await asyncio.sleep(0)
        _install_signal_handlers(
            loop,
            shutdown_event=shutdown_event,
            session_registry=registry,
            maintenance=MaintenanceMode(),
            shutdown_scheduler=shutdown_scheduler,
            # Long enough that every assertion below runs well before
            # the countdown would actually fire and disconnect anything.
            graceful_delay_seconds=5.0,
        )
        signal.raise_signal(signal.SIGTERM)
        for _ in range(50):
            if shutdown_scheduler.is_scheduled():
                break
            await asyncio.sleep(0.01)

        assert shutdown_scheduler.is_scheduled() is True
        assert shutdown_scheduler.source() == "sigterm"
        assert shutdown_scheduler.is_cancellable() is False

        original_task = shutdown_scheduler._current.task
        assert shutdown_scheduler.cancel() is False  # refused -- the actual enforcement point
        assert shutdown_scheduler.is_scheduled() is True

        # schedule() itself stays unconditional regardless of the
        # outgoing sequence's own cancellability (see its own
        # docstring) -- used here only to tear the real signal-
        # triggered task down cleanly instead of waiting out the full
        # 5s countdown.
        replacement = asyncio.create_task(asyncio.Event().wait())
        shutdown_scheduler.schedule(replacement, deadline=loop.time() + 60.0, message=None)
        await asyncio.gather(original_task, return_exceptions=True)
        replacement.cancel()
        await asyncio.gather(replacement, return_exceptions=True)
        connected.cancel()
        await asyncio.gather(connected, return_exceptions=True)

    asyncio.run(scenario())


def test_default_log_file_rotates_instead_of_growing_without_bound(tmp_path):
    """Issue #114: the default `netbbs.log` (issue #98) must be
    self-bounding. `_create_log_file_handler` is exercised directly with
    a deliberately tiny `maxBytes` override -- proving the rotation
    wiring itself is correct doesn't require ever writing a real
    multi-megabyte file."""
    log_path = tmp_path / "netbbs.log"
    handler = _create_log_file_handler(log_path)
    handler.maxBytes = 200  # tiny, so a handful of records force a rollover
    handler.backupCount = 2

    logger = logging.getLogger("test_default_log_file_rotates_instead_of_growing_without_bound")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        for i in range(50):
            logger.info("padding line %d to exceed the tiny rollover threshold", i)
    finally:
        logger.removeHandler(handler)
        handler.close()

    assert log_path.exists()
    rotated = sorted(tmp_path.glob("netbbs.log.*"))
    assert rotated, "expected at least one rotated backup file"
    assert len(rotated) <= 2, "backupCount=2 must cap the number of retained backups"


# -- reliable-node onboarding (design doc §16, issue #219) --------------------


def test_link_enabled_with_placeholder_display_name_raises_startup_error(tmp_path):
    """Decision 6, enforced at the real startup boundary: Link on plus
    the shipped placeholder name is refused with a StartupError naming
    the fix, before any listener binds."""
    config = _config(
        tmp_path,
        telnet=TransportConfig(True, "127.0.0.1", 0),
        link=LinkConfig(enabled=True, host="127.0.0.1", port=0),
    )
    db = Database(config.db_path)
    set_node_display_name(db, "NetBBS")  # back to the placeholder
    db.close()

    async def scenario():
        with pytest.raises(StartupError, match="placeholder 'NetBBS'"):
            await run(config, shutdown_event=asyncio.Event())

    asyncio.run(scenario())


def test_link_enabled_with_a_legacy_invalid_display_name_raises_startup_error(tmp_path):
    """A name persisted before setter validation existed never went
    through it. Link would sign and advertise it while every updated
    peer refuses the claim -- so it is refused here, naming the fix."""
    config = _config(
        tmp_path,
        telnet=TransportConfig(True, "127.0.0.1", 0),
        link=LinkConfig(enabled=True, host="127.0.0.1", port=0),
    )
    db = Database(config.db_path)
    set_config(db, "node_display_name", "Legacy · Node")  # bypasses today's setter, as an old release did
    db.close()

    async def scenario():
        with pytest.raises(StartupError, match="cannot be advertised"):
            await run(config, shutdown_event=asyncio.Event())

    asyncio.run(scenario())


def test_link_enabled_canonicalizes_a_legacy_display_name_in_place(tmp_path):
    """A persisted name that only needs its Unicode form fixed is
    migrated rather than refused, so an upgrade never strands a node."""
    config = _config(
        tmp_path,
        telnet=TransportConfig(True, "127.0.0.1", 0),
        # Issue #536: an explicit realtime port. `effective_realtime_port`
        # derives one as `port + 1000`, so `port=0` lands on exactly 1000 --
        # which an unprivileged process cannot bind on a POSIX host. The
        # listener then failed to start before this test reached what it is
        # actually about; it only passed on Windows, which has no
        # privileged-port rule.
        link=LinkConfig(enabled=True, host="127.0.0.1", port=0, realtime_port=0),
    )
    db = Database(config.db_path)
    set_config(db, "node_display_name", "Cafe\u0301 Node")
    db.close()

    asyncio.run(_run_until_ready_then_shut_down(config))

    db = Database(config.db_path)
    assert get_node_display_name(db) == "Caf\u00e9 Node"
    db.close()


def test_placeholder_display_name_is_fine_for_a_local_only_node(tmp_path):
    """The gate is about Link participation, not local operation: a node
    with Link off starts normally under the placeholder name."""
    config = _config(tmp_path, link=LinkConfig(enabled=False))
    db = Database(config.db_path)
    set_node_display_name(db, "NetBBS")
    db.close()
    asyncio.run(_run_until_ready_then_shut_down(config))


def _link_listener_started(caplog) -> bool:
    return any("NetBBS Link listening on" in record.getMessage() for record in caplog.records)


def test_silent_link_config_with_accepted_participation_starts_link(tmp_path, caplog):
    """A config that never mentions [link] enabled, plus a SysOp who
    accepted reliable-node participation, runs Link -- the frictionless
    path the design describes, with no TOML edit."""
    # A real port: run() re-validates the Link block once a silent config
    # resolves to enabled, and 0 is not a valid configured port.
    config = _config(tmp_path, link=LinkConfig(host="127.0.0.1", port=port(12420)))
    assert config.link.enabled is None
    db = Database(config.db_path)
    set_participation(db, Participation.ACCEPTED)
    db.close()
    with caplog.at_level(logging.INFO, logger="netbbs.__main__"):
        asyncio.run(_run_until_ready_then_shut_down(config))
    assert _link_listener_started(caplog)
    assert any("participation decision" in r.getMessage() for r in caplog.records)


def test_silent_link_config_without_acceptance_leaves_link_off(tmp_path, caplog):
    config = _config(tmp_path, link=LinkConfig(host="127.0.0.1", port=0))
    with caplog.at_level(logging.INFO, logger="netbbs.__main__"):
        asyncio.run(_run_until_ready_then_shut_down(config))
    assert not _link_listener_started(caplog)


def test_silent_config_resolved_to_enabled_still_validates_the_link_block(tmp_path):
    """Code review (PR #267): the Link checks skipped at config-load time
    for a silent config run at startup once participation enables Link."""
    config = _config(tmp_path, link=LinkConfig(host="127.0.0.1", port=port(12423), sync_interval_seconds=0))
    db = Database(config.db_path)
    set_participation(db, Participation.ACCEPTED)
    db.close()

    async def scenario():
        with pytest.raises(StartupError, match="sync_interval_seconds"):
            await run(config, shutdown_event=asyncio.Event())

    asyncio.run(scenario())


def test_silent_config_full_peer_via_participation_gets_the_full_peer_warning(tmp_path, caplog):
    """Code review (PR #267): insecure-binding warnings are logged after the
    tri-state is resolved, so a participation-enabled full peer is warned
    exactly like an explicitly configured one."""
    config = _config(
        tmp_path,
        link=LinkConfig(host="127.0.0.1", port=port(12422), outgoing_only=False, advertised_host="203.0.113.5"),
    )
    db = Database(config.db_path)
    set_participation(db, Participation.ACCEPTED)
    db.close()
    with caplog.at_level(logging.WARNING, logger="netbbs.__main__"):
        asyncio.run(_run_until_ready_then_shut_down(config))
    assert any("configured as a full peer" in r.getMessage() for r in caplog.records)


def test_explicit_link_disabled_wins_over_accepted_participation(tmp_path, caplog):
    """An operator's explicit `enabled = false` is never overridden by a
    console answer."""
    config = _config(tmp_path, link=LinkConfig(enabled=False, host="127.0.0.1", port=0))
    db = Database(config.db_path)
    set_participation(db, Participation.ACCEPTED)
    db.close()
    with caplog.at_level(logging.INFO, logger="netbbs.__main__"):
        asyncio.run(_run_until_ready_then_shut_down(config))
    assert not _link_listener_started(caplog)


# -- the configured managed-DNS service address (issue #583) -----------------


def test_run_mirrors_a_configured_managed_dns_service_url_into_the_database(tmp_path):
    """The only path by which an operator's `[managed_dns] service_url`
    reaches `netbbs.managed_dns.state`, which every other part of the
    feature -- the updater, the opt-in continuation, the SysOp console's
    DNS screen -- reads it from. Before #583 nothing in the installed
    package wrote that key at all."""
    config = _config(
        tmp_path,
        telnet=TransportConfig(True, "127.0.0.1", port(12441)),
        managed_dns=ManagedDnsConfig(service_url="http://127.0.0.1:8099"),
    )

    asyncio.run(_run_until_ready_then_shut_down(config))

    db = Database(config.db_path)
    assert get_service_url(db) == "http://127.0.0.1:8099"
    db.close()


def test_run_records_the_nodes_listener_ports_for_the_dns_screen(tmp_path):
    """Issue #603: the SysOp console's DNS screen states the standard-
    ports convention against this node's own listeners, and cannot reach
    `config` -- so startup records them, a disabled transport as no
    port, `[web] public_url` alongside."""
    config = _config(
        tmp_path,
        telnet=TransportConfig(True, "127.0.0.1", port(12443)),
        ssh=TransportConfig(False, "127.0.0.1", 2222),
        web=TransportConfig(False, "127.0.0.1", 8080, public_url="https://board.example"),
    )

    asyncio.run(_run_until_ready_then_shut_down(config))

    db = Database(config.db_path)
    facts = get_local_listeners(db)
    assert facts.telnet_port == port(12443)
    assert facts.ssh_port is None
    assert facts.web_port is None
    assert facts.web_public_url == "https://board.example"
    db.close()


def test_run_mirrors_the_managed_dns_admin_token_and_clears_it_when_removed(tmp_path):
    """Design doc §16 Decision 4: the token travels like `service_url`,
    absence included, so taking it out of the config file withdraws the
    administration screen on the next start."""
    configured = _config(
        tmp_path,
        telnet=TransportConfig(True, "127.0.0.1", port(12444)),
        managed_dns=ManagedDnsConfig(service_url="http://127.0.0.1:8099", admin_token="s3cret"),
    )
    asyncio.run(_run_until_ready_then_shut_down(configured))
    db = Database(configured.db_path)
    assert get_admin_token(db) == "s3cret"
    db.close()

    plain = _config(tmp_path, seed_sysop=False, telnet=TransportConfig(True, "127.0.0.1", port(12444)))
    asyncio.run(_run_until_ready_then_shut_down(plain))
    db = Database(plain.db_path)
    assert get_admin_token(db) is None
    db.close()


def test_run_clears_a_managed_dns_service_url_the_operator_removed(tmp_path):
    """Written unconditionally, absence included: a node whose operator
    takes the setting back out returns to the shipped default on the
    next startup rather than staying pinned to an address it was told
    about once."""
    configured = _config(
        tmp_path,
        telnet=TransportConfig(True, "127.0.0.1", port(12442)),
        managed_dns=ManagedDnsConfig(service_url="http://127.0.0.1:8099"),
    )
    asyncio.run(_run_until_ready_then_shut_down(configured))

    plain = _config(tmp_path, seed_sysop=False, telnet=TransportConfig(True, "127.0.0.1", port(12442)))
    asyncio.run(_run_until_ready_then_shut_down(plain))

    db = Database(plain.db_path)
    # Back on the shipped address, not pinned to the override the
    # previous start was told about.
    from netbbs.managed_dns.state import DEFAULT_SERVICE_URL

    assert get_service_url(db) == DEFAULT_SERVICE_URL
    assert get_service_url(db) != "http://127.0.0.1:8099"
    db.close()


def test_the_suite_cannot_reach_the_live_reliable_node(tmp_path):
    """Issue #714: a node with participation accepted dials the shipped
    roster. In the suite that name must not resolve, or every run registers
    a fake peer on the production seed."""
    import socket as socket_module

    from netbbs.link.reliable_nodes import FALLBACK_RELIABLE_NODES

    host = FALLBACK_RELIABLE_NODES[0].url.split("//", 1)[1].split(":", 1)[0]
    with pytest.raises(socket_module.gaierror, match="must not reach real hosts"):
        socket_module.getaddrinfo(host, 7862)
    assert socket_module.getaddrinfo("127.0.0.1", 7862)


def test_the_suite_ignores_proxies_that_would_route_around_the_name_check():
    """Codex review of #715: with a proxy in the environment, a client
    resolves only the proxy and asks it for the real hostname."""
    import os
    import urllib.request

    assert not any(os.environ.get(name) for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"))
    assert urllib.request.getproxies().get("https") is None


def test_startup_log_explains_a_loopback_listener_and_a_utc_clock(tmp_path, caplog):
    """Issue #834: two first-day surprises the log now names. Telnet enabled on
    its loopback default refused every outside caller without a word (F022),
    and the clock ran in UTC with nothing saying so (F016)."""
    from netbbs.timeutil import set_display_timezone

    config = _config(tmp_path, telnet=TransportConfig(True, "127.0.0.1", port(12445)))
    with caplog.at_level(logging.INFO, logger="netbbs.__main__"):
        asyncio.run(_run_until_ready_then_shut_down(config))
    messages = [record.getMessage() for record in caplog.records]
    assert any(m.startswith("Telnet listens on 127.0.0.1:") for m in messages)
    assert any(m.startswith("Times are shown in UTC because no timezone is set.") for m in messages)

    seed = Database(config.db_path)
    set_display_timezone(seed, "Europe/Berlin")
    seed.close()
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="netbbs.__main__"):
        asyncio.run(_run_until_ready_then_shut_down(config))
    assert not any("shown in UTC" in record.getMessage() for record in caplog.records)
