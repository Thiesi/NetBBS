"""Contract tests for the audit's confirmed findings. EVERY test here fails on baseline 03602a92.

    python -m pytest audit/2026-12-independent/regression -p no:cacheprovider

They live outside tests/ so the project's own suite is unchanged. Each name carries its finding id.
A test that starts passing means that finding is fixed; it can then move into tests/.
"""
import asyncio, datetime as dt, hashlib, inspect, io, pathlib, re, sys, time, zipfile
from dataclasses import replace
from unittest import mock
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[3]; sys.path.insert(0, str(ROOT))
from netbbs.auth.users import create_user
from netbbs.boards.boards import create_board, update_board
from netbbs.boards.posts import approve_post, create_post, delete_post, list_pending_posts, tombstone_post
from netbbs.files import storage
from netbbs.files.areas import create_file_area, delete_file_area, update_file_area
from netbbs.files.entries import download_file, get_file, upload_file
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane
from tests.test_board_list_and_reader import FakeSession

PW = "longenough1"


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "netbbs.db"); yield d; d.close()


@pytest.fixture
def sysop(db): return create_user(db, "sysop", password=PW, user_level=255)


def visible(s): return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", "".join(s.written))


def find_or_scan(db, user, function, keys):
    from netbbs.chat.hub import ChatHub
    from netbbs.chat.mailbox import MessageMailbox
    from netbbs.chat.presence import PresenceRegistry
    from netbbs.net.char_input import InputHistory
    lane = DatabaseLane(db.path); s = FakeSession(keys)
    try: asyncio.run(function(s, db, lane, ChatHub(), PresenceRegistry(), MessageMailbox(), InputHistory(), user))
    except AssertionError: pass  # the scripted keys ran out
    finally: lane.close()
    return visible(s)


def change(db, update, item, by, **changes):
    names = inspect.signature(update).parameters; who = next(n for n in names if n.endswith("_by"))
    update(db, item, **{**{n: getattr(item, n) for n in names if hasattr(item, n)}, **changes, who: by})


def test_F01_restored_node_serves_its_own_files(tmp_path):
    from netbbs.backup import create_backup, restore_backup
    from netbbs.link.node_identity import bootstrap_node_identity
    old, new = tmp_path / "old", tmp_path / "new"; old.mkdir(); new.mkdir(); d = Database(old / "netbbs.db"); s = create_user(d, "sysop", password=PW, user_level=255)
    upload_file(d, create_file_area(d, "Files", creator=s), s, "readme.txt", b"hello"); bootstrap_node_identity("n").save(old / "identity"); d.close(); (old / "vr").mkdir()
    create_backup(db_path=old / "netbbs.db", identity_dir=old / "identity", destination=tmp_path / "bk", voidrunner_save_dir=old / "vr")
    restore_backup(source=tmp_path / "bk", db_path=new / "netbbs.db", identity_dir=new / "identity", voidrunner_to=new / "vr")
    old.rename(tmp_path / "gone"); d = Database(new / "netbbs.db")
    try: assert download_file(get_file(d, d.connection.execute("select file_id from files").fetchone()[0])) == b"hello"
    finally: d.close()


@pytest.mark.parametrize("damage", ["encrypted", "corrupt"])
def test_F02_unreadable_mail_bundle_is_a_format_error(damage):
    """Anything else escapes _toss_file and drops the session's other, already acknowledged files."""
    from netbbs.ftn.bundle import build_bundle, unpack_bundle
    from netbbs.ftn.packet import FtnFormatError
    b = bytearray(build_bundle([("a.pkt", b"x" * 3000)]))
    if damage == "encrypted": b[6] |= 1; b[b.find(b"PK\x01\x02") + 8] |= 1
    else: b[35:47] = b"\xff" * 12
    with pytest.raises(FtnFormatError): unpack_bundle(bytes(b))


FTN = dict(name="fsxNet", domain="fsxnet", uplink_host="127.0.0.1", session_password="SECRET", enabled=True)


