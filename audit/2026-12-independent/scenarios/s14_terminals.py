"""Main screens in different terminals: does everything fit, is anything wider than the terminal?"""
from _setup import *
ensure(PORT, "termtia").hangup(); ensure(PORT, "termtia").hangup()
for cols, rws, tt, enc in ((80, 24, "xterm-256color", "utf-8"), (80, 25, "ansi", "cp437"), (80, 24, "dumb", "utf-8"), (60, 20, "vt100", "utf-8")):
    x = Caller(PORT, cols, rws, ttype=tt, encoding=enc); x.wait("(?i)username"); x.line("termtia"); x.line(PW, quiet=1.2)
    for _ in range(6):
        if x.has(r"(?s)ogoff.*Choice:\s*$"): break
        x.send(("2" if enc == "cp437" else "1") if x.has(r"\[1/2/3\]") else "n" if re.search(r"(?i)\[y/n\]:?\s*$", x.show()) else "\r", quiet=.6)
    top = x.show().splitlines()[0] if x.show() else ""; ok = x.has("essage boards")
    print(f"{cols}x{rws} {tt} {enc}: header/boards visible={ok} first line={top[:60]!r}")
    if not ok or cols == 40: print(x.show())
    time.sleep(.7); x.send("m", quiet=.7); print("   boards list ok:", x.has("General")); x.resize(100, 30) if hasattr(x, "resize") else None; x.send("\x0c", quiet=.5); print("   after resize ok:", x.has("General")); x.hangup()
