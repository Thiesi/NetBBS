"""Received network files survive a stop, a crash and one another's defects
(issue #1621; design doc §6.8, §6.11). The hub is this package's own
answering session on a loopback socket."""

from __future__ import annotations

import asyncio
import os
import contextlib
import datetime
import socket
from dataclasses import replace

import pytest

from netbbs import inbound_spool
from netbbs.auth.users import SYSOP_LEVEL, create_user
from netbbs.backup import create_backup, restore_backup
from netbbs.boards.boards import create_board
from netbbs.config import set_config
from netbbs.ftn import exchange, queue, tosser
from netbbs.ftn import listener as listener_module
from netbbs.ftn import mailer as mailer_module
from netbbs.ftn.address import FtnAddress
from netbbs.ftn.binkp import OutgoingFile, SystemInfo, run_session
from netbbs.ftn.bundle import build_bundle
from netbbs.ftn.listener import FtnListener
from netbbs.ftn.mailer import FtnMailer
from netbbs.ftn.message import FtnMessage, encode_message
from netbbs.ftn.networks import FtnNetwork, delete_network, get_network, save_network, set_board_area
from netbbs.ftn.packet import PacketHeader, build_packet
from netbbs.link.node_identity import bootstrap_node_identity
from netbbs.qwk.packet import Conference, PacketInfo, PacketMessage
from netbbs.qwk.packet import build_packet as build_qwk
from netbbs.qwknet import exchange as qwknet_exchange
from netbbs.qwknet import mailer as qwknet_mailer
from netbbs.qwknet.networks import QwknetNetwork, map_conference
from netbbs.qwknet.networks import get_network as get_qwknet
from netbbs.qwknet.networks import save_network as save_qwknet
from netbbs.qwknet.transport import CallOutcome
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane

NODE = FtnAddress(21, 1, 199)
HUB = FtnAddress(21, 1, 100)
WHEN = datetime.datetime(2026, 10, 7, 9, 0)


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "node.db")
    yield database
    database.close()


@pytest.fixture
def sysop(db):
    return create_user(db, "sysop", password="hunter2", user_level=SYSOP_LEVEL)


@pytest.fixture
def network(db, sysop):
    network = save_network(db, FtnNetwork(
        name="fsxNet", domain="fsxnet", our_address=NODE, uplink_address=HUB, uplink_host="127.0.0.1",
        session_password="SECRET", enabled=True))
    set_board_area(db, create_board(db, "general", creator=sysop), network.id, "FSX_GEN")
    return network


@pytest.fixture
def qwknet(db, sysop):
    network = save_qwknet(db, QwknetNetwork(name="DOVE", our_id="RELINK", hub_id="VERT", host="127.0.0.1", port=1,
                                            transport="http", password="x", enabled=True))
    map_conference(db, create_board(db, "dove", creator=sysop), network.id, 2001)
    return network


def packet(*subjects: str, bad: str | None = None, area: str = "FSX_GEN") -> bytes:
    """A hub's packet with one message per subject; `bad` gets a SEEN-BY
    line holding a digit-like byte no number has."""
    messages = []
    for index, subject in enumerate(subjects, start=1):
        packed = encode_message(FtnMessage(
            to_name="All", from_name="Hub", subject=subject, body="hello", area=area, date=WHEN,
            kludges=[("MSGID", f"21:1/100 {abs(hash(subject)) % 2**32:08x}")], origin="Hub (21:1/100)",
            orig_net=1, orig_node=100, dest_net=1, dest_node=199))
        messages.append(replace(packed, text=packed.text + b"SEEN-BY: 1/100 \xfd\r") if subject == bad else packed)
    return build_packet(PacketHeader(orig=HUB, dest=NODE, created=None), messages)


def subjects(db) -> list[str]:
    return sorted(row["subject"] for row in db.connection.execute("SELECT subject FROM posts"))


def spooled(db, owner="ftn") -> list:
    directory = inbound_spool.spool_dir(db, owner)
    return sorted(directory.iterdir()) if directory.is_dir() else []


