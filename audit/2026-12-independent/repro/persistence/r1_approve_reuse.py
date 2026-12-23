"""Moderator A has a pending post/file on screen; moderator B rejects it; another caller submits;
A presses Approve. Two independent connections."""
from common import *
from netbbs.boards.boards import create_board
from netbbs.boards.posts import *
from netbbs.files.areas import create_file_area
from netbbs.files.entries import *
p, db, sysop = node("r1"); db2 = Database(p)
u = create_user(db, "alice", password="longenough1"); v = create_user(db, "mallory", password="longenough1")
b = create_board(db, "General", moderated=True, creator=sysop)
create_post(db, b, u, "Harmless", "reviewed text")
onscreen = list_pending_posts(db, b, requesting_user=sysop)[0]
print("A reviews id", onscreen.id, repr(onscreen.subject), onscreen.post_id[:12])
delete_post(db2, list_pending_posts(db2, b, requesting_user=sysop)[0], deleted_by=sysop)
create_post(db2, b, v, "Never reviewed", "spam/abuse")
try: approve_post(db, onscreen, approved_by=sysop)
except PostError as e: print("A's screen says: Error:", str(e)[:40])
def show(t):
    for r in db.connection.execute("select p.id,p.%s x,u.username,p.status from %s p join users u on u.id=p.%s" % (("subject","posts","author_user_id") if t=="posts" else ("filename","files","uploader_user_id"))): print("  now in", t, tuple(r))
show("posts")
a = create_file_area(db, "Files", moderated=True, creator=sysop)
upload_file(db, a, u, "good.txt", b"ok")
f = list_pending_files(db, a, requesting_user=sysop)[0]
print("A reviews file", f.id, f.filename)
delete_file(db2, list_pending_files(db2, a, requesting_user=sysop)[0], deleted_by=sysop)
upload_file(db2, a, v, "evil.exe", b"bad")
try: approve_file(db, f, approved_by=sysop)
except FileEntryError as e: print("A's screen says: Error:", str(e)[:40])
show("files")
for r in db.connection.execute("select * from moderation_log order by id desc limit 6"): print("  log", dict(r))
