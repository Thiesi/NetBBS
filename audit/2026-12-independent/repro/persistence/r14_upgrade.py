from common import *
import subprocess, sqlite3
from netbbs.auth.users import *; from netbbs.boards.boards import *; from netbbs.boards.posts import *; from netbbs.files.areas import *; from netbbs.files.entries import *
from netbbs.mail import *; from netbbs.moderation.roles import *; from netbbs.moderation.blocklist import is_blocked; from netbbs.search import *
def counts(p):
    c = sqlite3.connect(p); t = [r[0] for r in c.execute("select name from sqlite_master where type='table' and name not like 'sqlite_%' and name not like '%search%'")]
    r = {x: c.execute(f'select count(*) from "{x}"').fetchone()[0] for x in t}; c.close(); return r
for tag in sys.argv[1:]:
    p = fresh("r14"); print("==", tag)
    r = subprocess.run([sys.executable, "-B", str(HERE/"r14_seed.py"), str(HERE/"old"/tag/"src"), str(p)], capture_output=True, text=True); print(r.stdout.rstrip(), r.stderr[-600:])
    b4 = counts(p); db = Database(p); af = counts(p)
    print("  row changes:", {k: (v, af.get(k)) for k, v in b4.items() if v != af.get(k)})
    c = db.connection; print("  integrity", c.execute("pragma integrity_check").fetchone()[0], "| fk problems", c.execute("pragma foreign_key_check").fetchall())
    S = get_user_by_username(db, "sysop"); u0, u1, u7 = (get_user_by_username(db, x) for x in ("user0", "user1", "user7"))
    pg = list_posts_page(db, get_board_by_name(db, "Board 0"), u1); print("  board0", len(pg.posts), "edited", sum(x.is_edited for x in pg.posts), "| pending", len(list_pending_posts(db, get_board_by_name(db, "Board 2"), requesting_user=S)))
    ar = get_file_area_by_name(db, "Area"); f = [get_file(db, r[0]) for r in c.execute("select file_id from files")]; print("  files ok", all(len(download_file(x)) == 50 for x in f), "| inbox u1", [(m.subject, m.read_at is not None) for m in list_inbox(db, u1)], "| blocked", is_blocked(db, u7), "| grant", has_permission(db, u0, object_type="board", object_id=1, permission=BoardPermission.DELETE), "| disabled", get_user_by_username(db, "user5").disabled_at is not None, "| login", bool(authenticate_password(db, "user1", "longenough1")))
    db.close()
