"""Shared UI steps, all through the caller's own screens."""
import re, sqlite3, sys, time
from caller import Caller

PW = "correct horse 9"


def tail(x, k=6):
    return "\n".join(x.show().splitlines()[-k:])


def ready(x):
    for _ in range(8):
        if x.has("ogoff"):
            break
        x.send("\r", quiet=.8)
    time.sleep(.65)
    return x


def register(port, name, pw=PW, **kw):
    x = Caller(port, **kw); x.wait("(?i)username")
    x.line("new", quiet=.5); x.line(name, quiet=.5); x.line(pw, quiet=.5); x.line(pw, quiet=1.2)
    return ready(x)


def login(port, name, pw=PW, **kw):
    x = Caller(port, **kw); x.wait("(?i)username")
    x.line(name, quiet=.5); x.line(pw, quiet=1.2)
    return ready(x)


def ensure(port, name, pw=PW, **kw):
    x = login(port, name, pw, **kw) if exists(port, name) else register(port, name, pw, **kw)
    return x


_db = {}


def use_db(port, path):
    _db[port] = str(path)


def rows(port, sql, *args):
    with sqlite3.connect(f"file:{_db[port]}?mode=ro", uri=True) as d:
        return d.execute(sql, args).fetchall()


def exists(port, name):
    return bool(rows(port, "select 1 from users where username=? collate nocase", name))


def menu(x):
    for _ in range(12):
        if x.has(r"(?s)ogoff.*Choice:\s*$"):
            break
        if re.search(r"(?i)\[y/n\]:?\s*$", x.show()):
            x.send("y", quiet=.4)
        else:
            x.send("\r" if x.has(r"\[Enter\]") else "b", quiet=.4)
    time.sleep(.65)
    return x


def pick(x, label, quiet=.6):
    for l in x.show().splitlines():
        m = re.match(r"\W*(\d\d)[. ]", l)
        if m and re.match(r"\W*\d\d[. ]+(?:\S )?" + re.escape(label), l):
            return x.send(m.group(1), quiet=quiet)
    for l in x.show().splitlines():  # a table whose label is not the first column
        m = re.match(r"\W*(\d\d)[. ]", l)
        if m and re.search(r"(?<!\S)" + re.escape(label), l):
            return x.send(m.group(1), quiet=quiet)
    raise AssertionError(f"no row {label!r}:\n{x.show()}")


def find(x, name):
    """Find by name in a picker; a single match opens by itself."""
    x.send("/", quiet=.4); x.line(name, quiet=.6)
    try: x.has(r"\[/\] Find") and pick(x, name)
    except AssertionError: pass  # the single match has already opened
    return x


def board(x, name):
    menu(x); x.send("m", quiet=.6); return pick(x, name)


def compose(x, subject, body, review=True):
    x.line(subject, quiet=.35)
    for l in body.split("\n"):
        x.line(l, quiet=.2)
    if review:
        x.line("/done", quiet=.6)
    return x


def console(x):
    menu(x); x.send("s", quiet=.7)
    assert x.has("operations console|Live health|LINK LOG"), x.show()
    return x


def set_level(sysop, name, level):
    console(sysop); sysop.send("u", quiet=.5); sysop.send("u", quiet=.5); find(sysop, name)
    sysop.send("l", quiet=.4); sysop.send("\x15%d\r" % level, quiet=.6)
    if sysop.has(r"\[A\]pply"):
        sysop.send("a", quiet=.6)
    assert sysop.has(f"now level {level}"), sysop.show()


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + (f" -- {detail}" if detail else ""), flush=True)
    return ok
