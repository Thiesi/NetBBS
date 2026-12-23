"""
The fullscreen prose editor (design doc -- prose editor): a
nano-keybound, word-wrapping, scrolling text composer, built on the
same screen-buffer/diff foundation and control-loop shape as
`netbbs.net.ansi_editor` -- but with a genuinely different
editing core underneath. The ANSI editor is a fixed-grid paint tool
(arrows move a cursor over a canvas, typing overwrites a cell, no
insertion, no wrap); this is real insert-mode text editing over
`netbbs.rendering.prose_buffer.ProseBuffer`, soft-wrapped for display
via that module's `wrap_lines`, with none of the ANSI editor's
glyph/color-picker machinery (nothing here has a CP437/SGR concept at
all -- this saves and loads plain text).

Deliberately generic/reusable, same posture as `ansi_editor.edit_ansi_art`:
knows nothing about "board post" or "bio" specifically -- see
`netbbs.net.login_flow` for both concrete callers. The only file this
module writes to directly is the autosave draft, never a caller's real
save target.

Viewport size is the session's *actual negotiated terminal size*
(`session.terminal_width`/`terminal_height`, minus a reserved status
row), not a fixed canvas -- unlike the ANSI editor, where 80x24 is the
*content's* own dimensions, prose has no fixed size of its own, so this
follows the same session-adaptive sizing `netbbs.net.picker` already
uses (design doc) rather than inventing a fixed default.
"""

from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass, field
from pathlib import Path

from netbbs.net.char_input import EditorKey, EditorKeyKind
from netbbs.net.composition import characters_over
from netbbs.net.draft_storage import delete_draft, offer_draft_recovery, save_draft
from netbbs.net.help_overlay import show_help
from netbbs.net.session import Session, SessionClosedError, write_prompt
from netbbs.net.session_activity import records_activity
from netbbs.rendering import (
    HEADER_COLOR,
    LABEL_COLOR,
    MUTED_COLOR,
    RULE_COLOR,
    VALUE_COLOR,
    ScreenBuffer,
    Snapshot,
    clear_line,
    clear_screen,
    colored,
    diff_ansi,
    full_render_ansi,
    highlight_hotkeys,
    move_cursor,
    sanitize_text,
    truncate,
)
from netbbs.rendering.pipe_codes import PastedColor
from netbbs.rendering.prose_buffer import (
    ProseBuffer,
    VisualRow,
    cell_width,
    cells,
    logical_position,
    paint_char,
    rewrap_quote,
    visual_position,
    wrap_lines,
)

DEFAULT_AUTOSAVE_INTERVAL_SECONDS = 30.0

# One blank line, then the status line -- same layout convention as
# netbbs.net.ansi_editor's _STATUS_ROW_OFFSET.
_STATUS_ROW_OFFSET = 2

# The viewport is never narrower/shorter than this even against a
# client that negotiated (or defaulted to) something smaller -- a
# genuinely unusable editor is worse than a floor that's occasionally
# larger than the real terminal, the same "must degrade gracefully
# above 40x24" floor design doc §4 already sets for rendering generally.
_MIN_WIDTH = 40
_MIN_HEIGHT = 10

# A header gives up its rows before the text drops below this many.
_MIN_TEXT_ROWS = 4

# Ctrl-R rewraps a quote to the screen's width, but no wider than this: a
# reply is read on other people's screens, and 72 columns fits an
# 80-column one with room to quote it again (issue #815).
_REWRAP_MAX_WIDTH = 72

_Color = int | tuple[int, int, int]
# One styled run of a header row: text, color, bold.
_Run = tuple[str, _Color | None, bool]


@dataclass(frozen=True)
class EditorHeader:
    """What is being written, drawn above the text (issue #813): a title
    and the facts that belong with it -- a letter's To and Subject, a post's
    board and subject. Plain text: the editor sanitizes it and cuts each row
    to the terminal. Without one, the editor was a blank page with a status
    line, and nothing on it said whom the letter was for."""

    title: str
    fields: tuple[tuple[str, str], ...] = ()
    color: _Color = HEADER_COLOR


