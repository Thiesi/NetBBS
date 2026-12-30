"""The Telnet peer of a native DOOR32 socket door (issue #1688)."""

from __future__ import annotations

import asyncio
import os
import sys

import pytest

from netbbs.doors import create_door
from netbbs.doors.profiles import DoorProfile
from netbbs.doors.runtime import run_door
from netbbs.doors.telnet import DO, DONT, ECHO, IAC, SB, SE, SGA, TTYPE, WILL, WONT, Door32Endpoint
from tests.test_doors_runtime import FakeSession, _write_script, db, lane, player  # noqa: F401 -- fixtures

STATUS = 5


class _Door:
    """A door's end as `Door32Endpoint` sees it: what it sends, chunk by
    chunk (an exception is raised), and what it was sent."""

    def __init__(self, *chunks, gone=False):
        self.chunks, self.gone, self.received = list(chunks), gone, bytearray()

    async def read(self, size=4096):
        chunk = self.chunks.pop(0) if self.chunks else b""
        if isinstance(chunk, Exception):
            raise chunk
        return chunk

    async def write(self, data):
        if self.gone:
            raise BrokenPipeError("the door has exited")
        self.received += data


def _shown(door) -> bytes:
    """Everything the caller is shown until the door's output ends."""
    async def scenario():
        endpoint, shown = Door32Endpoint(door, 80, 25), bytearray()
        while data := await endpoint.read():
            shown += data
        return bytes(shown)
    return asyncio.run(scenario())


def test_opendoors_status_request_is_answered_and_never_shown():
    door = _Door(bytes([IAC, DO, STATUS]), b"\x1b[2JScrapLeague")
    assert _shown(door) == b"\x1b[2JScrapLeague"
    assert door.received == bytes([IAC, WONT, STATUS])


def test_commands_split_across_reads_and_among_text_are_taken_out():
    door = _Door(b"a" + bytes([IAC]), bytes([WILL]), bytes([ECHO]) + b"b" + bytes([IAC, DO, TTYPE, IAC, SB, TTYPE, 1, IAC]),
                 bytes([SE]) + b"c", bytes([IAC, WILL, SGA, IAC, WILL, 99]) + b"d")
    assert _shown(door) == b"abcd"
    assert door.received == (bytes([IAC, DO, ECHO, IAC, WILL, TTYPE]) + bytes([IAC, SB, TTYPE, 0]) + b"ANSI"
                             + bytes([IAC, SE, IAC, DO, SGA, IAC, DONT, 99]))


def test_a_telnet_doors_escaped_bytes_are_restored():
    assert _shown(_Door(b"\xff\xff.\r\x00next\r\n")) == b"\xff.\rnext\r\n"


def test_a_door_that_writes_plain_bytes_is_shown_as_it_is():
    """An 0xFF before text, a color sequence or a block is CP437's blank."""
    text = b"\xffA\xff\x1b[1m\xff\xdb\xff"
    assert _shown(_Door(text, b"\r\nB")) == text + b"\r\nB"


@pytest.mark.parametrize("text", [b"\xff\xfa\xff\xfa art", b"\xff\xfa\x18 art", b"\xff\xfa\r\n art"])
@pytest.mark.parametrize("split", [False, True])
def test_a_plain_blank_and_middle_dot_does_not_freeze_the_screen(text, split):
    """Review of #1689: 0xFF 0xFA also starts a Telnet subnegotiation, whose
    end a plain door never sends."""
    door = _Door(*([bytes([byte]) for byte in text] if split else [text]), b" more")
    assert _shown(door) == text + b" more"
    assert not door.received


def test_a_door_gone_before_its_answer_still_has_its_last_output_shown():
    door = _Door(bytes([IAC, DO, STATUS]) + b"Goodbye", ConnectionResetError("reset"), gone=True)
    assert _shown(door) == b"Goodbye"


def test_the_callers_keys_reach_the_door_with_only_0xff_escaped():
    door = _Door()
    asyncio.run(Door32Endpoint(door, 80, 25).write(b"a\r\xff\r\nb"))
    assert door.received == b"a\r\xff\xff\r\nb"


@pytest.mark.skipif(os.name != "posix", reason="native socket doors are POSIX only")
@pytest.mark.parametrize("reads_answer", [True, False])
def test_a_native_door32_door_speaks_telnet_with_netbbs(reads_answer, db, lane, player, tmp_path):
    script = _write_script(tmp_path, "telnet_door.py", '''
        import os, pathlib, socket, sys
        node = pathlib.Path(os.environ['NETBBS_DOOR_NODE_DIR'])
        fields = (node / 'DOOR32.SYS').read_text().splitlines()
        assert fields[0] == '2'
        sock = socket.socket(fileno=int(fields[1]))
        sock.sendall(b'\\xff\\xfd\\x05')
        if sys.argv[1] == 'True':
            answer = b''
            while len(answer) < 3:
                answer += sock.recv(3 - len(answer))
            assert answer == b'\\xff\\xfc\\x05', answer
            sock.sendall(b'READY\\xff\\xff')
            key = b''
            while len(key) < 2:
                key += sock.recv(2 - len(key))
            assert key == b'\\xff\\xff', key
        else:
            import select
            select.select([sock], [], [])  # the answer is there, and stays unread
            sock.sendall(b'READY\\xff\\xff')
    ''')
    door = create_door(db, "Telnet", sys.executable, args=(str(script), str(reads_answer)), creator=player,
                       profile=DoorProfile(endpoint="socketpair", encoding="cp437", install_dir=str(tmp_path),
                                           width=80, height=25, drop_files=("DOOR32.SYS",)))

    async def scenario():
        session = FakeSession()
        session.terminal_height = 25
        task = asyncio.create_task(run_door(session, lane, door, player, wall_time_limit_seconds=30))
        if reads_answer:
            async with asyncio.timeout(45):
                while b"READY" not in session.written:
                    if task.done():
                        pytest.fail(str(task.result()))
                    await asyncio.sleep(0.01)
            session.type_in("\u00a0")  # CP437's 0xFF
        result = await task
        assert result.reason == "exited", result
        assert bytes(session.written).decode("utf-8").endswith("READY\u00a0")
        assert "\x05" not in bytes(session.written).decode("utf-8")
    asyncio.run(scenario())
