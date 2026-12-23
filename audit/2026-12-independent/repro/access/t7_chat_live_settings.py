from common import *
from netbbs.chat.channels import create_channel, update_channel, get_channel_by_name
from netbbs.net.chat_flow import _authorize_channel_entry, _live_send_refusal
db=newdb(); s=user(db,"sysop",255); al=user(db,"alice",10)
def case(n, **ch):
    c=create_channel(db,n,creator=s); print(f"#{n}: alice enters:",_authorize_channel_entry(db,c,al)[0])
    kw={k:getattr(c,k) for k in "name description min_level category_id pinned hidden members_only allow_member_invites min_age name_requirement community_id".split()}; kw.update(ch)
    update_channel(db,c,changed_by=s,**kw)
    print("   after SysOp sets",ch,": new entry",_authorize_channel_entry(db,get_channel_by_name(db,n),al)[0],"| her next send refused:",_live_send_refusal(db,c,al))
case("age",min_age=18); case("level",min_level=200); case("members",members_only=True)
db.close()
