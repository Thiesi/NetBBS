"""Several people acting on one post with stale screens."""
from _setup import *
w, o, s = ensure(PORT, "objwes"), ensure(PORT, "objola"), login(PORT, SYSOP, SYSOP_PW)
tag = str(int(time.time()))[-6:]
def new(title): board(w, "General"); w.send("p", quiet=.6); compose(w, title, "body of " + title); w.send("p", quiet=.8)
new(f"Gone {tag}"); board(o, "General"); pick(o, f"Gone {tag}"); print(tail(o, 5))
o.send("r", quiet=.6); print("reply screen:", tail(o, 3).replace("\n", "|"))
if o.has("Subject"): o.line("", quiet=.4)
o.line("my reply", quiet=.3); o.line("/done", quiet=.6); assert o.has("Review"), o.show()
board(s, "General"); pick(s, f"Gone {tag}"); print(tail(s, 6)); s.send("t", quiet=.7); print(tail(s, 3))
if s.has("(?i)y/n"): s.send("y", quiet=.8)
print("removed:", tail(s, 3).replace("\n", "|"))
o.send("p", quiet=1); print("caller publishes reply to a removed post:", tail(o, 4).replace("\n", "|"))
print(rows(PORT, "select id,subject,status,parent_post_id is not null,tombstoned_at is not null from posts where subject like ?", f"%{tag}"))
# author edits in two sessions
new(f"Twice {tag}"); w2 = login(PORT, "objwes")
for z, extra in ((w, "from session one"), (w2, "from session two")):
    board(z, "General"); pick(z, f"Twice {tag}"); z.send("e", quiet=.7); z.line("", quiet=.4) if z.has("Subject") and not z.has("\\d+>") else None
    z.line(extra, quiet=.3); z.line("/done", quiet=.6)
for z in (w, w2): z.send("s" if z.has(r"\[S\]ave") else "p", quiet=.9); print("edit result:", tail(z, 3).replace("\n", "|"))
print(rows(PORT, "select id,edit_of_post_id is not null,status,body from posts where subject like ? order by id", f"Twice {tag}"))
board(o, "General"); pick(o, f"Twice {tag}"); print(o.show())