async def with_hub(db, network, files, test):
    """Run `test(mailer, network)` against a hub offering `files`; returns
    `(its result, the names the hub was told had arrived)`."""
    told: list[str] = []

    async def handle(reader, writer):
        try:
            result = await run_session(
                reader, writer, originating=False, our_addresses=[HUB], system=SystemInfo("Hub", "hubop"),
                password_for=lambda addresses: "SECRET", outgoing_for=lambda addresses, secure: list(files), timeout=5)
        except Exception as exc:  # noqa: BLE001 -- what it managed to send is on the error
            result = getattr(exc, "result", None)
        finally:
            writer.close()
        told.extend(result.sent if result is not None else [])

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    network = save_network(db, replace(network, uplink_port=server.sockets[0].getsockname()[1]))
    lane = DatabaseLane(db.path)
    mailer = FtnMailer(lane)
    try:
        return await test(mailer, network), told
    finally:
        await mailer.close()
        lane.close()
        server.close()
        await server.wait_closed()


async def restart(db) -> None:
    """The next start of the node, without a call: only what was left over."""
    lane = DatabaseLane(db.path)
    try:
        await exchange.resume_inbound(lane, inbound_spool.leftovers(await lane.run(inbound_spool.spool_dir, "ftn")))
    finally:
        lane.close()


# --- stopping right after the acknowledgement ------------------------------------------


def test_a_shutdown_right_after_the_acknowledgement_loses_nothing(db, network, monkeypatch):
    """The mailer is closed, as `NetBBS` stopping does, while the received
    packet still waits to be tossed."""
    reached = asyncio.Event()

    async def never(*args, **kwargs):
        reached.set()
        await asyncio.Event().wait()

    async def stop(mailer, network):
        monkeypatch.setattr(mailer_module, "toss_received", never)
        await mailer.start()
        await asyncio.wait_for(reached.wait(), 10)
        await mailer.close()

    _, told = asyncio.run(with_hub(db, network, [OutgoingFile("0000abcd.pkt", packet("One", "Two"))], stop))
    assert told == ["0000abcd.pkt"]
    assert subjects(db) == [] and len(spooled(db)) == 1

    asyncio.run(restart(db))
    assert subjects(db) == ["One", "Two"]
    assert spooled(db) == []


def test_a_hard_stop_before_the_file_is_settled_posts_nothing_twice(db, network, monkeypatch):
    """The process dies after the packet was tossed and before its spooled
    copy went: the next start tosses it again, and every message is a
    duplicate."""
    async def call(mailer, network):
        monkeypatch.setattr(exchange, "settle", lambda path: None)
        return await mailer.poll(network)

    asyncio.run(with_hub(db, network, [OutgoingFile("0000abcd.pkt", packet("One", "Two"))], call))
    assert subjects(db) == ["One", "Two"] and len(spooled(db)) == 1

    monkeypatch.undo()
    asyncio.run(restart(db))
    assert subjects(db) == ["One", "Two"]
    assert spooled(db) == [] and queue.list_held(db) == []


def test_the_mailer_tosses_leftovers_when_it_starts(db, network):
    network = save_network(db, replace(network, enabled=False))  # so there is nothing to call
    directory = inbound_spool.spool_dir(db, "ftn")
    inbound_spool.keep(directory, {
        "session": "s", "network": network.id, "network_name": "fsxNet", "link": None, "secure": True,
        "remote": [str(HUB)], "sent": [], "name": "0000abcd.pkt"}, packet("One"))
    (directory / "half.part").write_bytes(b"{")  # never acknowledged

    async def run():
        lane = DatabaseLane(db.path)
        mailer = FtnMailer(lane)
        try:
            await mailer.start()
            for _ in range(500):
                if not spooled(db):
                    return
                await asyncio.sleep(0.02)
        finally:
            await mailer.close()
            lane.close()

    asyncio.run(run())
    assert subjects(db) == ["One"] and spooled(db) == []


