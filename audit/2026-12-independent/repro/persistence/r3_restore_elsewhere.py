"""Back up a node, restore it to a new directory (recovery machine, per the drill's example), old node gone."""
from common import *
from netbbs.link.node_identity import bootstrap_node_identity
from netbbs.backup import create_backup, restore_backup
from netbbs.files.areas import create_file_area
from netbbs.files.entries import *
from netbbs.net.ssh import ensure_host_key
p, db, sysop = node("r3")
a = create_file_area(db, "Files", creator=sysop); upload_file(db, a, sysop, "readme.txt", b"hello")
ensure_host_key(db)
(p.parent/"netbbs_welcome_banner.ans").write_text("hi")
idd = p.parent/"identity"; bootstrap_node_identity("n").save(idd)
db.close()
bk = p.parent.parent / (p.parent.name + "_bk")
(p.parent/"vr").mkdir(); create_backup(db_path=p, identity_dir=idd, destination=bk, voidrunner_save_dir=p.parent/"vr")
for label, newname in (("same db name, new directory", "netbbs.db"), ("new directory and new db name", "bbs2.db")):
    new = p.parent.parent / (p.parent.name + "_new_" + newname); new.mkdir()
    restore_backup(source=bk, db_path=new/newname, identity_dir=new/"identity", voidrunner_to=new/"careers")
    hidden = p.parent.with_name(p.parent.name + "_gone")
    p.parent.rename(hidden)          # the old machine/disk is gone
    d2 = Database(new/newname)
    f = get_file(d2, d2.connection.execute("select file_id from files").fetchone()[0])
    print("==", label); print("   restored tree:", sorted(x.name for x in new.iterdir()))
    print("   storage_path inside new dir:", str(new) in f.storage_path)
    try: print("   download:", download_file(f))
    except Exception as e: print("   download FAILS:", type(e).__name__, str(e)[-90:])
    print("   blob present under new root:", any((new/(newname[:-3]+"_files")).rglob(f.sha256)))
    from netbbs.net.welcome_banner import banner_path
    print("   node looks for banner", banner_path(d2).name, "exists:", banner_path(d2).exists(), "; ssh key", (new/(newname[:-3]+"_ssh_host_key")).exists())
    d2.close(); hidden.rename(p.parent)
