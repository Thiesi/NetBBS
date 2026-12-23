"""Upgrade a v7.14.0-schema database (106) with two real processes starting together; no patching."""
from common import *
import sqlite3, subprocess, shutil, time
from netbbs.storage import database as D
full = D.MIGRATIONS; start = int(sys.argv[1]) if len(sys.argv) > 1 else 106
D.MIGRATIONS = full[:start]; p = fresh("r12c"); Database(p).close(); D.MIGRATIONS = full
code = "import sys,time,pathlib; from netbbs.storage.database import Database; import netbbs.storage.migrations\nwhile time.time() < float(sys.argv[2]): pass\nDatabase(pathlib.Path(sys.argv[1]))"
brick = clash = 0; N = 25
for i in range(N):
    q = p.parent/f"c{i}.db"; shutil.copy(p, q); t = str(time.time()+1.0)
    ps = [subprocess.Popen([sys.executable, "-B", "-c", code, str(q), t], stderr=subprocess.PIPE, text=True) for _ in range(2)]
    errs = [x.communicate()[1] for x in ps]; clash += any(x.returncode for x in ps)
    c = sqlite3.connect(q); v = c.execute("pragma user_version").fetchone()[0]; c.close()
    if v != len(full):
        r = subprocess.run([sys.executable, "-B", "-c", code, str(q), "0"], stderr=subprocess.PIPE, text=True)
        brick += 1; msg = r.stderr.strip().splitlines()[-1] if r.returncode else "reopens"
print(f"start schema {start}: one process refused in {clash}/{N}; file left at an older version in {brick}/{N}", ("-> later start: " + msg) if brick else "")
