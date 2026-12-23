"""
Shared plain-text draft persistence (dogfood feature request, issue
#149): three small, permission-tolerant file operations plus the
"a draft was found -- resume it?" prompt, factored out of
`netbbs.net.prose_editor`'s own pre-existing crash-recovery autosave so
`netbbs.net.composition`'s line editor can offer the identical
recovery/`/exit`-and-resume experience without duplicating it. Callers
own the path convention (`netbbs.net.board_flow._post_draft_path`/
`netbbs.net.profile_flow._bio_draft_path`, both built on this module's
own `drafts_directory`)
and the UX around *when* to offer recovery, delete, or leave a draft in
place -- this module has no opinion on any of that, only on reading,
writing, deleting, and (issue #158) pruning stale ones in bulk.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from netbbs.guest_call import current_guest_call
from netbbs.net.confirm import prompt_yes_no
from netbbs.net.session import Session
from netbbs.rendering import MUTED_COLOR, colored
from netbbs.storage.database import Database

_logger = logging.getLogger(__name__)

# How long a draft sits untouched before a real (non-dry-run) prune
# pass will actually delete it (issue #158). Generous on purpose --
# these are recoverable, deliberately-kept-around drafts (an explicit
# /exit, "Keep draft & exit," or a crash-recovery autosave), not
# transient scratch state; a caller who genuinely means to come back to
# one "eventually" shouldn't lose it to routine maintenance run a few
# days later. Only `kind="edit"`/bio drafts can actually accumulate
# unboundedly at all -- `kind="new"` drafts are one file per (user,
# board), always overwritten -- so there's no pressure to prune
# aggressively; the goal is bounding eventual growth, not freeing space
# on any particular schedule.
_DEFAULT_MIN_AGE_SECONDS = 30 * 24 * 3600.0  # 30 days


def drafts_directory(db: Database) -> Path:
    """The one directory every draft file lives in, colocated with the
    node's database the same way `netbbs.net.welcome_banner.
    banner_path` colocates its own single global draft -- there just
    needs to be more than one slot here, one per in-progress
    composition/edit, so this is a subdirectory rather than a single
    flat sibling file. Single source of truth for the convention
    `netbbs.net.board_flow._post_draft_path`/`netbbs.net.profile_flow.
    _bio_draft_path` and `prune_stale_drafts` below all build on.

    A guest call's drafts are its own (issue #1075): guest login puts every
    anonymous caller on one account, and a file named after that account
    would offer one guest's unfinished post to the next, or have two guests
    write it at once. Such a call gets its own directory
    (`netbbs.guest_call`), deleted when the call ends. Kept as files rather
    than in memory because that is what both editors write, autosave and
    `/exit` included, and they behave exactly as for anyone else within
    the call."""
    call = current_guest_call()
    if call is not None:
        return call.subdirectory("drafts")
    directory = db.path.parent / f"{db.path.name}_drafts"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


@dataclass(frozen=True)
class DraftPruneReport:
    """What a prune pass found/did (issue #158) -- `dry_run` mirrors
    the same argument on the call that produced it, so a caller/UI can
    tell "these are the stale drafts that would be removed" from
    "these were actually removed" from the report alone, same shape
    `netbbs.files.gc.GCReport` already uses for the analogous blob-
    reclaim pass."""

    dry_run: bool
    stale_files: int
    stale_bytes: int
    skipped_recent: int  # newer than min_age_seconds -- not touched, safety margin
    errors: list[str] = field(default_factory=list)


def prune_stale_drafts(
    db: Database, *, dry_run: bool = True, min_age_seconds: float = _DEFAULT_MIN_AGE_SECONDS
) -> DraftPruneReport:
    """Deletes every `*.draft` file in `drafts_directory(db)` older
    than `min_age_seconds` (by mtime), unless `dry_run` (the default),
    with the fields file kept beside it (issue #814); a fields file left
    without its draft is judged and counted on its own.

    Deliberately does not distinguish which caller wrote a given draft
    (a new-post draft, an edit-in-progress draft, a bio draft) -- every
    one of them is a recoverable convenience artifact, never
    authoritative data (see this module's own docstring), so all are
    safe to prune the same way once stale: whichever recovery path
    would have offered it (a board-entry prompt, reopening a specific
    post, reopening the profile screen) simply finds nothing and
    proceeds normally, the same as it already does for a draft that
    was never created at all.
    """
    directory = drafts_directory(db)
    now = time.time()
    stale_files = 0
    stale_bytes = 0
    skipped_recent = 0
    errors: list[str] = []
    # A draft's fields (issue #814) go with it; only a fields file whose
    # draft is gone is judged on its own.
    orphan_fields = [path for path in directory.glob(f"*{_FIELDS_SUFFIX}") if not path.with_suffix(".draft").exists()]
    for path in [*directory.glob("*.draft"), *orphan_fields]:
        try:
            stat = path.stat()
        except OSError as exc:
            errors.append(f"{path}: {exc}")
            continue
        if now - stat.st_mtime < min_age_seconds:
            skipped_recent += 1
            continue
        stale_files += 1
        stale_bytes += stat.st_size
        if not dry_run:
            try:
                path.unlink()
            except OSError as exc:
                errors.append(f"{path}: {exc}")
                stale_files -= 1
                stale_bytes -= stat.st_size
                continue
            if path.suffix == ".draft":
                delete_draft_fields(path)
    return DraftPruneReport(
        dry_run=dry_run, stale_files=stale_files, stale_bytes=stale_bytes,
        skipped_recent=skipped_recent, errors=errors,
    )


def save_draft(path: Path, text: str) -> None:
    try:
        path.write_text(text, encoding="utf-8")
    except OSError:
        _logger.warning("could not write draft to %s", path, exc_info=True)


def load_draft(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def delete_draft(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        _logger.warning("could not delete draft at %s", path, exc_info=True)


# Beside a draft, what it is for (issue #814): a letter's To and Subject.
# The editors only ever write the text, so the rest lives next to it.
_FIELDS_SUFFIX = ".fields"


def _fields_path(draft_path: Path) -> Path:
    return draft_path.with_suffix(_FIELDS_SUFFIX)


def save_draft_fields(draft_path: Path, fields: dict[str, str | None]) -> None:
    """Keep `fields` beside the draft at `draft_path` -- what the text is
    for, which an editor's autosave cannot know. Permission-tolerant like
    `save_draft`."""
    try:
        _fields_path(draft_path).write_text(json.dumps(fields), encoding="utf-8")
    except OSError:
        _logger.warning("could not write draft fields beside %s", draft_path, exc_info=True)


def load_draft_fields(draft_path: Path) -> dict[str, str | None]:
    """The fields kept beside `draft_path`, or `{}` when there are none or
    they cannot be read -- a draft from before #814 has only its text."""
    try:
        loaded = json.loads(_fields_path(draft_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {str(key): value for key, value in loaded.items() if value is None or isinstance(value, str)}


def delete_draft_fields(draft_path: Path) -> None:
    try:
        _fields_path(draft_path).unlink(missing_ok=True)
    except OSError:
        _logger.warning("could not delete draft fields beside %s", draft_path, exc_info=True)


def forget_draft(draft_path: Path) -> None:
    """Delete the draft at `draft_path` and the fields beside it: its text
    was posted, sent or discarded."""
    delete_draft(draft_path)
    delete_draft_fields(draft_path)


@contextmanager
def draft_under_review(draft_path: Path) -> Iterator[None]:
    """Put the draft back if the block deletes it. A caller on the review
    screen who opens the editor again and cancels there keeps the text they
    are reviewing, and it is still a draft until it is posted, sent or
    discarded (issue #1624)."""
    try:
        kept = draft_path.read_bytes()
    except OSError:
        kept = None
    try:
        yield
    finally:
        if kept is not None and not draft_path.exists():
            try:
                draft_path.write_bytes(kept)
            except OSError:
                _logger.warning("could not write draft to %s", draft_path, exc_info=True)


async def offer_draft_recovery(session: Session) -> bool:
    """Asks whether to resume a draft found on disk at editor entry --
    shared wording/prompt for both editors, so a caller sees the same
    message regardless of which one it opens into."""
    await session.write_line(
        colored(
            "\r\nA draft from a previous session was found here (likely left behind by a "
            "dropped connection, or an earlier /exit).",
            fg_color=MUTED_COLOR,
        )
    )
    return await prompt_yes_no(session, "Resume it?", default=False)
