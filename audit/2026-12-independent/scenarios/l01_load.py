"""Concurrent callers doing ordinary things against a disposable node; keystroke-to-first-byte latency.
usage: l01_load.py WORKDIR PYTHON CALLERS [repetitions]"""
import pathlib, sys, shutil, threading, statistics, subprocess, random; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "harness"))
from ui import *; from node import Node
d, py, N = pathlib.Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]); shutil.rmtree(d, ignore_errors=True); R = pathlib.Path(__file__).resolve().parents[3]
port = 5000 + N * 10; n = Node(d, port, name="load", python=py, extra="[throttle]\nper_source_capacity = 5000\n")
for a in [("create_test_user.py", str(n.db), f"u{i}", PW, "255" if i == 0 else "10", f"U{i}") for i in range(N)] + [("create_test_board.py", str(n.db), "general", "General")]:
    subprocess.run([str(R / ".venv/Scripts/python.exe"), str(R / "scripts" / a[0]), *a[1:]], cwd=R, check=True, capture_output=True)
n.start(); lat = []; errs = []; stop = time.time() + 35
def key(x, k, want):
    x.text = "" if isinstance(getattr(x, "text", None), str) else x.text; mark = len(x.raw)
    t = time.perf_counter(); x.send(k, quiet=0) if False else x.sock.sendall(k.encode()); end = t + 20
    while time.perf_counter() < end:
        x.pump(quiet=.001)
        if want.encode() in bytes(x.raw[mark:]): lat.append((time.perf_counter() - t) * 1000); x.pump(quiet=.2); return
    raise TimeoutError(want)
def run(i):
    try:
        x = login(port, f"u{i}"); r = random.Random(i); menu(x)
        while time.time() < stop:
            time.sleep(r.uniform(.7, 1.5)); key(x, "m", "SysOp's order"); pick(x, "general", quiet=.3); time.sleep(r.uniform(.2, 1)); x.send("p", quiet=.3); compose(x, f"s{i}-{time.time():.2f}", "a line of text"); key(x, "p", "Posted."); time.sleep(.3); menu(x)
        x.hangup()
    except Exception as e: errs.append(f"{i}: {type(e).__name__} {str(e)[:90]!r}")
th = [threading.Thread(target=run, args=(i,)) for i in range(N)]; [t.start() for t in th]; [t.join(60) for t in th]; use_db(port, n.db)
lat.sort(); print(f"{N} callers: {len(lat)} keys, median {statistics.median(lat):.0f} ms, p95 {lat[int(len(lat)*.95)]:.0f} ms, max {lat[-1]:.0f} ms; posts {rows(port, 'select count(*) from posts')[0][0]}, distinct {rows(port, 'select count(distinct subject) from posts')[0][0]}; errors {len(errs)} {errs[:2]}; integrity {rows(port, 'pragma integrity_check')}"); n.kill()