@dataclass
class _EditorState:
    buffer: ProseBuffer
    max_bytes: int
    scroll_row: int = 0  # index into the current wrap_lines() result
    dirty: bool = False
    # Rows drawn above the text, fixed for the whole session (issue #813).
    header: list[list[_Run]] = field(default_factory=list)
    # Ctrl-K's cut lines, which Ctrl-Y pastes (issue #815). Ctrl-K pressed
    # again straight after adds the next line to them, as in nano.
    cut_lines: list[str] = field(default_factory=list)
    cutting: bool = False
    # Each line's soft-wrapped rows, for `_rows`: a keystroke changes one
    # line, and wrapping a 200 KB text whole several times per key made
    # typing into a long reply visibly lag.
    wrap_cache: dict[str, list[str]] = field(default_factory=dict)
    wrap_width: int = 0


def _rows(state: _EditorState, width: int) -> list[VisualRow]:
    """The text's soft-wrapped rows at `width`."""
    if state.wrap_width != width:
        state.wrap_cache.clear()
        state.wrap_width = width
    return wrap_lines(state.buffer.lines, width, state.wrap_cache)


def _header_rows(header: EditorHeader | None, *, width: int, rows: int, unicode_style: bool) -> list[list[_Run]]:
    """`header` as rows of styled runs, trimmed so the text keeps at least
    `_MIN_TEXT_ROWS` of the `rows` the editor has: the rule goes first, then
    the title, then fields from the last -- whom a letter is for is what a
    writer most needs to keep in sight."""
    if header is None:
        return []
    title: list[_Run] = [(sanitize_text(header.title), header.color, True)]
    fields: list[list[_Run]] = [
        [(f"{sanitize_text(label)}: ", LABEL_COLOR, False), (sanitize_text(value), VALUE_COLOR, False)]
        for label, value in header.fields
    ]
    rule: list[_Run] = [(("\u2500" if unicode_style else "-") * width, RULE_COLOR, False)]
    keep_title = keep_rule = True
    while rows - (len(fields) + keep_title + keep_rule) < _MIN_TEXT_ROWS and (fields or keep_title or keep_rule):
        if keep_rule:
            keep_rule = False
        elif keep_title:
            keep_title = False
        else:
            fields.pop()
    return ([title] if keep_title else []) + fields + ([rule] if keep_rule else [])


def _byte_length(text: str) -> int:
    return len(text.encode("utf-8"))


def _size_in_characters(text: str, max_bytes: int) -> tuple[int, int]:
    """`(used, limit)` for the status line's size counter (issue #815), in
    characters, never bytes (issue #812). The limit is stored in UTF-8
    bytes, so `limit` is how many characters the text holds at most if the
    rest is plain letters: an accented letter takes two bytes and lowers it
    by one. It reaches `used` when not even a plain letter fits."""
    over = characters_over(text, max_bytes)
    if over:
        return len(text), len(text) - over
    return len(text), len(text) + max_bytes - _byte_length(text)


