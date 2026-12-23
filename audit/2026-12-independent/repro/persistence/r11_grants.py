from common import *
from netbbs.boards.boards import *
from netbbs.moderation.roles import *
p, db, sysop = node("r11"); db2 = Database(p); m = create_user(db, "mod", password="longenough1")
b = create_board(db, "Old", creator=sysop)
delete_board(db2, b, deleted_by=sysop)
print("grant on the deleted board:", grant_permissions(db, m, object_type="board", object_id=b.id, permissions=BoardPermission.DELETE, granted_by=sysop).id)
n = create_board(db, "New", creator=sysop)
print("same id:", n.id == b.id, "| mod may delete on New:", has_permission(db, m, object_type="board", object_id=n.id, permission=BoardPermission.DELETE))
# lost update: two SysOps grant different bits at once, and a revoke racing a grant
import threading
lost = 0
for i in range(60):
    db.connection.execute("DELETE FROM moderator_grants"); db.connection.commit()
    grant_permissions(db, m, object_type="board", object_id=n.id, permissions=BoardPermission.EDIT, granted_by=sysop)
    bar = threading.Barrier(2)
    def g(perm):
        d = Database(p); bar.wait();
        try: grant_permissions(d, m, object_type="board", object_id=n.id, permissions=perm, granted_by=sysop)
        finally: d.close()
    ts = [threading.Thread(target=g, args=(x,)) for x in (BoardPermission.DELETE, BoardPermission.APPROVE)]; [t.start() for t in ts]; [t.join() for t in ts]
    mask = db.connection.execute("select permissions from moderator_grants").fetchone()[0]
    if mask != int(BoardPermission.EDIT|BoardPermission.DELETE|BoardPermission.APPROVE): lost += 1
print("grants silently lost:", lost, "of 60")
