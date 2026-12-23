from common import *
from netbbs.boards.boards import create_board
from netbbs.boards.posts import create_post, list_posts_page
from netbbs.files.areas import create_file_area
from netbbs.files.entries import upload_file, list_files_page
from netbbs.search import search_posts, search_files
from netbbs.activity import unread_post_count
db=newdb(); s=user(db,"sysop",255); al=user(db,"alice",10)
b=create_board(db,"Ads",creator=s,max_post_age_days=30); a=create_file_area(db,"Temp",creator=s,max_file_age_days=30)
create_post(db,b,s,"zebra for sale","call 555"); upload_file(db,a,s,"zebra.zip",b"x",description="zebra pics")
db.connection.execute("update posts set created_at='2020-01-01T00:00:00.000000Z'"); db.connection.execute("update files set created_at='2020-01-01T00:00:00.000000Z'"); db.connection.commit()
f=lambda: (print("  Find posts:",[(h.subject,h.body) for h in search_posts(db,al,"zebra")]),print("  Find files:",[(h.filename,h.description) for h in search_files(db,al,"zebra")]))
print("before anyone opens the board/area (6 years past a 30 day limit):"); f()
print("listing itself:",len(list_posts_page(db,b,al).posts),"posts,",len(list_files_page(db,a,al).files if hasattr(list_files_page(db,a,al),'files') else list_files_page(db,a,al).entries),"files")
print("after:"); f(); db.close()
