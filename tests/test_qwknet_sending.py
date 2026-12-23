"""What a QWK network's messages carry (design doc §6.11): a caller's text
can't change where it comes from (#1632), a backlog goes up in packets the hub
takes (#1633), and text CP437 lacks goes out as UTF-8 (#1634)."""

from __future__ import annotations

import asyncio
import io
import random
import zipfile
from dataclasses import replace

import pytest

from netbbs.auth.users import SYSOP_LEVEL, create_user
from netbbs.boards.boards import create_board
from netbbs.boards.posts import create_labelled_post, create_post
from netbbs.qwk.format import escape_routing_lines, split_kludges
from netbbs.qwknet import exchange
from netbbs.qwknet.exchange import (
    build_node_packet,
    build_uplink_rep,
    list_held,
    queue_post_if_qwknet,
    toss_hub_packet,
    toss_node_rep,
)
from netbbs.qwknet.mailer import QwknetMailer
from netbbs.qwknet.networks import (
    QwknetNetwork,
    QwknetNode,
    get_network,
    map_conference,
    save_network,
    save_node,
)
from netbbs.qwknet.transport import CallOutcome, PacketTooLarge
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane


class System:
    """One BBS on the network, with a sysop and a board on conference 1."""

    def __init__(self, path, **network):
        self.db = Database(path)
        self.sysop = create_user(self.db, "Carrier", password="hunter2", user_level=SYSOP_LEVEL)
        self.board = create_board(self.db, "General", creator=self.sysop)
        self.network = save_network(self.db, QwknetNetwork(name="HomeNet", enabled=True, **network))
        map_conference(self.db, self.board, self.network.id, 1)

    def write(self, body: str, subject: str = "Hello"):
        post = create_post(self.db, self.board, self.sysop, subject, body)
        assert queue_post_if_qwknet(self.db, post, self.board)
        return post

    def posts(self) -> list[tuple[str, str, str]]:
        return [tuple(row) for row in self.db.connection.execute(
            "SELECT author_label, subject, body FROM posts ORDER BY id")]


@pytest.fixture
def node(tmp_path):
    system = System(tmp_path / "node.db", our_id="RELINK", hub_id="HOMEHUB", host="hub.example", password="x")
    yield system
    system.db.close()


@pytest.fixture
def hub(tmp_path):
    system = System(tmp_path / "hub.db", our_id="HOMEHUB", serve_nodes=True)
    system.account = save_node(system.db, QwknetNode(network_id=system.network.id, qwk_id="RELINK"), password_hash="x")
    yield system
    system.db.close()


def upload(node, hub):
    rep = build_uplink_rep(node.db, get_network(node.db, node.network.id))
    return toss_node_rep(hub.db, hub.network, hub.account, rep.data)


def text_of(body: str) -> str:
    return body.split("\n---\n")[0]


# --- origin (#1632) -----------------------------------------------------------------------

FORGERIES = ["@VIA: OTHER\nHi", "@VIA: HOMEHUB\nHi", "@MSGID: <1@X>\n@REPLY: <2@X>\nHi", "\n\n@VIA: OTHER\nHi",
             "@Joe: hello", "Subject: another\nHi", "To: someone\nHi"]


@pytest.mark.parametrize("text", FORGERIES)
def test_a_callers_text_never_changes_where_a_post_comes_from(node, hub, text):
    node.write(text)
    result = upload(node, hub)
    assert (result.posts, result.loops) == (1, 0)
    ((author, subject, body),) = hub.posts()
    assert author == "Carrier (RELINK)" and subject == "Hello"
    assert [line.strip() for line in text_of(body).split("\n") if line] == [line for line in text.split("\n") if line]


@pytest.mark.parametrize("text", FORGERIES)
def test_a_hubs_own_post_arrives_from_the_hub(node, hub, text):
    hub.write(text)
    result = toss_hub_packet(node.db, node.network, build_node_packet(hub.db, hub.network, hub.account))
    assert (result.posts, result.loops) == (1, 0)
    ((author, _subject, body),) = node.posts()
    assert author == "Carrier (HOMEHUB)" and text.strip().split("\n")[-1] in body


