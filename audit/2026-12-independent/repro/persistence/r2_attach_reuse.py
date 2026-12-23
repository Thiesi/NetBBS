"""(a) attach area deleted, next area created gets its id -> netmail files published there.
(b) letter waiting for its file deleted, next letter gets its id -> the file is attached to a stranger's letter."""
from common import *
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[4])
from dataclasses import replace
from tests.test_ftn_netmail_extras import _toss_session, _packet, _netmail, ATTR_FILE_ATTACHED, NODE, HUB, FtnNetwork, save_network
from netbbs.ftn.networks import get_network
from netbbs.files.areas import create_file_area, delete_file_area, update_file_area
from netbbs.file_refs import mail_refs
from netbbs.mail import *
import logging; logging.disable(50)
p, db, sysop = node("r2")
alice = create_user(db, "alice", password="longenough1", user_level=10); bob = create_user(db, "bob", password="longenough1", user_level=10)
net = save_network(db, FtnNetwork(name="fsxNet", domain="fsxnet", our_address=NODE, uplink_address=HUB, uplink_host="127.0.0.1", session_password="SECRET", enabled=True, netmail_min_level=10))
priv = create_file_area(db, "SysOp-only netmail files", min_read_level=200, creator=sysop)
net = save_network(db, replace(net, attach_area_id=priv.id))
delete_file_area(db, priv, deleted_by=sysop)
pub = create_file_area(db, "Public downloads", min_read_level=0, creator=sysop)
print("(a) deleted area id", priv.id, "-> new area id", pub.id, "; network.attach_area_id =", get_network(db, net.id).attach_area_id)
t = _toss_session(db, get_network(db, net.id), [("0000beef.pkt", _packet(_netmail(subject="PAYROLL.ZIP", attributes=ATTR_FILE_ATTACHED))), ("PAYROLL.ZIP", b"PK private")])
print("   files stored/held:", t.files, t.held, [tuple(r) for r in db.connection.execute("select a.name,f.filename,f.status from files f join file_areas a on a.id=f.area_id")])

print("(b)")
_toss_session(db, get_network(db, net.id), [("0000bef0.pkt", _packet(_netmail(subject="SECRET2.ZIP", attributes=ATTR_FILE_ATTACHED, msgid="21:3/110 0000bef0")))])
l = max(list_inbox(db, alice), key=lambda m: m.id); print("   alice's letter id", l.id, "waits:", [ (r['mail_id'], r['file_name']) for r in db.connection.execute("select * from ftn_attach_waits")])
delete_for_recipient(db, alice, l)
m = send_mail(db, sysop, bob, "Hello Bob", "unrelated"); print("   bob's new letter id", m.id)
_toss_session(db, get_network(db, net.id), [("SECRET2.ZIP", b"PK private 2")])
print("   files on bob's letter 'Hello Bob' from sysop:", [r.filename for r in mail_refs(db, m.id)])
