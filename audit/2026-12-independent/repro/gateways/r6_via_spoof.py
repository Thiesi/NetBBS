"""A caller's post starting with @VIA:/@MSGID:, sent node -> hub through the product's own builder and tosser."""
import tempfile,pathlib,datetime,logging
from netbbs.auth.users import SYSOP_LEVEL,create_user
from netbbs.boards.boards import create_board
from netbbs.boards.posts import create_post
from netbbs.qwknet.exchange import build_uplink_rep,toss_node_rep,queue_post_if_qwknet,list_held
from netbbs.qwknet import networks as N
from netbbs.storage.database import Database
logging.disable(50); H=pathlib.Path(__file__).parent
def node(our,hub):
    db=Database(pathlib.Path(tempfile.mkdtemp(prefix="db-",dir=H))/"n.db"); s=create_user(db,"sysop",password="hunter2pw",user_level=SYSOP_LEVEL); b=create_board(db,"General",creator=s)
    n=N.save_network(db,N.QwknetNetwork(name="DOVE",our_id=our,hub_id=hub,host="127.0.0.1",transport="http",password="x",enabled=True)); N.map_conference(db,b,n.id,2001); return db,s,b,n
A,sa,ba,na=node("RELINK","VERT"); joe=create_user(A,"Joe",password="hunter2pw",user_level=50)
B,sb,bb,nb=node("VERT","TOP")
nn=N.save_node(B,N.QwknetNode(network_id=nb.id,qwk_id="RELINK"),password_hash="x")
try: B.connection.execute("insert into qwknet_node_conferences select ?,2001",(nn.id,)); B.connection.commit()
except Exception: pass
CASES={"control":"Hello\nworld","@VIA: OTHER":"@VIA: OTHER\nHello from elsewhere","@VIA: VERT (hub's own id)":"@VIA: VERT\nHello","quoted @MSGID/@REPLY":"@MSGID: <1.x@Y>\n@REPLY: <2.x@Y>\nwhy do my mails start like this?"}
for i,(k,body) in enumerate(CASES.items()):
    na=N.get_network(A,na.id); p=create_post(A,ba,joe,f"S{i}",body); assert queue_post_if_qwknet(A,p,ba)
    rep=build_uplink_rep(A,na); r=toss_node_rep(B,nb,nn,rep.data)
    from netbbs.qwknet.exchange import confirm_uplink; confirm_uplink(A,na.id,rep.upto)
    row=B.connection.execute("select author_label,subject,body from posts where subject=?",(f"S{i}",)).fetchone()
    print(f"{k}: posts={r.posts} loops={r.loops} held={r.held} dup={r.duplicates} problems={r.problems} ->",tuple(row) if row else None)