def test_a_file_that_cannot_be_kept_is_not_acknowledged(db, network, monkeypatch):
    async def call(mailer, network):
        monkeypatch.setattr(inbound_spool, "MAX_SPOOL_BYTES", 10)
        return await mailer.poll(network)

    status, told = asyncio.run(with_hub(db, network, [OutgoingFile("0000abcd.pkt", packet("One"))], call))
    assert told == [] and subjects(db) == []
    assert "could not be kept here" in status.last_error


def test_an_answered_call_keeps_its_files_too(db, network, monkeypatch):
    seen = []

    async def note(lane, network, result, *, link=None):
        seen.extend((item.name, item.spooled.exists()) for item in result.received)
        return tosser.TossResult()

    monkeypatch.setattr(listener_module, "toss_received", note)

    async def run():
        lane = DatabaseLane(db.path)
        listener = FtnListener(lane)
        try:
            await listener.reconcile()
            reader, writer = await asyncio.open_connection(*listener.listening_on)
            await run_session(reader, writer, originating=True, our_addresses=[HUB], system=SystemInfo("Hub", "op"),
                              password="SECRET", outgoing=[OutgoingFile("0000abcd.pkt", packet("One"))], timeout=5)
            writer.close()
            for _ in range(500):
                if seen:
                    return
                await asyncio.sleep(0.02)
        finally:
            await listener.close()
            lane.close()

    save_network(db, replace(network, answers_calls=True))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        set_config(db, listener_module.PORT_CONFIG_KEY, str(probe.getsockname()[1]))
    set_config(db, listener_module.HOST_CONFIG_KEY, "127.0.0.1")
    asyncio.run(run())
    assert seen == [("0000abcd.pkt", True)]
    asyncio.run(restart(db))
    assert subjects(db) == ["One"]  # the caller had proven to be the uplink


def test_an_unproven_callers_leftover_is_still_held(db, network):
    inbound_spool.keep(inbound_spool.spool_dir(db, "ftn"), {
        "session": "s", "network": network.id, "network_name": "fsxNet", "link": None, "secure": False,
        "remote": ["21:1/7"], "sent": [], "name": "0000abcd.pkt"}, packet("One"))
    asyncio.run(restart(db))
    assert subjects(db) == []
    assert [held.file_name for held in queue.list_held(db)] == ["0000abcd.pkt"]


def test_a_leftover_of_a_removed_network_is_held_not_given_to_its_successor(db, network):
    inbound_spool.keep(inbound_spool.spool_dir(db, "ftn"), {
        "session": "s", "network": network.id, "network_name": "fsxNet", "link": None, "secure": True,
        "remote": [str(HUB)], "sent": [], "name": "0000abcd.pkt"}, packet("One"))
    delete_network(db, network.id)
    successor = save_network(db, FtnNetwork(name="other", domain="other", our_address=NODE, uplink_address=HUB,
                                            uplink_host="127.0.0.1", session_password="SECRET", enabled=True))
    assert successor.id == network.id  # SQLite gives the number out again
    asyncio.run(restart(db))
    (held,) = queue.list_held(db)
    assert held.network_id is None and "removed" in held.reason and spooled(db) == []


def test_a_backup_takes_received_files_along(db, network, tmp_path, monkeypatch):
    monkeypatch.setenv("VOIDRUNNER_SAVE_DIR", str(tmp_path / "voidrunner"))
    inbound_spool.keep(inbound_spool.spool_dir(db, "ftn"), {
        "session": "s", "network": network.id, "network_name": "fsxNet", "link": None, "secure": True,
        "remote": [str(HUB)], "sent": [], "name": "0000abcd.pkt"}, packet("One"))
    bootstrap_node_identity("n").save(tmp_path / "identity")
    create_backup(db_path=db.path, identity_dir=tmp_path / "identity", destination=tmp_path / "backup")
    restore_backup(source=tmp_path / "backup", db_path=tmp_path / "new" / "node.db",
                   identity_dir=tmp_path / "new" / "identity")
    restored = Database(tmp_path / "new" / "node.db")
    try:
        asyncio.run(restart(restored))
        assert subjects(restored) == ["One"]
    finally:
        restored.close()


