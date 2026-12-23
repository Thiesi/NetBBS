"""An independent caller: raw Telnet with real option negotiation, rendered by pyte.

Shares no code with NetBBS, so what it shows is what a third-party terminal
would show. Every byte received is kept in `raw` for later inspection.
"""
import re, socket, time
import pyte

IAC, DONT, DO, WONT, WILL, SB, SE = 255, 254, 253, 252, 251, 250, 240
BINARY, ECHO, SGA, TTYPE, NAWS = 0, 1, 3, 24, 31


class Caller:
    def __init__(self, port, cols=80, rows=24, ttype="xterm-256color", encoding="utf-8", host="127.0.0.1"):
        self.cols, self.rows, self.ttype, self.encoding = cols, rows, ttype, encoding
        self.screen = pyte.Screen(cols, rows)
        self.stream = pyte.Stream(self.screen)
        self.raw, self.text, self.closed = bytearray(), "", False
        self._pending = b""
        self._partial = b""
        self.sock = socket.create_connection((host, port), timeout=10)
        self.sock.setblocking(False)

    # -- wire ---------------------------------------------------------------
    def _reply(self, data):
        try:
            self.sock.sendall(data)
        except OSError:
            self.closed = True

    def _naws(self):
        body = bytes([self.cols >> 8, self.cols & 255, self.rows >> 8, self.rows & 255]).replace(b"\xff", b"\xff\xff")
        self._reply(bytes([IAC, SB, NAWS]) + body + bytes([IAC, SE]))

    def resize(self, cols, rows):
        self.cols, self.rows = cols, rows
        self.screen.resize(rows, cols)
        self._naws()

    def _feed(self, data):
        data = self._pending + data
        out, i = bytearray(), 0
        while i < len(data):
            b = data[i]
            if b != IAC:
                out.append(b); i += 1; continue
            if i + 1 >= len(data):
                break
            c = data[i + 1]
            if c == IAC:
                out.append(255); i += 2
            elif c in (DO, DONT, WILL, WONT):
                if i + 2 >= len(data):
                    break
                o = data[i + 2]; i += 3
                if c == DO:
                    self._reply(bytes([IAC, WILL if o in (NAWS, TTYPE, BINARY, SGA) else WONT, o]))
                    if o == NAWS:
                        self._naws()
                elif c == WILL:
                    self._reply(bytes([IAC, DO if o in (ECHO, SGA, BINARY) else DONT, o]))
            elif c == SB:
                end = data.find(bytes([IAC, SE]), i)
                if end < 0:
                    break
                if data[i + 2] == TTYPE:
                    self._reply(bytes([IAC, SB, TTYPE, 0]) + self.ttype.encode() + bytes([IAC, SE]))
                i = end + 2
            else:
                i += 2
        self._pending = bytes(data[i:])
        self.raw += out
        chunk = self._partial + bytes(out)
        cut = len(chunk)
        if self.encoding == "utf-8":
            for back in range(1, min(4, len(chunk)) + 1):
                byte = chunk[-back]
                if byte >= 0xC0:
                    need = 2 if byte < 0xE0 else 3 if byte < 0xF0 else 4
                    if need > back:
                        cut = len(chunk) - back
                    break
                if byte < 0x80:
                    break
        self._partial = chunk[cut:]
        text = chunk[:cut].decode(self.encoding, "replace")
        self.text += text
        self.stream.feed(text)

    def pump(self, seconds=0.0, quiet=None):
        """Read for `seconds`, or stop once nothing arrived for `quiet`."""
        end = time.time() + seconds
        last = time.time()
        while True:
            try:
                data = self.sock.recv(65536)
                if not data:
                    self.closed = True
                    return
                self._feed(data); last = time.time(); continue
            except BlockingIOError:
                pass
            except OSError:
                self.closed = True
                return
            now = time.time()
            if now >= end or (quiet is not None and now - last >= quiet):
                return
            time.sleep(0.01)

    # -- caller actions -------------------------------------------------------
    def send(self, text, quiet=0.35, timeout=15):
        """Type `text`, wait for the reply to begin, then for it to go quiet."""
        before = len(self.raw)
        self._reply(text.encode(self.encoding).replace(b"\xff", b"\xff\xff"))
        end = time.time() + timeout
        while len(self.raw) == before and time.time() < end and not self.closed:
            self.pump(0.05)
            if time.time() > end - timeout + 2.0:
                break
        self.pump(timeout, quiet=quiet)
        return self.show()

    def line(self, text, **kw):
        return self.send(text + "\r", **kw)

    def wait(self, pattern, timeout=20, quiet=0.25):
        end = time.time() + timeout
        while time.time() < end:
            self.pump(0.1)
            if re.search(pattern, self.show()):
                self.pump(5, quiet=quiet)
                return self.show()
            if self.closed:
                break
        raise AssertionError(f"never saw {pattern!r}; closed={self.closed}\n{self.show()}")

    def show(self):
        return "\n".join(line.rstrip() for line in self.screen.display).rstrip()

    def has(self, pattern):
        return re.search(pattern, self.show()) is not None

    def hangup(self):
        self.sock.close(); self.closed = True

    def login(self, name, password):
        """Sign in and pass the once-only pauses, landing on the main menu."""
        self.wait(r"(?i)username|login|name:")
        self.line(name)
        self.wait(r"(?i)password")
        self.line(password)
        return self.to_menu()

    def to_menu(self, tries=12):
        for _ in range(tries):
            self.pump(3, quiet=0.4)
            s = self.show()
            if re.search(r"\[?L\]?ogoff|Logoff", s):
                return s
            if self.closed:
                raise AssertionError("closed:\n" + s)
            if re.search(r"(?i)\(y/n\)|\[y/n\]", s):
                self.send("y" if re.search("(?i)look right|unicode|sample", s) else "n")
            else:
                self.send("\r")
        raise AssertionError("no main menu:\n" + self.show())