@records_activity("Writing")
async def edit_prose(
    session: Session,
    *,
    initial_text: str | None,
    draft_path: Path,
    max_bytes: int,
    autosave_interval_seconds: float = DEFAULT_AUTOSAVE_INTERVAL_SECONDS,
    unicode_style: bool = False,
    keep_pasted_color: bool = False,
    cursor_at_end: bool = False,
    header: EditorHeader | None = None,
    offer_recovery: bool = True,
    keep_draft: bool = False,
    revising: bool = False,
) -> str | None:
    """
    Run a fullscreen prose editing session against `session`, returning
    the saved text on a real save, or `None` if quit without saving.

    `draft_path` is a periodic autosave target, same recovery contract
    as `netbbs.net.ansi_editor.edit_ansi_art`: a pre-existing draft
    there is offered for recovery on entry instead of `initial_text`;
    saving or explicitly discarding deletes it; a genuine disconnect
    leaves it in place for next time. Ctrl-X's "Keep draft & exit"
    outcome (dogfood feature request, issue #149) does the same thing
    on purpose, without needing an actual disconnect: forces a fresh
    write of the current buffer and returns `None`, leaving the draft
    for a caller like `netbbs.net.login_flow`'s board-entry screen to
    offer resuming later.

    `max_bytes` (GitHub issue #32) is a required content ceiling, not
    given a generic default -- this module stays deliberately unaware
    of "board post" vs. "bio" (see module docstring), and those two
    have genuinely different limits (`netbbs.boards.posts.
    MAX_BODY_BYTES` vs. `netbbs.directory.MAX_BIO_BYTES`), so every
    caller must decide rather than silently inheriting one meant for
    the other. Enforced here, not only at save time in the domain layer
    -- the DoS this closes is the unbounded *editing* work (full-
    document rewrap per keystroke, periodic full autosave writes)
    itself, which already happens before a save is ever attempted.
    Additional input at the ceiling is refused with a bell and a status
    line indicator, rather than silently dropped with no feedback.

    `cursor_at_end` (issue #675): the cursor starts under the text rather
    than at the top -- a reply's quote is above where the reply is written.
    Text that ends in an empty line, as a quote does, keeps it as the blank
    line between the two, and the cursor starts on a new line below it:
    the reply comes out as the line editor, which appends, makes it. A
    recovered draft is left exactly as saved, with the cursor at its end.

    `keep_pasted_color` (issue #754): pasted SGR color is typed into the
    text as pipe codes, which the caller will show as color -- a post on
    a board that allows it. Without it a pasted SGR is dropped.

    `header` (issue #813) is drawn above the text on every repaint: what is
    being written and, for a letter, to whom and under what subject. Its
    rows come out of the text's own, never the status line's.

    `offer_recovery` False (issue #814) leaves the draft decision to a
    caller that made it with its own Resume/Discard choice -- a letter,
    whose draft slot belongs to that one letter: nothing is asked,
    `initial_text` is loaded, and the draft on disk stays until this
    session's autosave or save replaces it. With it True, a draft found
    there is offered *instead of* `initial_text`, which is only right
    when `draft_path` names this one composition and nothing else.

    `keep_draft` (issue #1624) is for a caller that shows the text again
    before storing it: saving writes the finished text to the draft instead
    of deleting it, and the caller deletes it once the text is posted, sent
    or discarded.

    `revising`: the caller's review screen opened the editor on the text it
    already holds. Ctrl-X with nothing changed then returns that text. It
    would otherwise return `None` beside the kept draft, which means "Keep
    draft & exit".
    """
    width = max(_MIN_WIDTH, session.terminal_width)
    rows = max(_MIN_HEIGHT, session.terminal_height) - _STATUS_ROW_OFFSET - 1
    header_rows = _header_rows(header, width=width, rows=rows, unicode_style=unicode_style)
    height = rows - len(header_rows)

    loaded_text: str | None
    recovered = False
    if offer_recovery and draft_path.exists() and await offer_draft_recovery(session):
        loaded_text = draft_path.read_text(encoding="utf-8")
        recovered = True
    else:
        if offer_recovery and draft_path.exists():
            draft_path.unlink()
        loaded_text = initial_text
        if not offer_recovery and initial_text is not None and draft_path.exists():
            # The caller handed in the draft itself (a resumed letter, issue
            # #814): it is the caller's own words, kept line for line below.
            try:
                recovered = draft_path.read_text(encoding="utf-8") == initial_text
            except (OSError, UnicodeDecodeError):
                pass

    state = _EditorState(buffer=ProseBuffer.from_text(loaded_text or ""), max_bytes=max_bytes, header=header_rows)
    if cursor_at_end:
        # The separator is for fresh text; a recovered draft is the caller's
        # own words, kept line for line (Codex review on #786).
        if not recovered and len(state.buffer.lines) > 1 and state.buffer.lines[-1] == "":
            state.buffer.lines.append("")
        state.buffer.cursor_line = len(state.buffer.lines) - 1
        state.buffer.cursor_col = len(state.buffer.lines[-1])
        # A quote taller than the screen opens on its end, where the cursor
        # is, not on its first line (Codex review on #786).
        _scroll_into_view(state, width, height)
    # Passed only when asked for, so a Session that predates the option
    # still reads keys here.
    read_options = {"pasted_color": PastedColor()} if keep_pasted_color else {}
    autosave_task = asyncio.create_task(_autosave_loop(state, draft_path, autosave_interval_seconds))

    def _finish() -> str:
        result = state.buffer.to_text()
        if keep_draft:
            save_draft(draft_path, result)
        else:
            delete_draft(draft_path)
        return result

    async def _full_redraw() -> Snapshot:
        """Clear-and-repaint from scratch, not a diff against the
        editor's own last-known snapshot -- needed both at entry and
        after Ctrl+G's help block (issue #150), which writes plain
        scrolled text the diff machinery has no record of, unlike
        every other in-loop redraw (`_redraw`), which can assume the
        real terminal still matches `previous`."""
        await session.write(clear_screen())
        rows = _rows(state, width)
        current = _render(state, width, height, rows)
        await session.write(full_render_ansi(current) + _status_and_cursor(state, width, height, rows))
        return current

    try:
        previous = await _full_redraw()

        while True:
            key = await session.read_editor_key(**read_options)
            if not (key.kind == EditorKeyKind.CTRL and key.char == "k"):
                # Any other key ends a run of Ctrl-K cuts, including the
                # ones handled here and never dispatched -- Ctrl+G's help
                # and Ctrl+X's Cancel (claude review on #876).
                state.cutting = False

            if key.kind == EditorKeyKind.CTRL and key.char == "g":
                # Ctrl+G, nano's own Help convention -- deliberately
                # reserved for this and left unused elsewhere in both
                # fullscreen editors (see netbbs.net.ansi_editor's own
                # module docstring).
                #
                # netbbs.net.help_overlay's own docstring documents the
                # contract every cursor-addressed caller must follow:
                # "clears first and redraws its own previous state
                # afterward". This clear was missing -- show_help's
                # plain session.write_line calls started printing from
                # wherever the cursor-addressed editor last left the
                # real terminal cursor (mid-document, not the top),
                # scrolling the help text in on top of/interleaved with
                # the editor's own already-painted content instead of
                # onto a clean screen.
                await session.write(clear_screen())
                await show_help(
                    session,
                    "Fullscreen editor keys",
                    [
                        "  Arrows         move the cursor",
                        "  Home / End     start / end of the current line",
                        "  Page Up/Down   scroll by a screenful",
                        "  Enter          new line",
                        "  Backspace/Del  delete before / at the cursor",
                        "  Ctrl+W         delete a word back (browser: Alt+Backspace)",
                        "  Ctrl+K         cut the line; again adds the next line",
                        "  Ctrl+Y         paste the cut lines",
                        "  Ctrl+E         erase all the text (Ctrl+Y brings it back)",
                        "  Ctrl+R         rewrap the quoted (>) paragraph",
                        "  Ctrl+O         save and finish",
                        "  Ctrl+X         exit -- Save, Keep draft & exit, Discard, or Cancel",
                        "  Ctrl+G         this help",
                        "  Status line    line, column, characters used/limit",
                        "",
                        '"Keep draft & exit" keeps your text, unsent, and leaves. It is offered',
                        "again where you started: a letter at Mail's [C]ompose, a reply when you",
                        "reply to the same message or post, a post on that board's next [P]ost.",
                    ],
                    unicode_style=unicode_style,
                )
                previous = await _full_redraw()
                continue

            if key.kind == EditorKeyKind.CTRL and key.char == "x":
                if not state.dirty:
                    return initial_text if revising else None
                outcome = await _confirm_quit(session)
                if outcome == "save":
                    return _finish()
                if outcome == "discard":
                    delete_draft(draft_path)
                    return None
                if outcome == "keep":
                    # Dogfood feature request, issue #149: unlike
                    # "discard," this leaves the draft on disk on
                    # purpose -- the same file a genuine disconnect
                    # already leaves behind for next time (see this
                    # function's own docstring), just reachable without
                    # actually dropping the connection. Force a fresh
                    # write here rather than relying on the periodic
                    # autosave loop, which may not have run since the
                    # most recent edit.
                    save_draft(draft_path, state.buffer.to_text())
                    return None
                # Cancel: same reasoning as Ctrl+G's own clear-first
                # fix above -- _confirm_quit's prompt is a plain
                # session.write, not tracked by the cursor-addressed
                # diff machinery, so an incremental _redraw() has no
                # record of it and leaves it sitting on screen. A full
                # clear-and-repaint is the only redraw that actually
                # erases it.
                previous = await _full_redraw()
                continue

            if key.kind == EditorKeyKind.CTRL and key.char == "e":
                # Erase all (issue #837): clearing a bio meant holding
                # Delete. Asked first, and the text goes where Ctrl+K puts
                # a cut, so Ctrl+Y undoes it.
                if state.buffer.to_text():
                    if await _confirm_erase(session):
                        state.cut_lines = list(state.buffer.lines)
                        state.buffer = ProseBuffer.from_text("")
                        state.scroll_row = 0
                        state.dirty = True
                else:
                    await session.write("\a")
                previous = await _full_redraw()
                continue

            if key.kind == EditorKeyKind.CTRL and key.char == "o":
                return _finish()

            rejected = _dispatch(state, key, width, height)
            previous = await _redraw(session, state, previous, width, height, bell=rejected)
    finally:
        # GitHub issue #38: same fix as netbbs.net.ansi_editor's -- every
        # exit path above returns from mid-loop with the status line
        # still painted on its own row and the real cursor left at the
        # last edit position, neither of which the caller cleans up
        # before drawing its own next screen. A `finally` block runs on
        # every exit (including an unhandled exception), so clearing
        # here once covers all of them.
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
        # access -- keeps what was typed since the last autosave tick.
        if isinstance(sys.exc_info()[1], asyncio.CancelledError) and state.dirty:
            save_draft(draft_path, state.buffer.to_text())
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


