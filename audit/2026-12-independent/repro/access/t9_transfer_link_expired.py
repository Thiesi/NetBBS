"""A download link minted while the file was listed; the file then passes the area's age limit; nobody opens the area; link redeemed."""
from common import *
from netbbs.files.areas import create_file_area
from netbbs.files.entries import upload_file, list_files_page
from netbbs.net.file_transfer import TransferGrants, resolve, TransferError
from netbbs.file_refs import ref_for_entry, open_ref
db=newdb(); s=user(db,"sysop",255); al=user(db,"alice",10)
a=create_file_area(db,"Temp",creator=s,max_file_age_days=30); e=upload_file(db,a,s,"zebra.zip",b"x")
g=TransferGrants(base_url="http://localhost"); gr=g.issue(direction="download",user=al,area=a,file_id=e.file_id)
db.connection.execute("update files set created_at='2020-01-01T00:00:00.000000Z'"); db.connection.commit()
def go():
    try: return "serves "+resolve(db,gr).entry.filename
    except TransferError as x: return f"refused: {x}"
print("past its age, area not opened since:",go(),"| file reference in a post says:",open_ref(db,al,ref_for_entry(e,a)).state)
list_files_page(db,a,al); print("after anyone lists the area:",go()); db.close()
