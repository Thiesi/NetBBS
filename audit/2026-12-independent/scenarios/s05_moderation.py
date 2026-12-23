"""Moderated board: held post visible only to its author, approve, reject with reason, author told."""
from _setup import *
w, o, s = ensure(PORT, "modwill"), ensure(PORT, "modotto"), login(PORT, SYSOP, SYSOP_PW)
tag = str(int(time.time()))[-6:]
for title in (f"Good {tag}", f"Bad {tag}"):
    board(w, "Queue"); w.send("p", quiet=.6); compose(w, title, "text of " + title); w.send("p", quiet=.8)
check("author told it waits", w.has("(?i)approv|held"), tail(w, 3).replace("\n", "|")); check("author sees it held", w.has("held"))
board(o, "Queue"); check("other callers do not see held posts", not o.has(tag))
menu(o); o.send("/", quiet=.6); o.line(f"Good {tag}", quiet=.9); check("Find does not reveal a held post", o.show().count(f"Good {tag}") <= 1, tail(o, 5).replace("\n", "|"))
console(s); s.send("c", quiet=.6); s.send("p", quiet=.8); print(tail(s, 14))
pick(s, f"Good {tag}"); print(tail(s, 6)); s.send("a", quiet=.8)
if not s.has(f"Bad {tag}"): s.send("b", quiet=.5); s.send("p", quiet=.6)
print(tail(s, 10)); pick(s, f"Bad {tag}"); s.send("r", quiet=.7); print(tail(s, 4)); s.line("off topic", quiet=.8)
if s.has("(?i)y/n"): s.send("y", quiet=.8)
print(rows(PORT, "select subject,status from posts where subject like ?", f"%{tag}"))
menu(w); check("author told of both decisions", bool(re.search(rf"Good {tag}.{{0,40}}approved", w.text)) and f"Bad {tag}" in w.text.split("Good")[-1], tail(w, 5).replace("\n", "|"))
w.send("e", quiet=.7); check("rejection arrives as System mail", w.has("System")); pick(w, "System"); check("mail holds reason and text", w.has("off topic") and w.has(f"text of Bad {tag}"))
board(o, "Queue"); check("approved visible, rejected not", o.has(f"Good {tag}") and not o.has(f"Bad {tag}"))
