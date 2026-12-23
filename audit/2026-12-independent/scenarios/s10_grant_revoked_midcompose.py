"""A helper with a posting grant is composing when the SysOp revokes the grant. Expected: a refusal, text kept."""
from _setup import *
s, h = login(PORT, SYSOP, SYSOP_PW), ensure(PORT, "helphal")
if not rows(PORT, "select 1 from boards where name='Announce'"):
    console(s); s.send("c", quiet=.5); s.send("m", quiet=.5); s.send("c", quiet=.5); s.send("01", quiet=.4); s.line("Announce", quiet=.4); s.send("04", quiet=.4); s.send("\x15255\r", quiet=.4); s.send("s", quiet=.7)
console(s); s.send("c", quiet=.5); s.send("g", quiet=.6); s.send("01", quiet=.5); find(s, "helphal"); s.send("02", quiet=.6); s.send("m", quiet=.7); pick(s, "Announce")
for _ in range(4):
    if s.has(r"04 Preset: +.*post"): break
    s.send("04", quiet=.5)
print(tail(s, 14)); s.send("s", quiet=.9); print("GRANT", tail(s, 4))
if s.has(r"(?i)\[y/n\]:?\s*$"): s.send("y", quiet=.7)
print(rows(PORT, "select object_type,object_id,user_id from moderator_grants") if rows(PORT, "select 1 from sqlite_master where name='moderator_grants'") else [r[0] for r in rows(PORT, "select name from sqlite_master where name like '%grant%' or name like '%moderator%'")])
board(h, "Announce"); h.send("p", quiet=.7); compose(h, "Long notice", "an hour of careful writing"); print("HELPER", tail(h, 3).replace("\n", "|"))
console(s); s.send("c", quiet=.5); s.send("r", quiet=.8); print("REVOKE", s.show()); find(s, "helphal"); print(tail(s, 14)); s.send("01", quiet=.8); print(tail(s, 6))
if s.has(r"(?i)\[y/n\]:?\s*$"): s.send("y", quiet=.8); print(tail(s, 3))
h.send("p", quiet=1.5); print("HELPER AFTER", tail(h, 8)); print("connection closed:", h.closed)
print("stored:", rows(PORT, "select subject from posts where subject='Long notice'")); h2 = login(PORT, "helphal"); check("the helper's text survives", bool(rows(PORT, "select 1 from drafts where body like '%careful writing%'")) if rows(PORT, "select 1 from sqlite_master where name='drafts'") else False, str([r[0] for r in rows(PORT, "select name from sqlite_master where name like '%draft%'")]))
