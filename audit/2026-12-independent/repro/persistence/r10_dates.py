"""A carried board_post's created_at through the real receive path, then the expiry sweep and the board screen."""
from common import *
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[4])
import asyncio, datetime as dt, traceback
from netbbs.link.protocol import LinkNode
from netbbs.link.node_identity import bootstrap_node_identity
from netbbs.link.events import build_board_genesis, build_board_post
from netbbs.link.boards import materialize_carried_board, materialize_carried_post
from netbbs.boards.boards import *
from netbbs.boards.posts import list_posts_page, sweep_expired_posts
from netbbs.timeutil import utc_now_iso
from tests.test_mail_flow import FakeSession, _visible_text
from netbbs.net.board_flow import _show_board
p, db, sysop = node("r10"); u = create_user(db, "caller", password="longenough1", user_level=10)
al = LinkNode(identity=bootstrap_node_identity("a")); bob = LinkNode(identity=bootstrap_node_identity("b"))
bob.handle_hello(al.build_hello(addresses=None, outgoing_only=True, created_at=utc_now_iso()))
now = dt.datetime.now(dt.timezone.utc)
def carry(bid, stamps, age):
    g = build_board_genesis(signing_identity=al.identity.signing_key, origin_fingerprint=al.identity.fingerprint, board_id=bid, name=bid, created_at=utc_now_iso())
    bob.handle_events(al.identity.fingerprint, [g.to_dict()]); b = materialize_carried_board(db, g)
    db.connection.execute("UPDATE boards SET max_post_age_days=? WHERE id=?", (age, b.id)); db.connection.commit()
    for name, s in stamps:
        q = build_board_post(signing_identity=al.identity.signing_key, home_node_fingerprint=al.identity.fingerprint, local_user_id="w", board_id=bid, subject=name, body="x", created_at=s)
        try: bob.handle_events(al.identity.fingerprint, [q.to_dict()]); materialize_carried_post(db, q, sender_fingerprint=al.identity.fingerprint)
        except Exception as e: print("  refused:", name, type(e).__name__, str(e)[:100])
    return get_board_by_id(db, b.id)
t = lambda d, tz=0: (now - d).astimezone(dt.timezone(dt.timedelta(hours=tz)))
b = carry("age", [("29d20h old, UTC-8 offset", t(dt.timedelta(days=29, hours=20), -8).isoformat()), ("30d6h old, UTC+10 offset", t(dt.timedelta(days=30, hours=6), 10).isoformat()),
  ("400 days old, basic ISO form", t(dt.timedelta(days=400)).strftime("%Y%m%dT%H%M%SZ")), ("29d20h old, Z", t(dt.timedelta(days=29,hours=20)).strftime("%Y-%m-%dT%H:%M:%SZ")), ("30d6h old, Z", t(dt.timedelta(days=30,hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ"))], 30)
sweep_expired_posts(db, b)
print("max age 30 days:"); [print("  ", r["status"], "|", r["subject"], "|", r["created_at"]) for r in db.connection.execute("select * from posts")]
b2 = carry("bad", [("fine", utc_now_iso()), ("poison", "not a date")], None)
print("posts stored on 'bad':", db.connection.execute("select count(*) from posts where board_id=?", (b2.id,)).fetchone()[0])
s = FakeSession(keys=["b", "b", "q"])
try: asyncio.run(_show_board(s, db, b2, u)); print("board opened; visible:", "fine" in _visible_text(s))
except BaseException as e: print("opening the board raises", type(e).__name__, ":", e); print("  ", traceback.format_exc().strip().splitlines()[-6].strip())
