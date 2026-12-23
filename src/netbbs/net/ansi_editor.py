"""
The WYSIWYG ANSI art editor (design doc -- welcome banner) -- the
first real consumer of the screen-buffer/diff abstraction (design
doc).

Deliberately generic/reusable: this module knows nothing about
"welcome banner" specifically -- see `netbbs.net.admin_flow`'s
`[X] edit` screen for the one concrete caller today. A future caller
can reuse `edit_ansi_art` against a different save target without any
changes here; the only file this module writes to directly is the
autosave draft, never a caller's real save target.

First-version scope, confirmed with Thiesi: cursor movement, typing
(with a glyph picker for CP437's block/line-drawing characters no
keyboard can type directly, and a 16-color palette picker for
foreground/background), save/quit, and periodic autosave with
crash/disconnect recovery. No undo/redo, no block copy/fill/select, no
line/box-drawing tools, no canvas resize -- a real, planned later
phase, not abandoned.

Ctrl-key bindings deliberately follow nano's scheme wherever nano has
an equivalent action (Ctrl+O save, Ctrl+X quit, Ctrl+G help), shared
with the prose editor for one consistent muscle-memory set across
both fullscreen editors. Ctrl+S (legacy terminal XOFF) was avoided for
the same reason; glyph picking uses Ctrl+T instead. Foreground/
background color picking (Ctrl+P/Ctrl+B) has no nano equivalent to
defer to, so those keys were kept as originally chosen.

Online help (dogfood-reported gap, GitHub issue #209: this editor had
no help at all, unlike the prose editor's Ctrl+G or the plain field
editor's Ctrl-H) was wired up after the fact via `netbbs.net.
help_overlay.show_help`, the same shared primitive the prose editor
already used -- Ctrl+G was free specifically because it had been kept
reserved for this since v1 (the glyph-picker choice above), not a new
key needing a fresh collision check.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from datetime import date
from dataclasses import dataclass
from pathlib import Path

from netbbs.net.char_input import EditorKey, EditorKeyKind
from netbbs.net.confirm import prompt_yes_no
from netbbs.net.help_overlay import show_help
from netbbs.net.picker import pick_item
from netbbs.net.session import Session, SessionClosedError, write_prompt
from netbbs.net.session_activity import records_activity
from netbbs.rendering import (
    MUTED_COLOR,
    ScreenBuffer,
    Snapshot,
    clear_line,
    clear_screen,
    colored,
    decode_art_bytes,
    decode_cp437_art,
    diff_ansi,
    encode_ansi_bytes,
    full_render_ansi,
    highlight_hotkeys,
    move_cursor,
    parse_ansi_into_buffer,
    truncate,
)
from netbbs.rendering.charset import art_glyphs_to_cp437_controls
from netbbs.rendering.sauce import Sauce, build_sauce, split_sauce

_logger = logging.getLogger(__name__)

# Overridable so tests don't wait 30 real seconds; production callers
# get a real, sensible default (design doc -- welcome banner:
# confirmed with Thiesi: periodic autosave, not explicit-save-only).
DEFAULT_AUTOSAVE_INTERVAL_SECONDS = 30.0

# The status line lives one row below the fixed canvas, addressed
# directly (not part of the diffed ScreenBuffer) -- simple ordinary
# writes, since it's a single line rewritten in full each time, not
# something worth diffing.
_STATUS_ROW_OFFSET = 2  # one blank line, then the status line

# The 16 classic ANSI colors -- xterm 256-color palette indices 0-15,
# exactly the classic set real scene ANSI art overwhelmingly targets.
# Deliberately not the full 256-color range `colored()` elsewhere
# supports (design doc -- welcome banner: a stated V1
# restriction, also keeps this a single unpaginated picker screen).
_PALETTE = [
    "Black", "Red", "Green", "Yellow", "Blue", "Magenta", "Cyan", "White",
    "Bright Black", "Bright Red", "Bright Green", "Bright Yellow",
    "Bright Blue", "Bright Magenta", "Bright Cyan", "Bright White",
]

# A representative set of CP437 block/shade/line-drawing glyphs -- the
# signature look of ANSI art, and something no ordinary keyboard can
# type directly (this picker's whole reason for existing).
_GLYPHS: list[tuple[str, str]] = [
    ("Full block", "█"),
    ("Dark shade", "▓"),
    ("Medium shade", "▒"),
    ("Light shade", "░"),
    ("Upper half block", "▀"),
    ("Lower half block", "▄"),
    ("Left half block", "▌"),
    ("Right half block", "▐"),
    ("Box light: horizontal", "─"),
    ("Box light: vertical", "│"),
    ("Box light: top-left", "┌"),
    ("Box light: top-right", "┐"),
    ("Box light: bottom-left", "└"),
    ("Box light: bottom-right", "┘"),
    ("Box light: cross", "┼"),
    ("Box double: horizontal", "═"),
    ("Box double: vertical", "║"),
    ("Box double: top-left", "╔"),
    ("Box double: top-right", "╗"),
    ("Box double: bottom-left", "╚"),
    ("Box double: bottom-right", "╝"),
    ("Plain space", " "),
]


@dataclass
class _EditorState:
    buffer: ScreenBuffer
    row: int = 0
    col: int = 0
    current_fg: int | None = 7  # white
    current_bg: int | None = None
    dirty: bool = False


@records_activity("Drawing")
async def edit_ansi_art(
    session: Session,
    *,
    initial_bytes: bytes | None,
    draft_path: Path,
    width: int = 80,
    height: int = 24,
    autosave_interval_seconds: float = DEFAULT_AUTOSAVE_INTERVAL_SECONDS,
    redraw_in_place: bool = False,
    unicode_style: bool = False,
    collapsed: bool = False,
    offer_recovery: bool = True,
    keep_draft: bool = False,
) -> bytes | None:
    """
    Run a WYSIWYG ANSI art editing session against `session`, returning
    the saved bytes on a real save, or `None` if the SysOp quit without
    saving.

    `draft_path` is a periodic autosave target: a pre-existing draft
    there (left behind by a prior disconnect/crash) is offered for
    recovery on entry, instead of `initial_bytes`. Saving or explicitly
    discarding deletes the draft; a genuine disconnect
    (`SessionClosedError` propagating out of a key read) leaves it in
    place -- that's the recovery path working as intended, not a bug
    to catch.

    `offer_recovery` False leaves the draft decision to a caller that has
    already made it with its own Resume/Discard/Back choice (a board's art
    post, issue #711): nothing is asked, `initial_bytes` is loaded, and a
    draft on disk stays until this session's autosave or save replaces it.

    `keep_draft` (issue #1624) is for a caller that shows the drawing again
    before storing it: saving writes it to the draft instead of deleting the
    draft, and the caller deletes it once the drawing is posted or discarded.
    """
    buffer = ScreenBuffer(width, height)

    loaded_bytes: bytes | None = None
    from_draft = False
    if offer_recovery and draft_path.exists() and await _offer_draft_recovery(session):
        loaded_bytes = draft_path.read_bytes()
        from_draft = True
    else:
        if offer_recovery and draft_path.exists():
            draft_path.unlink()
        loaded_bytes = initial_bytes

    # The credit a save keeps (`_saved_bytes`) comes from the file being
    # edited, even when a draft of it is resumed: drafts carry no SAUCE
    # (review on #989).
    loaded_sauce: Sauce | None = split_sauce(initial_bytes)[1] if initial_bytes else None
    if loaded_bytes is not None:
        # A draft is this editor's own output, always CP437
        # (`encode_ansi_bytes`); only a caller's `initial_bytes` may be an
        # external file for `decode_art_bytes` to guess about. Guessing on
        # a draft read two glyphs whose bytes form UTF-8 as one other
        # character (Codex review on #753).
        if from_draft:
            text = decode_cp437_art(loaded_bytes)
        else:
            text = decode_art_bytes(loaded_bytes)[0]
        parse_ansi_into_buffer(text, buffer)

    state = _EditorState(buffer=buffer)
    autosave_task = asyncio.create_task(
        _autosave_loop(state, draft_path, autosave_interval_seconds)
    )

    def _finish() -> bytes:
        result = _saved_bytes(buffer, loaded_sauce)
        if keep_draft:
            _write_draft(state, draft_path)
        else:
            _delete_draft(draft_path)
        return result

    try:
        previous = buffer.snapshot()
        await session.write_art(full_render_ansi(previous))
        await _flush(session, state)

        while True:
            key = await session.read_editor_key()

            if key.kind == EditorKeyKind.CTRL and key.char == "x":
                if not state.dirty:
                    return None
                outcome = await _confirm_quit(session)
                if outcome == "save":
                    return _finish()
                if outcome == "discard":
                    _delete_draft(draft_path)
                    return None
                # Cancel: _confirm_quit's prompt is a plain,
                # non-cursor-addressed write, and cancelling leaves the
                # canvas itself unchanged -- so the diff-based
                # `_redraw()` below (which only touches cells that
                # actually differ from `previous`) computes an empty
                # diff and writes nothing, leaving the prompt sitting
                # on screen. Same bug shape already found and fixed in
                # the prose editor's own Ctrl+X handling; a real full
                # clear-and-repaint is the only redraw that erases it.
                previous = state.buffer.snapshot()
                await session.write_art(full_render_ansi(previous))
                await _flush(session, state)
                continue

            if key.kind == EditorKeyKind.CTRL and key.char == "o":
                return _finish()

            if key.kind == EditorKeyKind.CTRL and key.char == "l":
                # Ctrl+L repaints everything, as it does at every picker
                # and menu (issue #841: it did nothing here).
                previous = buffer.snapshot()
                await session.write_art(full_render_ansi(previous))
                await _flush(session, state)
                continue

            if key.kind == EditorKeyKind.CTRL and key.char == "g":
                # help_overlay's own docstring contract for a cursor-
                # addressed caller: clear first, full-redraw afterward --
                # same fix `prose_editor`'s identical Ctrl+G handler
                # already needed, for the same reason (show_help's plain
                # session.write_line calls aren't tracked by the diff
                # machinery, so an incremental _redraw() can't erase them).
                await session.write(clear_screen())
                await show_help(
                    session,
                    "Fullscreen editor keys",
                    [
                        "  Arrows         move the cursor",
                        "  Home / End     start / end of the current row",
                        "  Page Up/Down   jump to the top / bottom row",
                        "  Enter          move to the start of the next row",
                        "  Backspace/Del  clear before / at the cursor",
                        "  Ctrl+K         clear from the cursor to the end of the row",
                        "  Ctrl+L         repaint the screen",
                        "  Ctrl+T         pick a CP437 block/line-drawing glyph",
                        "  Ctrl+P         pick the foreground color",
                        "  Ctrl+B         pick the background color",
                        "  Ctrl+O         save and finish",
                        "  Ctrl+X         quit -- Save, Discard, or Cancel",
                        "  Ctrl+G         this help",
                        "",
                        "Typing a character (a space too) paints it over the cell at the cursor in",
                        "the current colors and moves right; at a row's end the cursor stays put.",
                        "Retyping a shorter line leaves the old line's end; Ctrl+K clears it.",
                        "",
                        "Your work is saved as you go: after a dropped connection, opening the same",
                        "drawing again offers to resume it.",
                    ],
                    unicode_style=unicode_style,
                )
                previous = buffer.snapshot()
                await session.write_art(full_render_ansi(previous))
                await _flush(session, state)
                continue

            if key.kind == EditorKeyKind.CTRL and key.char == "t":
                # A chosen glyph is painted immediately, like a typed
                # character would be -- CP437's block/line-drawing
                # glyphs are this picker's whole reason for existing
                # precisely because no real keyboard key ever sends
                # them as a literal character, so there's no ordinary
                # "typing" event a glyph choice could otherwise wait
                # to apply to.
                choice = await _pick_glyph(
                    session, redraw_in_place=redraw_in_place, unicode_style=unicode_style, collapsed=collapsed
                )
                if choice is not None:
                    _paint(state, choice)
                previous = await _repaint(session, state)
                continue

            if key.kind == EditorKeyKind.CTRL and key.char == "p":
                choice = await _pick_color(
                    session, "Foreground",
                    redraw_in_place=redraw_in_place, unicode_style=unicode_style, collapsed=collapsed,
                )
                if choice != "unchanged":
                    state.current_fg = choice
                previous = await _repaint(session, state)
                continue

            if key.kind == EditorKeyKind.CTRL and key.char == "b":
                choice = await _pick_color(
                    session, "Background",
                    redraw_in_place=redraw_in_place, unicode_style=unicode_style, collapsed=collapsed,
                )
                if choice != "unchanged":
                    state.current_bg = choice
                previous = await _repaint(session, state)
                continue

            _dispatch(state, key)
            previous = await _redraw(session, state, previous)
    finally:
        # GitHub issue #38: every exit path above returns from mid-loop
        # with the real terminal cursor left wherever _flush() last put
        # it and the status line still painted on its own row -- neither
        # gets cleaned up by the caller, which just writes its own next
        # screen starting from that same cursor position, leaving the
        # status line visibly stuck on screen. A `finally` block runs on
        # every one of those exits (including an unhandled exception),
        # so clearing here once covers all of them instead of repeating
        # it before each individual `return`.
        #
        # GitHub issue #43: cancellation must not depend on that write
        # succeeding -- a genuine disconnect makes session.write() raise
        # SessionClosedError, which used to skip the two lines below
        # entirely and leak the autosave task running forever against a
        # dead session. Task cleanup now always runs; the screen clear
        # is best-effort and simply skipped for a transport that's
        # already gone (there's no terminal left to clean up).
        #
        # Issue #659: a cancelled edit -- a disconnect, or the session
        # being unwound to the main menu after a SysOp reduced its
        # access -- keeps what was drawn since the last autosave tick.
        if isinstance(sys.exc_info()[1], asyncio.CancelledError) and state.dirty:
            _write_draft(state, draft_path)
        try:
            await session.write(clear_screen())
        except SessionClosedError:
            pass
        autosave_task.cancel()
        try:
            await autosave_task
        except asyncio.CancelledError:
            # The autosave task's own cancellation is expected; one aimed
            # at this session's task, landing on this await, is not and
            # must keep propagating.
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise


def _dispatch(state: _EditorState, key: EditorKey) -> None:
    buffer = state.buffer
    if key.kind == EditorKeyKind.UP:
        state.row = max(0, state.row - 1)
    elif key.kind == EditorKeyKind.DOWN:
        state.row = min(buffer.height - 1, state.row + 1)
    elif key.kind == EditorKeyKind.LEFT:
        state.col = max(0, state.col - 1)
    elif key.kind == EditorKeyKind.RIGHT:
        state.col = min(buffer.width - 1, state.col + 1)
    elif key.kind == EditorKeyKind.HOME:
        state.col = 0
    elif key.kind == EditorKeyKind.END:
        # The cell after the row's last painted one, as in a text editor
        # (issue #841: End always went to the last column).
        state.col = min(_row_end(buffer, state.row), buffer.width - 1)
    elif key.kind == EditorKeyKind.PAGE_UP:
        state.row = 0
    elif key.kind == EditorKeyKind.PAGE_DOWN:
        state.row = buffer.height - 1
    elif key.kind == EditorKeyKind.ENTER:
        state.row = min(buffer.height - 1, state.row + 1)
        state.col = 0
    elif key.kind == EditorKeyKind.DELETE:
        buffer.write_cell(state.row, state.col, " ", fg=None, bg=None, bold=False)
        state.dirty = True
    elif key.kind == EditorKeyKind.BACKSPACE:
        if state.col > 0:
            state.col -= 1
        elif state.row > 0:
            state.row -= 1
            state.col = buffer.width - 1
        buffer.write_cell(state.row, state.col, " ", fg=None, bg=None, bold=False)
        state.dirty = True
    elif key.kind == EditorKeyKind.CTRL and key.char == "k":
        for col in range(state.col, buffer.width):
            buffer.write_cell(state.row, col, " ", fg=None, bg=None, bold=False)
        state.dirty = True
    elif key.kind == EditorKeyKind.CHAR and key.char is not None and _savable(key.char):
        _paint(state, key.char)
    # TAB and unrecognized kinds: no-op.


def _saved_bytes(buffer: ScreenBuffer, loaded: Sauce | None) -> bytes:
    """What a save writes: the canvas as CP437 art, then a SAUCE record
    (issue #929) with its width, its lines and the "IBM VGA" font, keeping
    the title, author and group of a file that had them. The editor draws
    no blink, so the iCE flag stays off."""
    art = encode_ansi_bytes(buffer)
    return art + build_sauce(
        width=buffer.width,
        lines=buffer.height,
        title=loaded.title if loaded else "",
        author=loaded.author if loaded else "",
        group=loaded.group if loaded else "",
        date=date.today().strftime("%Y%m%d"),
        file_size=len(art),
    )


def _savable(char: str) -> bool:
    """Whether `char` survives the CP437 save (`encode_ansi_bytes`): one
    that does not would be painted, then saved as "?" (Codex review on
    #753), so it is not painted at all."""
    try:
        art_glyphs_to_cp437_controls(char).encode("cp437")
    except UnicodeEncodeError:
        return False
    return True


def _paint(state: _EditorState, char: str) -> None:
    """Writes `char` at the cursor with the current fg/bg, then
    advances the cursor one cell. Shared by ordinary typing and a glyph
    picker selection -- the latter behaves exactly like typing that
    glyph would, since that's the whole reason the picker exists (see
    its call site).

    At the last column the cursor stays where it is (issue #841): it used
    to wrap to the next row, typewriter-style, so the 81st letter of a
    line landed silently at the start of the row below, where it broke
    that row's art. Staying put overwrites the last cell instead, which
    the status line's column shows, and Enter is how to go on."""
    buffer = state.buffer
    buffer.write_cell(state.row, state.col, char, fg=state.current_fg, bg=state.current_bg, bold=False)
    state.dirty = True
    if state.col < buffer.width - 1:
        state.col += 1


def _row_end(buffer: ScreenBuffer, row: int) -> int:
    """The column just after the last cell on `row` that shows anything:
    a character other than a space, or a coloured background."""
    for col in range(buffer.width - 1, -1, -1):
        cell = buffer.get_cell(row, col)
        if cell.char not in (" ", "") or cell.bg is not None:
            return col + 1
    return 0


async def _repaint(session: Session, state: _EditorState) -> Snapshot:
    """Clears the screen and draws the whole canvas again. A picker draws
    its own list over the canvas, which the cell diff in `_redraw` knows
    nothing about, so after one only a full repaint puts the drawing back
    (issue #841: the picker's rows stayed on screen instead)."""
    current = state.buffer.snapshot()
    await session.write_art(full_render_ansi(current))
    await _flush(session, state)
    return current


async def _redraw(session: Session, state: _EditorState, previous: Snapshot) -> Snapshot:
    current = state.buffer.snapshot()
    # One write per keystroke, as in `netbbs.net.prose_editor._redraw`:
    # the status line is plain ASCII, which `write_art` sends unchanged.
    await session.write_art(diff_ansi(previous, current) + _status_and_cursor(session, state))
    return current


# Below this canvas width the status line leads with its essential keys.
_FULL_STATUS_WIDTH = 60


async def _flush(session: Session, state: _EditorState) -> None:
    """Redraws the status line and repositions the terminal's real
    cursor to the logical edit position -- called after every action,
    so the SysOp always sees exactly where they are and what they'll
    paint with next, matching how a real terminal editor behaves."""
    await session.write(_status_and_cursor(session, state))


def _status_and_cursor(session: Session, state: _EditorState) -> str:
    """`_flush`'s output, as one string."""
    fg_label = _PALETTE[state.current_fg] if state.current_fg is not None else "default"
    bg_label = _PALETTE[state.current_bg] if state.current_bg is not None else "default"
    if state.buffer.width < _FULL_STATUS_WIDTH:
        # A narrow canvas (a message board's art post, issue #711) leads
        # with the keys to save, quit and get help, which the full layout
        # below would cut first (Codex review on #753).
        status = f"^G help ^O save ^X quit  {state.row + 1},{state.col + 1}"
    else:
        status = (
            f"Row {state.row + 1}/{state.buffer.height}  Col {state.col + 1}/{state.buffer.width}"
            f"{' (end)' if state.col == state.buffer.width - 1 else ''}  "
            f"fg={fg_label} bg={bg_label}  "
            f"Ctrl+G help  Ctrl+O save  Ctrl+X quit  Ctrl+T glyph  Ctrl+P fg  Ctrl+B bg"
        )
    # Must never exceed the canvas width: a status line long enough to
    # wrap (the palette names alone push this well past 80 columns,
    # e.g. "Bright Magenta") corrupts every subsequent redraw -- the
    # wrapped remainder lands on the row below, which this function's
    # single clear_line() never touches, so it accumulates garbage
    # there on every redraw instead of being overwritten in place.
    #
    # Code review follow-up (PR #211): "Ctrl+G help" must survive that
    # truncation, not just be present in the untruncated string -- at
    # the default 80-column canvas the full line is well past 80
    # columns even before accounting for the worst-case palette names
    # ("Bright Magenta" on both fg and bg), so something has to be cut.
    # Ordered so the least critical hints (the individual paint-tool
    # keys, all re-discoverable via Ctrl+G itself) are what gets cut on
    # a narrow terminal, never the help hint that exists specifically to
    # be discoverable. Position/color state and "how do I get help"
    # both fit comfortably within 80 columns even in the worst case.
    #
    # Nor may it reach the terminal's last column on a terminal that wraps
    # as soon as it writes it (issue #964): the status line sits on the
    # bottom row, where that wrap scrolls the whole screen up a line on
    # every redraw. `terminal_width` is already a column short there; the
    # canvas itself keeps its full width.
    status = truncate(status, min(state.buffer.width, session.terminal_width))
    return (
        move_cursor(state.buffer.height + _STATUS_ROW_OFFSET, 1)
        + clear_line()
        + colored(status, fg_color=MUTED_COLOR)
        + move_cursor(state.row + 1, state.col + 1)
    )


async def _offer_draft_recovery(session: Session) -> bool:
    await session.write_line(
        colored(
            "\r\nA draft from a previous session was found here (likely left behind by a "
            "dropped connection).",
            fg_color=MUTED_COLOR,
        )
    )
    return await prompt_yes_no(session, "Resume it?", default=False)


async def _confirm_quit(session: Session) -> str:
    """Returns `"save"`, `"discard"`, or `"cancel"`.

    A single keystroke, like every other editor command -- Ctrl+X to
    get here in the first place already didn't need Enter, so requiring
    it only for this one sub-prompt would be the odd one out. Any key
    other than S/D defaults to "cancel" (dropping the SysOp back into
    the editor with nothing lost), same fallback `read_line`'s
    startswith-based check used before."""
    await write_prompt(session, highlight_hotkeys("\r\nUnsaved changes. [S]ave, [D]iscard, or [C]ancel? "))
    answer = (await session.read_key()).lower()
    if answer == "s":
        return "save"
    if answer == "d":
        return "discard"
    return "cancel"


async def _pick_glyph(
    session: Session, *, redraw_in_place: bool = False, unicode_style: bool = False, collapsed: bool = False
) -> str | None:
    selected = await pick_item(
        session, _GLYPHS,
        name_of=lambda item: item[0],
        stable_id_of=lambda item: _GLYPHS.index(item),
        description_of=lambda item: item[1],
        title="Glyph",
        empty_message="No glyphs available.",
        redraw_in_place=redraw_in_place, unicode_style=unicode_style, collapsed=collapsed,
    )
    return selected[1] if selected is not None else None


async def _pick_color(
    session: Session, label: str, *, redraw_in_place: bool = False, unicode_style: bool = False, collapsed: bool = False
) -> int | None | str:
    """Returns the chosen palette index, `None` for "default" (no
    color), or the sentinel `"unchanged"` if the picker was cancelled
    without a choice."""
    named = list(enumerate(_PALETTE))
    selected = await pick_item(
        session, named,
        name_of=lambda item: item[1],
        stable_id_of=lambda item: item[0],
        title=f"{label} color",
        empty_message="No colors available.",
        redraw_in_place=redraw_in_place, unicode_style=unicode_style, collapsed=collapsed,
    )
    return selected[0] if selected is not None else "unchanged"


async def _autosave_loop(state: _EditorState, draft_path: Path, interval_seconds: float) -> None:
    """
    A genuine independent background task, not a "check between
    keystrokes" approximation -- the latter wouldn't help if a long
    pause precedes a disconnect. Runs until cancelled by `edit_ansi_art`
    returning, regardless of reason (including a `SessionClosedError`
    propagating out of the main loop) -- autosave surviving past the
    interactive session dying is exactly the point.
    """
    while True:
        await asyncio.sleep(interval_seconds)
        if not state.dirty:
            continue
        _write_draft(state, draft_path)


def _write_draft(state: _EditorState, draft_path: Path) -> None:
    try:
        draft_path.write_bytes(encode_ansi_bytes(state.buffer))
    except OSError:
        _logger.warning("could not write ANSI editor autosave draft to %s", draft_path, exc_info=True)


def _delete_draft(draft_path: Path) -> None:
    try:
        draft_path.unlink(missing_ok=True)
    except OSError:
        _logger.warning("could not delete ANSI editor draft at %s", draft_path, exc_info=True)
