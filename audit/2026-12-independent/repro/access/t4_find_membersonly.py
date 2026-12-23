from common import *
from netbbs.chat.channels import create_channel
from netbbs.chat.scrollback import record_message
from netbbs.chat.hub import ChatHub
from netbbs.chat.mailbox import MessageMailbox
from netbbs.chat.presence import PresenceRegistry
from netbbs.chat.moderation import ban_user
from netbbs.net.char_input import InputHistory
from netbbs.net import scan_and_find
from netbbs.net.chat_flow import _authorize_channel_entry, list_visible_channels_for
from tests.test_board_list_and_reader import FakeSession
import inspect
db=newdb(); lane=DatabaseLane(db.path); s=user(db,"sysop",255); bob=user(db,"bob",10); al=user(db,"alice",10)
def mk(name, **k):
    c=create_channel(db,name,creator=s,**k)
    record_message(db,c,kind="message",author_label="bob",author_fingerprint=None,author_user_id=bob.id,body=f"zebra secret spoken in {name}")
    return c
chs=[mk("control"),mk("membersonly",members_only=True),mk("hiddenmembers",members_only=True,hidden=True),mk("namegated",name_requirement="verified"),mk("agegated18",min_age=18),mk("level200",min_level=200),mk("bannedhere")]
ban_user(db,chs[-1],al,duration=None,reason="x",banned_by=s) if "banned_by" in inspect.signature(ban_user).parameters else ban_user(db,chs[-1],al,None,"x",s)
print("listed:",[c.name for c in list_visible_channels_for(db,al)])
for c in chs: print(f"enter #{c.name}:", _authorize_channel_entry(db,c,al))
print(inspect.signature(scan_and_find._find_screen))
se=FakeSession(["zebra","b","b","b"])
try: asyncio.run(scan_and_find._find_screen(se,db,lane,ChatHub(),PresenceRegistry(),MessageMailbox(),InputHistory(),al))
except AssertionError as e: print("end",e)
for l in vis(se).splitlines():
    if "zebra" in l or "CHAT" in l.upper(): print("FIND|",l.strip())
se=FakeSession(["b"])
asyncio.run(scan_and_find._new_scan_screen(se,db,lane,ChatHub(),PresenceRegistry(),MessageMailbox(),InputHistory(),al))
for l in vis(se).splitlines():
    if "channel" in l: print("SCAN|",l.strip())
lane.close(); db.close()