def _dispatch(state: _EditorState, key: EditorKey, width: int, height: int) -> bool:
    """Applies `key` to `state`. Returns True if the keystroke was
    refused for being at `state.max_bytes` (GitHub issue #32), or had
    nothing to act on -- Ctrl-K on the empty last line, Ctrl-Y with nothing
    cut, Ctrl-R off a quote
    (issue #815) -- rather than applied. The caller sounds the bell for this, adapting
    `netbbs.rendering.ansi.reject_keystroke`'s "that key doesn't do
    anything here" convention to an editor that draws its own screen
    rather than relying on real terminal echo to visibly undo."""
    buffer = state.buffer
    cutting, state.cutting = state.cutting, False
    if key.kind == EditorKeyKind.CTRL and key.char == "k":
        if buffer.cursor_line == len(buffer.lines) - 1 and not buffer.lines[-1]:
            return True  # the empty last line: nothing to cut
        if not cutting:
            state.cut_lines = []
        state.cut_lines.append(buffer.cut_line())
        state.cutting = True
        state.dirty = True
    elif key.kind == EditorKeyKind.CTRL and key.char == "y":
        if not state.cut_lines:
            return True
        # Whole lines, so they go in above the cursor's line from its start;
        # pasted mid-line they end it there, as in nano. Into an empty text
        # there is no line to go above: pasted without the break, Ctrl+Y
        # after Ctrl+E gives back exactly what was erased, even a text at
        # the size limit (review on #902).
        pasted = "\n".join(state.cut_lines) + ("\n" if buffer.to_text() else "")
        if _byte_length(buffer.to_text()) + _byte_length(pasted) > state.max_bytes:
            return True
        buffer.insert_text(pasted)
        state.dirty = True
    elif key.kind == EditorKeyKind.WORD_BACKSPACE or (key.kind == EditorKeyKind.CTRL and key.char == "w"):
        buffer.delete_word_before()
        state.dirty = True
    elif key.kind == EditorKeyKind.CTRL and key.char == "r":
        rewrapped = rewrap_quote(buffer.lines, buffer.cursor_line, min(width, _REWRAP_MAX_WIDTH))
        if rewrapped is None:
            return True
        start, end, new_lines = rewrapped
        after = buffer.lines[:start] + new_lines + buffer.lines[end:]
        if _byte_length("\n".join(after)) > state.max_bytes:
            return True
        buffer.lines[:] = after
        buffer.cursor_line = start + len(new_lines) - 1
        buffer.cursor_col = len(new_lines[-1])
        state.dirty = True
    elif key.kind == EditorKeyKind.LEFT:
        buffer.move_left()
    elif key.kind == EditorKeyKind.RIGHT:
        buffer.move_right()
    elif key.kind == EditorKeyKind.UP:
        _move_visual_row(state, width, delta=-1)
    elif key.kind == EditorKeyKind.DOWN:
        _move_visual_row(state, width, delta=1)
    elif key.kind == EditorKeyKind.PAGE_UP:
        _move_visual_row(state, width, delta=-height)
    elif key.kind == EditorKeyKind.PAGE_DOWN:
        _move_visual_row(state, width, delta=height)
    elif key.kind == EditorKeyKind.HOME:
        buffer.move_home()
    elif key.kind == EditorKeyKind.END:
        buffer.move_end()
    elif key.kind == EditorKeyKind.ENTER:
        if _byte_length(buffer.to_text()) + 1 > state.max_bytes:
            return True
        buffer.insert_newline()
        state.dirty = True
    elif key.kind == EditorKeyKind.BACKSPACE:
        buffer.backspace()
        state.dirty = True
    elif key.kind == EditorKeyKind.DELETE:
        buffer.delete()
        state.dirty = True
    elif key.kind == EditorKeyKind.CHAR and key.char is not None:
        if _byte_length(buffer.to_text()) + len(key.char.encode("utf-8")) > state.max_bytes:
            return True
        buffer.insert_char(key.char)
        state.dirty = True
    # TAB and unrecognized kinds: no-op, matching
    # netbbs.net.ansi_editor._dispatch's own precedent -- no tab-width
    # convention has been settled on, so inserting a raw tab character
    # (unpredictable rendering width across terminals) is deliberately
    # not attempted rather than guessed at.
    buffer.clamp_cursor()
    _scroll_into_view(state, width, height)
    return False


