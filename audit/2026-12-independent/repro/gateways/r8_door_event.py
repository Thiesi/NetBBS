"""Door event/standings naming an account id beyond SQLite's INTEGER range."""
import json,tempfile,pathlib,logging
from netbbs.auth.users import create_user
from netbbs.boards.boards import create_board
from netbbs.doors.outbound import *
from netbbs.doors.outbound import OUTBOUND_DIRNAME,drain,enable_outbound,allow_target,results_dir
from netbbs.doors.events import set_events_enabled,public_standings
from netbbs.doors.registry import create_door
from netbbs.storage.database import Database
H=pathlib.Path(__file__).parent; d=pathlib.Path(tempfile.mkdtemp(prefix="db-",dir=H)); db=Database(d/"n.db")
s=create_user(db,"sysop",password="hunter2pw",user_level=255); b=create_board(db,"Chronicle",creator=s); door=create_door(db,"Blacksite","/bin/true",creator=s)
enable_outbound(db,door,enabled_by=s); allow_target(db,door,b,allowed_by=s); set_events_enabled(db,door,True,changed_by=s)
def run(label,*reqs):
    w=pathlib.Path(tempfile.mkdtemp(prefix="wd-",dir=d)); o=w/OUTBOUND_DIRNAME; o.mkdir()
    for i,r in enumerate(reqs): (o/f"{i}.json").write_text(json.dumps(r))
    try: print(label,"-> drain",drain(db,door,w))
    except Exception as e: print(label,"-> drain RAISED",type(e).__name__,e)
    print("   receipts:",sorted((json.loads(p.read_text())["request"],json.loads(p.read_text())["status"]) for p in results_dir(db,door.id).glob(f"{w.name}.*.json")),"left in drop dir:",sorted(p.name for p in o.iterdir()))
post={"subject":"Season","body":"x"}
run("control: unknown small id",{"event":{"type":"rank","title":"T","user_id":999}},post)
run("user_id 2**63",{"event":{"type":"rank","title":"T","user_id":2**63}},post,post)
run("standings, user_id 2**63",{"standings":{"title":"Top","rows":[{"user_id":s.id,"value":"9"},{"user_id":2**63,"value":"1"}]}})
try: print("public_standings:",public_standings(db,door))
except Exception as e: print("public_standings RAISED",type(e).__name__,e)
print("posts:",db.connection.execute("select count(*) from posts").fetchone()[0])
