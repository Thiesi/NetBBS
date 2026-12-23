"""Download from a restored node while the original installation's file store is unavailable.
usage: n03_restored_download.py RESTORED_DIR ORIGINAL_DIR PYTHON"""
import pathlib, sys, urllib.request, urllib.error; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "harness"))
from ui import *; from node import Node
t, src, py = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), sys.argv[3]
n = Node(t, 4300, name="restored", python=py, extra="[throttle]\nper_source_capacity = 500\n").start(); use_db(4300, n.db)
def attempt(label):
    x = login(4300, "filegus"); menu(x); x.send("f", quiet=.6); pick(x, "Uploads", quiet=.7); [x.send("\x1b[B", quiet=.4) for _ in range(4)]; fn_shown = tail(x, 30); x.send("w", quiet=.7); x.send("d", quiet=.8)
    m = re.search(r"Choice|name", x.show()); fn = rows(4300, "select filename from files where filename like 'data-%' order by id desc limit 1")[0][0]
    if not re.search(r"https?://\S+", x.show()): print(fn_shown); print(tail(x, 14))
    u = re.search(r"https?://\S+", x.show()); print(tail(x, 4).replace("\n", "|"))
    if not u: x.hangup(); return print(label, "no link offered")
    try: r = urllib.request.urlopen(u.group(0)); body = r.read(); print(label, r.status, len(body))
    except urllib.error.HTTPError as e: body = b""; print(label, e.code, e.read()[:120])
    x.hangup(); return len(body)
store = src / "netbbs_files"; aside = src / "netbbs_files.aside"
try:
    a = attempt("original store present:"); store.rename(aside); b = attempt("original store absent:")
finally:
    if aside.exists(): aside.rename(store)
    n.kill()
print("blob inside the restored tree:", sum(1 for p in (t / "netbbs_files").rglob("*") if p.is_file())); check("restored node serves its own copy of the file", b == 300000)