# --- one bad item costs only itself ------------------------------------------------------


@pytest.mark.parametrize("damage", ["encrypted", "corrupt"])
def test_a_damaged_bundle_is_held_and_the_sessions_other_files_are_tossed(db, network, damage):
    bundle = bytearray(build_bundle([("a.pkt", packet("Lost") * 5)]))
    if damage == "encrypted":
        bundle[6] |= 1
        bundle[bundle.find(b"PK\x01\x02") + 8] |= 1
    else:
        bundle[35:47] = b"\xff" * 12

    async def call(mailer, network):
        return await mailer.poll(network)

    asyncio.run(with_hub(db, network, [OutgoingFile("00020063.we0", bytes(bundle)),
                                       OutgoingFile("0000abcd.pkt", packet("One"))], call))
    assert subjects(db) == ["One"]
    assert [held.file_name for held in queue.list_held(db)] == ["00020063.we0"]


def test_an_unforeseen_error_holds_that_file_and_the_next_is_tossed(db, network, monkeypatch):
    real = exchange._toss_file

    async def fail_first(lane, network, received, *args, **kwargs):
        if received.name == "bad.pkt":
            raise RuntimeError("a defect")
        await real(lane, network, received, *args, **kwargs)

    monkeypatch.setattr(exchange, "_toss_file", fail_first)

    async def call(mailer, network):
        return await mailer.poll(network)

    status, _ = asyncio.run(with_hub(db, network, [OutgoingFile("bad.pkt", packet("Bad")),
                                                   OutgoingFile("good.pkt", packet("Good"))], call))
    assert subjects(db) == ["Good"] and spooled(db) == []
    (held,) = queue.list_held(db)
    assert held.file_name == "bad.pkt" and "a defect" in held.reason
    assert "1 held" in status.last_summary


def test_of_two_files_sorted_together_only_the_one_not_held_waits(db, network, monkeypatch):
    """A TIC and its file. Holding the TIC twice would list it twice."""
    directory = inbound_spool.spool_dir(db, "ftn")
    items = [exchange.ReceivedFile(name, b"content", inbound_spool.keep(directory, {}, b"content"))
             for name in ("a.tic", "a.zip")]
    real = exchange._hold_file

    def full(db, network_id, remote, name, *rest):
        if name == "a.zip":
            raise OSError("disk full")
        return real(db, network_id, remote, name, *rest)

    monkeypatch.setattr(exchange, "_hold_file", full)
    total = tosser.TossResult()

    async def sort():
        lane = DatabaseLane(db.path)
        try:
            async with exchange._settling(lane, network, str(HUB), items, total):
                raise RuntimeError("a defect")
        finally:
            lane.close()

    asyncio.run(sort())
    assert (total.held, total.lost) == (1, 1)
    assert [held.file_name for held in queue.list_held(db)] == ["a.tic"]
    assert [item.spooled.exists() for item in items] == [False, True]


def test_one_bad_seenby_byte_costs_nothing(db, network):
    tosser.toss_packet(db, network, packet("One", "Two", "Three", bad="One"), secure=True, remote_address=str(HUB),
                       file_name="a.pkt")
    assert subjects(db) == ["One", "Three", "Two"]


def test_a_message_that_cannot_be_tossed_is_held_and_the_rest_go_on(db, network, monkeypatch):
    real = tosser._toss_echomail

    def fail(db, network, message, *args, **kwargs):
        if message.subject == "Two":
            raise RuntimeError("a defect")
        return real(db, network, message, *args, **kwargs)

    monkeypatch.setattr(tosser, "_toss_echomail", fail)
    result = tosser.toss_packet(db, network, packet("One", "Two", "Three"), secure=True, remote_address=str(HUB),
                                file_name="a.pkt")
    assert subjects(db) == ["One", "Three"] and result.held == 1

    # Releasing it fails again: it is still held, once.
    tosser.release_held(db, network, queue.list_held(db)[0].id)
    assert len(queue.list_held(db)) == 1
    monkeypatch.undo()
    tosser.release_held(db, network, queue.list_held(db)[0].id)
    assert subjects(db) == ["One", "Three", "Two"] and queue.list_held(db) == []


