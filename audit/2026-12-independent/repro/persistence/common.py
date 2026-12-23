import os, sys, tempfile, pathlib
from netbbs.storage.database import Database
from netbbs.auth.users import create_user
HERE = pathlib.Path(__file__).resolve().parent
def fresh(prefix="t"):
    d = pathlib.Path(tempfile.mkdtemp(prefix=prefix + "_"))
    return d / "netbbs.db"
def node(prefix="t"):
    p = fresh(prefix); db = Database(p)
    return p, db, create_user(db, "sysop", password="longenough1", user_level=255)
