"""One SEEN-BY byte 0xFD (CP437 superscript two) raises ValueError out of toss_packet."""
from common import *
from dataclasses import replace as rep
logging.disable(logging.CRITICAL)
m1=msg(1); bad=rep(m1,text=m1.text+b"SEEN-BY: 1/100 \xfd\r")
nov=rep(msg(1),text=msg(1).text+b"SEEN-BY: 1/"+b"9"*5000+b"\r")
for label,b0 in (("0xFD",bad),("5000 digits",nov)):
    db,s,n,b=setup()
    async def t(m,n): return await m.poll(n)
    st,info=asyncio.run(with_hub(db,n,[OutgoingFile("a.pkt",pkt(b0,msg(2),msg(3))),OutgoingFile("b.pkt",pkt(msg(4)))],t))
    print(label,"| hub was told GOT for:",info["hub_confirmed_sent"]); print("  node last_error:",st.last_error); print("  node state:",state(db)); db.close()
