"""store_bytes interrupted (disk full) half-way: what do later uploads, downloads, backup and restore do?"""
from common import *
import hashlib
from unittest import mock
from netbbs.files.areas import create_file_area
from netbbs.files import storage
from netbbs.files.entries import *
from netbbs.files.gc import reclaim_orphaned_blobs
from netbbs.backup import create_backup, restore_backup, BackupError
from netbbs.link.node_identity import bootstrap_node_identity
p, db, sysop = node("r4"); a = create_file_area(db, "Files", creator=sysop)
data = b"A"*1000 + b"B"*1000
real = pathlib.Path.write_bytes
def full(self, d):
    with open(self, "wb") as f: f.write(d[:500])
    raise OSError(28, "No space left on device")
with mock.patch.object(pathlib.Path, "write_bytes", full):
    try: storage.store_bytes(db, data)
    except OSError as e: print("1st receipt of the file fails:", e)
sha, path = storage.store_bytes(db, data)      # what fileecho.store_ftn_file calls on the retry
print("retry 'succeeds'; bytes on disk:", path.stat().st_size, "expected", len(data))
e = upload_file(db, a, sysop, "x.bin", data)
got = download_file(e); print("row size", e.size_bytes, "| downloaded", len(got), "| hash ok:", hashlib.sha256(got).hexdigest() == e.sha256)
t = storage.new_incoming_temp_path(db); t.write_bytes(data)
e2 = upload_file_from_temp(db, a, sysop, "again.bin", temp_path=t, sha256=e.sha256, size_bytes=len(data))
print("a caller re-uploading it via Zmodem/web: downloaded", len(download_file(e2)))
idd = p.parent/"identity"; bootstrap_node_identity("n").save(idd); (p.parent/"vr").mkdir()
bk = p.parent/"bk"; create_backup(db_path=p, identity_dir=idd, destination=bk, voidrunner_save_dir=p.parent/"vr"); print("backup create: reports success")
new = p.parent/"new"; new.mkdir()
try: restore_backup(source=bk, db_path=new/"netbbs.db", identity_dir=new/"identity", voidrunner_to=new/"vr"); print("restore ok")
except BackupError as x: print("restore REFUSED:", str(x)[:160])
