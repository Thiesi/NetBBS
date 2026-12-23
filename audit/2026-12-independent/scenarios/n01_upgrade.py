"""Authentic upgrade: a node created and used through the v6.0.0 release's own screens, then started on v7.46.0.
usage: n01_upgrade.py WORKDIR OLD_PYTHON NEW_PYTHON"""
import pathlib, sys, shutil, hashlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "harness"))
from ui import *; from node import Node, GUARD; from console import Console
work, old, new = sys.argv[1:4]; d = pathlib.Path(work); shutil.rmtree(d, ignore_errors=True)
n = Node(d, 4200, name="upg", python=old); use_db(4200, n.db)
c = Console([old, GUARD, "netbbs.admin", "--db", str(n.db)], n.dir); c.wait("Username"); c.send("oldsys\r")
for _ in range(12):
    t = c.show().splitlines()[-1] if c.show() else ""
    if re.search(r"(?i)sign in with", t): c.send("p")
    elif re.search("(?i)password", t): c.send(PW + "\r")
    elif re.search(r"\[Y/n\]|\[y/N\]", t): c.send("n", quiet=1)
    elif re.search("(?i)choice", t): break
    elif re.search("(?i)key|blank", t): c.send("\r")
    else: c.pump(2, .8)
print("v6 bootstrap:", c.show().splitlines()[-1]); c.process.terminate(force=True); time.sleep(.5)
n.start(); print("v6 node up")
s = Caller(4200); s.wait("(?i)username"); s.line("oldsys"); s.line(PW, quiet=1.5); print(s.show())
s.line('n', quiet=1); print('V6 MENU', s.show()); x = Caller(4200); x.wait("(?i)username"); x.line("new", quiet=.6); x.line("vera", quiet=.6); print(tail(x, 3)); x.line(PW, quiet=.6); x.line(PW, quiet=1.5); x.line("n", quiet=1); time.sleep(.7)

def go(x, *keys):
    for k in keys: x.send(k, quiet=.8)
def make(kind, name):
    s.send("c", quiet=.7); s.send("n", quiet=.6); s.line(name, quiet=.6); s.send("s", quiet=.9); print(kind, tail(s, 4).replace("\n", "|")[:200]); s.send("b", quiet=.6)
go(s, "s", "c" if False else "s"); print(tail(s, 6))
s.send("b", quiet=.7) if not s.has("CONSOLE") else None
go(s, "m", "m"); make("board", "Old Talk"); go(s, "f"); make("area", "Old Files"); go(s, "n"); make("channel", "oldchat"); print(tail(s, 25))
go(s, "b", "b"); print("MAIN", tail(s, 30))
print("V6 rows", [(q, rows(4200, f"select count(*) from {q}")[0][0]) for q in ("users", "boards", "file_areas", "channels", "posts")])
time.sleep(1); go(x, "j"); print(x.show()); go(x, "m"); print(x.show()); x.send("01", quiet=.9); print("BOARD", tail(x, 14)); x.send("p", quiet=.8); x.line("Greetings from v6", quiet=.8); print("COMPOSE", tail(x, 14))
x.line("First line, caf\u00e9 \u65e5\u672c", quiet=.4); x.line("second line", quiet=.4); x.line("/done" if x.has("/done") else "", quiet=.9); print("AFTER", tail(x, 14))
if x.has(r"\[P\]ost|\[P\]ublish"): x.send("p", quiet=.9); print("POSTED", tail(x, 12))
time.sleep(.7); s.send("e", quiet=.9); print("MAIL", tail(s, 14)); s.send("c", quiet=.8); s.line("vera", quiet=.6); s.line("Old letter", quiet=.7); s.line("written on v6", quiet=.4); s.line("/done" if s.has("/done") else "", quiet=.9); print("MAIL2", tail(s, 12))
if s.has(r"\[S\]end"): s.send("s", quiet=.9); print(tail(s, 6))
print("V6 content", rows(4200, "select subject,body from posts"), rows(4200, "select subject,body from mail_messages")); n.kill()
