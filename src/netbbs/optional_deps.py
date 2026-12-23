"""What to say when an optional dependency can't be imported (issue #1664)."""

from __future__ import annotations


def why_unavailable(exc: ImportError, package: str, extra: str) -> str:
    """"asyncssh is not installed (pip install netbbs[ssh])", or, when it is
    there but fails to load, the real error: on NetBSD a missing library path
    otherwise reads as a missing package."""
    if isinstance(exc, ModuleNotFoundError) and exc.name == package:
        return f"{package} is not installed (pip install netbbs[{extra}])"
    text = f"{package} is installed but can't be loaded: {exc}"
    if "libssl" in str(exc) or "libcrypto" in str(exc):
        text += " (on NetBSD, set LD_LIBRARY_PATH=/usr/pkg/lib; see \"SSH fails with libssl.so.3 not found\" in the SysOp Handbook)"
    return text