def _move_visual_row(state: _EditorState, width: int, *, delta: int) -> None:
    """Move the cursor up/down by `delta` *visual* (soft-wrapped) rows,
    not logical lines -- pressing Down from the middle of a long
    wrapped paragraph moves one screen line, the way every real text
    editor behaves, not one keypress per logical line regardless of
    how many screen rows it spans."""
    buffer = state.buffer
    rows = _rows(state, width)
    pos = visual_position(buffer.lines, width, buffer.cursor_line, buffer.cursor_col, rows)
    buffer.cursor_line, buffer.cursor_col = logical_position(rows, pos.row_index + delta, pos.col)


def _scroll_into_view(state: _EditorState, width: int, height: int) -> None:
    rows = _rows(state, width)
    pos = visual_position(state.buffer.lines, width, state.buffer.cursor_line, state.buffer.cursor_col, rows)
    if pos.row_index < state.scroll_row:
        state.scroll_row = pos.row_index
    elif pos.row_index >= state.scroll_row + height:
        state.scroll_row = pos.row_index - height + 1


def _render(state: _EditorState, width: int, height: int, rows: list[VisualRow] | None = None) -> Snapshot:
    """Paint the current viewport (scroll_row .. scroll_row+height) of
    soft-wrapped text into a `ScreenBuffer`, reusing the same diffed-
    render primitives `netbbs.net.ansi_editor` does -- the only place
    this module touches `ScreenBuffer` at all; every actual edit
    operation works purely on `ProseBuffer`, wrap-unaware.

    Advances by each character's real display width (design doc,
    dogfood feature request: international users found non-ASCII
    handling poor), not one grid column per character: an East Asian
    Wide/Fullwidth character reserves two grid columns via `Screen
    Buffer.write_wide_cell` (matching the two physical terminal columns
    it actually occupies), and a zero-width combining mark is merged
    into the previous cell's own glyph rather than claiming a column of
    its own. `wrap_lines` already bounds every row to `width` display
    columns, so the `col + w > width` guard below is defensive, not
    something normal wrapped text should ever hit.

    `state.header` (issue #813) takes the top rows and the text the rows
    under it; `height` is the text's own share."""
    top = len(state.header)
    canvas = ScreenBuffer(width, top + height)
    for header_row, runs in enumerate(state.header):
        col = 0
        for text, fg, bold in runs:
            col = _paint(canvas, header_row, col, text, width=width, fg=fg, bold=bold)
    if rows is None:
        rows = _rows(state, width)
    for viewport_row in range(height):
        row_index = state.scroll_row + viewport_row
        if row_index >= len(rows):
            break
        _paint(canvas, top + viewport_row, 0, rows[row_index].text, width=width)
    return canvas.snapshot()


