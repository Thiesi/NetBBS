"""Browser-link transfers by an ordinary Telnet caller: bytes, token reuse, revocation, hostile names."""
from _setup import *
import hashlib, os, urllib.request, urllib.error, uuid, json
WEB = PORT + 2
def fetch(url, data=None, headers={}):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=15) as f: return f.status, f.read(), dict(f.headers)
    except urllib.error.HTTPError as e: return e.code, e.read(), dict(e.headers)
def link(x):
    m = re.search(r"https?://\S+", x.show()); return m and m.group(0)
def upload(url, name, content):
    st, page, h = fetch(url); b = uuid.uuid4().hex
    field = re.search(rb'<input[^>]*type="file"[^>]*name="([^"]+)"|name="([^"]+)"[^>]*type="file"', page)
    field = (field and (field.group(1) or field.group(2)) or b"file").decode()
    body = (f'--{b}\r\nContent-Disposition: form-data; name="{field}"; filename="{name}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode() + content + f"\r\n--{b}--\r\n".encode()
    return fetch(url, body, {"Content-Type": f"multipart/form-data; boundary={b}", "Origin": f"http://127.0.0.1:{WEB}"})
x, y = ensure(PORT, "filefay"), ensure(PORT, "filegus")
def area(z, name="Uploads"): menu(z); z.send("f", quiet=.6); return pick(z, name)
tag = uuid.uuid4().hex[:6]; content = os.urandom(300_000); fname = f"data-{tag}.bin"
area(x); x.send("w", quiet=.7); x.send("u", quiet=.9); print(tail(x, 12)); up = link(x); print("upload link:", up)
st, body, _ = upload(up, fname, content); check("upload accepted", st == 200, f"{st} {body[:120]!r}")
x.pump(1.5); check("uploader told in the terminal", x.has(tag) or x.has("(?i)received|arrived"), tail(x, 4).replace("\n", "|"))
st2, body2, _ = upload(up, f"again-{tag}.bin", b"second"); print("second use of the upload link:", st2, body2[:160])
area(y); check("other caller sees the file", y.has(fname[:12]))
y.send("w", quiet=.7); y.send("d", quiet=.9); print(tail(y, 9)); dl = link(y); print("download link:", dl)
if dl:
    st, got, h = fetch(dl); check("bytes identical", hashlib.sha256(got).digest() == hashlib.sha256(content).digest(), f"{st} {len(got)} {h.get('Content-Disposition')}")
    st, got, _ = fetch(dl); print("second use of the download link:", st, len(got))
s = login(PORT, SYSOP, SYSOP_PW); set_level(s, "filefay", 10); set_level(s, "filegus", 10); x.pump(1); y.pump(1)
area(x, "Vault"); x.send("w", quiet=.7); x.send("u", quiet=.7); st, body, _ = upload(link(x), f"vault-{tag}.bin", content); print("vault upload", st)
x.pump(4); print("uploader's terminal afterwards:", tail(x, 3).replace("\n", "|"))
area(y, "Vault"); y.send("w", quiet=.7); y.send("d", quiet=.8); old = link(y); area(x, "Vault"); x.send("w", quiet=.7); x.send("u", quiet=.8); oldup = link(x)
set_level(s, "filegus", 0); set_level(s, "filefay", 0)
st, got, _ = fetch(old); check("download link minted before demotion is refused after it", st != 200, f"{st} {got[:90]!r}")
st, got, _ = upload(oldup, "late.bin", b"x"); check("upload link minted before demotion is refused after it", st != 200, f"{st} {got[:90]!r}")
for bad in ("a\x1b[31mred.txt",):
    menu(x); area(x); x.send("w", quiet=.7)
    if x.has(r"(?i)\[U\]pload"): x.send("u", quiet=.7)
    u = link(x); st, body, _ = upload(u, bad, b"x" * 10 + bad.encode("utf-8", "replace")) if u else (None, tail(x, 6).encode(), 0)
    print("name", repr(bad)[:30], "->", st, re.sub(rb"<[^>]+>|\s+", b" ", body)[-140:].strip())
print(rows(PORT, "select filename,size_bytes,status from files order by id desc limit 9"))
