import sys, pathlib, inspect
sys.path.insert(0, sys.argv[1]); p = pathlib.Path(sys.argv[2])
import netbbs; assert sys.argv[1].replace("\\","/") in netbbs.__file__.replace("\\","/"), netbbs.__file__
from netbbs.storage.database import Database
from netbbs.auth.users import *
from netbbs.boards.boards import *; from netbbs.boards.posts import *; from netbbs.files.areas import *; from netbbs.files.entries import *
from netbbs.chat.channels import create_channel; from netbbs.communities import create_community
from netbbs.mail import send_mail, list_inbox, mark_read; from netbbs.moderation.roles import *; from netbbs.moderation.blocklist import block_user
db = Database(p); S = create_user(db, "sysop", password="longenough1", user_level=255)
us = [create_user(db, f"user{i}", password="longenough1", user_level=10) for i in range(8)]
def step(n, f):
    try: return f()
    except Exception as e: print("   seed skipped", n, type(e).__name__, str(e)[:80])
cm = step("community", lambda: create_community(db, "Retro", creator=S)) or step("community", lambda: create_community(db, "Retro", created_by=S))
bs = [create_board(db, f"Board {i}", creator=S, moderated=i==2, max_post_age_days=[None,30,None][i]) for i in range(3)]
for b in bs:
    for i in range(6):
        q = create_post(db, b, us[i], f"s{i} ä", "body\nline"); create_post(db, b, us[i+1], "re", "r", parent_post_id=q.post_id)
        if b is bs[0] and i < 3: step("edit", lambda: edit_post(db, q, b, subject="edited", body="new", edited_by=us[i]))
a = create_file_area(db, "Area", creator=S); [upload_file(db, a, us[i], f"f{i}.txt", bytes([i])*50, description="d") for i in range(4)]
c = step("channel", lambda: create_channel(db, "lounge", creator=S))
for i in range(5): send_mail(db, us[i], us[i+1], f"m{i}", "hello")
step("read", lambda: mark_read(db, us[1], list_inbox(db, us[1])[0]))
grant_permissions(db, us[0], object_type="board", object_id=bs[0].id, permissions=BoardPermission.DELETE, granted_by=S)
block_user(db, us[7], blocked_by=S)
step("deluser", lambda: delete_user(db, us[6], deleted_by=S))
step("disable", lambda: set_user_disabled(db, us[5], True, changed_by=S))
print("  seeded schema", db.connection.execute("pragma user_version").fetchone()[0]); db.close()
