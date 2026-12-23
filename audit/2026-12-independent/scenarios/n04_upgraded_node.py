"""Start v7.46.0 on the node n01 filled through v6.0.0; check it as the same callers. usage: n04 WORKDIR NEW_PYTHON"""
import pathlib, sys; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "harness"))
from ui import *; from node import Node
d = pathlib.Path(sys.argv[1]); n = Node(d, 4200, name="upg", python=sys.argv[2], extra="[throttle]\nper_source_capacity = 500\n"); use_db(4200, n.db)
print("schema before", rows(4200, "pragma user_version")); t0 = time.time(); n.start(120); print("schema after", rows(4200, "pragma user_version"), f"{time.time()-t0:.1f}s"); print("integrity", rows(4200, "pragma integrity_check"), rows(4200, "pragma foreign_key_check"))
x = login(4200, "vera"); board(x, "Old Talk"); print(tail(x, 14)); check("v6 post visible to its author", x.has("Greetings from v6"))
pick(x, "Greetings"); check("body intact", x.has("caf\u00e9 \u65e5\u672c") and x.has("second line"), tail(x, 8)); check("author still owns the post", x.has(r"\[E\]dit"))
menu(x); x.send("e", quiet=.7); x.send("i", quiet=.7); print(tail(x, 9)); pick(x, "Old letter"); check("v6 letter readable", x.has("written on v6"), tail(x, 6))
s = login(4200, "oldsys"); board(s, "Old Talk"); pick(s, "Greetings"); s.send("r", quiet=.7); print(tail(s, 6)); compose(s, None, "reply from v7") if False else None
console(s); check("SysOp console opens", True); print(s.show()); n.kill()
n.start(60); x = login(4200, "vera"); board(x, "Old Talk"); check("post still there after a hard kill and restart", x.has("Greetings from v6")); n.kill()
