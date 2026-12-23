"""Personal mail between ordinary callers: arrival notice, privacy, reply, receipts, block, draft at review."""
from _setup import *
t, u = ensure(PORT, "mailtom"), ensure(PORT, "mailuma")
def write(x, to, subject, body, send=True):
    menu(x); x.send("e", quiet=.6); x.send("c", quiet=.6)
    if x.has(r"\[D\]iscard|\[R\]esume"): return "draft-menu"
    x.line(to, quiet=.5)
    if not x.has("Subject:"): return "refused"
    compose(x, subject, body)
    if send: x.send("s", quiet=.8)
    return "ok"
tag = str(int(time.time()))[-6:]
write(t, "mailuma", f"Lunch {tag}", "Tomorrow at noon?"); check("sender told", t.has("(?i)sent"), tail(t, 3).replace("\n", "|"))
u.pump(2); check("recipient told while idle on the main menu", u.has(f"Lunch {tag}"), tail(u, 3).replace("\n", "|"))
menu(u); u.send("e", quiet=.7); pick(u, f"Lunch {tag}"); check("letter opens with its text", u.has("Tomorrow at noon"))
u.send("r", quiet=.7); u.line("Yes, noon.", quiet=.3); u.line("/done", quiet=.6); u.send("s", quiet=.8); check("reply sent", u.has("(?i)sent"))
menu(t); t.send("e", quiet=.7); check("reply arrives", t.has(f"Re: Lunch {tag}")); t.send("s", quiet=.7); check("read receipt shown to sender", t.has("(?i)\\bread\\b"), "")
# block
menu(u); u.send("e", quiet=.7)
pick(u, f"Lunch {tag}"); u.send("s", quiet=.6); check("block toggled", u.has("blocked: yes"))
r = write(t, "mailuma", "Again", "hello", send=True); check("blocked sender is refused and told", r == "refused" and t.has("(?i)not accept"), tail(t, 4).replace("\n", "|"))
t.send("\x1b", quiet=.6)
menu(u); u.send("e", quiet=.7); pick(u, f"Lunch {tag}"); u.send("s", quiet=.6); check("block lifted", u.has("blocked: no"))
# connection drops at review
print(write(t, "mailuma", f"Lost {tag}", "long letter", send=False)); assert t.has("(?i)review"), t.show(); t.hangup(); time.sleep(1.2)
t = login(PORT, "mailtom"); menu(t); t.send("e", quiet=.7); check("letter kept as draft after a drop at review", t.has(r"\[D\]raft"), tail(t, 5).replace("\n", "|"))
