"""make_room picks a victim, then deletes it unconditionally; the owner keeps/unreads that letter in between (other connection)."""
from common import *
from netbbs import mail
from netbbs.mail import *
p, db, sysop = node("r9"); db2 = Database(p)   # db = background lane, db2 = owner's session
u = create_user(db, "owner", password="longenough1")
mail.MAX_MAIL_PER_RECIPIENT = 3
for i in range(3): send_mail(db, sysop, u, f"letter {i}", "x")
first = min(list_inbox(db, u), key=lambda m: m.id); mark_read(db, u, first)
real = mail.utc_now_iso; state = {"n": 0}
real_exec = db.connection
orig = mail._hard_delete_or_mark
import netbbs.mail as M
# interleave exactly between make_room's SELECT and its first write
real_ic = M.inbox_count
class C:
    def __init__(s, c): s.c = c
    def __getattr__(s, n): return getattr(s.c, n)
    def execute(s, sql, *a):
        r = s.c.execute(sql, *a)
        if "ORDER BY from_system DESC" in sql:
            row = r.fetchone(); set_kept(db2, u, [first.id], kept=True)
            print("owner presses [K]eep on letter", first.id, "-> kept_count", kept_count(db2, u))
            class R:
                def fetchone(self): return row
            return R()
        return r
class D:
    connection = C(db.connection); path = db.path
    def __getattr__(s, n): return getattr(db, n)
d = D()
make_room(d, u); db.connection.commit()
print("kept letters left:", kept_count(db2, u), "| inbox:", [m.subject for m in list_inbox(db2, u)])
