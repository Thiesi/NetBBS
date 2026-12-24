"""Outbound RFC 1282 service adapter. No caller-controlled destination or root port."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import select
import socket
import stat
import struct
import string
from pathlib import Path

_CONNECT_ATTEMPT_SECONDS = 2

#: The longest `terminal_type` accepted. RFC 1282 servers commonly read the
#: terminal-type field into a buffer of about 64 bytes.
MAX_TERMINAL_TYPE_LENGTH = 64


def validate_remote(profile):
    options = profile.options
    host, port = options.get("host"), options.get("port", 513)
    if not isinstance(host, str) or not host or len(host) > 253 or any(c.isspace() for c in host):
        raise ValueError("Remote service needs a fixed destination host")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Remote port must be between 1 and 65535")
    allowlist = options.get("allowed_destinations", [])
    if not isinstance(allowlist, list) or f"{host}:{port}" not in allowlist:
        raise ValueError("Remote destination must appear in allowed_destinations as host:port")
    if options.get("insecure_acknowledged") is not True:
        try:
            local = ipaddress.ip_address(host).is_loopback
        except ValueError:
            local = False
        if not local:
            raise ValueError("Use an SSH/TLS tunnel on a loopback IP, or explicitly acknowledge insecure RLogin")
    if not isinstance(options.get("service_name"), str) or not options["service_name"].strip() or len(options["service_name"]) > 160:
        raise ValueError("Remote service identity must be shown to callers (service_name)")
    if options.get("credential_file"):
        path = options["credential_file"]
        if not isinstance(path, str) or not Path(path).is_absolute():
            raise ValueError("Credential file must be an absolute path")
    for key, default in (("local_user", "{user_id}"), ("remote_user", "{handle}")):
        try:
            _field(options.get(key, default), {"handle": "probe", "user_id": 1})
        except (ValueError, KeyError) as exc:
            raise ValueError(f"Invalid provider {key} template: {exc}") from exc
    if "terminal_type" in options:
        terminal_type(profile)
    return host, port


def terminal_type(profile) -> bytes:
    """The RFC 1282 terminal-type field, without its NUL (issue #983).

    `ansi/<baud>` unless the profile sets `terminal_type`, which is then sent
    exactly as written. Door servers built on Synchronet read this field to
    pick a game (`xtrn=LORD`) or a section (`xtrn_sec=GAMES`), so one
    registration can open one game. Fixed per registration, like
    `service_name`: printable ASCII with no spaces and no `{...}`
    substitution, so nothing a caller does reaches it."""
    value = profile.options.get("terminal_type")
    if value is None:
        return f"ansi/{profile.baud}".encode()
    if (not isinstance(value, str) or not value or len(value) > MAX_TERMINAL_TYPE_LENGTH
            or any(not 0x21 <= ord(c) <= 0x7E for c in value) or "{" in value or "}" in value):
        raise ValueError(
            f"terminal_type must be 1-{MAX_TERMINAL_TYPE_LENGTH} printable ASCII characters, "
            "with no spaces and no {...} substitutions, e.g. xtrn=LORD"
        )
    return value.encode("ascii")


def _credentials(path):
    value = read_private_json(path)
    if set(value) - {"local_user", "remote_user"}:
        raise ValueError("Credential file permits local_user and remote_user only")
    return value


def read_private_json(path):
    """An operator-created secret file: absolute, regular, chmod 600, at most
    4 KiB, holding one JSON object. Shared by every remote adapter; each one
    checks the keys it permits."""
    path = Path(path)
    if not path.is_absolute():
        raise ValueError("Credential file must be an absolute path")
    # A mistaken FIFO/device path must not block a preflight worker forever.
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(descriptor, "rb") as source:
        metadata = os.fstat(source.fileno())
        if not stat.S_ISREG(metadata.st_mode) or (os.name == "posix" and metadata.st_mode & 0o077):
            raise ValueError("Credential file must be a private regular file (chmod 600)")
        raw = source.read(4097)
    if len(raw) > 4096:
        raise ValueError("Credential file exceeds 4 KiB")
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise ValueError("Credential file is not valid JSON") from exc
    if not isinstance(value, dict):
        raise ValueError("Credential file must hold a JSON object")
    return value


def _field(value, info):
    if not isinstance(value, str):
        raise ValueError("RLogin identity fields must be strings")
    for _, name, spec, conversion in string.Formatter().parse(value):
        if name is not None and (name not in ("handle", "user_id") or spec or conversion):
            raise ValueError("Provider identity accepts only {handle} and {user_id} substitutions")
    result = value.format_map({"handle": info["handle"], "user_id": info["user_id"]})
    if any(ord(c) < 32 or ord(c) == 127 for c in result):
        raise ValueError("RLogin identity contains control characters")
    data = result.encode("utf-8")
    if not data or len(data) > 128:
        raise ValueError("RLogin identity must contain 1-128 UTF-8 bytes")
    return data + b"\x00"


def identity_fields(profile, info):
    """Resolve and validate the same effective identities in preflight and play."""
    options = profile.options
    credentials = _credentials(options["credential_file"]) if options.get("credential_file") else {}
    return tuple(_field(credentials.get(key, options.get(key, default)), info)
                 for key, default in (("local_user", "{user_id}"), ("remote_user", "{handle}")))


class RemoteEndpoint:
    """A server that closes with bytes of ours still unread resets the
    connection, so a reset ends the door like any other hang-up (issue #1676).
    `reset` keeps the error for the log."""

    def __init__(self, sock, width, height):
        self.sock = sock
        self.reset = None
        self.window = b"\xff\xffss" + struct.pack("!HHHH", height, width, 0, 0)
        self.write_lock = asyncio.Lock()
        self.urgent = asyncio.create_task(self._urgent_loop())

    async def _urgent_loop(self):
        # asyncio has no portable exceptional-fd callback; bounded polling handles
        # RFC 1282's urgent window request on both NetBSD and Linux.
        while True:
            if select.select([], [], [self.sock], 0)[2]:
                try:
                    control = self.sock.recv(1, socket.MSG_OOB)
                except BlockingIOError:
                    control = b""
                except ConnectionError as exc:
                    self.reset = exc
                    return
                if control and control[0] & 0x80:
                    try:
                        await self.write(self.window)
                    except ConnectionError as exc:
                        # `read` still delivers what the server sent before.
                        self.reset = exc
                        return
            await asyncio.sleep(0.05)

    async def read(self, size=4096):
        read = asyncio.create_task(asyncio.get_running_loop().sock_recv(self.sock, size))
        try:
            done, _ = await asyncio.wait([read, self.urgent], return_when=asyncio.FIRST_COMPLETED)
            if self.urgent in done:
                self.urgent.result()
            return await read
        except ConnectionError as exc:
            self.reset = exc
            return b""
        finally:
            if not read.done():
                read.cancel()
            await asyncio.gather(read, return_exceptions=True)

    async def write(self, data):
        async with self.write_lock:
            await asyncio.get_running_loop().sock_sendall(self.sock, data)

    async def close(self):
        self.urgent.cancel()
        await asyncio.gather(self.urgent, return_exceptions=True)
        self.sock.close()


async def connect_remote(profile, info, width, height):
    host, port = validate_remote(profile)
    local, remote = identity_fields(profile, info)
    handshake = b"\x00" + local + remote + terminal_type(profile) + b"\x00"
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(10):
        addresses = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        last_error = OSError("Remote service hostname resolved to no usable addresses")
        for family, kind, proto, _, address in addresses:
            sock = None
            try:
                sock = socket.socket(family, kind, proto)
                sock.setblocking(False)
                await asyncio.wait_for(loop.sock_connect(sock, address), _CONNECT_ATTEMPT_SECONDS)
            except OSError as exc:
                if sock is not None:
                    sock.close()
                last_error = exc
            except BaseException:
                if sock is not None:
                    sock.close()
                raise
            else:
                break
        else:
            raise last_error
        try:
            # Once connected, a provider's rejection is authoritative; do not
            # replay credentials to another address after handshake failure.
            await loop.sock_sendall(sock, handshake)
            ack = await loop.sock_recv(sock, 1)
            if ack != b"\x00":
                raise ValueError("Remote RLogin service refused the handshake; check provider access and credentials")
            return RemoteEndpoint(sock, width, height)
        except BaseException:
            sock.close()
            raise
