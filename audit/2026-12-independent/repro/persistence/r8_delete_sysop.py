from common import *
from netbbs.auth.users import *
from netbbs.boards.boards import create_board
from netbbs.moderation.roles import *
from netbbs.moderation import blocklist as bl
import inspect
print([n for n in dir(bl) if "block" in n.lower()][:12])
p, db, sysop = node("r8"); s2 = create_user(db, "cosysop", password="longenough1", user_level=255)
m = create_user(db, "mod", password="longenough1"); t = create_user(db, "troll", password="longenough1")
b = create_board(db, "General", creator=sysop)
grant_permissions(db, m, object_type="board", object_id=b.id, permissions=BoardPermission.DELETE, granted_by=s2)
print(inspect.signature(bl.block_user)); bl.block_user(db, t, blocked_by=s2)
from netbbs.chat.channels import create_channel
print("before: troll blocked", bl.is_blocked(db, t), "| mod may delete", has_permission(db, m, object_type="board", object_id=b.id, permission=BoardPermission.DELETE))
delete_user(db, s2, deleted_by=sysop)
print("after : troll blocked", bl.is_blocked(db, t), "| mod may delete", has_permission(db, m, object_type="board", object_id=b.id, permission=BoardPermission.DELETE))
print([ (r['action'], r['detail']) for r in db.connection.execute("select * from moderation_log order by id desc limit 2")])
