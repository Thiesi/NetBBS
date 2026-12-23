"""Mutation fuzz of in-process parsers; reports exception types outside each one's contract."""
import random,collections,datetime,io,zipfile,sys,time
from common import *
from netbbs.ftn import FtnFormatError
from netbbs.ftn.packet import parse_packet
from netbbs.ftn.message import decode_message
from netbbs.ftn.tic import parse_tic
from netbbs.ftn.bundle import unpack_bundle,build_bundle
from netbbs.ftn.nodelist import parse_nodelist,NodelistError
from netbbs.ftn.nodelist_feed import unpack
from netbbs.qwk.rep import parse_rep,build_rep,OutgoingReply,RepError
from netbbs.qwk.packet import *
from netbbs.qwk.format import QwkFormatError
R=random.Random(7); W=datetime.datetime(2026,10,1,12,30)
P=pkt(*[msg(i,seen_by=[(1,2)],path=[(1,2)]) for i in range(3)])
def pp(d):
    for x in parse_packet(d).messages: decode_message(x)
TIC=b"Area NIX\r\nFile A.ZIP\r\nCrc 12345678\r\nSize 10\r\nFrom 1:2/3\r\nPath 1:2/3 1\r\nSeenby 1:2/3\r\nPw X\r\n"
REP=build_rep("NODE",[OutgoingReply(1,"All","Joe","Hi","text\nmore",headers={"Message-ID":"<a>","WhenWritten":"20260101000000"})],todoor=["AREA 1 D"])
QWK=build_packet(PacketInfo("VERT","V","ME",W),[Conference(0,"M"),Conference(1,"G")],[PacketMessage(1,1,W,"All","Joe","Hi","text",headers={"Message-ID":"<a>"})])
NL=b";A x -- Day number 001 : 00000\r\nZone,1,a,b,c,d,300,CM\r\n,2,a,b,c,d,300,CM,IBN:x.example:24554,INA:y\r\n"
ZN=build_bundle([("NODELIST.001",NL)])
T={"packet+decode":(P,pp,(FtnFormatError,)),"tic":(TIC,parse_tic,(FtnFormatError,)),"ftn zip bundle":(build_bundle([("a.pkt",P)]),unpack_bundle,(FtnFormatError,)),
"qwk rep":(REP,lambda d:parse_rep(d,bbs_id="NODE"),(RepError,)),"qwk hub packet (tosser's except list)":(QWK,read_packet,(QwkFormatError,zipfile.BadZipFile,zipfile.LargeZipFile,NotImplementedError,RuntimeError,EOFError,OSError,__import__("zlib").error)),
"nodelist text":(NL,lambda d:parse_nodelist(d.decode("cp437")),(NodelistError,)),"nodelist zip":(ZN,lambda d:unpack(d,"NODELIST"),(NodelistError,))}
def mut(d):
    b=bytearray(d)
    for _ in range(R.choice((1,1,2,4))):
        k=R.random(); i=R.randrange(len(b))
        if k<.7: b[i]=R.choice((R.randrange(256),0,255,0xfd,0x1b,ord("9")))
        elif k<.8: del b[i:i+R.randrange(1,20)]
        elif k<.9: b[i:i]=bytes(R.randrange(256) for _ in range(R.randrange(1,9)))
        else: del b[i:]
        if not b: b=bytearray(b"x")
    return bytes(b)
for k,(d,f,ok) in T.items():
    c=collections.Counter(); ex={}; t=time.time(); n=0
    while time.time()-t<6:
        n+=1; x=mut(d)
        try: f(x)
        except ok: c["expected refusal"]+=1
        except Exception as e:
            key=type(e).__name__; c[key]+=1; ex.setdefault(key,str(e)[:110])
    print(k,n,dict(c),ex)
