"""A backlog bigger than the hub's documented reply-packet limit is refused on every call and never shrinks."""
import asyncio,random,string
from r6_via_spoof import *
from netbbs.boards.posts import create_post
from netbbs.qwknet.exchange import build_uplink_rep,toss_node_rep
rnd=random.Random(1); na=N.get_network(A,na.id)
for i in range(300): queue_post_if_qwknet(A,create_post(A,ba,joe,f"B{i}","".join(rnd.choices(string.ascii_letters+" ",k=60000))),ba)
for call in range(3):
    rep=build_uplink_rep(A,N.get_network(A,na.id)); print(f"call {call+1}: {rep.messages} messages, {len(rep.data)//1024} KiB archive; hub limit {nn.rep_kib} KiB ->",end=" ")
    if len(rep.data)>nn.rep_kib*1024: print("HTTP 413 (hub.py:172-181), cursor stays",N.get_network(A,na.id).uplink_seq)
