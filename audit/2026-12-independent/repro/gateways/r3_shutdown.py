"""Graceful mailer.close() during a call: files already confirmed with M_GOT are gone."""
from common import *
from netbbs.ftn.binkp import encode_frame, read_frame, M_NUL,M_ADR,M_PWD,M_OK,M_FILE,M_GOT,M_EOB
logging.disable(logging.CRITICAL)
db,s,n,b=setup(); got=asyncio.Event() if False else None
async def main():
    got=asyncio.Event()
    async def hub(r,w):
        w.write(encode_frame(M_ADR,b"21:1/100"));
        while (await read_frame(r))[0]!=M_PWD: pass
        w.write(encode_frame(M_OK,b"secure"))
        d=pkt(msg(1),msg(2)); w.write(encode_frame(M_FILE,b"a.pkt %d 1 0"%len(d))+encode_frame(None,d))
        while True:
            c,a=await read_frame(r)
            if c==M_GOT: print("hub received M_GOT:",a.decode()); got.set(); break
        await asyncio.sleep(3); w.close()
    async def t(m,n):
        await m.start(); await got.wait(); await m.close()   # what __main__ does at shutdown
    return await with_hub(db,n,[],t,hub)
asyncio.run(main()); print("after shutdown:",state(db)); db.close()
