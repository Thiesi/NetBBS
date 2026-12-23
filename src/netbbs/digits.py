"""The one test for "is this text a number `int()` will take".

`str.isdigit()` is true for "²", "³", "①" and other characters `int()`
rejects with `ValueError`; "²" is AltGr+2 on a German keyboard, so a
caller types it by accident. Guarding `int()` with `isdigit()` alone ended
sessions at a numeric prompt (#859, #902, #928). `isdecimal()` does not
crash but still takes fullwidth and Arabic-Indic digits, which no prompt
here means to accept. Test with this instead.
"""

from __future__ import annotations


def is_ascii_number(text: str) -> bool:
    """True when `text` is one or more ASCII digits `0-9` and nothing else."""
    return bool(text) and text.isascii() and text.isdigit()


MAX_ROW_ID = 2 ** 63 - 1
"""The largest integer SQLite stores, so the largest row id there can be."""


def bounded_number(text: str, maximum: int) -> int | None:
    """The number `text` spells, or None when it is no plain number or is
    over `maximum`. For numbers from outside this node: `int()` also refuses
    very long ones, and SQLite any past 63 bits (issue #1622)."""
    if not is_ascii_number(text) or len(text.lstrip("0")) > len(str(maximum)):
        return None
    number = int(text.lstrip("0") or "0")
    return number if number <= maximum else None
