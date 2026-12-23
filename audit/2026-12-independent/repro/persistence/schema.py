import sys,pathlib,tempfile
from netbbs.storage.database import Database
import netbbs; print(netbbs.__file__)
d=pathlib.Path(tempfile.mkdtemp(dir='.'))
db=Database(d/'n.db')
for r in db.connection.execute("select type,name,sql from sqlite_master where sql is not null order by type,name"): print(r['sql'],';')
db.close()
