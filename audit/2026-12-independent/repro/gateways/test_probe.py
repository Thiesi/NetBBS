"""Run from the checkout: pytest <this file>. Doors (cleanup), bot !top crash, MRC handler fuzz."""
import asyncio,random,sys,tempfile,time,pathlib,os,json,re
import pytest
from netbbs.doors import create_door
from netbbs.doors.runtime import run_door
from netbbs.chat.hub import ChatHub,ParticipantId
from netbbs.chat.scrollback import record_message
from netbbs.mrc.bridge import MrcState
from netbbs.mrc.protocol import parse_line
from netbbs.mrc.settings import set_mrc_room
from tests.mrc_fake_hub import FakeMrcHub
from tests.test_doors_runtime import FakeSession,_write_script,player
from tests.test_mrc_bridge import _connected_bridge,_enable,alice,db,lane,lobby,sysop
WD=[]
@pytest.fixture(autouse=True)
def _wd(monkeypatch):
    real=tempfile.mkdtemp; WD.clear()
    def mk(*a,**k):
        r=real(*a,**k); WD.append(pathlib.Path(r)); return r
    monkeypatch.setattr(tempfile,"mkdtemp",mk)
CASES={
 "crash":("import sys;print('hi',flush=True);sys.exit(3)","none","crashed"),
 "disconnect":("import time\nwhile True: time.sleep(.05)","disconnect","caller_disconnected"),
 "timeout":("import time\nwhile True: time.sleep(.05)","timeout","timed_out"),
 "flood_disconnect":("import sys\nwhile True: sys.stdout.buffer.write(b'x'*65536)","disconnect","caller_disconnected"),
 "flood_slow_timeout":("import sys\nwhile True: sys.stdout.buffer.write(b'x'*65536)","slow","timed_out"),
 "never_reads_input":("import time\nwhile True: time.sleep(.05)","input","timed_out"),
 "closes_stdout_and_stays":("import os,time\nos.close(1);os.close(2)\nwhile True: time.sleep(.05)","timeout","timed_out"),
}
@pytest.mark.parametrize("name",CASES)
def test_door(name,db,lane,player,tmp_path):
    body,how,want=CASES[name]; s=_write_script(tmp_path,name+".py",f"import os\nopen(r'{tmp_path}/pid','w').write(str(os.getpid()))\n"+body)
    d=create_door(db,name[:20],sys.executable,args=(str(s),),creator=player)
    class S(FakeSession):
        async def write_raw(self,data):
            if how=="slow": await asyncio.sleep(.2)
            self.written.extend(data);
            if len(self.written)>10**6: self.written.clear(); await asyncio.sleep(0)
    async def go():
        ses=S(); t0=time.monotonic(); t=asyncio.create_task(run_door(ses,lane,d,player,wall_time_limit_seconds=2 if want=="timed_out" else 20))
        await asyncio.sleep(1)
        if how=="input": ses.type_in("y"*2_000_000)
        if how=="disconnect": ses.disconnect()
        r=await asyncio.wait_for(t,15); return r,time.monotonic()-t0
    r,el=asyncio.run(go()); import ctypes
    pid=int((tmp_path/"pid").read_text()); h=ctypes.windll.kernel32.OpenProcess(0x1000,False,pid); code=ctypes.c_ulong(); alive=False
    if h: ctypes.windll.kernel32.GetExitCodeProcess(h,ctypes.byref(code)); alive=code.value==259; ctypes.windll.kernel32.CloseHandle(h)
    print(name,r.reason,r.exit_code,f"{el:.1f}s workdirs left:",[str(w) for w in WD if w.exists()],"of",len(WD),"alive:",alive)
    assert r.reason==want and WD and not any(w.exists() for w in WD) and not alive
def test_mrc_fuzz(db,lane,lobby,alice):
    rnd=random.Random(5); atoms=["SERVER","CLIENT","alice","bob","My_Board","Site","lobby","","NOTME","ALL","ctcp_echo_channel","\x1b[2J","\x1b]0;x\x07","|04","|UN","\xfd","\x9b31m","%s","{0}","9"*400,"USERLIST:","USERROOM:x","USERNICK:evil","ROOMTOPIC:lobby:hi","STATS:1 2 3 4","STATS:x","PING","PONG","NOTIFY:hello","BANNER:x","LIST","*.: #room 3 topic","[CTCP] bob alice PING","[CTCP-REPLY] VERSION x","* bob waves","<bob> hi","bob [A B] text","(((((","- bob has left","HELLO","1e999","nan"]
    async def go():
        fake=FakeMrcHub(); await fake.start(); _enable(db,fake.port); set_mrc_room(db,lobby,"lobby"); hub=ChatHub(); q=hub.join(lobby.name,ParticipantId("alice",1))
        b=await _connected_bridge(db,lane,hub,fake); bad=[]; esc=0; seen=0
        try:
            await fake.wait_for(lambda p:p.body.startswith("NEWROOM:")); end=time.monotonic()+12; n=0
            while time.monotonic()<end:
                line="~".join("".join(rnd.choice(atoms) for _ in range(rnd.choice((1,1,1,2,3)))) for _ in range(rnd.choice((7,7,7,7,8,6))))+"~"
                p=parse_line(line); n+=1
                if p is None: continue
                try: await b._handle_packet(p)
                except ConnectionError: pass
                except Exception as e: bad.append((type(e).__name__,str(e),line))
                while not q.empty():
                    i=q.get_nowait(); seen+=1; t=getattr(i,"text",None) or getattr(i,"body",None) or ""
                    t+=getattr(i,"author_label","") or ""
                    if re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]",t): esc+=1
            print("mrc lines",n,"delivered",seen,"with control chars",esc,"unexpected exceptions",len(bad),bad[:3]); assert not bad and not esc
        finally: await b.close(); await fake.close()
    asyncio.run(go())
