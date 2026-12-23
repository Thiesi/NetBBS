"""Caller sits on a board/area; SysOp changes or deletes+recreates it on another connection."""
from common import *
from netbbs.boards.boards import *
from netbbs.boards.posts import *
from netbbs.files.areas import *
from netbbs.files.entries import *
p, db, sysop = node("r7"); db2 = Database(p)
u = create_user(db, "caller", password="longenough1", user_level=10)
b = create_board(db, "Open", creator=sysop); a = create_file_area(db, "Open files", creator=sysop)
update_board(db2, b, name="Open", description=None, min_read_level=0, min_write_level=0, category_id=None, pinned=False, moderated=True, max_post_age_days=None, updated_by=sysop) if False else None
import inspect
kw = {k: getattr(b, k) for k in inspect.signature(update_board).parameters if hasattr(b, k)}; kw["moderated"]=True
who = [k for k in inspect.signature(update_board).parameters if k.endswith("_by")][0]
update_board(db2, b, **kw, **{who: sysop})
kw = {k: getattr(a, k) for k in inspect.signature(update_file_area).parameters if hasattr(a, k)}; kw["moderated"]=True
update_file_area(db2, a, **kw, **{[k for k in inspect.signature(update_file_area).parameters if k.endswith("_by")][0]: sysop})
print("board now moderated:", bool(db.connection.execute("select moderated from boards").fetchone()[0]))
x = create_post(db, b, u, "after moderation was on", "text"); print("1. new post status:", x.status)
f = upload_file(db, a, u, "f.zip", b"zz"); print("2. new upload status (area moderated):", f.status)
kw = {k: getattr(b, k) for k in inspect.signature(update_board).parameters if hasattr(b, k)}; kw["min_write_level"]=100
update_board(db2, b, **kw, **{who: sysop})
try: x = create_post(db, b, u, "after write level 100", "t"); print("3. level-10 caller posts to a level-100 board:", x.status)
except Exception as e: print("3.", type(e).__name__, e)
delete_board(db2, get_board_by_id(db2, b.id), deleted_by=sysop)
try: create_post(db, b, u, "to deleted", "t")
except Exception as e: print("4. post to deleted board:", type(e).__name__, e)
s = create_board(db2, "Staff only", min_read_level=200, min_write_level=200, creator=sysop)
create_post(db2, s, sysop, "Confidential", "staff text")
print("5. deleted id", b.id, "new staff board id", s.id)
pg = list_posts_page(db, b, u)
print("   level-10 caller still 'on' the deleted board lists:", [q.subject for q in pg.posts])
z = create_post(db, b, u, "oops", "t"); print("   and posts into:", db.connection.execute("select b.name from posts p join boards b on b.id=p.board_id where p.post_id=?", (z.post_id,)).fetchone()[0])