def _paint(
    canvas: ScreenBuffer, row: int, col: int, text: str, *, width: int, fg: _Color | None = None, bold: bool = False
) -> int:
    """Write `text` into `row` from `col` by display width, stopping at
    `width`; returns the column after it. A control character (a tab in
    loaded text) is drawn as a blank (`paint_char`)."""
    last_col: int | None = None
    for char in text:
        w = cell_width(char)
        char = paint_char(char)
        if w == 0:
            if last_col is not None:
                existing = canvas.get_cell(row, last_col)
                canvas.write_cell(
                    row, last_col, existing.char + char,
                    fg=existing.fg, bg=existing.bg, bold=existing.bold,
                )
            continue
        if col + w > width:
            break
        if w == 2:
            canvas.write_wide_cell(row, col, char, fg=fg, bg=None, bold=bold)
        else:
            canvas.write_cell(row, col, char, fg=fg, bg=None, bold=bold)
        last_col = col
        col += w
    return col


async def _redraw(
    session: Session, state: _EditorState, previous: Snapshot, width: int, height: int, *, bell: bool = False
) -> Snapshot:
    """One keystroke's repaint: the changed cells, the status line and the
    cursor, sent as one write. Sent as five, each its own TCP segment
    (Telnet sets TCP_NODELAY), SSH packet or websocket message, the caret
    visibly visited the status line between a letter and its echo."""
    rows = _rows(state, width)
    current = _render(state, width, height, rows)
    prefix = "\a" if bell else ""
    await session.write(prefix + diff_ansi(previous, current) + _status_and_cursor(state, width, height, rows))
    return current


