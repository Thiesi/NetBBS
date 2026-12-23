"""1. A members-only channel created in the console admits nobody, its SysOp included.
2. Find shows a members-only channel's retained chat to a non-member.
Contract: design 6.6 "search can never be a side-channel that reveals a restricted resource's existence or content"."""
from _setup import *
s, m, v = login(PORT, SYSOP, SYSOP_PW), ensure(PORT, "innermia"), ensure(PORT, "snoopval")
def channels(x): menu(x); x.send("c", quiet=.7)
def make(name, members_only):
    if rows(PORT, "select 1 from channels where name=?", name): return
    console(s); s.send("c", quiet=.5); s.send("l", quiet=.5); s.send("c", quiet=.5); s.send("01", quiet=.4); s.line(name, quiet=.4)
    if members_only: s.send("10", quiet=.4)
    s.send("s", quiet=.7)
make("sealed", True); channels(s); pick(s, "sealed", quiet=1); check("the SysOp can enter the members-only channel they created", s.has(r"#sealed\["), tail(s, 2).replace("\n", "|"))
make("attic", False)
channels(s); pick(s, "attic", quiet=1.2)
if s.has(r"#attic\["):
    s.line("/grantaccess innermia", quiet=.6); s.line("the zebracode is 4711", quiet=.6); s.line("/quit", quiet=.6)
if not rows(PORT, "select 1 from channels where name='attic' and members_only=1"):
    console(s); s.send("c", quiet=.5); s.send("l", quiet=.5); s.send("l", quiet=.6); pick(s, "attic"); s.send("10", quiet=.5); s.send("s", quiet=.7); print(tail(s, 2))
print(rows(PORT, "select members_only from channels where name='attic'"), rows(PORT, "select body from channel_messages where body like '%zebracode%'"))
assert rows(PORT, "select 1 from channel_messages where body like '%zebracode%'"), "precondition"
channels(m); pick(m, "attic", quiet=1.2); check("granted member enters after it is made members-only", m.has(r"#attic\["))
channels(v); pick(v, "attic", quiet=1.2); check("non-member cannot enter", not v.has(r"#attic\["), tail(v, 2).replace("\n", "|"))
menu(v); v.send("/", quiet=.6); v.line("zebracode", quiet=1); print(v.show())
check("Find does not show the channel text to a non-member", "zebracode" not in v.show().split("Choice")[0].replace("Find: zebracode", ""))
