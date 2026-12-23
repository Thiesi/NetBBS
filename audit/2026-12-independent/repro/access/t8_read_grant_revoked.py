"""Real _show_board / enter_file_area for a caller let in by a READ grant; the grant is revoked by another session, then the caller presses a key that reloads the list."""
from common import *
from netbbs.boards.boards import create_board
from netbbs.boards.posts import create_post
from netbbs.files.areas import create_file_area
from netbbs.files.entries import upload_file
from netbbs.moderation.roles import BoardPermission as P, grant_permissions, revoke_permissions
from netbbs.net import board_flow, file_flow
from tests.test_board_list_and_reader import FakeSession
db=newdb(); lane=DatabaseLane(db.path); other=Database(db.path); s=user(db,"sysop",255); al=user(db,"alice",10)
class S(FakeSession):
    hook=None
    async def read_editor_key(self,*a,**k):
        self.n=getattr(self,"n",0)+1; self.log=getattr(self,"log",[])+[len(self.written)]
        if self.n==2: self.hook()
        return await super().read_editor_key(*a,**k)
b=create_board(db,"Private",creator=s,min_read_level=200); a=create_file_area(db,"PrivArea",creator=s,min_read_level=200)
for i in range(60): create_post(db,b,s,f"post {i}","x"); upload_file(db,a,s,f"f{i}.txt",b"%d"%i)
for revoke in (False,True):
  for kind,obj,run in (("board",b,lambda se: board_flow._show_board(se,db,b,al)),("file_area",a,lambda se: file_flow.enter_file_area(se,lane,a,al))):
    grant_permissions(db,al,object_type=kind,object_id=obj.id,permissions=P.READ,granted_by=s)
    se=S(["<","<","b","b"]); se.hook=(lambda: revoke_permissions(other,al,object_type=kind,object_id=obj.id,permissions=P.READ,revoked_by=s)) if revoke else (lambda: None)
    err=None
    try: asyncio.run(run(se))
    except BaseException as e: err=repr(e)
    print(f"{kind}: revoked={revoke} keys={se.n} raised={err}"); t="".join(se.written[se.log[1]:]) if len(se.log)>1 else ""; print("   after 2nd key:", re.findall(r"post \d+|f\d+\.txt",SGR.sub("",t))[:4])
lane.close(); other.close(); db.close()
