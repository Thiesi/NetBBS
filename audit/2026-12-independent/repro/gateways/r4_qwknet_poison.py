"""A QWKnet hub packet with one hostile field: nothing after it is ever tossed; the hub serves it forever."""
import asyncio,datetime,tempfile,pathlib,logging,io,zipfile
from aiohttp import web
from netbbs.auth.users import SYSOP_LEVEL, create_user
from netbbs.boards.boards import create_board
from netbbs.qwk.packet import Conference,PacketInfo,PacketMessage,build_packet
from netbbs.qwknet.exchange import list_held
from netbbs.qwknet.networks import QwknetNetwork,save_network,map_conference,get_network
from netbbs.qwknet.mailer import QwknetMailer
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane
logging.disable(logging.CRITICAL)
W=datetime.datetime(2026,10,1,12,30); HERE=pathlib.Path(__file__).parent
def m(n,**h): return PacketMessage(conference=2001,number=n,when=W,to="All",sender="Joe",subject=f"Msg {n}",body="Hi",headers={"Message-ID":f"<{n}@X>",**h})
def packet(*ms): return build_packet(PacketInfo("VERT","Vert","RELINK",W),[Conference(0,"Mail"),Conference(2001,"General")],list(ms))
def readd(data,name,content):
    i=zipfile.ZipFile(io.BytesIO(data)); o=io.BytesIO()
    with zipfile.ZipFile(o,"w") as z:
        for x in i.infolist(): z.writestr(x.filename,content if x.filename==name else i.read(x))
    return o.getvalue()
CASES={"control: clean packet":packet(m(1),m(2),m(3)),
 "WhenWritten year 0001 +1400":packet(m(1),m(2,WhenWritten="00010101000000+1400"),m(3)),
 "TOREADER.EXT 'AREA \\xfd a'":readd(packet(m(1),m(2),m(3)),"TOREADER.EXT",b"AREA \xfd a\r\n")}
async def run(label,data):
    d=pathlib.Path(tempfile.mkdtemp(prefix="db-")); db=Database(d/"n.db"); s=create_user(db,"sysop",password="hunter2pw",user_level=SYSOP_LEVEL); b=create_board(db,"General",creator=s)
    log=[]; pending=[data]
    async def h(r):
        if r.method=="GET":
            log.append("GET"); return web.Response(body=pending[0]) if pending else web.Response(status=204)
        if "received" in r.query: log.append("CONFIRMED"); pending.clear(); return web.Response(status=204)
        return web.Response(status=200)
    app=web.Application(); app.router.add_route("*","/qwk.ssjs",h); rn=web.AppRunner(app); await rn.setup(); site=web.TCPSite(rn,"127.0.0.1",0); await site.start()
    n=save_network(db,QwknetNetwork(name="DOVE",our_id="RELINK",hub_id="VERT",host="127.0.0.1",port=site._server.sockets[0].getsockname()[1],transport="http",password="x",enabled=True)); map_conference(db,b,n.id,2001)
    lane=DatabaseLane(db.path); q=QwknetMailer(lane)
    for i in range(3):
        try: r=await q.poll(get_network(db,n.id))
        except Exception as e: r=f"ESCAPED {type(e).__name__}: {e}"
        print(f"  call {i+1}: {r}")
    print("  hub log:",log,"| posts:",[r["subject"] for r in db.connection.execute("select subject from posts order by id")],"| held:",list_held(db,n.id),"| last_poll_at, outcome:",tuple(db.connection.execute("select last_poll_at,last_poll_outcome from qwknet_networks").fetchone()))
    lane.close(); await rn.cleanup(); db.close()
for k,v in CASES.items(): print(k); asyncio.run(run(k,v))
