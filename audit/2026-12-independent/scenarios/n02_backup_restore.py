"""Back up a busy node with the shipped CLI, restore into a separate installation, use it as a caller.
usage: n02_backup_restore.py SOURCE_DIR SOURCE_PORT WORKDIR PYTHON SYSOP PASSWORD"""
import pathlib, sys, shutil, subprocess, json, threading; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "harness"))
from ui import *; from node import Node, GUARD
src, port, work, py, sysop, spw = sys.argv[1:7]; port = int(port); src, work = pathlib.Path(src), pathlib.Path(work); shutil.rmtree(work, ignore_errors=True); work.mkdir(parents=True)
use_db(port, src / "netbbs.db"); stop = []
w = ensure(port, "bakwriter"); board(w, "General")
def busy():
    i = 0
    while not stop: w.send("p", quiet=.3); compose(w, f"busy {i}", "during the backup"); w.send("p", quiet=.4); i += 1
th = threading.Thread(target=busy); th.start(); time.sleep(1)
r = subprocess.run([py, GUARD, "netbbs.backup", "create", "--db", str(src / "netbbs.db"), "--identity-dir", str(src / "netbbs_identity"), "--to", str(work / "bk")], capture_output=True, text=True); stop.append(1); th.join(); w.hangup()
print("create:", r.returncode, (r.stdout + r.stderr)[-1500:]); man = json.load(open(work / "bk/manifest.json", encoding="utf-8")); print("manifest keys:", list(man))
t = work / "restored"; t.mkdir(); worlds = man.get("war_dialer") or {}
cmd = [py, GUARD, "netbbs.backup", "restore", "--from", str(work / "bk"), "--db", str(t / "netbbs.db"), "--identity-dir", str(t / "netbbs_identity")]
r = subprocess.run(cmd, capture_output=True, text=True); print("restore without door destinations:", r.returncode, (r.stdout + r.stderr)[-500:])
r = subprocess.run(cmd + ["--voidrunner-to", str(t / "netbbs.db.doors/voidrunner"), "--war-dialer-to", "1=" + str(t / "netbbs.db.doors/war-dialer.db")], capture_output=True, text=True); print("restore:", r.returncode, (r.stdout + r.stderr)[-900:])
n = Node(t, 4300, name="restored", python=py, extra="[throttle]\nper_source_capacity = 500\n").start(); use_db(4300, n.db)
for q in ("users", "posts", "files", "mail_messages", "channel_messages", "moderation_log", "doors"): print(q, rows(port, f"select count(*) from {q}")[0][0], "->", rows(4300, f"select count(*) from {q}")[0][0])
print("integrity", rows(4300, "pragma integrity_check"), "fk", rows(4300, "pragma foreign_key_check"))
x = login(4300, "filegus"); board(x, "General"); check("old post readable on the restored node", x.has("Hello from Anna|busy")); menu(x); x.send("f", quiet=.6); check("level gate survives", not x.has("Vault")); pick(x, "Uploads")
x.send("w", quiet=.7); x.send("d", quiet=.8); u = re.search(r"https?://\S+", x.show()); import urllib.request
data = urllib.request.urlopen(u.group(0)).read() if u else b""; print("downloaded", len(data)); fn = rows(4300, "select filename,size_bytes from files where status='approved' order by id desc limit 1"); check("a stored file downloads from the restored node", len(data) > 0, str(fn))
g = login(4300, "doorvoid"); menu(g); g.send("g", quiet=.6); pick(g, "Voidrunner", quiet=2.5); g.send(" ", quiet=2); print("\n".join(g.show().splitlines()[:6])); check("saved Voidrunner career resumes", not g.has("No career dossier found")); g.hangup(); time.sleep(2); n.kill()
