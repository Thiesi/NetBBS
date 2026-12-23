"""A helper with a posting grant is composing when the SysOp revokes the grant. Expected: a refusal, text kept."""
from _setup import *
s, h = login(PORT, SYSOP, SYSOP_PW), ensure(PORT, "helphal")
if not rows(PORT, "select 1 from boards where name='Announce'"):
    console(s); s.send("c", quiet=.5); s.send("m", quiet=.5); s.send("c", quiet=.5); s.send("01", quiet=.4); s.line("Announce", quiet=.4); s.send("04", quiet=.4); s.send("\x15255\r", quiet=.4); s.send("s", quiet=.7)
console(s); s.send("c", quiet=.5); s.send("g", quiet=.6); s.send("01", quiet=.5); find(s, "helphal"); s.send("02", quiet=.6); print(s.show())
for want in ("One message board", "One board", "A message board", "Message board", "Announce"):
    try: pick(s, want); print("picked", want)
    except AssertionError: pass
print(s.show()); s.send("04", quiet=.6); print(s.show())
