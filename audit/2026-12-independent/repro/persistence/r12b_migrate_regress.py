"""Loser of a two-process upgrade: it read user_version=V, the other process then finished the upgrade, now it continues.
Runs the real _apply_migrations; only the version read is held back. What version is the file left at, does it still open?"""
from common import *
import shutil, sqlite3
from netbbs.storage.migrations import MIGRATIONS
L = len(MIGRATIONS); p = fresh("r12b"); Database(p).close()
class Late:
    def __init__(s, c, v): s.c, s.v = c, v
    def __getattr__(s, n): return getattr(s.c, n)
    def execute(s, q, *a):
        if q == "PRAGMA user_version" and s.v is not None:
            v, s.v = s.v, None
            return s.c.execute(f"SELECT {v}")
        return s.c.execute(q, *a)
bricked = []; clean = 0; silent = []
for V in range(L):
    q = p.parent / f"v{V}.db"; shutil.copy(p, q); d = Database(q); real = d.connection; d.connection = Late(real, V)
    err = None
    try: d._apply_migrations()
    except Exception as e: err = str(e)[:70]
    real.close()
    c = sqlite3.connect(q); v = c.execute("PRAGMA user_version").fetchone()[0]; c.close()
    if v < L:
        try: Database(q).close(); again = "opens"
        except Exception as e: again = "NEVER OPENS: " + str(e)[:60]
        bricked.append((V, v, again))
    elif err: clean += 1
    else: silent.append(V)
    pass
print("latest version", L, "| loser fails cleanly:", clean, "| re-ran silently:", silent)
print("file left at an older version:", len(bricked)); [print("  started at", *b) for b in bricked[-25:]]
