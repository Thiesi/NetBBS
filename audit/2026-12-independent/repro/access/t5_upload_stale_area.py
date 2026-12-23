"""Real _handle_upload; the area's settings / the caller's grant change (second connection) while the Zmodem transfer runs."""
from common import *
import hashlib
from netbbs.files.areas import create_file_area, get_file_area_by_name, update_file_area
from netbbs.files.entries import list_files_page
from netbbs.moderation.roles import BoardPermission as FileAreaPermission, grant_permissions, revoke_permissions
from netbbs.net import file_flow
from tests.test_board_list_and_reader import FakeSession
import inspect
from types import SimpleNamespace
db=newdb(); lane=DatabaseLane(db.path); other=Database(db.path); s=user(db,"sysop",255); al=user(db,"alice",10)
names=[p for p in inspect.signature(update_file_area).parameters if p not in("db","area","changed_by","age_requirement")]
def upd(a, **ch):
    kw={n:getattr(a,n) for n in names if hasattr(a,n)}; kw.update(ch); update_file_area(other,a,changed_by=s,**kw)
file_flow.supports_zmodem=lambda s: True
def case(name, change, grant=None, **k):
    a=create_file_area(db,name,creator=s,**k)
    if grant: grant_permissions(db,al,object_type="file_area",object_id=a.id,permissions=grant,granted_by=s)
    async def recv(session,*,max_bytes,dest_path):
        dest_path.write_bytes(b"data"+name.encode()); change(a)
        d=dest_path.read_bytes(); return SimpleNamespace(filename="f.txt",sha256=hashlib.sha256(d).hexdigest(),size_bytes=len(d))
    file_flow.zmodem.receive_file=recv
    err=None
    try: asyncio.run(file_flow._handle_upload(FakeSession([]),lane,a,al))
    except BaseException as e: err=repr(e)
    print(f"{name}: stored={[tuple(r) for r in other.connection.execute('select filename,status from files where area_id=?',(a.id,))]} raised={err}")
case("control",lambda a:None)
case("moderation switched on",lambda a:upd(a,moderated=True))
case("write level raised to 200",lambda a:upd(a,min_write_level=200))
case("min age 18 set",lambda a:upd(a,min_age=18))
case("write grant revoked",lambda a:revoke_permissions(other,al,object_type="file_area",object_id=a.id,permissions=FileAreaPermission.WRITE,revoked_by=s),grant=FileAreaPermission.WRITE,min_write_level=255)
lane.close(); other.close(); db.close()
