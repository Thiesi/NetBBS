"""Two processes open the same not-yet-upgraded database at once."""
from common import *
import subprocess, sqlite3
from netbbs.storage import migrations as m, database as d
import inspect
code = "import pathlib; from netbbs.storage.database import Database; Database(pathlib.Path(r'%s')); print('ok')"
bad = 0
for i in range(8):
    p = fresh("r12"); c = sqlite3.connect(p); c.close()
    ps = [subprocess.Popen([sys.executable, "-B", "-c", code % p], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(3)]
    for q in ps:
        o, e = q.communicate()
        if q.returncode: bad += 1; print(i, e.strip().splitlines()[-1][:140])
print("failures:", bad, "of 24")
