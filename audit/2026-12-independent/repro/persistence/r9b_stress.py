"""Free-running threads, no patching except the cap: two connections deliver into one mailbox at cap; owner keeps letters."""
from common import *
import threading
from netbbs import mail as M
from netbbs.mail import *
p, db, sysop = node("r9b"); u = create_user(db, "owner", password="longenough1"); M.MAX_MAIL_PER_RECIPIENT = 5
over = lost = 0
for rnd in range(60):
    db.connection.execute("DELETE FROM mail_messages"); db.connection.commit()
    for i in range(4): send_mail(db, sysop, u, f"{i}", "x")
    bar = threading.Barrier(2); errs = []
    def w():
        d = Database(p); bar.wait()
        try: send_mail(d, sysop, u, "n", "x")
        except Exception as e: errs.append(type(e).__name__)
        d.close()
    ts = [threading.Thread(target=w) for _ in range(2)]; [t.start() for t in ts]; [t.join() for t in ts]
    n = inbox_count(db, u)
    if n > 5: over += 1
    db.connection.execute("DELETE FROM mail_messages"); db.connection.commit()
print("rounds with an inbox past its cap (all unread):", over, "of 60")
