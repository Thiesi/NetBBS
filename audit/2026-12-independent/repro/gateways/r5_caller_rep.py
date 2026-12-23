"""A caller's damaged reply packet: receive_rep must turn it into a report, not an exception."""
import tempfile,pathlib,datetime,logging,warnings
from netbbs.auth.users import create_user
from netbbs.qwk.offline import receive_rep
from netbbs.qwk.offline import get_qwk_bbs_id
from netbbs.qwk.rep import build_rep,OutgoingReply
from netbbs.storage.database import Database
warnings.simplefilter("ignore")
d=pathlib.Path(tempfile.mkdtemp(prefix="db-",dir=pathlib.Path(__file__).parent)); db=Database(d/"n.db"); u=create_user(db,"joe",password="hunter2pw")
bid=get_qwk_bbs_id(db); good=build_rep(bid,[OutgoingReply(1,"All","Joe","Hi","text")])
e=good.rfind(b"PK\x05\x06")
seek=bytearray(good); seek[e+16:e+20]=(int.from_bytes(good[e+16:e+20],"little")+8).to_bytes(4,"little")   # central-directory offset 8 too high
name=bytearray(good); cd=good.find(b"PK\x01\x02"); name[cd+9]|=8; name[cd+46]=0xff                         # member name marked UTF-8, not UTF-8
trunc=good[:len(good)//2]
for label,data in (("control",good),("truncated",trunc),("directory offset off by 8",bytes(seek)),("bad UTF-8 member name",bytes(name))):
    try: r=receive_rep(db,u,data); print(label,"->",r.ok,r.title,r.lines[:2])
    except Exception as x: print(label,"-> ESCAPED",type(x).__name__,x)
db.close()
