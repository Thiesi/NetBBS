"""Is typed text kept as a draft when composition is ended for the caller?

Contract: SysOp handbook, "Changes reach callers who are online": "Text they were
composing is kept as a draft." User handbook, line editor tip: "Both editors keep
what you have typed if the connection drops."
"""
from _setup import *
import os
where, how = sys.argv[5], sys.argv[6]            # editor|review, demote|hangup|idle
name = f"dr{where[0]}{how[0]}"
boardname = "Members" if how == "demote" else "General"
x = ensure(PORT, name)
if how == "demote":
    s = login(PORT, SYSOP, SYSOP_PW); set_level(s, name, 10); x.pump(1)
board(x, boardname); x.send("p", quiet=.6)
compose(x, "Kept?", "an hour of typing", review=where == "review")
assert x.has("Review composition") == (where == "review"), x.show()
if how == "demote":
    set_level(s, name, 0); x.pump(1.5); print("caller sees:", tail(x, 2).replace("\n", " | ")); set_level(s, name, 10); s.hangup()
else:
    x.hangup(); time.sleep(1.5); x = login(PORT, name)
board(x, boardname); x.pump(.5)
offered = x.has("(?i)saved post draft|\\[D\\]raft")
check(f"draft kept: {where}, {how}", offered, "" if offered else "board screen offers no draft; text is gone")
print("draft files:", os.listdir(DB + "_drafts") if os.path.isdir(DB + "_drafts") else None)