def test_releasing_keeps_the_item_when_the_held_store_is_full(db, network, monkeypatch):
    tosser.toss_packet(db, network, packet("One"), secure=False, remote_address=str(HUB), file_name="a.pkt")
    monkeypatch.setattr(queue, "MAX_HELD_PACKETS", 1)
    monkeypatch.setattr(tosser, "_toss_echomail", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("a defect")))
    result = tosser.release_held(db, network, queue.list_held(db)[0].id)
    assert (result.held, result.lost) == (1, 0) and len(queue.list_held(db)) == 1


def test_a_bad_echo_stays_until_it_is_tossed(db, network, sysop, monkeypatch):
    tosser.toss_packet(db, network, packet("One", area="FSX_NEW"), secure=True, remote_address=str(HUB),
                       file_name="a.pkt")
    waiting = queue.bad_echo_ids(db, network.id, "FSX_NEW")
    assert len(waiting) == 1
    assert tosser.retoss_bad_echo(db, network, "FSX_NEW").bad_echo == 1  # still no board
    assert queue.bad_echo_ids(db, network.id, "FSX_NEW") == waiting

    set_board_area(db, create_board(db, "new", creator=sysop), network.id, "FSX_NEW")
    with monkeypatch.context() as patch:
        patch.setattr(tosser, "toss_packet", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("the node stops")))
        with pytest.raises(RuntimeError):
            tosser.retoss_bad_echo(db, network, "FSX_NEW")
    assert queue.bad_echo_ids(db, network.id, "FSX_NEW") == waiting
    assert tosser.retoss_bad_echo(db, network, "FSX_NEW").posts == 1
    assert queue.bad_echo_ids(db, network.id, "FSX_NEW") == []


# --- QWKnet ------------------------------------------------------------------------------


def hub_packet(*numbers: int, conference: int = 2001, **headers) -> bytes:
    """`headers` go on message 2."""
    return build_qwk(PacketInfo("VERT", "V", "RELINK", WHEN), [Conference(0, "Mail"), Conference(2001, "General")], [
        PacketMessage(conference=conference, number=number, when=WHEN, to="All", sender="Joe", subject=f"Msg {number}",
                      body="Hi", headers={"Message-ID": f"<{number}@X>", **(headers if number == 2 else {})})
        for number in numbers])


def qwknet_poll(db, network, call):
    async def run():
        lane = DatabaseLane(db.path)
        mailer = qwknet_mailer.QwknetMailer(lane, call=call)
        try:
            return await mailer.poll(network), mailer._failures.get(network.id, 0)
        finally:
            lane.close()

    return asyncio.run(run())


def delivering(data: bytes):
    async def call(network, rep, toss, *, on_uploaded=None):
        return CallOutcome(received=len(data), toss_summary=await toss(data))

    return call


def test_one_bad_date_does_not_stop_the_network(db, qwknet):
    line, failures = qwknet_poll(db, qwknet, delivering(hub_packet(1, 2, 3, WhenWritten="00010101000000+1400")))
    assert subjects(db) == ["Msg 1", "Msg 2", "Msg 3"]
    assert failures == 0 and "3 posts" in line and spooled(db, "qwknet") == []


def test_a_qwknet_message_that_cannot_be_tossed_is_held_alone(db, qwknet, monkeypatch):
    real = qwknet_exchange._written_at
    monkeypatch.setattr(qwknet_exchange, "_written_at", lambda db, message: (
        (_ for _ in ()).throw(RuntimeError("a defect")) if message.subject == "Msg 2" else real(db, message)))
    result = qwknet_exchange.toss_hub_packet(db, qwknet, hub_packet(1, 2, 3))
    assert subjects(db) == ["Msg 1", "Msg 3"] and result.held == 1

    # Re-tossing leaves it held until it works, and never holds it twice.
    qwknet_exchange.retoss_conference(db, qwknet, 2001)
    assert [group.count for group in qwknet_exchange.list_held(db, qwknet.id)] == [1]
    monkeypatch.undo()
    assert qwknet_exchange.retoss_conference(db, qwknet, 2001).posts == 1
    assert qwknet_exchange.list_held(db, qwknet.id) == []


