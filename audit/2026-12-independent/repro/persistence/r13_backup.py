from common import *
import threading, time, shutil, sqlite3
from unittest import mock
from netbbs.backup import *
from netbbs import backup as B
from netbbs.files.areas import create_file_area
from netbbs.files.entries import *
from netbbs.files.storage import storage_root
from netbbs.boards.boards import create_board
from netbbs.boards.posts import create_post
from netbbs.link.node_identity import bootstrap_node_identity
p, db, sysop = node("r13"); idd = p.parent/"identity"; bootstrap_node_identity("n").save(idd); vr = p.parent/"vr"; vr.mkdir()
a = create_file_area(db, "F", creator=sysop); b = create_board(db, "B", creator=sysop)
stop = threading.Event(); cnt = [0]
def writer():
    d = Database(p)
    while not stop.is_set():
        create_post(d, b, sysop, f"s{cnt[0]}", "b"*200); upload_file(d, a, sysop, f"f{cnt[0]}", os.urandom(3000)); cnt[0] += 1
    d.close()
ts = [threading.Thread(target=writer) for _ in range(1)]; [t.start() for t in ts]
time.sleep(.5); base = p.parent.parent/(p.parent.name+"_bk")
for i in range(3):
    create_backup(db_path=p, identity_dir=idd, destination=pathlib.Path(f"{base}{i}"), voidrunner_save_dir=vr)
stop.set(); [t.join() for t in ts]
for i in range(3):
    c = sqlite3.connect(f"{base}{i}/netbbs.db"); rows = c.execute("select sha256 from files").fetchall()
    miss = [r for r in rows if not (pathlib.Path(f"{base}{i}")/"files"/r[0][:2]/r[0]).exists()]
    print("backup under writes", i, "integrity", c.execute("pragma integrity_check").fetchone()[0], "fk", len(c.execute("pragma foreign_key_check").fetchall()), "files", len(rows), "missing blobs", len(miss)); c.close()
print("total written", cnt[0])
new = p.parent.parent/(p.parent.name+"_r"); new.mkdir()
restore_backup(source=pathlib.Path(f"{base}2"), db_path=new/"netbbs.db", identity_dir=new/"identity", voidrunner_to=new/"vr"); d2 = Database(new/"netbbs.db"); print("restored; posts", d2.connection.execute("select count(*) from posts").fetchone()[0]); d2.close()
# (b) disk fills while blobs are copied
dst = pathlib.Path(f"{base}_full"); real = shutil.copytree
def boom(s, d, *x, **k):
    if pathlib.Path(s).name.endswith("_files"): pathlib.Path(d).mkdir(); raise OSError(28, "No space left on device")
    return real(s, d, *x, **k)
with mock.patch.object(B.shutil, "copytree", boom):
    try: create_backup(db_path=p, identity_dir=idd, destination=dst, voidrunner_save_dir=vr)
    except Exception as e: print("(b) create fails:", type(e).__name__, e, "| leftover dir:", dst.exists(), sorted(x.name for x in dst.iterdir()) if dst.exists() else "")
try: create_backup(db_path=p, identity_dir=idd, destination=dst, voidrunner_save_dir=vr)
except BackupError as e: print("    retry:", str(e)[:60])
# (c) a blob missing on disk: is it noticed at create or restore?
h = db.connection.execute("select sha256 from files limit 1").fetchone()[0]; (storage_root(db)/h[:2]/h).unlink()
dst = pathlib.Path(f"{base}_miss"); create_backup(db_path=p, identity_dir=idd, destination=dst, voidrunner_save_dir=vr)
new2 = p.parent.parent/(p.parent.name+"_r2"); new2.mkdir()
restore_backup(source=dst, db_path=new2/"netbbs.db", identity_dir=new2/"identity", voidrunner_to=new2/"vr"); print("(c) missing blob: create and restore both report success")
