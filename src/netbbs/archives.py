"""What reading somebody else's ZIP can raise (issue #1622).

`zipfile` reports a damaged or unusual archive with whatever its parts
raise: `RuntimeError` for an encrypted member, `zlib.error` or `LZMAError`
for a broken stream, `NotImplementedError` for an unknown method, and
`struct.error`, `ValueError` or `UnicodeDecodeError` for a broken directory.
Catch this tuple around opening an archive and around reading a member.
"""

from __future__ import annotations

import struct
import zipfile
import zlib

try:
    from lzma import LZMAError
except ImportError:  # a Python built without lzma can't raise it either
    LZMAError = zlib.error

UNREADABLE_ARCHIVE = (
    zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, RuntimeError, EOFError, OSError,
    ValueError, struct.error, zlib.error, LZMAError,
)
