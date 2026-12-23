"""Caller has the board list open; SysOp raises the read level; caller pages on."""
from common import *
from netbbs.boards.boards import create_board, update_board
from netbbs.boards.posts import create_post
from netbbs.net import board_flow
from netbbs.communities import meets_read_gate
from netbbs.boards.boards import get_board_by_name
from tests.test_board_list_and_reader import FakeSession
db=newdb(); other=Database(db.path); s=user(db,"sysop",255); al=user(db,"alice",10)
b=create_board(db,"Board",creator=s)
for i in range(60): create_post(db,b,s,f"post {i}","x")
class S(FakeSession):
    n=0; mark=0
    async def read_editor_key(self,*a,**k):
        self.n+=1
        if self.n==2:
            self.mark=len(self.written)
            update_board(other,b,name=b.name,description=None,min_read_level=200,min_write_level=200,category_id=None,pinned=False,moderated=False,max_post_age_days=None,min_age=None,name_requirement=None,community_id=None,allow_color=False,changed_by=s)
            create_post(other,get_board_by_name(other,"Board"),s,"zz staff only text","secret")
        return await super().read_editor_key(*a,**k)
se=S(["<",">",">",">","b","b"]); asyncio.run(board_flow._show_board(se,db,b,al))
t=SGR.sub("","".join(se.written[se.mark:]))
print("alice passes the read gate now:",meets_read_gate(db,al,get_board_by_name(db,"Board")),"| post written after the change is listed to her:","zz staff only" in t)
print("rows drawn after the change:",re.findall(r"post \d+|zz staff only text",t)[-4:])
other.close(); db.close()
