from common import *
from netbbs.boards.boards import create_board
from netbbs.boards.posts import create_post, tombstone_post, edit_post, list_posts_page
from netbbs.activity import ensure_board_baseline, unread_replies_to
from netbbs.net import scan_and_find
from netbbs.chat.hub import ChatHub
from netbbs.chat.mailbox import MessageMailbox
from netbbs.chat.presence import PresenceRegistry
from netbbs.net.char_input import InputHistory
from tests.test_board_list_and_reader import FakeSession
import time
db=newdb(); lane=DatabaseLane(db.path); s=user(db,"sysop",255); al=user(db,"alice",10); bob=user(db,"bob",10)
b=create_board(db,"General",creator=s)
root=create_post(db,b,al,"My question","hi"); ensure_board_baseline(db,al,b); time.sleep(.05)
r1=create_post(db,b,bob,"Alice lives at 12 Elm Street","x",parent_post_id=root.post_id); time.sleep(.05)
r2=create_post(db,b,bob,"Re: you are a [slur]","x",parent_post_id=root.post_id); time.sleep(.05)
tombstone_post(db,r1,b,tombstoned_by=s); time.sleep(.05)
edit_post(db,r2,b,subject="Re: [subject edited by moderator]",body="x",edited_by=s)
print("board list:", [p.subject for p in list_posts_page(db,b,al).posts])
def run(keys):
    se=FakeSession(keys)
    try: asyncio.run(scan_and_find._new_scan_screen(se,db,lane,ChatHub(),PresenceRegistry(),MessageMailbox(),InputHistory(),al))
    except AssertionError as ex: print("  (script end)",ex)
    return vis(se)
t=run(["r","b","b"])
for line in t.splitlines():
    if "Elm" in line or "slur" in line or "Replies to you" in line or "removed" in line: print("SCAN|",line.strip())
lane.close(); db.close()