def test_a_packet_no_reader_foresaw_is_held_whole(db, qwknet, monkeypatch):
    monkeypatch.setattr(qwknet_exchange, "read_packet", lambda data: (_ for _ in ()).throw(KeyError("a defect")))
    assert "packet held" in qwknet_exchange.toss_hub_packet(db, qwknet, b"PK").summary()
    assert [group.conference for group in qwknet_exchange.list_held(db, qwknet.id)] == [None]


def test_every_qwknet_call_stores_its_outcome(db, qwknet):
    async def broken(network, rep, toss, *, on_uploaded=None):
        raise ValueError("nobody foresaw this")

    line, failures = qwknet_poll(db, qwknet, broken)
    stored = get_qwknet(db, qwknet.id)
    assert failures == 1 and "nobody foresaw this" in line
    assert stored.last_poll_outcome == line and stored.last_poll_at


def test_a_fetched_packet_survives_a_stop_before_it_is_tossed(db, qwknet, monkeypatch):
    """Over FTP the hub counts the packet as delivered once it is fetched."""
    data = hub_packet(1, 2)
    with monkeypatch.context() as patch:
        patch.setattr(qwknet_mailer, "toss_hub_packet", lambda *a, **k: (_ for _ in ()).throw(OSError("disk gone")))
        qwknet_poll(db, qwknet, delivering(data))
    assert subjects(db) == [] and len(spooled(db, "qwknet")) == 1
    resume_qwknet(db)
    assert subjects(db) == ["Msg 1", "Msg 2"] and spooled(db, "qwknet") == []


def test_a_packet_from_another_hub_than_the_networks_is_held(db, qwknet, monkeypatch):
    """The hub's ID was changed since, or the number is another network's."""
    with monkeypatch.context() as patch:
        patch.setattr(qwknet_mailer, "toss_hub_packet", lambda *a, **k: (_ for _ in ()).throw(OSError("disk gone")))
        qwknet_poll(db, qwknet, delivering(hub_packet(1)))
    save_qwknet(db, replace(qwknet, name="Other", hub_id="ELSE"))  # as the next network with this number
    resume_qwknet(db)
    assert subjects(db) == [] and spooled(db, "qwknet") == []
    [held] = qwknet_exchange.list_held(db, qwknet.id)
    assert held.conference is None and "made by 'VERT', not by the hub ELSE" in held.reason


def resume_qwknet(db):
    """Start the QWKnet mailer, as after a stop, until its spool is empty."""
    async def start():
        lane = DatabaseLane(db.path)

        async def nothing(network, rep, toss, *, on_uploaded=None):
            return CallOutcome()

        mailer = qwknet_mailer.QwknetMailer(lane, call=nothing)
        try:
            await mailer.start()
            for _ in range(500):
                if not spooled(db, "qwknet"):
                    return
                await asyncio.sleep(0.02)
        finally:
            await mailer.close()
            lane.close()

    asyncio.run(start())


def test_a_file_settled_while_another_is_kept_does_no_harm(tmp_path, monkeypatch):
    """Up to four callers and the tosser share the directory."""
    first = inbound_spool.keep(tmp_path, {"n": 1}, b"first")
    real = os.scandir

    @contextlib.contextmanager
    def scandir(directory):
        with real(directory) as entries:
            listed = list(entries)
        inbound_spool.settle(first)
        yield iter(listed)

    with monkeypatch.context() as patch:
        patch.setattr(inbound_spool.os, "scandir", scandir)
        second = inbound_spool.keep(tmp_path, {"n": 2}, b"second")
    assert inbound_spool.read_content(second) == b"second" and not first.exists()
