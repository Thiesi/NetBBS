"""NetBBS's side of a Telnet connection with a door, shared by the BBSLink
connector (`netbbs.doors.bbslink`) and native DOOR32 socket doors."""
from __future__ import annotations

import asyncio

IAC, DONT, DO, WONT, WILL, SB, SE = 255, 254, 253, 252, 251, 250, 240
BINARY, ECHO, SGA, TTYPE, NAWS = 0, 1, 3, 24, 31
TTYPE_IS, TTYPE_SEND = 0, 1
#: What the door's side may do (BBSLink offers echo and suppress-go-ahead) and
#: what this side agrees to do. Everything else -- terminal speed, X display,
#: environment -- is refused; BBSLink was observed to carry on normally.
_THEIRS = frozenset({BINARY, ECHO, SGA})
_OURS = frozenset({BINARY, SGA, TTYPE, NAWS})
_MAX_SUBNEGOTIATION = 512
_FIRST_COMMAND = 236  # EOF (RFC 1184), the lowest-numbered command


class TelnetPeer:
    """Telnet as bytes, without a connection: `feed` what the door sent,
    `encode` what the caller typed."""

    #: Whether an 0xFF followed by no Telnet command is passed on as text.
    plain_iac = False

    def __init__(self, width, height, terminal_type="ANSI"):
        self.width, self.height, self.terminal_type = width, height, terminal_type
        self.theirs, self.ours = set(), set()
        self.state, self.command, self.sub = "data", 0, bytearray()
        self.after_cr_in = self.after_cr_out = False

    def _naws(self):
        payload = bytes([self.width >> 8 & 255, self.width & 255, self.height >> 8 & 255, self.height & 255])
        return bytes([IAC, SB, NAWS]) + payload.replace(b"\xff", b"\xff\xff") + bytes([IAC, SE])

    def _negotiate(self, command, option, replies):
        if command == WILL:
            if option in _THEIRS:
                if option not in self.theirs:
                    self.theirs.add(option)
                    replies += bytes([IAC, DO, option])
            else:
                replies += bytes([IAC, DONT, option])
        elif command == WONT and option in self.theirs:
            self.theirs.discard(option)
            replies += bytes([IAC, DONT, option])
        elif command == DO:
            if option in _OURS:
                if option not in self.ours:
                    self.ours.add(option)
                    replies += bytes([IAC, WILL, option])
                if option == NAWS:
                    replies += self._naws()
            else:
                replies += bytes([IAC, WONT, option])
        elif command == DONT and option in self.ours:
            self.ours.discard(option)
            replies += bytes([IAC, WONT, option])

    def _subnegotiation(self, replies):
        if bytes(self.sub[:2]) == bytes([TTYPE, TTYPE_SEND]) and TTYPE in self.ours:
            replies += bytes([IAC, SB, TTYPE, TTYPE_IS]) + self.terminal_type.encode("ascii") + bytes([IAC, SE])

    def feed(self, chunk):
        """Split received bytes into game data and the replies they call for."""
        data, replies = bytearray(), bytearray()
        for byte in chunk:
            state = self.state
            if state == "data":
                if byte == IAC:
                    self.state = "iac"
                elif byte == 0 and self.after_cr_in and BINARY not in self.theirs:
                    self.after_cr_in = False  # NVT's CR NUL is a bare CR
                else:
                    data.append(byte)
                    self.after_cr_in = byte == 13
            elif state == "iac":
                if byte == IAC:
                    data.append(IAC)
                    self.after_cr_in = False
                    self.state = "data"
                elif byte in (WILL, WONT, DO, DONT):
                    self.command, self.state = byte, "option"
                elif byte == SB:
                    self.sub.clear()
                    self.state = "sb_option" if self.plain_iac else "sb"
                else:
                    self.state = "data"  # NOP, GA, AYT and the like carry nothing here
                    if self.plain_iac and byte < _FIRST_COMMAND:
                        data += bytes([IAC, byte])
                        self.after_cr_in = byte == 13
            elif state == "option":
                self._negotiate(self.command, byte, replies)
                self.state = "data"
            elif state == "sb_option":
                # A door may only send one for an option agreed on. Anything
                # else is a plain door's text, which would never end it.
                if byte in self.ours:
                    self.sub.append(byte)
                    self.state = "sb"
                else:
                    data += bytes([IAC, SB])
                    self.state = "iac" if byte == IAC else "data"
                    if byte != IAC:
                        data.append(byte)
                    self.after_cr_in = byte == 13
            elif state == "sb":
                if byte == IAC:
                    self.state = "sb_iac"
                elif len(self.sub) < _MAX_SUBNEGOTIATION:
                    self.sub.append(byte)
            elif state == "sb_iac":
                if byte == SE:
                    self._subnegotiation(replies)
                    self.state = "data"
                else:
                    if byte == IAC and len(self.sub) < _MAX_SUBNEGOTIATION:
                        self.sub.append(IAC)
                    self.state = "sb"
        return bytes(data), bytes(replies)

    def encode(self, data):
        """Caller keys for the wire: IAC doubled, and outside binary mode
        every Enter -- CR, CR LF or CR NUL from the caller's client -- sent as
        NVT CR NUL, which is what a BSD telnet client sends in character mode."""
        out = bytearray()
        for byte in data:
            if BINARY in self.ours:
                out += b"\xff\xff" if byte == IAC else bytes([byte])
                continue
            if self.after_cr_out and byte in (0, 10):
                self.after_cr_out = False
                continue
            self.after_cr_out = byte == 13
            out += b"\r\x00" if byte == 13 else b"\xff\xff" if byte == IAC else bytes([byte])
        return bytes(out)


class Door32Endpoint(TelnetPeer):
    """The Telnet peer DOOR32.SYS promises a native socket door (comm type 2,
    issue #1688), around the `endpoint` that carries its bytes.

    Some doors ignore the comm type and use the socket as a plain stream, so
    this is more lenient than BBSLink's side: an 0xFF before a byte that is no
    command, or before a subnegotiation of an option not agreed on, is text,
    and Enter goes to the door as the caller typed it, without NVT's NUL,
    which such a door would take for a key."""

    plain_iac = True

    def __init__(self, endpoint, width, height):
        super().__init__(width, height)
        self.endpoint = endpoint
        self.write_lock = asyncio.Lock()

    def encode(self, data):
        return data.replace(b"\xff", b"\xff\xff")

    async def _send(self, data):
        # Answers and the caller's keys come from two tasks; a command must
        # not land inside the other's bytes.
        async with self.write_lock:
            await self.endpoint.write(data)

    async def read(self, size=4096):
        while True:
            try:
                chunk = await self.endpoint.read(size)
            except ConnectionResetError:
                # The door left an answer or a key unread when it exited:
                # Linux reports that as a reset, after all of its output.
                return b""
            if not chunk:
                return b""
            data, replies = self.feed(chunk)
            if replies:
                try:
                    await self._send(replies)
                except ConnectionError:
                    pass  # the door is gone; its last output is in `data`
            if data:
                return data

    async def write(self, data):
        await self._send(self.encode(data))

    async def close(self):
        await self.endpoint.close()