def ftn(db, sysop):
    from netbbs.ftn.address import FtnAddress
    from netbbs.ftn.message import FtnMessage, encode_message
    from netbbs.ftn.networks import FtnNetwork, save_network, set_board_area
    from netbbs.ftn.packet import PacketHeader, build_packet
    us, hub = FtnAddress(21, 1, 199), FtnAddress(21, 1, 100); n = save_network(db, FtnNetwork(our_address=us, uplink_address=hub, **FTN)); set_board_area(db, create_board(db, "general", creator=sysop), n.id, "FSX_GEN")
    def m(i, seen=b""):
        x = encode_message(FtnMessage(to_name="All", from_name="Hub", subject=f"Msg {i}", body="hello", area="FSX_GEN", date=dt.datetime(2026, 10, 7), kludges=[("MSGID", f"21:1/100 {i:08x}")], origin="Hub (21:1/100)", orig_net=1, orig_node=100, dest_net=1, dest_node=199))
        return replace(x, text=x.text + seen)
    return n, hub, build_packet(PacketHeader(orig=hub, dest=us, created=None), [m(1, b"SEEN-BY: 1/100 \xfd\r"), m(2), m(3)])


def subjects(db): return {r[0] for r in db.connection.execute("select subject from posts")}


def test_F02_one_bad_seenby_byte_does_not_lose_the_packet(db, sysop):
    from netbbs.ftn import tosser
    n, hub, packet = ftn(db, sysop); tosser.toss_packet(db, n, packet, secure=True, remote_address=str(hub), file_name="a.pkt"); assert {"Msg 2", "Msg 3"} <= subjects(db)


def test_F02_releasing_a_held_packet_never_destroys_it(db, sysop):
    from netbbs.ftn import queue, tosser
    n, hub, packet = ftn(db, sysop); tosser.toss_packet(db, n, packet, secure=False, remote_address=str(hub), file_name="a.pkt")
    try: tosser.release_held(db, n, queue.list_held(db)[0].id)
    except ValueError: pass
    assert queue.list_held(db) or {"Msg 2", "Msg 3"} <= subjects(db)


def test_F03_one_bad_qwknet_date_does_not_stop_the_network(db, sysop):
    from netbbs.qwk.packet import Conference, PacketInfo, PacketMessage, build_packet
    from netbbs.qwknet.exchange import toss_hub_packet
    from netbbs.qwknet.networks import QwknetNetwork, map_conference, save_network
    w = dt.datetime(2026, 10, 1); n = save_network(db, QwknetNetwork(name="DOVE", our_id="RELINK", hub_id="VERT", host="127.0.0.1", port=1, transport="http", password="x", enabled=True)); map_conference(db, create_board(db, "G", creator=sysop), n.id, 2001)
    m = lambda i, **h: PacketMessage(conference=2001, number=i, when=w, to="All", sender="Joe", subject=f"Msg {i}", body="Hi", headers={"Message-ID": f"<{i}@X>", **h})
    toss_hub_packet(db, n, build_packet(PacketInfo("VERT", "V", "RELINK", w), [Conference(0, "Mail"), Conference(2001, "General")], [m(1), m(2, WhenWritten="00010101000000+1400"), m(3)])); assert {"Msg 1", "Msg 3"} <= subjects(db)


def test_F04_find_hides_chat_from_a_members_only_channel(db, sysop):
    from netbbs.chat.channels import create_channel
    from netbbs.chat.scrollback import record_message
    from netbbs.net.scan_and_find import _find_screen
    for name, private in (("open", False), ("inner", True)): record_message(db, create_channel(db, name, creator=sysop, members_only=private), kind="message", author_label="sysop", author_fingerprint=None, author_user_id=sysop.id, body=f"zebra {name}")
    out = find_or_scan(db, create_user(db, "alice", password=PW, user_level=10), _find_screen, ["zebra", "b", "b"]); assert "zebra open" in out and "zebra inner" not in out


def test_F05_moderation_switched_on_applies_to_a_caller_already_there(db, sysop):
    u, b = create_user(db, "u", password=PW, user_level=10), create_board(db, "B", creator=sysop); change(db, update_board, b, sysop, moderated=True); assert create_post(db, b, u, "s", "t").status == "pending"


def test_F05_raised_write_level_applies_to_a_caller_already_there(db, sysop):
    u, b = create_user(db, "u", password=PW, user_level=10), create_board(db, "B", creator=sysop); change(db, update_board, b, sysop, min_write_level=200)
    with pytest.raises(Exception): create_post(db, b, u, "s", "t")


def test_F05_area_moderation_applies_to_an_upload_already_under_way(db, sysop):
    a = create_file_area(db, "A", creator=sysop); change(db, update_file_area, a, sysop, moderated=True); assert upload_file(db, a, create_user(db, "u", password=PW, user_level=10), "f", b"x").status == "pending"


