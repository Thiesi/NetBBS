import asyncio
from tests.test_door_events import *
from tests.test_door_events import _bot,_events_on,_drop
from netbbs.bots.runtime import BotRuntime
from netbbs.doors.outbound import drain
def test_top_restarts_bot(db,lane,hub,presence,sysop,alice,bob,channel,door,tmp_path):
    _events_on(db,door,sysop); b=_bot(db,sysop,channel,door,queries=["top"])
    _drop(tmp_path,{"standings":{"title":"Hall","rows":[{"user_id":2**63,"value":"1"}]}}); print("drain",drain(db,door,tmp_path))
    async def run():
        rt=BotRuntime(lane,hub,presence=presence,poll_seconds=.03,restart_seconds=.03); pid=ParticipantId(bob.username,1); q=hub.join(channel.name,pid); rt.start()
        try:
            await eventually(lambda:b.id in rt.running_ids); presence.enter(bob.username)
            for i in range(2):
                await eventually(lambda:b.id in rt.running_ids); proc=rt.workers[b.id].proc
                m=record_message(db,channel,kind="message",author_label=bob.username,body="!top"); await rt.addressed(channel,bob,m,pid)
                async with asyncio.timeout(15):
                    while True:
                        x=await q.get(); t=str(getattr(x,"text","") or getattr(x,"body","") or x); print("caller sees:",t[:150])
                        if "stopped before replying" in t or "Standings" in t: break
                await asyncio.sleep(.5); print("same process after !top:",rt.workers[b.id].proc is proc)
        finally: await rt.close()
    asyncio.run(run())
