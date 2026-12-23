"""A damaged or encrypted ZIP member escapes unpack_bundle; every later file of the session is lost."""
from common import *
from netbbs.ftn.bundle import build_bundle, unpack_bundle
import struct
logging.disable(logging.CRITICAL)
good=build_bundle([("b.pkt",pkt(msg(2,"in the good bundle")))])
z=build_bundle([("a.pkt",pkt(msg(1,"x"*3000)))])
enc=bytearray(z); enc[6]|=1; cd=enc.find(b"PK\x01\x02"); enc[cd+8]|=1
cor=bytearray(z); off=30+5; cor[off:off+12]=b"\xff"*12
for label,bad in (("encrypted flag",bytes(enc)),("corrupt deflate",bytes(cor))):
    try: unpack_bundle(bad)
    except Exception as e: print(label,"-> unpack_bundle raises",type(e).__module__,type(e).__name__,e)
    db,s,n,b=setup()
    async def t(m,n): return await m.poll(n)
    st,info=asyncio.run(with_hub(db,n,[OutgoingFile("00000063.we0",bad),OutgoingFile("00000063.we1",good),OutgoingFile("news.txt",b"plain file")],t))
    print("  hub was told GOT for:",info["hub_confirmed_sent"]); print("  node last_error:",st.last_error); print("  node state:",state(db)); db.close()
