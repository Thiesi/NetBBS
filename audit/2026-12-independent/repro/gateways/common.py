import asyncio, datetime, sys, tempfile, pathlib, logging, os
from dataclasses import replace
from netbbs.auth.users import SYSOP_LEVEL, create_user
from netbbs.boards.boards import create_board
from netbbs.ftn import queue
from netbbs.ftn.address import FtnAddress
from netbbs.ftn.binkp import OutgoingFile, SystemInfo, run_session
from netbbs.ftn.mailer import FtnMailer
from netbbs.ftn.message import FtnMessage, encode_message
from netbbs.ftn.networks import FtnNetwork, save_network, set_board_area
from netbbs.ftn.packet import PacketHeader, build_packet
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane
NODE=FtnAddress(21,1,199); HUB=FtnAddress(21,1,100)
HERE=pathlib.Path(__file__).parent
def setup():
    d=pathlib.Path(tempfile.mkdtemp(prefix="db-"))
    db=Database(d/"node.db")
    s=create_user(db,"sysop",password="hunter2pw",user_level=SYSOP_LEVEL)
    n=save_network(db,FtnNetwork(name="fsxNet",domain="fsxnet",our_address=NODE,uplink_address=HUB,uplink_host="127.0.0.1",session_password="SECRET",enabled=True))
    b=create_board(db,"general",creator=s); set_board_area(db,b,n.id,"FSX_GEN")
    return db,s,n,b
def msg(i,body="hello",**k):
    a=dict(to_name="All",from_name="Hub Person",subject=f"Msg {i}",body=body,area="FSX_GEN",date=datetime.datetime(2026,10,7,9,0),kludges=[("MSGID",f"21:1/100 {i:08x}")],origin="Hub (21:1/100)",orig_net=1,orig_node=100,dest_net=1,dest_node=199); a.update(k)
    return encode_message(FtnMessage(**a))
def pkt(*m): return build_packet(PacketHeader(orig=HUB,dest=NODE,created=None),list(m))
async def with_hub(db,n,files,test,handler=None):
    info={}
    async def handle(r,w):
        try:
            res=await run_session(r,w,originating=False,our_addresses=[HUB],system=SystemInfo("Hub","op"),password_for=lambda a:"SECRET",outgoing_for=lambda a,s:list(files),timeout=5)
            info["hub_confirmed_sent"]=res.sent
        except Exception as e:
            info["hub_error"]=repr(e); info["hub_confirmed_sent"]=getattr(getattr(e,"result",None),"sent",None)
        finally: w.close()
    srv=await asyncio.start_server(handler or handle,"127.0.0.1",0)
    n=save_network(db,replace(n,uplink_port=srv.sockets[0].getsockname()[1]))
    lane=DatabaseLane(db.path); m=FtnMailer(lane)
    try: r=await test(m,n)
    finally:
        await m.close(); await asyncio.sleep(.2); lane.close(); srv.close()
    return r,info
def state(db):
    c=db.connection.execute
    return dict(posts=[r["subject"] for r in c("SELECT subject FROM posts ORDER BY id")],held=[(h.file_name,h.reason) for h in queue.list_held(db)])
