"""Voter opens [V]ote; author edits the answers (allowed, no votes yet); voter saves."""
from common import *
from netbbs.boards.boards import create_board
from netbbs.boards.posts import create_post
from netbbs.boards.polls import *
from netbbs.net.poll_view import vote_summary
p, db, sysop = node("r6"); db2 = Database(p)
au = create_user(db, "author", password="longenough1"); vo = create_user(db, "voter", password="longenough1")
b = create_board(db, "General", creator=sysop)
post = create_post(db, b, au, "Close the board?", "x", poll=PollSpec(("Yes, close it", "No, keep it"), 1, default_closes_at()))
seen = get_poll(db, post.root_post_id)
update_poll(db2, get_poll(db2, post.root_post_id), au.id, b, PollSpec(("No, keep it", "Yes, close it"), 1, seen.closes_at), changed_by=au)
v = cast_vote(db, seen, b, vo, [0])
print("screen tells the voter:", vote_summary(seen, v))
now = get_poll(db, post.root_post_id); print("vote stored for      :", now.options[v[0]], "|", tally(db, now))
update_poll(db2, now, au.id, b, now.spec, changed_by=au)
