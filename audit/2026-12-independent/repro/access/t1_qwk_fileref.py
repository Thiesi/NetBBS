from common import *
from netbbs.boards.boards import create_board
from netbbs.boards.posts import create_post
from netbbs.files.areas import create_file_area
from netbbs.files.entries import upload_file
from netbbs.file_refs import ref_for_entry, open_ref
from netbbs.activity import follow, ensure_board_baseline
from netbbs.qwk.offline import build_caller_packet
from netbbs.qwk.packet import read_packet
from netbbs.net import board_flow
from netbbs.mail import send_mail
from tests.test_board_list_and_reader import FakeSession
db=newdb(); s=user(db,"sysop",255); al=user(db,"alice",10); bob=user(db,"bob",60)
b=create_board(db,"General",creator=s)
follow(db,al,"board",b.id); ensure_board_baseline(db,al,b)
area=create_file_area(db,"Staff secrets",creator=s,min_read_level=50)
e=upload_file(db,area,bob,"salary-list-2026.zip",b"x"*2000)
ref=ref_for_entry(e,area)
p=create_post(db,b,bob,"Look here","see file",files=[ref])
print("open_ref for alice:", open_ref(db,al,ref).state)
pk=build_caller_packet(db,al,include_sent=True)
r=read_packet(pk.data)
print("packet:", [ (m.subject,m.body) for m in getattr(r,"messages",r)])
sess=FakeSession(["0","1","b","b"])
asyncio.run(board_flow._show_board(sess,db,b,al))
t=vis(sess)
print("board reader names file:", "salary-list" in t, "| names area:", "Staff secrets" in t, "| shows closed line:", "can't open" in " ".join(t.split()))
print("reader line:", [l.strip() for l in t.splitlines() if "file area" in l])
# letters with a file
pub=create_file_area(db,"Public",creator=s)
e2=upload_file(db,pub,bob,"minutes.txt",b"hello")
send_mail(db,bob,al,"Minutes","Attached.",files=[ref_for_entry(e2,pub)])
pk=build_caller_packet(db,al,include_sent=True)
r=read_packet(pk.data)
print("letters in packet:", [ (m.subject,m.body) for m in getattr(r,"messages",r) if m.conference==0])
db.close()
