"""Real board screen: caller (level 10) has the board open; the SysOp raises its read level to 200; staff post; caller moves on in the list."""
from common import *
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[4])
import asyncio, inspect
from tests.test_mail_flow import FakeSession, _visible_text
from netbbs.net.board_flow import _show_board
from netbbs.boards.boards import *; from netbbs.boards.posts import *
from netbbs.communities import meets_read_gate
p, db, S = node("r7b"); db2 = Database(p); u = create_user(db, "caller", password="longenough1", user_level=10)
b = create_board(db, "Open", creator=S); [create_post(db, b, S, f"Public post {i}", "x") for i in range(40)]
class Se(FakeSession):
    n = 0
    async def read_key(self, echo=True):
        self.n += 1
        if self.n == 1:
            kw = {k: getattr(b, k) for k in inspect.signature(update_board).parameters if hasattr(b, k)}; kw["min_read_level"] = kw["min_write_level"] = 200
            nb = update_board(db2, b, **kw, **{[k for k in inspect.signature(update_board).parameters if k.endswith("_by")][0]: S})
            create_post(db2, nb, S, "Confidential staff post", "secret")
            print("fresh gate says caller may read:", meets_read_gate(db, u, get_board_by_id(db, b.id))); self.written.clear()
        return await super().read_key(echo)
s = Se(keys=sys.argv[1].split(","))
try: asyncio.run(_show_board(s, db, b, u))
except AssertionError as e: print("(script ran out of keys)")
print("caller's screen afterwards shows it:", "Confidential staff post" in _visible_text(s), "| body:", "secret" in _visible_text(s))
