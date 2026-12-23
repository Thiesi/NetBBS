"""SysOp releases a held packet (unsecure session) whose 1st message has a SEEN-BY byte 0xFD: the item is deleted first, then the toss raises."""
from common import *; from netbbs.ftn import tosser
logging.disable(50); db,s,n,b=setup()
from dataclasses import replace as rep; m1=msg(1); bad=rep(m1,text=m1.text+b"SEEN-BY: 1/100 \xfd\r")
data=pkt(bad,msg(2),msg(3))
r=tosser.toss_packet(db,n,data,secure=False,remote_address=str(HUB),file_name="a.pkt")
print("unsecure:",r.held,state(db))
hid=queue.list_held(db)[0].id
try: print(tosser.release_held(db,n,hid))
except Exception as e: print("release_held RAISED",type(e).__name__,e)
print("after:",state(db))
