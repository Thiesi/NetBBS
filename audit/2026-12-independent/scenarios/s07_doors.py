"""Launch every bundled door through the Games menu, use it, leave it, and drop the line inside it."""
from _setup import *
import subprocess
def procs():
    out = subprocess.run(["powershell", "-NoProfile", "-Command", "Get-CimInstance Win32_Process -Filter \"name like 'python%'\" | % CommandLine"], capture_output=True, text=True).stdout
    return [l for l in out.splitlines() if "bundled" in l and "live\\fresh" in l or "v746" in l and "bundled" in l]
door = sys.argv[5]; g = ensure(PORT, "door" + door[:4].strip().lower(), cols=int(sys.argv[6]), rows=int(sys.argv[7]))
menu(g); g.send("g", quiet=.7); pick(g, door, quiet=2.5); print("--- splash\n" + g.show())
g.send(" ", quiet=1.5); g.send(" ", quiet=1.5); print("--- first screen\n" + g.show())
for key in ("q", "y", "\r", "q", "y", "\r", "x", "\r"):
    if g.has("ogoff|Available doors"): break
    g.send(key, quiet=1.0)
back = g.has("ogoff|Available doors"); check(f"{door}: left through its own keys", back, "" if back else g.show())
menu(g); g.send("g", quiet=.6); pick(g, door, quiet=2.5); g.send(" ", quiet=1); before = len(procs()); g.hangup(); time.sleep(6)
print("door processes before/after hangup:", before, len(procs()))
g = login(PORT, "door" + door[:4].strip().lower(), cols=int(sys.argv[6]), rows=int(sys.argv[7])); check(f"{door}: can call again after a drop", g.has("ogoff"))
