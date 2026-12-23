"""File sweep / date boundaries, local rows only, both spellings and boundary instants."""
from common import *
import datetime as dt
from netbbs.files.areas import *; from netbbs.files.entries import *; from netbbs.files.entries import _sweep_expired_files
from netbbs.boards.boards import *; from netbbs.boards.posts import *
p, db, S = node("r15"); a = create_file_area(db, "A", max_file_age_days=30, creator=S); b = create_board(db, "B", max_post_age_days=30, creator=S); now = dt.datetime.now(dt.timezone.utc)
from netbbs.config import *
for lab, d in (("29d23h59m", dt.timedelta(days=30)-dt.timedelta(minutes=1)), ("30d+1m", dt.timedelta(days=30, minutes=1)), ("400d", dt.timedelta(days=400))):
    for f in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S+00:00"):
        s = (now-d).strftime(f); e = upload_file(db, a, S, lab+f[-6:], (lab+f).encode()); q = create_post(db, b, S, lab+f[-6:], f)
        db.connection.execute("update files set created_at=? where file_id=?", (s, e.file_id)); db.connection.execute("update posts set created_at=? where post_id=?", (s, q.post_id))
root = create_post(db, b, S, "old root", "x"); create_post(db, b, S, "reply", "y", parent_post_id=root.post_id); ed = create_post(db, b, S, "old, edited today", "x"); edit_post(db, ed, b, subject="old, edited today", body="z", edited_by=S)
db.connection.execute("update posts set created_at=? where post_id in (?,?)", ((now-dt.timedelta(days=400)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), root.post_id, ed.post_id)); db.connection.commit()
sweep_expired_posts(db, b); _sweep_expired_files(db, a); sweep_expired_posts(db, b); _sweep_expired_files(db, a)
print("files", [tuple(r) for r in db.connection.execute("select filename,status from files")]); print("posts", [tuple(r) for r in db.connection.execute("select subject,status from posts")])
print("listed:", [q.subject + (" (edited)" if q.is_edited else "") for q in list_posts_page(db, b, S).posts])