def test_no_first_line_of_a_sent_text_looks_like_routing_to_synchronet():
    """Its importer (`qwktomsg.cpp`) skips blank lines, then takes every line
    starting `@`, `To:`, `From:` or `Subject:` out of the text."""
    for text in FORGERIES:
        first = next(line for line in escape_routing_lines(text).split("\n") if line)
        assert not first.startswith(("@", "To:", "From:", "Subject:"))
    for text in ("Hi @VIA: X", "Hi\n@VIA: X", "Together: yes", "", "\n"):
        assert escape_routing_lines(text) == text


def test_with_headers_a_routing_line_counts_only_where_it_repeats_them():
    """Synchronet can write both; an older NetBBS sends a caller's line as is."""
    headers = {"message-id": "<1@VERT>", "sendernetaddr": "OTHER", "whenwritten": "20261007090000+0200  c1e0"}
    lines = ["@VIA: OTHER", "@MSGID: <1@VERT>", "@TZ: c1e0", "", "Hi"]
    assert split_kludges(lines, headers).lines == ["Hi"]
    forged = ["@VIA: ELSE", "Hi"]
    assert split_kludges(forged, headers).lines == forged
    assert split_kludges(["@REPLY: <2@X>", "Hi"], headers).values == {}
    assert split_kludges(forged).values == {"via": "ELSE"}  # no HEADERS.DAT: the line is all there is


# --- upload size (#1633) --------------------------------------------------------------------


def calls(node, limit: int):
    """A hub taking packets up to `limit` bytes: `(run one poll, what it took)`."""
    taken: list[bytes] = []
    offered: list[int] = []

    async def call(network, rep, toss, *, on_uploaded=None):
        outcome = CallOutcome()
        if rep:
            offered.append(len(rep))
            if len(rep) > limit:
                raise PacketTooLarge("the hub answered 413 to the upload packet")
            taken.append(rep)
            await on_uploaded()
            outcome.uploaded = True
        return outcome

    async def poll():
        lane = DatabaseLane(node.db.path)
        try:
            return await mailer(lane).poll(get_network(node.db, node.network.id))
        finally:
            lane.close()

    keeper: list[QwknetMailer] = []

    def mailer(lane):
        if not keeper:
            keeper.append(QwknetMailer(lane, call=call))
        keeper[0]._lane = lane
        return keeper[0]

    return lambda: asyncio.run(poll()), taken, offered


