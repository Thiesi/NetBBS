"""Settings/grants changed by a second connection (another session) while a caller has the compose screen open. Drives the real _show_board."""
from common import *
from netbbs.boards.boards import create_board, update_board, get_board_by_name
from netbbs.boards.posts import list_pending_posts, list_posts_page
from netbbs.moderation.roles import BoardPermission, grant_permissions, revoke_permissions
from netbbs.net import board_flow
from tests.test_replies import FakeSession
import tests.test_replies as tr
db=newdb(); other=Database(db.path) if hasattr(db,'path') else None
s=user(db,"sysop",255); al=user(db,"alice",10);
class S(FakeSession):
    """runs hook when the marker input is consumed"""
    def __init__(self, inputs, hook): super().__init__(inputs); self.hook=hook
    def _pop(self):
        while self._inputs and self._inputs[0]=="@HOOK":
            self._inputs.pop(0); self.hook(); self.fired=True
    async def read_line(self,*a,**k):
        self._pop(); return await super().read_line(*a,**k)
    async def read_editor_key(self,*a,**k):
        self._pop(); return await super().read_editor_key(*a,**k)
    async def read_key(self,*a,**k):
        self._pop(); return await super().read_key(*a,**k)
def upd(b, **ch):
    b=get_board_by_name(other,b.name)
    kw=dict(name=b.name,description=b.description,min_read_level=b.min_read_level,min_write_level=b.min_write_level,category_id=None,pinned=False,moderated=b.moderated,max_post_age_days=None,min_age=b.min_age,name_requirement=b.name_requirement,community_id=None,allow_color=False,changed_by=s)
    kw.update(ch); update_board(other,b,**kw)
KEYS=["p","Hello","Some text","/done","@HOOK","p","b"]
def case(name, change, grant=None, **board):
    b=create_board(db,name,creator=s,**board)
    if grant: grant_permissions(db,al,object_type="board",object_id=b.id,permissions=grant,granted_by=s)
    se=S(list(KEYS), lambda: change(b))
    err=None
    try: asyncio.run(board_flow._show_board(se,db,b,al))
    except BaseException as e: err=repr(e)
    import glob; drafts=[Path(p).name for p in glob.glob(str(TMP/"*_drafts"/"*"))]
    rows=db.connection.execute("select subject,status from posts where board_id=?",(b.id,)).fetchall()
    print(f"{name}: hook_ran={getattr(se,'fired',False)} stored={[tuple(r) for r in rows]} raised={err} drafts={drafts} said={'Posted.' if 'Posted.' in vis(se) else 'Submitted' if 'Submitted' in vis(se) else '-'}")
case("control", lambda b: None)
case("moderation switched on", lambda b: upd(b,moderated=True))
case("write level raised to 200", lambda b: upd(b,min_write_level=200))
case("read+write level raised to 200", lambda b: upd(b,min_read_level=200,min_write_level=200))
case("min age 18 set", lambda b: upd(b,min_age=18))
case("verified name required", lambda b: upd(b,name_requirement="verified"))
case("write grant revoked", lambda b: revoke_permissions(other,al,object_type="board",object_id=b.id,permissions=BoardPermission.WRITE,revoked_by=s), grant=BoardPermission.WRITE, min_write_level=255)
other.close(); db.close()
