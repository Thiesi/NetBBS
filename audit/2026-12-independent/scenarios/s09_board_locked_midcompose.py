"""SysOp tightens a board while a caller is composing on it."""
from _setup import *
what = sys.argv[5]; key, val, bn = {"moderated": ("10", None, "LockA"), "level": ("04", "200", "LockB")}[what]
s, v = login(PORT, SYSOP, SYSOP_PW), ensure(PORT, "lock" + what[:3])
if not rows(PORT, "select 1 from boards where name=?", bn):
    console(s); s.send("c", quiet=.5); s.send("m", quiet=.5); s.send("c", quiet=.5); s.send("01", quiet=.4); s.line(bn, quiet=.4); s.send("s", quiet=.7)
board(v, bn); v.send("p", quiet=.6); compose(v, "During the lock", "should not go live")
console(s); s.send("c", quiet=.5); s.send("m", quiet=.5); s.send("l", quiet=.6); pick(s, bn); s.send(key, quiet=.5)
if val: s.send("\x15" + val + "\r", quiet=.5)
s.send("s", quiet=.8); print("SYSOP:", tail(s, 3).replace("\n", "|")); print("stored settings:", rows(PORT, "select moderated,min_write_level from boards where name=?", bn))
v.send("p", quiet=1); print("CALLER:", tail(v, 3).replace("\n", "|"))
r = rows(PORT, "select p.subject,p.status from posts p join boards b on b.id=p.board_id where b.name=? order by p.id desc limit 1", bn); print("stored:", r)
check(f"{what}: the new setting governs the post", not r or r[0][1] != "approved")