def noise(seed: int, size: int) -> str:
    """Text ZIP can't shrink much."""
    rng = random.Random(seed)
    return "\n".join("".join(rng.choices("abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ+/", k=70))
                     for _ in range(size // 71))


def delivered(hub, taken) -> list[str]:
    for rep in taken:
        assert toss_node_rep(hub.db, hub.network, hub.account, rep).duplicates == 0
    return [subject for _author, subject, _body in hub.posts()]


def test_a_backlog_goes_up_in_order_over_several_calls(node, hub, monkeypatch):
    monkeypatch.setattr("netbbs.qwknet.mailer.MAX_REP_TEXT_BYTES", 100_000)
    subjects = [f"Post {index}" for index in range(12)]
    for index, subject in enumerate(subjects):
        node.write(noise(index, 30_000), subject)
    poll, taken, offered = calls(node, limit=110_000)
    lines = [poll() for _ in range(5)]
    assert lines == ["sent 3; nothing waiting"] * 4 + ["sent nothing; nothing waiting"]
    assert delivered(hub, taken) == subjects


def test_a_hub_with_a_smaller_limit_gets_smaller_packets_in_the_same_call(node, hub):
    subjects = [f"Post {index}" for index in range(8)]
    for index, subject in enumerate(subjects):
        node.write(noise(index, 30_000), subject)
    poll, taken, offered = calls(node, limit=60_000)
    assert poll() == "sent 2; nothing waiting"
    tried = len(offered)
    while poll() != "sent nothing; nothing waiting":
        pass
    assert len(offered) == tried + 3  # what the hub takes is remembered
    assert delivered(hub, taken) == subjects


def test_one_message_the_hub_never_takes_is_held_and_the_rest_go_on(node, hub):
    for index, (subject, size) in enumerate([("One", 500), ("Huge", 60_000), ("Three", 500)]):
        node.write(noise(index, size), subject)
    poll, taken, _offered = calls(node, limit=20_000)
    lines = []
    while not lines or not lines[-1].endswith("sent nothing; nothing waiting"):
        lines.append(poll())
    assert any("1 too large for the hub, held" in line for line in lines)
    assert delivered(hub, taken) == ["One", "Three"]
    (held,) = list_held(node.db, node.network.id)
    assert held.conference is None and "'Huge' by Carrier" in held.reason
    assert len(node.posts()) == 3  # the post stays on its board


# --- UTF-8 (#1634) ----------------------------------------------------------------------------


def members(packet: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(packet)) as archive:
        return {info.filename: archive.read(info) for info in archive.infolist()}


@pytest.mark.parametrize("subject, body", [
    ("☃ 日本語", "Schnee ☃ 日本語 😀\n\nzweite Zeile ã"),
    ("A subject that is longer than twenty-five characters 日本", "plain"),
    ("plain", "ends with an emoji 😀"),
])
def test_emoji_and_other_scripts_survive_both_ways(node, hub, subject, body):
    node.write(body, subject)
    assert upload(node, hub).posts == 1
    hub.write(body, subject)
    toss_hub_packet(node.db, node.network, build_node_packet(hub.db, hub.network, hub.account))
    for author, got_subject, got_body in (hub.posts()[0], node.posts()[1]):
        assert (got_subject, text_of(got_body)) == (subject, body)


def test_text_cp437_can_carry_is_sent_as_before(node):
    node.write("Grüße, café, ░▒▓ π", "Grüße")
    files = members(build_uplink_rep(node.db, node.network).data)
    assert "Grüße, café, ░▒▓ pi".encode("cp437") in files["HOMEHUB.MSG"]
    assert b"Utf8" not in files["HEADERS.DAT"]


def test_a_name_outside_ascii_does_not_mark_cp437_text_as_utf8(node, hub):
    """Synchronet reads a whole message as UTF-8 when a name in HEADERS.DAT is
    valid UTF-8 beyond ASCII, so its text would be garbled."""
    subject = "Größere Überschriften als fünfundzwanzig Zeichen"
    parent = create_labelled_post(node.db, node.board, "Jürgen (ELSE)", "Hi", "Hallo")
    post = create_post(node.db, node.board, node.sysop, subject, "Grüße", parent_post_id=parent.post_id)
    queue_post_if_qwknet(node.db, post, node.board)
    files = members(build_uplink_rep(node.db, node.network).data)
    assert files["HEADERS.DAT"].isascii()
    assert "Jürgen".encode("cp437") in files["HOMEHUB.MSG"]
    upload(node, hub)
    ((author, got_subject, body),) = hub.posts()
    assert (author, got_subject, text_of(body)) == ("Carrier (RELINK)", subject, "Grüße")


def test_the_switch_keeps_a_network_to_cp437(node, hub):
    save_network(node.db, replace(node.network, send_utf8=False))
    node.write("Schnee ☃", "Hello")
    files = members(build_uplink_rep(node.db, get_network(node.db, node.network.id)).data)
    assert b"Schnee ?" in files["HOMEHUB.MSG"] and b"Utf8" not in files["HEADERS.DAT"]


def test_networks_send_utf8_unless_switched_off(node):
    assert get_network(node.db, node.network.id).send_utf8
    assert exchange.MAX_REP_TEXT_BYTES < 4 * 1024 * 1024  # a NetBBS hub's own default limit
