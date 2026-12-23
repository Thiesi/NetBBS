"""Statement-deletion schemata: each bare call statement (audit entry, commit, rollback, revoke, unlink, forget ...) becomes skippable, plus `with db.connection:`-style blocks keep. usage: instr2.py TREE module..."""
import ast,sys,pathlib,json,re
tree=pathlib.Path(sys.argv[1]); mods=sys.argv[2:]
skip=re.compile(r'(^|\.)(debug|info|warning|error|exception|write_line|write|drain|append|add|sleep|set_result|discard|extend|update|insert|pop)$')
out={};n=0
for m in mods:
    p=tree/"src/netbbs"/m; src=p.read_text(encoding="utf-8"); enc=[l.encode() for l in src.splitlines(keepends=True)]; T=ast.parse(src)
    parents={c:x for x in ast.walk(T) for c in ast.iter_child_nodes(x)}
    ed=[]
    for x in ast.walk(T):
        if not isinstance(x,ast.Expr): continue
        v=x.value.value if isinstance(x.value,ast.Await) else x.value
        if not isinstance(v,ast.Call): continue
        name=ast.unparse(v.func)
        if skip.search(name): continue
        q=x;fn=None
        while q in parents:
            q=parents[q]
            if isinstance(q,(ast.FunctionDef,ast.AsyncFunctionDef)): fn=q.name;break
        if fn is None: continue
        # must start its own line
        if enc[x.lineno-1][:x.col_offset].strip(): continue
        n+=1; out[n]=dict(file=m,line=x.lineno,fn=fn,kind='stmt',test=ast.unparse(x)[:260],body='')
        ed.append((x.lineno,x.col_offset,f"if __import__('nbmut').g({n},True): "))
    for ln,col,t in sorted(ed,reverse=True):
        b=enc[ln-1]; enc[ln-1]=b[:col]+t.encode()+b[col:]
    p.write_bytes(b"".join(enc))
json.dump(out,open(sys.argv[1]+"/mutants.json","w"),indent=1); print(n)
from collections import Counter; print(Counter(v['file'] for v in out.values()))
