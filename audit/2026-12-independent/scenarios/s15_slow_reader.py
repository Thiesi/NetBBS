"""A caller who stops reading must not delay the others."""
from _setup import *
import socket, statistics
a = ensure(PORT, "slowsid"); b = ensure(PORT, "quickq"); menu(b)
def lat(k=25):
    r = []
    for _ in range(k):
        t = time.time(); b.sock.sendall(b"\x0c"); b.sock.settimeout(5); b.sock.recv(65536); b.sock.setblocking(False); r.append((time.time() - t) * 1000); b.pump(quiet=.05)
    return f"median {statistics.median(r):.0f} ms, max {max(r):.0f} ms"
print("baseline", lat()); board(a, "General"); a.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024); a.sock.setblocking(False); sent = 0; end = time.time() + 8
while time.time() < end:
    try: sent += a.sock.send(b"\x0c" * 200)
    except (BlockingIOError, OSError): time.sleep(.05)
print("redraws requested without reading:", sent); print("while that caller does not read:", lat())
