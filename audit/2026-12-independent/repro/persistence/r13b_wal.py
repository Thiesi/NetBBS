"""Node hard-killed with an uncheckpointed WAL, then restore an older backup over it."""
from common import *
import subprocess, sqlite3
from netbbs.backup import *; from netbbs.link.node_identity import bootstrap_node_identity
from netbbs.boards.boards import create_board
p, db, sysop = node("r13b"); idd = p.parent/"identity"; bootstrap_node_identity("n").save(idd); vr = p.parent/"vr"; vr.mkdir()
create_board(db, "before backup", creator=sysop); db.close()
bk = p.parent/"bk"; create_backup(db_path=p, identity_dir=idd, destination=bk, voidrunner_save_dir=vr)
code = f"import os,pathlib; from netbbs.storage.database import Database; from netbbs.auth.users import *; from netbbs.boards.boards import *\ndb=Database(pathlib.Path(r'{p}')); s=get_user_by_username(db,'sysop')\nfor i in range(40): create_board(db,f'after {{i}}',creator=s)\nos._exit(9)"
subprocess.run([sys.executable, "-B", "-c", code]); w = pathlib.Path(str(p)+"-wal"); print("wal left by the kill:", w.exists() and w.stat().st_size)
restore_backup(source=bk, db_path=p, identity_dir=idd, voidrunner_to=p.parent/"vr2")
print("wal after restore:", w.exists()); d = Database(p); print("boards:", [r[0] for r in d.connection.execute("select name from boards")][:5], d.connection.execute("pragma integrity_check").fetchone()[0])
