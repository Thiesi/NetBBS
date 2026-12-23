"""Run a NetBBS module with every non-loopback name lookup refused.

    python guard.py netbbs --config node.toml
    python guard.py netbbs.admin --db netbbs.db

A fresh node offers, by default, to join the live NetBBS Link and to register a
netbbs.org name. An audit node must not be able to do either by accident. The
product code is not modified; only `socket.getaddrinfo` is wrapped. Proxies are
cleared because they would resolve names on our behalf.

"""
import ipaddress, os, runpy, socket, sys

_real = socket.getaddrinfo


def _guarded(host, *args, **kwargs):
    name = host.decode() if isinstance(host, bytes) else host
    if name not in (None, "", "localhost"):
        try:
            address = ipaddress.ip_address(str(name).split("%", 1)[0])
        except ValueError:
            print(f"AUDIT-GUARD refused lookup of {name}", file=sys.stderr, flush=True)
            raise socket.gaierror(socket.EAI_NONAME, f"audit guard: {name!r} refused") from None
        if not (address.is_loopback or address.is_unspecified):
            raise socket.gaierror(socket.EAI_NONAME, f"audit guard: {name!r} refused")
    return _real(host, *args, **kwargs)


socket.getaddrinfo = _guarded
for key in list(os.environ):
    if key.lower().endswith("_proxy"):
        del os.environ[key]

if __name__ == "__main__":
    module = sys.argv[1]
    sys.argv = [module] + sys.argv[2:]
    sys.path.pop(0)
    runpy.run_module(module, run_name="__main__", alter_sys=True)
