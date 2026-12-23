import sys,pathlib,os
sys.path.insert(0,'src')
from netbbs.net import nodeconfig as n
p=pathlib.Path(os.path.dirname(os.path.abspath(sys.argv[0])))/'typo.toml'
for t in ['[telnet]\nenabled = "false"\n','[database]\npaht = "/var/lib/netbbs/netbbs.db"\n','[node]\nidentity_dri = "/x"\n','[telnet]\nport = "abc"\n','[link]\nenabeld = true\n','[link]\nenabled = "false"\n']:
    p.write_text(t)
    try:
        c=n.load_config(["--config",str(p)]); print(repr(t),'-> accepted: telnet.enabled=',c.telnet.enabled,'db=',c.db_path,'identity=',c.identity_dir,'link=',c.link.enabled)
    except BaseException as e: print(repr(t),'->',type(e).__name__,e)
