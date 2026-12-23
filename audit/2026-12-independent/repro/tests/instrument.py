"""Instrument guard ifs (body ends in raise/return/continue) in a scratch src tree. usage: instrument.py TREE module..."""
import ast,sys,pathlib,json
tree=pathlib.Path(sys.argv[1]); mods=sys.argv[2:]
out={}; n=0
for m in mods:
    p=tree/"src/netbbs"/m
    src=p.read_text(encoding="utf-8"); lines=src.splitlines(keepends=True)
    enc=[l.encode() for l in lines]
    T=ast.parse(src); edits=[]
    parents={}
    for x in ast.walk(T):
        for c in ast.iter_child_nodes(x): parents[c]=x
    for x in ast.walk(T):
        if not isinstance(x,ast.If): continue
        last=x.body[-1]
        if not isinstance(last,(ast.Raise,ast.Return,ast.Continue)): continue
        q=x; fn=None
        while q in parents:
            q=parents[q]
            if isinstance(q,(ast.FunctionDef,ast.AsyncFunctionDef)): fn=q.name;break
        if fn is None: continue
        n+=1; t=x.test
        kind=type(last).__name__
        exc=""
        if kind=="Raise" and last.exc is not None: exc=ast.unparse(last.exc)[:120]
        elif kind=="Return" and last.value is not None: exc=ast.unparse(last.value)[:80]
        out[n]=dict(file=m,line=t.lineno,fn=fn,kind=kind,test=ast.unparse(t)[:200],body=exc)
        edits.append((t.lineno,t.col_offset,1,f"__import__('nbmut').g({n}, (")); edits.append((t.end_lineno,t.end_col_offset,0,"))"))
    for ln,col,_,txt in sorted(edits,key=lambda e:(e[0],e[1],e[2]),reverse=True):
        b=enc[ln-1]; enc[ln-1]=b[:col]+txt.encode()+b[col:]
    p.write_bytes(b"".join(enc))
json.dump(out,open(sys.argv[1]+"/mutants.json","w"),indent=1)
from collections import Counter
print(n,Counter(v["file"] for v in out.values()),Counter(v["kind"] for v in out.values()))