async def _flush(session: Session, state: _EditorState, width: int, height: int) -> None:
    """Redraws the status line and repositions the terminal's real cursor
    to the logical edit position (`_status_and_cursor`), in one write."""
    await session.write(_status_and_cursor(state, width, height))


def _status_and_cursor(state: _EditorState, width: int, height: int, rows: list[VisualRow] | None = None) -> str:
    """The status line, then the terminal's real cursor moved to the
    logical edit position, mirroring `netbbs.net.ansi_editor._flush` in
    shape -- except the cursor's real terminal column, unlike the ANSI
    editor's fixed-width CP437 grid, has to be measured in display
    columns, not `pos.col`'s character offset within the row (design doc,
    dogfood feature request: international users found non-ASCII handling
    poor) -- an East Asian Wide/Fullwidth character before the cursor
    pushes it two columns right, not one.

    A cursor after a word that ends exactly at the edge, before the space
    hanging there (`soft_wrap`), is one past the last column: it is drawn
    on the last column, where a terminal leaves its own cursor after
    writing there."""
    if rows is None:
        rows = _rows(state, width)
    pos = visual_position(state.buffer.lines, width, state.buffer.cursor_line, state.buffer.cursor_col, rows)
    row_text = rows[pos.row_index].text if rows else ""
    display_col = min(cells(row_text[: pos.col]), width - 1)
    top = len(state.header)
    screen_row = pos.row_index - state.scroll_row
    text = state.buffer.to_text()
    used, limit = _size_in_characters(text, state.max_bytes)
    size = f"{used}/{limit}"
    # GitHub issue #32: visible even outside the instant a keystroke
    # gets rejected at the ceiling, not just a flash-on-reject bell --
    # once at the limit it stays a standing fact about this document
    # until something is deleted. Beside the count, ahead of the key
    # hints, so a narrow screen cuts the hints rather than this.
    if _byte_length(text) >= state.max_bytes:
        size += " AT LENGTH LIMIT"
    status = (
        f"Line {state.buffer.cursor_line + 1}  Col {state.buffer.cursor_col + 1}  {size}  "
        f"Ctrl+O save  Ctrl+X exit  Ctrl+G help"
    )
    status = truncate(status, width)
    return (
        move_cursor(top + height + _STATUS_ROW_OFFSET, 1)
        + clear_line()
        + colored(status, fg_color=MUTED_COLOR)
        + move_cursor(top + max(1, screen_row + 1), display_col + 1)
    )


async def _confirm_erase(session: Session) -> bool:
    """Ctrl+E's question (issue #837): one keystroke, Y erases."""
    await write_prompt(session, highlight_hotkeys("\r\nErase all the text? Ctrl+Y brings it back. [Y]es or [N]o? "))
    return (await session.read_key()).lower() == "y"


async def _confirm_quit(session: Session) -> str:
    """Returns `"save"`, `"keep"`, `"discard"`, or `"cancel"` -- single
    keystroke, same shape as `netbbs.net.ansi_editor._confirm_quit`
    plus one addition: `"keep"` (dogfood feature request, issue #149)
    leaves the in-progress draft on disk and exits without submitting
    it, instead of forcing a choice between finishing now or losing the
    work."""
    await write_prompt(
        session, highlight_hotkeys("\r\nUnsaved changes. [S]ave, [K]eep draft & exit, [D]iscard, or [C]ancel? ")
    )
    answer = (await session.read_key()).lower()
    if answer == "s":
        return "save"
    if answer == "k":
        return "keep"
    if answer == "d":
        return "discard"
    return "cancel"


async def _autosave_loop(state: _EditorState, draft_path: Path, interval_seconds: float) -> None:
    """Same independent-background-task shape as
    `netbbs.net.ansi_editor._autosave_loop` -- runs until cancelled by
    `edit_prose` returning, surviving past the interactive session
    dying on purpose."""
    while True:
        await asyncio.sleep(interval_seconds)
        if not state.dirty:
            continue
        save_draft(draft_path, state.buffer.to_text())
