import sys, os, tempfile, asyncio, re, traceback, shutil
from pathlib import Path
ROOT = __import__("pathlib").Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT/"src")); sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True
from netbbs.storage.database import Database
from netbbs.storage.execution import DatabaseLane
from netbbs.auth.users import create_user
from netbbs.net.redraw_preference import set_redraw_in_place_enabled
TMP = Path(tempfile.mkdtemp(prefix="acc-"))
import atexit
def newdb(name="node.db"):
    d = Database(TMP/name)
    return d
def user(db, name, level=10, **k):
    u = create_user(db, name, password="hunter2pw", user_level=level, **k)
    set_redraw_in_place_enabled(db, u, True)
    return u
SGR = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
def vis(session): return SGR.sub("", "".join(session.written))
def cleanup():
    shutil.rmtree(TMP, ignore_errors=True)
atexit.register(cleanup)
