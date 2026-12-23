"""
A loopback MRC hub for tests (issue #275): speaks the real
tilde-delimited wire protocol `netbbs.mrc.protocol` documents --
handshake line in, `HELLO` out, `PING`/`IMALIVE`, `NEWROOM`/`LOGOFF`/
`USERLIST` bookkeeping, and the one behaviour that matters most for a
bridge, echoing every room message back to *every* connected site
including the sender. Deliberately minimal and fully scriptable
(`send_line`, `ping`, `drop_clients`, `reject_version`) so bridge tests
can exercise reconnects and hostile input without a real hub.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from netbbs.mrc.protocol import MrcPacket, build_line, parse_line, parse_server_command


class FakeMrcHub:
    def __init__(self, *, reject_version: str | None = None, hello: bool = True) -> None:
        self._server: asyncio.Server | None = None
        self._writers: list[asyncio.StreamWriter] = []
        self._reject_version = reject_version
        self._hello = hello
        self.port = 0
        self.handshakes: list[str] = []
        self.received: list[MrcPacket] = []
        # Issue #375: (packet, loop time) per arrival, for spacing tests.
        self.arrivals: list[tuple[MrcPacket, float]] = []
        self.connections = 0
        # (site lower, nick lower) -> room
        self.users: dict[tuple[str, str], str] = {}
        # Issue #304: away messages by (site, nick) (None = back), room
        # topics, and the banner line pushed after HELLO.
        self.afk: dict[tuple[str, str], str | None] = {}
        # Issue #373: the IAMHERE extension per user, and every server
        # command the spec does not define (the real hub answers those
        # with an error the caller sees; a test asserts the list is empty).
        self.activity: dict[tuple[str, str], str] = {}
        self.lastseen: dict[tuple[str, str], str] = {}  # issue #378
        # Issue #377: per-user facts (USERIP, TERMSIZE, BBSMETA) by verb.
        self.facts: dict[tuple[str, str], dict[str, str]] = {}
        self.unknown_commands: list[str] = []
        self.topics: dict[str, str] = {}
        self.banner: str | None = "|14Welcome to the fake hub"
        # Issue #1283: the server stats query (a lone `~` on a connection
        # of its own) -- the line it answers, and how many asked. None
        # makes the hub close without answering.
        self.server_stats: str | None = "3 2 5 1"
        self.stats_queries = 0
        self._event = asyncio.Event()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        await self.drop_clients()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def drop_clients(self) -> None:
        writers, self._writers = self._writers, []
        for writer in writers:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def send_line(self, line: str) -> None:
        if not line.endswith("\n"):
            line += "\n"
        for writer in list(self._writers):
            writer.write(line.encode("ascii", errors="replace"))
            await writer.drain()

    async def send_packet(self, packet: MrcPacket) -> None:
        await self.send_line(build_line(packet))

    async def ping(self) -> None:
        await self.send_packet(MrcPacket("SERVER", "", "", "CLIENT", "", "", "PING"))

    async def caught_up(self) -> None:
        """Return once the bridge has dealt with every line sent so far. It
        takes them in order, so its answer to a HELLO says so, however slow
        the host is. (A ping won't do: its answer is also sent on every
        keepalive tick.) The bridge says the same once by itself, when it
        connects, and that may still be on its way: hence two."""
        answers = len(self.packets(body_prefix="CAPABILITIES:"))
        for _ in range(2):
            await self.send_packet(MrcPacket("SERVER", "", "", "CLIENT", "", "", "HELLO"))
        await self.wait_for(lambda p: len(self.packets(body_prefix="CAPABILITIES:")) >= answers + 2, timeout=30)

    async def wait_for(self, predicate: Callable[[MrcPacket], bool], *, timeout: float = 2.0) -> MrcPacket:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            for packet in self.received:
                if predicate(packet):
                    return packet
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise AssertionError(f"no packet matched within {timeout}s; got {self.received!r}")
            self._event.clear()
            try:
                await asyncio.wait_for(self._event.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                pass

    async def wait_for_connections(self, count: int, *, timeout: float = 2.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while self.connections < count:
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError(f"expected {count} connections, saw {self.connections}")
            await asyncio.sleep(0.01)

    def reply_lines(self, command: str, params: str) -> list[str]:
        """What the hub says back to a user-level informational command
        (overridable per test). Two lines by default, colored the way
        the real hub decorates its replies."""
        return [f"|10{command} reply line 1", f"|07{command} reply line 2 {params}".rstrip()]

    def packets(self, *, body_prefix: str | None = None, from_user: str | None = None) -> list[MrcPacket]:
        return [
            packet for packet in self.received
            if (body_prefix is None or packet.body.upper().startswith(body_prefix.upper()))
            and (from_user is None or packet.from_user.lower() == from_user.lower())
        ]

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.append(writer)
        try:
            handshake = await reader.readline()
            if handshake.strip() == b"~":
                self.stats_queries += 1
                if self.server_stats is not None:
                    writer.write((self.server_stats + "\n").encode("ascii"))
                    await writer.drain()
                return
            self.connections += 1
            if not handshake:
                return
            self.handshakes.append(handshake.decode("ascii", errors="replace").rstrip("\r\n"))
            if self._reject_version is not None:
                writer.write(build_line(
                    MrcPacket("SERVER", "", "", "CLIENT", "", "", f"OLDVERSION:{self._reject_version}")
                ).encode("ascii"))
                await writer.drain()
                return
            if self._hello:
                writer.write(build_line(MrcPacket("SERVER", "", "", "CLIENT", "", "", "HELLO")).encode("ascii"))
                if self.banner:
                    writer.write(build_line(MrcPacket("SERVER", "", "", "CLIENT", "", "", f"BANNER:{self.banner}")).encode("ascii"))
                await writer.drain()
            while True:
                raw = await reader.readline()
                if not raw:
                    return
                packet = parse_line(raw.decode("ascii", errors="replace"))
                if packet is None:
                    continue
                self.received.append(packet)
                self.arrivals.append((packet, asyncio.get_running_loop().time()))
                self._event.set()
                await self._handle(packet, writer)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            if writer in self._writers:
                self._writers.remove(writer)
            try:
                writer.close()
            except Exception:
                pass

    async def _handle(self, packet: MrcPacket, writer: asyncio.StreamWriter) -> None:
        if packet.to_user.upper() == "SERVER":
            command, params = parse_server_command(packet.body)
            key = (packet.from_site.lower(), packet.from_user.lower())
            if command == "NEWROOM":
                _old, _, new_room = params.partition(":")
                self.users[key] = new_room or "lobby"
            elif command == "LOGOFF":
                self.users.pop(key, None)
            elif command.startswith("STATUS LASTSEEN"):
                self.lastseen[key] = params if ":" in packet.body else packet.body.split(" ", 2)[-1].strip().upper()
            elif command.startswith("STATUS AFK"):
                # MRCDoc rev 1.26, STATUS: `command` is upper-cased for
                # matching; the message keeps its case from the body.
                message = packet.body[len("STATUS AFK"):].strip()
                self.afk[key] = message or None
            elif command == "IAMHERE":
                self.activity[key] = params
            elif command == "IMALIVE" and packet.msg_ext:
                # Issue #377: the epoch comes back in PONG for latency.
                await self.send_packet(MrcPacket("SERVER", "", "", "CLIENT", packet.msg_ext, "", "PONG"))
            elif command in ("USERIP", "TERMSIZE") or command.startswith("BBSMETA"):
                verb = command.split(":", 1)[0].split(" ", 1)[0]
                self.facts.setdefault(key, {})[verb] = packet.body.split(":", 1)[1].strip() if ":" in packet.body else ""
            elif command.split(" ", 1)[0] in ("AFK", "STATUS"):
                self.unknown_commands.append(packet.body)
            elif command == "NEWTOPIC":
                room, _, text = params.partition(":")
                self.topics[room.lower()] = text
                await self.send_packet(MrcPacket("SERVER", "", "", "CLIENT", "", "", f"ROOMTOPIC:{room}:{text}"))
            elif command == "STATS":
                # Issue #304: the Mystic layout, from this hub's own view.
                sites = {site for site, _nick in self.users}
                rooms = {room.lower() for room in self.users.values()}
                # Four fields per the spec (issue #378): the last is the
                # activity level 0-3; this hub calls itself "low".
                reply = MrcPacket("SERVER", "", "", packet.from_user, "", "", f"STATS:{len(sites)} {len(rooms)} {len(self.users)} 1")
                writer.write(build_line(reply).encode("ascii"))
                await writer.drain()
            elif command.split(" ", 1)[0] in ("LIST", "MOTD", "CHATTERS", "CONNECTED", "INFO", "HELP", "TOPICS"):
                # Issue #298: an informational command (`LIST`, or
                # `CONNECTED phenom` with a space-separated argument) is
                # answered with plain text lines addressed to the asking
                # nick -- the shape every such hub reply has.
                word, _, argument = command.partition(" ")
                for line in self.reply_lines(word, argument.lower()):
                    writer.write(build_line(MrcPacket("SERVER", "", "", packet.from_user, "", "", line)).encode("ascii"))
                await writer.drain()
            elif command == "USERLIST":
                room = (packet.to_room or self.users.get(key, "")).lower()
                names = ",".join(
                    f"{nick}@{site}" for (site, nick), user_room in sorted(self.users.items())
                    if user_room.lower() == room
                )
                reply = MrcPacket("SERVER", "", "", packet.from_user, "", packet.to_room or room, f"USERLIST:{names}")
                writer.write(build_line(reply).encode("ascii"))
                await writer.drain()
            return
        # Room traffic (and anything else): fan out to every site, the
        # sender included -- exactly what the real hub does.
        await self.send_packet(packet)
