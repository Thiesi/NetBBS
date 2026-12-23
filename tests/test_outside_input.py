"""Numbers and archives from outside this node (issue #1622): what a parser
can't use it refuses with its own error, never with whatever `int()`,
`zipfile` or SQLite happen to raise."""

from __future__ import annotations

import datetime
import io
import random
import struct
import zipfile

import pytest

from netbbs.archives import UNREADABLE_ARCHIVE
from netbbs.auth.users import SYSOP_LEVEL, create_user
from netbbs.digits import MAX_ROW_ID, bounded_number
from netbbs.files.diz import _read_zip_diz
from netbbs.ftn import FtnFormatError
from netbbs.ftn.address import FtnAddress
from netbbs.ftn.binkp import OutgoingFile, _Transfer
from netbbs.ftn.bundle import build_bundle, unpack_bundle
from netbbs.ftn.chrs import codec_for_kludge
from netbbs.ftn.message import decode_message, parse_net_nodes
from netbbs.ftn.nodelist import NodelistError, parse_header, parse_nodelist
from netbbs.ftn.nodelist_feed import unpack
from netbbs.ftn.packet import PackedMessage, PacketHeader, parse_packet
from netbbs.ftn.packet import build_packet as build_mail
from netbbs.ftn.tic import parse_tic
from netbbs.qwk.format import QwkFormatError, parse_headers_dat, read_number
from netbbs.qwk.offline import receive_rep
from netbbs.qwk.packet import Conference, PacketInfo, PacketMessage, build_packet, read_packet
from netbbs.qwk.rep import OutgoingReply, RepError, build_rep, parse_rep
from netbbs.storage.database import Database

WHEN = datetime.datetime(2026, 10, 7, 9, 0)
#: Digits to `str.isdigit()`, no numbers to `int()`; and one too long for it.
NOT_NUMBERS = ["²", "①", "1²", "9" * 5000]


@pytest.mark.parametrize("text, expected", [
    ("0", 0), ("65535", 65535), ("0000000065535", 65535), ("65536", None), ("", None), ("-1", None), ("²", None),
    ("٣", None), ("9" * 5000, None), ("0" * 5000 + "7", 7),
])
def test_a_bounded_number(text, expected):
    assert bounded_number(text, 0xFFFF) == expected


def zipped(**members: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name.replace("__", "."), content)
    return buffer.getvalue()


def damaged(archive: bytes) -> list[bytes]:
    """The first member encrypted, with a broken stream, with an unknown
    method, and the directory cut or scrambled."""
    directory = archive.find(b"PK\x01\x02")
    start = 30 + struct.unpack("<H", archive[26:28])[0]
    encrypted = bytearray(archive)
    encrypted[6] |= 1
    encrypted[directory + 8] |= 1
    broken = bytearray(archive)
    broken[start:start + 12] = b"\xff" * 12
    lzma = bytearray(archive)
    lzma[8:10] = lzma[directory + 10:directory + 12] = struct.pack("<H", 14)
    unknown = bytearray(archive)
    unknown[8:10] = unknown[directory + 10:directory + 12] = struct.pack("<H", 97)
    named = bytearray(archive)  # marked UTF-8, and it isn't
    named[directory + 9] |= 8
    named[directory + 46] = 0xFF
    return [bytes(item) for item in (encrypted, broken, lzma, unknown, named)] + [archive[:-10], archive[:directory]]


# --- FTN ---------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", NOT_NUMBERS)
def test_ftn_numbers(bad):
    assert parse_net_nodes(f"1/100 {bad} 2/{bad} {bad}/3 101") == [(1, 100), (1, 101)]
    assert parse_nodelist(f"Zone,{bad},x\nZone,21,Asia,A,B,-\n,{bad},x\n,7,Node,A,B,-")[-1].node == 7
    parse_nodelist(f"Zone,21,a,b,c,d,e,INA:host.example,IBN:{bad}")
    assert parse_header(b"A nodelist for Friday -- Day number 289 : " + bad.encode("utf-8")).crc is None
    codec_for_kludge("IBMPC 2", default="cp437", codepage=bad)


