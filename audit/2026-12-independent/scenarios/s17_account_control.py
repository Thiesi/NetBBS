"""Disable and delete an account while its owner is online and has posts, mail and a draft."""
from _setup import *
v = ensure(PORT, "gonegil"); w = ensure(PORT, "witwanda"); s = login(PORT, SYSOP, SYSOP_PW)
board(v, "General"); v.send("p", quiet=.5); compose(v, "Gil was here", "still readable?"); v.send("p", quiet=.8)
menu(v); v.send("e", quiet=.6); v.send("c", quiet=.6); v.line("witwanda", quiet=.6); v.line("From Gil", quiet=.6); v.line("hello", quiet=.3); v.line("/done", quiet=.7); v.send("s", quiet=.8); menu(v)
def open_user(name): console(s); s.send("u", quiet=.5); s.send("u", quiet=.5); find(s, name)
open_user("gonegil"); s.send("t", quiet=.9); print("DISABLE", tail(s, 3))
if s.has(r"(?i)\[y/n\]:?\s*$"): s.send("y", quiet=.9); print(tail(s, 3))
if s.has(r"(?i)reason[^\n]*:\s*$"): s.line("testing", quiet=.9); print(tail(s, 3))
v.pump(2); v.send("m", quiet=1); print("disabled caller sees:", tail(v, 4), v.closed); check("a disabled caller is cut off", v.closed)
y = Caller(PORT); y.wait("(?i)username"); y.line("gonegil"); y.line(PW, quiet=1); check("a disabled account cannot sign in", not y.has("ogoff"), tail(y, 2)); y.hangup()
open_user("gonegil"); s.send("d", quiet=.9); print("DELETE", tail(s, 12))
for _ in range(3):
    if s.has(r"(?i)\[y/n\]:?\s*$"): s.send("y", quiet=.9)
    elif s.has(r"(?i)type[^\n]*(name|delete)"): s.line("gonegil", quiet=.9)
print("DELETED?", tail(s, 4)); check("account removed", not rows(PORT, "select 1 from users where username='gonegil'"))
menu(w); board(w, "General"); check("the post stays readable", w.has("Gil was here")); pick(w, "Gil was here"); print(tail(w, 7)); menu(w); w.send("e", quiet=.6); w.send("i", quiet=.7); pick(w, "From Gil") if w.has("From Gil") else None; print(tail(w, 9))
w.send("r", quiet=.8); print("reply to a deleted sender:", tail(w, 4))
print("fk", rows(PORT, "pragma foreign_key_check"))
