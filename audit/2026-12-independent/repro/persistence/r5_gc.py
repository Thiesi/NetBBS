"""GC on one connection during an FTN/Link store on another; blob is an old orphan (mtime > 1 h)."""
from common import *
import os, time
from netbbs.files.areas import create_file_area
from netbbs.files.entries import *
from netbbs.files import entries as E
from netbbs.files.gc import reclaim_orphaned_blobs
p, db, sysop = node("r5"); db2 = Database(p); a = create_file_area(db, "Files", creator=sysop)
old = upload_file(db, a, sysop, "a.zip", b"same bytes");
os.utime(old.storage_path, (time.time()-7200,)*2)
db.connection.execute("DELETE FROM files"); db.connection.commit()   # expired/deleted long ago -> orphan blob
real = E._finalize_upload
def between(*a_, **k): print("GC on other connection reclaims:", reclaim_orphaned_blobs(db2, dry_run=False).reclaimable_blobs); return real(*a_, **k)
E._finalize_upload = between
n = upload_file(db, a, sysop, "a-again.zip", b"same bytes")
print("row", n.id, n.status, "| blob exists:", pathlib.Path(n.storage_path).exists())