def test_F07_approve_never_publishes_an_item_the_moderator_did_not_see(db, sysop):
    b, u = create_board(db, "B", moderated=True, creator=sysop), create_user(db, "u", password=PW); create_post(db, b, u, "Reviewed", "x"); seen = list_pending_posts(db, b, requesting_user=sysop)[0]; delete_post(db, seen, deleted_by=sysop); create_post(db, b, u, "Never reviewed", "x")
    try: approve_post(db, seen, approved_by=sysop)
    except Exception: pass
    assert db.connection.execute("select status from posts where subject='Never reviewed'").fetchone()[0] == "pending"


def test_F08_interrupted_blob_write_is_not_accepted_later(db, sysop):
    data = b"A" * 1000 + b"B" * 1000
    def full(self, d):
        with open(self, "wb") as f: f.write(d[:500])
        raise OSError(28, "No space left on device")
    with mock.patch.object(pathlib.Path, "write_bytes", full):
        with pytest.raises(OSError): storage.store_bytes(db, data)
    sha, path = storage.store_bytes(db, data); assert hashlib.sha256(path.read_bytes()).hexdigest() == sha


def test_F09_deleting_an_area_clears_the_ftn_attach_target(db, sysop):
    from netbbs.ftn.address import FtnAddress
    from netbbs.ftn.networks import FtnNetwork, get_network, save_network
    n = save_network(db, FtnNetwork(our_address=FtnAddress(21, 1, 199), uplink_address=FtnAddress(21, 1, 100), **FTN)); private = create_file_area(db, "Private", min_read_level=200, creator=sysop); save_network(db, replace(n, attach_area_id=private.id))
    delete_file_area(db, private, deleted_by=sysop); public = create_file_area(db, "Public", creator=sysop); assert get_network(db, n.id).attach_area_id != public.id


def test_F10_unreadable_carried_date_does_not_break_the_board(db, sysop):
    from netbbs.net.board_flow import _show_board
    b = create_board(db, "B", creator=sysop); create_post(db, b, sysop, "fine", "x"); create_post(db, b, sysop, "odd", "x"); db.connection.execute("update posts set created_at='not a date' where subject='odd'"); db.connection.commit()
    s = FakeSession(["b", "b"]); asyncio.run(_show_board(s, db, b, sysop)); assert "fine" in visible(s)


def test_F11_replies_to_you_hides_a_removed_subject(db, sysop):
    from netbbs.activity import ensure_board_baseline
    from netbbs.net.scan_and_find import _new_scan_screen
    al, bob, b = create_user(db, "alice", password=PW), create_user(db, "bob", password=PW), create_board(db, "B", creator=sysop); root = create_post(db, b, al, "Q", "x"); ensure_board_baseline(db, al, b); time.sleep(.02)
    r = create_post(db, b, bob, "Lives at 12 Elm Street", "x", parent_post_id=root.post_id); tombstone_post(db, r, b, tombstoned_by=sysop); assert "Elm Street" not in find_or_scan(db, al, _new_scan_screen, ["r", "b", "b"])


def test_F12_qwk_packet_does_not_name_a_file_the_caller_may_not_see(db, sysop):
    from netbbs.activity import ensure_board_baseline, follow
    from netbbs.file_refs import ref_for_entry
    from netbbs.qwk.offline import build_caller_packet
    from netbbs.qwk.packet import read_packet
    al, b = create_user(db, "alice", password=PW, user_level=10), create_board(db, "B", creator=sysop); follow(db, al, "board", b.id); ensure_board_baseline(db, al, b); area = create_file_area(db, "Staff secrets", creator=sysop, min_read_level=50)
    create_post(db, b, sysop, "Look", "see file", files=[ref_for_entry(upload_file(db, area, sysop, "salary.zip", b"x"), area)]); r = read_packet(build_caller_packet(db, al, include_sent=False).data); assert r.messages and not any("salary" in m.body or "Staff secrets" in m.body for m in r.messages)


def test_F13_find_does_not_return_expired_posts(db, sysop):
    from netbbs.search import search_posts
    create_post(db, create_board(db, "Ads", creator=sysop, max_post_age_days=30), sysop, "zebra", "x"); db.connection.execute("update posts set created_at='2020-01-01T00:00:00.000000Z'"); db.connection.commit(); assert not search_posts(db, sysop, "zebra")
