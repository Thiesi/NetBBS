"""Same as r2 through a ^APATH line in the middle of the body: any author on the network can write it."""
from common import *
from dataclasses import replace as rep
logging.disable(logging.CRITICAL)
m=msg(1,"line one\nMARK\nline two"); bad=rep(m,text=m.text.replace(b"MARK",b"\x01PATH: 1/100 \xfd"))
db,s,n,b=setup()
async def t(m,n):
    await m.poll(n); return await m.poll(n)
class Once:
    n=0
files=[OutgoingFile("a.pkt",pkt(msg(10),bad,msg(2),msg(3))),OutgoingFile("b.pkt",pkt(msg(4)))]
async def one(m,n): return await m.poll(n)
st,info=asyncio.run(with_hub(db,n,files,one))
print("hub was told GOT for:",info["hub_confirmed_sent"]); print("last_error:",st.last_error); print("state:",state(db)); db.close()