@pytest.mark.parametrize("bad", NOT_NUMBERS)
def test_a_binkp_get_with_a_bad_offset_is_ignored(bad):
    outbox = _Transfer([OutgoingFile("a.pkt", b"12345")])
    waiting = list(outbox.to_send)
    outbox.resend(f"a.pkt 5 0 {bad}")
    outbox.resend("a.pkt 5 0 6")
    assert outbox.to_send == waiting
    outbox.resend("a.pkt 5 0 3")
    assert outbox.to_send[0][1] == 3


def test_damaged_archives_are_refused_as_such(tmp_path):
    for data in damaged(build_bundle([("a.pkt", b"x" * 3000)])):
        with pytest.raises(FtnFormatError):
            unpack_bundle(data)
    for data in damaged(zipped(FSXNET__289=b"list " * 900)):
        with pytest.raises(NodelistError):
            unpack(data, "FSXNET")
    for index, data in enumerate(damaged(zipped(FILE_ID__DIZ=b"words " * 900))):
        path = tmp_path / f"{index}.zip"
        path.write_bytes(data)
        assert _read_zip_diz(path) is None


def test_a_nodelist_over_the_limit_keeps_its_own_reason(monkeypatch):
    from netbbs.ftn import nodelist_feed

    monkeypatch.setattr(nodelist_feed, "MAX_NODELIST_BYTES", 100)
    with pytest.raises(NodelistError, match="^FSXNET.289 unpacks to more than"):
        unpack(zipped(FSXNET__289=b"list " * 900), "FSXNET")


# --- QWK ---------------------------------------------------------------------------------


def hub_packet(**extra: bytes) -> bytes:
    """A packet with members added or replaced."""
    data = build_packet(PacketInfo("VERT", "V", "RELINK", WHEN), [Conference(0, "Mail"), Conference(2001, "General")], [
        PacketMessage(conference=2001, number=1, when=WHEN, to="All", sender="Joe", subject="Hi", body="Hi",
                      headers={"Message-ID": "<1@X>"})])
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        members = {info.filename: archive.read(info) for info in archive.infolist()}
    members.update({name.replace("__", "."): content for name, content in extra.items()})
    return zipped(**members)


@pytest.mark.parametrize("bad", ["²", "9" * 5000, "70000"])
def test_qwk_numbers(bad):
    area = f"AREA {bad} a\r\nAREA 2001 p\r\n".encode("cp437")
    flags = {item.number: item.flags for item in read_packet(hub_packet(TOREADER__EXT=area)).conferences}
    assert flags == {0: "a", 2001: "p"}
    with zipfile.ZipFile(io.BytesIO(hub_packet())) as archive:
        lines = archive.read("CONTROL.DAT").decode("cp437").split("\r\n")
    for position in (10, 11):
        changed = [bad if index == position else line for index, line in enumerate(lines)]
        with pytest.raises(QwkFormatError):
            read_packet(hub_packet(CONTROL__DAT="\r\n".join(changed).encode("cp437")))
    assert read_number("²".encode("cp437")) is None


def test_damaged_qwk_packets_are_refused_as_such():
    control_first = hub_packet()
    for data in damaged(control_first):
        with pytest.raises(QwkFormatError):
            read_packet(data)


def test_a_callers_damaged_reply_packet_is_reported_not_raised(tmp_path):
    db = Database(tmp_path / "node.db")
    try:
        sysop = create_user(db, "sysop", password="hunter2", user_level=SYSOP_LEVEL)
        from netbbs.config import get_qwk_bbs_id

        rep = build_rep(get_qwk_bbs_id(db), [OutgoingReply(conference=1, to="All", sender="sysop", subject="s", body="b " * 900,
                                                 when=WHEN)])
        for data in damaged(rep):
            report = receive_rep(db, sysop, data)
            assert not report.ok and report.title == "Reply packet not used"
    finally:
        db.close()


# --- random input --------------------------------------------------------------------------


