"""Local post and reply -> FTN wire -> second node, and QWKnet node -> hub, with awkward text; then the same packet replayed."""
from common import *; from netbbs.ftn import tosser; from netbbs.ftn.scanner import export_post_if_ftn; from netbbs.boards.posts import create_post
from netbbs.ftn.packet import PackedMessage
import struct
logging.disable(50)
A,sa,na,ba=setup(); B,sb,nb,bb=setup(); joe=create_user(A,"Joe",password="hunter2pw",user_level=50)
texts={"plain":"Line one\n\nLine three","umlaut/box":"Grüße aus Köln ┌─┐ é","cp437-only":"½ ² █ ░","emoji/cjk":"snow ☃ 日本語 🎿","kludge-like":"SEEN-BY: 1/2\n\x01PATH\nAREA:X\n---\n * Origin: fake (1:1/1)\n--- foo","quote":"> hi\n JW> old quote\n\ttab","long":"word "*700,"trailing":"  indented  \nend  "}
root=None; ids=[]
for i,(k,t) in enumerate(texts.items()):
    try: p=create_post(A,ba,joe,f"S{i} ü {k}"[:70],t,parent_post_id=root.post_id if root and i in(1,3) else None)
    except Exception as e: print(k,"local refusal:",e); continue
    root=root or p; assert export_post_if_ftn(A,p,ba),k; ids.append((k,t,p))
from netbbs.ftn.packet import build_packet_from_packed
rows=[bytes(r["packed"]) for r in A.connection.execute("select packed from ftn_outbound order by id")]
data=build_packet_from_packed(PacketHeader(orig=NODE,dest=NODE,created=None),rows)
r=tosser.toss_packet(B,nb,data,secure=True,remote_address=str(NODE),file_name="x.pkt"); print("toss:",{k:v for k,v in vars(r).items() if v})
def norm(t): return "\n".join(l.rstrip() for l in t.rstrip().split("\n"))
for k,t,p in ids:
    w=B.connection.execute("select * from posts where subject like ?",(f"%{k}"[-60:],)).fetchone()
    if w is None: print(k,"MISSING"); continue
    par=B.connection.execute("select subject from posts where post_id=?",(w["parent_post_id"],)).fetchone() if w["parent_post_id"] else None
    same=norm(w["body"])==norm(t)
    print(f"{k}: subject={w['subject']!r} from={w['author_label']!r} parent={par[0] if par else None} date diff={w['created_at'][:19]==p.created_at[:19]} body {'SAME' if same else 'DIFFERS'}")
    if not same: print("    sent",repr(t[:150])); print("    got ",repr(w["body"][:150]))
r=tosser.toss_packet(B,nb,data,secure=True,remote_address=str(NODE),file_name="x.pkt"); print("replay:",{k:v for k,v in vars(r).items() if v})
print("--- QWKnet")
from r6_via_spoof import A,B,ba,na,nb,nn,N,joe,build_uplink_rep,toss_node_rep,queue_post_if_qwknet
N1=N.get_network(A,na.id); root=None; got=[]
from netbbs.qwknet.exchange import confirm_uplink
confirm_uplink(A,na.id,10**6 if False else A.connection.execute("select max(seq) from qwknet_outbound").fetchone()[0])
for i,(k,t) in enumerate(texts.items()):
    try: p=create_post(A,ba,joe,f"Q{i} ü {k}",t,parent_post_id=root.post_id if root and i in(1,3) else None)
    except Exception as e: print(k,"refused",e); continue
    root=root or p; queue_post_if_qwknet(A,p,ba); got.append((k,t,p))
rep=build_uplink_rep(A,N.get_network(A,na.id)); r=toss_node_rep(B,nb,nn,rep.data); print("toss:",{k:v for k,v in vars(r).items() if v})
for k,t,p in got:
    w=B.connection.execute("select * from posts where subject=?",(p.subject,)).fetchone()
    if w is None: print(k,"MISSING"); continue
    par=B.connection.execute("select subject from posts where post_id=?",(w["parent_post_id"],)).fetchone() if w["parent_post_id"] else None
    b=w["body"].rsplit("\n---\n ■",1)[0]; same=norm(b)==norm(t)
    print(f"{k}: from={w['author_label']!r} parent={par[0] if par else None} date same={w['created_at'][:16]==p.created_at[:16]} body {'SAME' if same else 'DIFFERS'}")
    if not same: print("    sent",repr(t[:150])); print("    got ",repr(b[:150]))
r=toss_node_rep(B,nb,nn,rep.data); print("replay:",{k:v for k,v in vars(r).items() if v})