def mutations(sample: bytes, count: int, seed: int) -> list[bytes]:
    """`count` copies of `sample`, each with a few bytes changed, dropped or
    doubled. Digit-like CP437 bytes come up often."""
    rng = random.Random(seed)
    result = []
    for _ in range(count):
        data = bytearray(sample)
        for _ in range(rng.randint(1, 6)):
            at = rng.randrange(len(data))
            action = rng.randrange(4)
            if action == 0:
                data[at] = rng.choice([0, 0xFD, 0xFF, rng.randrange(256)])
            elif action == 1:
                del data[at:at + rng.randint(1, 40)]
            elif action == 2:
                data[at:at] = data[at:at + 20]
            else:
                data[at:at + 1] = rng.choice([b"\xfd", b"99999999999999999999", b"-1", b"\r", b" "])
            if not data:
                data = bytearray(b"\0")
        result.append(bytes(data))
    return result


NODELIST = b";A FidoNet Nodelist -- Day number 289 : 12345\r\nZone,21,Asia,A,B,1,300,CM,INA:h.example,IBN\r\n" \
           b"Host,1,Net,A,B,-,300,IBN:24555\r\n,100,Hub,A,B,-,300,IBN:[::1]:24554\r\n"
TIC = b"Area FSX_FILE\r\nOrigin 21:1/100\r\nFrom 21:1/100\r\nTo 21:1/199\r\nFile A.ZIP\r\nSize 1234\r\nCrc 1A2B3C4D\r\n" \
      b"Desc Text\r\nPath 21:1/100 1760000000\r\nSeenby 21:1/100\r\nPw SECRET\r\n"
HEADERS = b"[80]\r\nMessage-ID: <1@X>\r\nWhenWritten: 20261007090000+0100\r\nUtf8: true\r\n[208]\r\nTo: All\r\n"
MESSAGE = b"AREA:FSX_GEN\r\x01MSGID: 21:1/100 00000001\r\x01CHRS: IBMPC 2\r\x01CODEPAGE: 437\r\x01TZUTC: 0100\rHi\r" \
          b" * Origin: Hub (21:1/100)\rSEEN-BY: 1/100 199\r\x01PATH: 1/100\r"


def _ftn_message(data: bytes):
    decode_message(PackedMessage(1, 100, 1, 199, 0, 0, b"07 Oct 26  09:00:00", b"All", b"Hub", b"s", data))


@pytest.mark.parametrize("parse, sample, refusal", [
    (_ftn_message, MESSAGE, FtnFormatError),
    (parse_packet, build_mail(PacketHeader(orig=FtnAddress(21, 1, 100), dest=FtnAddress(21, 1, 199), created=WHEN),
                              [PackedMessage(1, 100, 1, 199, 0, 0, b"07 Oct 26  09:00:00", b"All", b"Hub", b"s", MESSAGE)]),
     FtnFormatError),
    (parse_tic, TIC, FtnFormatError),
    (lambda data: parse_nodelist(data.decode("cp437")), NODELIST, NodelistError),
    (lambda data: parse_header(data.split(b"\r\n")[0]), NODELIST, NodelistError),
    (unpack_bundle, build_bundle([("a.pkt", bytes(range(256)) * 4)]), FtnFormatError),
    (lambda data: unpack(data, "FSXNET"), zipped(FSXNET__289=NODELIST), NodelistError),
    (parse_headers_dat, HEADERS, QwkFormatError),
    (read_packet, hub_packet(TOREADER__EXT=b"AREA 2001 p\r\n"), QwkFormatError),
    (lambda data: parse_rep(data, bbs_id="VERT"), build_rep("VERT", [
        OutgoingReply(conference=1, to="All", sender="Joe", subject="s", body="Hi there", when=WHEN)]), RepError),
], ids=["message", "packet", "tic", "nodelist", "list header", "bundle", "zipped list", "headers.dat", "qwk", "rep"])
def test_no_parser_raises_anything_but_its_own_error(parse, sample, refusal):
    try:
        parse(sample)
    except refusal:
        pytest.fail("the unchanged sample must be readable")
    for data in mutations(sample, 1500, seed=1622):
        try:
            parse(data)
        except refusal:
            pass


def test_what_an_archive_can_raise_is_listed_once():
    assert {zipfile.BadZipFile, RuntimeError, NotImplementedError, ValueError} <= set(UNREADABLE_ARCHIVE)
    assert MAX_ROW_ID == 2**63 - 1
