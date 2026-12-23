"""
HTTP file transfer for callers whose terminal cannot speak Zmodem
(issue #475).

Zmodem lives inside the terminal's byte stream, so the *emulator* has
to implement it. SyncTERM, NetRunner, Qodem, Tera Term, ZOC, MobaXterm
and minicom do; PuTTY, Windows Terminal and an ordinary OpenSSH client
do not, and neither does this project's own browser terminal
(`netbbs.net.web`, whose `write_raw`/`read_byte` are available only
inside door mode). For most callers `[U]pload` could never have worked,
and the file area was effectively unreachable — see the issue for the
full accounting.

This module is the other path: one bounded, single-use HTTP grant per
transfer, redeemed against the aiohttp application the web transport
already runs. A caller on any transport can be handed a URL; a caller
already in the browser gets the page's own drag-and-drop and download
buttons pointed at the same endpoints (a later slice).

**A grant is not a capability.** It names *who* asked for *what*, and
every gate the terminal path enforces — area read/write level, age and
name requirements, Community inheritance, moderation state, the node's
maximum upload size — is enforced again when the grant is redeemed,
against the live user and area rows. A leaked URL therefore buys an
attacker exactly one thing: whatever that one caller could already do
with that one file, for the few minutes before it expires. It is not a
way around anything, and nothing here trusts the browser.

Grants live in memory only, deliberately: they are worth less than a
restart, they must not accumulate in the database, and a node that
restarts mid-transfer is a node whose caller can simply ask again.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import quote

from netbbs.attestation import meets_name_requirement
from netbbs.auth.users import SYSOP_LEVEL, User, get_user_by_id
from netbbs.communities import (
    get_effective_name_requirement,
    meets_read_gate,
    meets_write_gate,
    resource_age_gate,
)
from netbbs.config import get_max_upload_bytes
from netbbs.file_refs import past_its_age
from netbbs.files.areas import FileArea, get_file_area_by_area_id
from netbbs.files.diz import read_archive_description
from netbbs.files.entries import FileEntry, get_file, upload_file_from_temp
from netbbs.moderation import BoardPermission, has_permission
from netbbs.moderation.blocklist import is_blocked
from netbbs.files.storage import new_incoming_temp_path
from netbbs.link.files import queue_file_descriptor_if_linked
from netbbs.net.zmodem import safe_filename
from netbbs.permissions import meets_level
from netbbs.moderation.log import record_action
from netbbs.storage.database import Database
from netbbs.sysop_uploads import DOOR_FILE as SYSOP_UPLOAD_DOOR_FILE
from netbbs.sysop_uploads import SysOpUploadError, SysOpUploadTarget, install_upload

_logger = logging.getLogger(__name__)

DEFAULT_GRANT_TTL_SECONDS = 600
"""Ten minutes: long enough to switch to a browser, paste a URL and pick
a file; short enough that a URL shoulder-surfed off a terminal is worth
little by the time anyone acts on it."""

MAX_CONCURRENT_TRANSFERS = 4
"""How many transfers may be *in flight* across the node at once, in
each direction.

Distinct from the outstanding-grant ceiling, and needed alongside it
(Codex review): redeeming frees the grant slot before a single byte of
the body arrives, so without this a caller could mint, POST, mint, POST
and hold arbitrarily many long-running handlers, sockets and staging
files at once. A download is cheaper -- nothing staged, no long-running
handler -- but a slow client still holds a socket and a descriptor for
as long as it likes, so the same ceiling applies to both. Refused
visibly, with the caller told to retry."""

TRANSFER_TIMEOUT_SECONDS = 900
"""Wall-clock ceiling on one transfer, start to finish, in either
direction. Generous for a
large file on a slow line, and finite -- which is the point: without it
a caller can hold a request, a staging file and a handler task open for
as long as they care to."""

MULTIPART_FRAMING_ALLOWANCE = 64 * 1024
"""What a multipart upload may cost *beyond* its file, in bytes (issue #511).

`max_upload_bytes` bounds the file, identically on the Zmodem and HTTP
paths, so it cannot also bound the request: a browser's body includes its
own boundaries and part headers, and a ceiling on the whole body would
refuse files within the configured maximum. This is the second ceiling --
room for a browser's framing (a few hundred bytes) and a handful of small
form fields, and nothing like room for a preamble or a skipped part big
enough to matter."""

MAX_CONCURRENT_PROBES = 16
"""How many `HEAD` probes may be resolving against the database at once.

A probe spends nothing and holds no transfer slot, so without its own bound
anyone with one live link could queue unlimited work on the foreground lane
(Codex review of #702). Past it a probe answers 429, as a busy node does."""

DEFAULT_MAX_OUTSTANDING_GRANTS = 128
"""A ceiling on unredeemed grants across the whole node. Every caller
can mint these, so the table is remotely influenced and needs a bound
like any other (AGENTS.md); expired entries are swept first, and a node
genuinely holding this many live transfers refuses visibly rather than
growing."""

DOWNLOAD = "download"
UPLOAD = "upload"


@dataclass(frozen=True)
class PrivateTransfer:
    """Something of the caller's own that lives in no file area (issue
    #1389): a QWK packet built for them to download, or a reply packet they
    send. The grant still names its account and is re-checked when used;
    what the file is, and what happens to an upload, is the screen's.

    A download sends `path` as `filename`. An upload is bounded by
    `max_bytes` and handed, once received, to `receive(db, user, path,
    filename, node_identity=...)` on the gateway's lane, which returns what
    the browser page says: `{"title": ..., "lines": [...]}`. `on_received`
    is then told the same, for the terminal that asked for the link."""

    label: str
    filename: str = ""
    path: Path | None = None
    size: int = 0
    max_bytes: int = 0
    receive: Callable[..., dict] | None = field(default=None, compare=False, repr=False)
    on_received: Callable[[dict], None] | None = field(default=None, compare=False, repr=False)


class TransferError(Exception):
    """Raised when a grant cannot be issued -- the node is at its
    outstanding-grant ceiling, or the caller could not do this transfer
    in the terminal either."""


@dataclass(frozen=True)
class TransferGrant:
    """One caller's permission to perform one transfer, once.

    `area_id`/`file_id` are the *local* identifiers rather than the
    objects themselves: the grant is redeemed later, in a different
    task, and everything it names is re-read then. Holding a
    `FileEntry` here would be holding a snapshot of a row that may have
    been approved, deleted or expired in the meantime.
    """

    token: str
    direction: str
    user_id: int
    #: Checked against the account `user_id` resolves to. Both halves
    #: are needed (Codex review, twice): a SQLite rowid is reusable, and
    #: so is a username once the account holding it is deleted -- but an
    #: account's creation timestamp is not, so the two together name one
    #: account and no successor to it.
    username: str
    user_created_at: str
    #: The *content-addressed* area id, not the row id: see
    #: `netbbs.files.areas.get_file_area_by_area_id`. `None` for a SysOp
    #: upload, which goes to `sysop_upload` rather than into an area.
    area_id: str | None
    file_id: str | None
    expires_at: float
    #: Issue #728: a SysOp sending one file to a fixed place on the node --
    #: a banner piece or a door file -- instead of into a file area.
    sysop_upload: SysOpUploadTarget | None = None
    #: Issue #842: told about the file an upload grant stored, so the
    #: terminal that asked for the link can say it arrived. Without it the
    #: caller's screen stays silent while the file lands somewhere they
    #: cannot see.
    on_stored: Callable[[FileEntry], None] | None = field(default=None, compare=False, repr=False)
    #: Issue #1389: the caller's own file, in no area (`PrivateTransfer`).
    private: PrivateTransfer | None = None

    def is_live(self, *, now: float | None = None) -> bool:
        return (now if now is not None else time.monotonic()) < self.expires_at


class TransferGrants:
    """
    The node's outstanding transfer grants: issue one, redeem it once,
    forget it.

    Bounded and self-sweeping (see `DEFAULT_MAX_OUTSTANDING_GRANTS`).
    Not thread-safe and not meant to be: everything here runs on the
    node's event loop, the same as every other shared session service.
    """

    def __init__(
        self,
        *,
        ttl_seconds: int = DEFAULT_GRANT_TTL_SECONDS,
        max_outstanding: int = DEFAULT_MAX_OUTSTANDING_GRANTS,
        base_url: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_outstanding = max_outstanding
        self._base_url = base_url.rstrip("/") if base_url else None
        self._clock = clock
        self._grants: dict[str, TransferGrant] = {}

    @property
    def base_url(self) -> str | None:
        """Where a caller should be told to go, or `None` when this node
        has no idea -- a node whose web listener is loopback-only, or
        behind a proxy nobody configured, cannot honestly print a URL,
        and the interface says so rather than inventing one."""
        return self._base_url

    def issue(
        self, *, direction: str, user: User, area: FileArea, file_id: str | None = None,
        on_stored: Callable[[FileEntry], None] | None = None,
    ) -> TransferGrant:
        self._sweep()
        if len(self._grants) >= self._max_outstanding:
            raise TransferError(
                f"this node already has {len(self._grants)} transfers waiting to start -- "
                "try again in a few minutes"
            )
        grant = TransferGrant(
            # 32 bytes of urlsafe randomness: this is the only thing
            # standing between a URL and someone else's transfer, so it
            # is generated the way a session token is, never from a
            # counter or a hash of the file.
            token=secrets.token_urlsafe(32),
            direction=direction,
            user_id=user.id,
            username=user.username,
            user_created_at=user.created_at,
            area_id=area.area_id,
            file_id=file_id,
            expires_at=self._clock() + self._ttl_seconds,
            on_stored=on_stored,
        )
        self._grants[grant.token] = grant
        return grant

    def issue_sysop_upload(self, *, user: User, target: SysOpUploadTarget) -> TransferGrant:
        """A single-use upload link to one SysOp destination (issue #728).

        Counted against the same outstanding-grant ceiling as every other
        link, and redeemed through the same `resolve`, which re-checks that
        the account is still an enabled SysOp when the upload arrives."""
        self._sweep()
        if len(self._grants) >= self._max_outstanding:
            raise TransferError(
                f"this node already has {len(self._grants)} transfers waiting to start -- "
                "try again in a few minutes"
            )
        grant = TransferGrant(
            token=secrets.token_urlsafe(32),
            direction=UPLOAD,
            user_id=user.id,
            username=user.username,
            user_created_at=user.created_at,
            area_id=None,
            file_id=None,
            expires_at=self._clock() + self._ttl_seconds,
            sysop_upload=target,
        )
        self._grants[grant.token] = grant
        return grant

    def issue_private(self, *, direction: str, user: User, transfer: PrivateTransfer) -> TransferGrant:
        """A single-use link for the caller's own file (issue #1389): a QWK
        packet to download, or a reply packet to upload. Counted against the
        same ceiling as every other link."""
        self._sweep()
        if len(self._grants) >= self._max_outstanding:
            raise TransferError(
                f"this node already has {len(self._grants)} transfers waiting to start -- "
                "try again in a few minutes"
            )
        grant = TransferGrant(
            token=secrets.token_urlsafe(32),
            direction=direction,
            user_id=user.id,
            username=user.username,
            user_created_at=user.created_at,
            area_id=None,
            file_id=None,
            expires_at=self._clock() + self._ttl_seconds,
            private=transfer,
        )
        self._grants[grant.token] = grant
        return grant

    def peek(self, token: str) -> TransferGrant | None:
        """Look a grant up *without* spending it (Codex review).

        The upload flow needs this: opening the printed URL in a browser
        is a GET, and that GET has to serve a page with a file input on
        it. Redeeming there would consume the caller's one use before
        they had chosen a file, which is precisely the flow the screen
        tells them to follow."""
        self._sweep()
        grant = self._grants.get(token)
        return grant if grant is not None and grant.is_live(now=self._clock()) else None

    def redeem(self, token: str) -> TransferGrant | None:
        """Take a grant out of the table, or `None` if it was never
        there, has already been used, or has expired. Single-use is
        enforced by removal, not by a flag -- there is no state in which
        a redeemed grant still exists to be reasoned about."""
        self._sweep()
        grant = self._grants.pop(token, None)
        if grant is None or not grant.is_live(now=self._clock()):
            return None
        return grant

    def url_for(self, grant: TransferGrant) -> str | None:
        return f"{self._base_url}/transfer/{grant.token}" if self._base_url else None

    def _sweep(self) -> None:
        now = self._clock()
        expired = [token for token, grant in self._grants.items() if not grant.is_live(now=now)]
        for token in expired:
            del self._grants[token]

    def __len__(self) -> int:  # pragma: no cover - trivial, used by tests and logging
        return len(self._grants)


@dataclass(frozen=True)
class RedeemedTransfer:
    """A grant resolved back into the live rows it names, with every
    gate re-checked. Produced by `resolve`, which is the only way the
    HTTP handlers learn what they are allowed to do."""

    grant: TransferGrant
    user: User
    #: `None` only for a SysOp upload (`grant.sysop_upload`).
    area: FileArea | None
    entry: FileEntry | None
    max_upload_bytes: int


def resolve(db: Database, grant: TransferGrant) -> RedeemedTransfer:
    """
    Turn a redeemed grant back into live rows, re-applying every gate
    the terminal path applies.

    Raises `TransferError` for anything that would have been refused in
    the BBS itself: an account or area that has since gone, a level,
    age or name requirement the caller no longer meets, a file that was
    deleted or is still pending for someone who may not see it. The
    caller of this function turns that into an HTTP status; nothing
    here decides how to say it.
    """
    user = get_user_by_id(db, grant.user_id)
    if (
        user is None
        or user.disabled_at is not None
        or user.username != grant.username
        or user.created_at != grant.user_created_at
    ):
        # Name, id *and* creation time: a deleted account can hand its
        # rowid and even its username to a new one, but not the instant
        # it was created, so the three together are an identity no
        # recreation can inherit (Codex review).
        raise TransferError("this account can no longer transfer files")
    if grant.private is not None:
        # Issue #1389: the caller's own packet. Nobody else's gates apply,
        # but a lockout since the link was minted ends it.
        if is_blocked(db, user):
            raise TransferError("this account can no longer transfer files")
        if grant.direction == DOWNLOAD and (grant.private.path is None or not grant.private.path.exists()):
            raise TransferError("that packet is no longer on this node; ask for a new one")
        return RedeemedTransfer(
            grant=grant, user=user, area=None, entry=None,
            max_upload_bytes=grant.private.max_bytes,
        )
    if grant.sysop_upload is not None:
        # Issue #728. The link was minted by a SysOp at the console; by the
        # time a browser sends the file that account may have been demoted
        # or locked out, and the upload must not outlive either.
        if is_blocked(db, user) or not meets_level(user, SYSOP_LEVEL):
            raise TransferError("this account can no longer send files to the node")
        max_bytes = grant.sysop_upload.max_bytes
        if grant.sysop_upload.kind == SYSOP_UPLOAD_DOOR_FILE:
            # The door cap is the node's upload limit, read live like a file
            # area's: a limit lowered while the link was outstanding applies.
            max_bytes = min(max_bytes, get_max_upload_bytes(db))
        return RedeemedTransfer(
            grant=grant, user=user, area=None, entry=None, max_upload_bytes=max_bytes,
        )
    area = get_file_area_by_area_id(db, grant.area_id)
    if area is None:
        raise TransferError("that file area no longer exists")

    if is_blocked(db, user):
        # An administrative lockout revokes live sessions; an
        # outstanding link must not quietly outlive it (Codex review).
        raise TransferError("this account can no longer transfer files")

    age = resource_age_gate(db, user, area)
    if age == "unverified":
        raise TransferError("this file area needs a verified age")
    if age != "pass":
        raise TransferError("this file area has an age requirement your account no longer meets")

    # Reading the area is required either way: a link is issued from
    # inside it, and an upload grant redeemed after the read level rose
    # would let a caller contribute to an area they can no longer enter
    # (Codex review).
    if not meets_read_gate(db, user, area):
        raise TransferError("you may no longer read this file area")

    if grant.direction == UPLOAD:
        if not meets_write_gate(db, user, area):
            raise TransferError("you may no longer upload to this file area")
        # The name requirement gates *contributing*, not reading -- the
        # terminal applies it to `can_write` alone, and applying it to
        # downloads here would refuse over HTTP what Zmodem allows
        # (Codex review).
        if not meets_name_requirement(db, user, get_effective_name_requirement(db, area)):
            raise TransferError("this file area has a name requirement your account no longer meets")
        return RedeemedTransfer(
            grant=grant, user=user, area=area, entry=None,
            max_upload_bytes=get_max_upload_bytes(db),
        )

    entry = _visible_file(db, grant, area, user)
    return RedeemedTransfer(
        grant=grant, user=user, area=area, entry=entry, max_upload_bytes=get_max_upload_bytes(db),
    )


def _visible_file(db: Database, grant: TransferGrant, area: FileArea, user: User) -> FileEntry:
    assert grant.file_id is not None
    try:
        entry = get_file(db, grant.file_id)
    except Exception as exc:  # netbbs.files.entries raises its own error type
        raise TransferError("that file is no longer in this area") from exc
    if entry.area_id != area.id:
        # Compared against the resolved area's row id, since that is
        # what a `FileEntry` carries, while the grant names the area by
        # its content-addressed id. Nothing should be able to produce a
        # mismatch, which is exactly why it is checked: a grant names an
        # area, and the file it hands over must still be in it.
        raise TransferError("that file is no longer in this area")
    if entry.status == "pending" and not _may_see_pending(db, entry, user):
        raise TransferError("that file has not been approved yet")
    expired = entry.status == "expired" or (entry.status == "approved" and past_its_age(entry, area))
    if expired and not _may_recover(db, entry, user):
        # Expiry ends a caller's reach (design doc §5.3, issue #639), and
        # a link minted while the file was still listed must not outlive
        # that any more than an outstanding link outlives a lockout -- nor
        # until somebody opens the area and marks it (issue #1623). The
        # one holder it still serves is the SysOp recovering it from the
        # file area's expired-files screen.
        raise TransferError("that file has expired")
    if not Path(entry.storage_path).exists():
        raise TransferError("this node no longer has that file's content")
    return entry


def _may_see_pending(db: Database, entry: FileEntry, user: User) -> bool:
    """A pending file is its own uploader's, and a moderator holding
    APPROVE on the area reviews it -- the same split
    `netbbs.files.entries.list_pending_files` draws (Codex review -- a
    moderator reviewing an upload was being handed a link that always
    refused)."""
    if entry.uploader_user_id == user.id:
        return True
    return _may_recover(db, entry, user)


def _may_recover(db: Database, entry: FileEntry, user: User) -> bool:
    """APPROVE on the area: who `netbbs.files.entries.list_expired_files`
    shows an expired file to. Its uploader is not included -- once a
    file expires it is gone for them as for every other caller."""
    return has_permission(
        db, user, object_type="file_area", object_id=entry.area_id,
        permission=BoardPermission.APPROVE,
    )


def hash_and_measure(path: Path, *, chunk_size: int = 64 * 1024) -> tuple[str, int]:
    """The sha256 and size of an already-written staging file, read in
    bounded chunks -- the streaming-upload counterpart of what
    `netbbs.net.zmodem` computes incrementally while receiving."""
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


# -- the HTTP endpoints -------------------------------------------------
#
# Registered onto the aiohttp application the web transport already
# runs (`netbbs.net.web.WebServer.start`), because a node that offers
# links has an HTTP listener by definition. Kept here rather than in
# that module so the web transport stays about being a terminal:
# nothing below renders a screen, and nothing in `web.py` knows what a
# file area is.


class TransferGateway:
    """Serves `/transfer/{token}` for `TransferGrants`.

    Holds the grant table and a `DatabaseLane` -- the same lane
    discipline every other database caller follows, since these
    handlers run on the node's event loop alongside live sessions and
    must not do their SQLite work there.
    """

    def __init__(
        self, grants: "TransferGrants", lane, *, announce_identity=None,
        max_concurrent_uploads: int = MAX_CONCURRENT_TRANSFERS,
    ) -> None:
        self._grants = grants
        self._lane = lane
        self._uploads_in_flight = 0
        self._downloads_in_flight = 0
        self._probes_in_flight = 0
        self._max_concurrent_uploads = max_concurrent_uploads
        # A callable, not a value: a node builds its listeners before it
        # loads its Link identity, so asking at construction time would
        # be asking too early. Called once per upload, which is late
        # enough for the answer to exist and cheap enough not to care.
        # A plain identity (or `None`) is accepted too, for tests and
        # for any caller that already has one.
        self._announce_identity = (
            announce_identity if callable(announce_identity) else (lambda: announce_identity)
        )

    def add_routes(self, app) -> None:
        # `add_get` would register HEAD alongside GET, and a HEAD from a
        # link scanner, proxy or download manager would spend the
        # caller's one use without ever delivering a byte (Codex
        # review). HEAD gets its own handler, which answers without
        # touching the grant table.
        app.router.add_get("/transfer/{token}", self.handle_download, allow_head=False)
        app.router.add_route("HEAD", "/transfer/{token}", self.handle_head)
        app.router.add_post("/transfer/{token}", self.handle_upload)

    async def handle_head(self, request):
        """Say whether a GET would succeed, without spending anything
        (issue #511).

        The browser page probes a download with this before starting it:
        an `<a download>` saves whatever body comes back under the
        requested filename, so a refused download would otherwise land on
        disk as a file that looks like the one asked for. The probe runs
        the checks a GET runs -- the link, every live gate `resolve`
        applies, a free download slot -- and answers with the status a GET
        would, the reason in `X-NetBBS-Transfer-Message` because HEAD has
        no body.

        This used to answer 204 for every token so as not to be an oracle
        for guessing them. A token is 256 bits of `secrets`, so an oracle
        offers a guesser nothing, and the page needs the answer. It still
        spends nothing: a link scanner or proxy probing the URL does not
        burn the caller's one use.

        A probe is advice, not a reservation: the file can go, or the last
        slot be taken, between it and the GET.
        """
        from aiohttp import web

        grant = self._grants.peek(request.match_info["token"])
        if grant is None:
            return _head_refusal(404, "This transfer link is not valid. Ask the BBS for a new one.")
        if grant.direction == UPLOAD:
            # A GET serves the upload form, so a GET would succeed.
            return web.Response(status=200, headers={"Cache-Control": "no-store"})
        if self._probes_in_flight >= MAX_CONCURRENT_PROBES:
            return _head_refusal(429, "This node is already busy sending files. Try again in a moment.")
        self._probes_in_flight += 1
        try:
            resolved = await self._lane.run(resolve, grant)
        except TransferError as exc:
            return _head_refusal(403, str(exc))
        finally:
            self._probes_in_flight -= 1
        if self._downloads_in_flight >= self._max_concurrent_uploads:
            return _head_refusal(429, "This node is already busy sending files. Try again in a moment.")
        filename, size = _download_name_and_size(resolved)
        # A StreamResponse, so Content-Length can be the file's size rather
        # than the empty body's; a HEAD sends no body either way.
        response = web.StreamResponse(status=200, headers={
            "Content-Disposition": _content_disposition(filename),
            "Content-Type": "application/octet-stream",
            "Cache-Control": "no-store, no-cache, must-revalidate, private",
        })
        response.content_length = size
        await response.prepare(request)
        await response.write_eof()
        return response

    async def _redeem(self, request):
        """Take the grant named by the URL and resolve it against live
        rows, or raise the HTTP failure the caller should see.

        Redeemed *before* anything else happens, so a token is spent
        even when what follows fails: a link is one attempt, not one
        success, which is what keeps a leaked URL from being retried
        against a moving target."""
        from aiohttp import web

        grant = self._grants.redeem(request.match_info["token"])
        if grant is None:
            # One message for "never existed", "already used" and
            # "expired" alike -- distinguishing them tells an attacker
            # which tokens were once real.
            raise web.HTTPNotFound(text="This transfer link is not valid. Ask the BBS for a new one.")
        try:
            return await self._lane.run(resolve, grant)
        except TransferError as exc:
            raise web.HTTPForbidden(text=str(exc)) from exc

    async def handle_download(self, request):
        from aiohttp import web

        # An upload grant opened in a browser is the *advertised* flow
        # ("Open this in a browser to upload"), and a GET is how a
        # browser opens anything -- so it serves the form and leaves the
        # grant alone (Codex review: redeeming here spent the caller's
        # one use before they had chosen a file, which made the printed
        # instruction impossible to follow). The POST that follows is
        # what spends it.
        peeked = self._grants.peek(request.match_info["token"])
        if peeked is not None and peeked.direction == UPLOAD:
            return web.Response(
                text=_upload_form(request.path, peeked),
                content_type="text/html",
                headers={"Cache-Control": "no-store"},
            )

        # Reserved before anything is awaited (Codex review): several
        # GETs can otherwise pass this check while each waits on the
        # database lane, and every one of them then takes a slot that
        # was never counted.
        if self._downloads_in_flight >= self._max_concurrent_uploads:
            # A download costs less than an upload -- nothing staged, no
            # long-running handler -- but a slow client still holds a
            # socket and a descriptor, and a grant stops bounding
            # anything the moment it is redeemed (Codex review).
            raise web.HTTPTooManyRequests(
                text="This node is already busy sending files. Try again in a moment."
            )
        self._downloads_in_flight += 1
        try:
            return await self._send_file(request)
        finally:
            self._downloads_in_flight -= 1

    async def _send_file(self, request):
        from aiohttp import web

        resolved = await self._redeem(request)
        entry = resolved.entry
        private = resolved.grant.private
        if private is not None and resolved.grant.direction == DOWNLOAD:
            filename, size, path = private.filename, private.size, private.path
            _logger.info("transfer: %r downloading %s", resolved.user.username, private.label)
        elif entry is None:  # an upload grant that expired between peek and redeem
            raise web.HTTPMethodNotAllowed(method="GET", allowed_methods=["POST"])
        else:
            filename, size, path = entry.filename, entry.size_bytes, Path(entry.storage_path)
            _logger.info(
                "transfer: %r downloading %r from area %r",
                resolved.user.username, entry.filename, resolved.area.name,
            )

        # Streamed here rather than handed to `FileResponse`, so the
        # in-flight count falls when the *transfer* ends rather than
        # when this handler returns -- with `FileResponse` the body is
        # written after the handler is gone, which is precisely the
        # window the ceiling exists to bound. Range requests are no loss:
        # a single-use token cannot be resumed anyway.
        response = web.StreamResponse(
            headers={
                # RFC 6266's `filename*` form, so a CP437-era name with
                # non-ASCII characters survives the trip; `filename` is
                # the ASCII fallback for anything that still cares.
                "Content-Disposition": _content_disposition(filename),
                "Content-Type": "application/octet-stream",
                # A single-use URL that a browser or shared proxy can
                # replay from cache is not single-use (Codex review).
                "Cache-Control": "no-store, no-cache, must-revalidate, private",
                "Pragma": "no-cache",
            },
        )
        response.content_length = size
        await response.prepare(request)
        try:
            # Bounded in time as well as in count (Codex review): four
            # clients consuming at a trickle would otherwise hold every
            # slot for as long as they cared to, which is the same
            # denial the upload deadline exists to prevent.
            await asyncio.wait_for(_stream_file(response, path), timeout=TRANSFER_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            _logger.warning(
                "transfer: download of %r by %r exceeded %ss; dropping it",
                filename, resolved.user.username, TRANSFER_TIMEOUT_SECONDS,
            )
        return response

    async def handle_upload(self, request):
        from aiohttp import web

        if self._uploads_in_flight >= self._max_concurrent_uploads:
            raise web.HTTPTooManyRequests(
                text="This node is already busy receiving files. Try again in a moment."
            )
        self._uploads_in_flight += 1
        try:
            return await self._receive_and_store(request)
        finally:
            self._uploads_in_flight -= 1

    async def _receive_and_store(self, request):
        from aiohttp import web

        resolved = await self._redeem(request)
        if resolved.entry is not None or (
            resolved.grant.private is not None and resolved.grant.direction == DOWNLOAD
        ):  # a download grant used with POST
            raise web.HTTPMethodNotAllowed(method="POST", allowed_methods=["GET"])

        temp_path = await self._lane.run(new_incoming_temp_path)
        try:
            # Bounded in time, not only in bytes (Codex review): an
            # authenticated caller could otherwise hold a POST open
            # indefinitely, keeping a staging file, a socket and a
            # handler task for as long as they liked. The deadline
            # covers the whole receive rather than each read, so a
            # trickle is refused as surely as a stall.
            filename, received = await asyncio.wait_for(
                _receive_upload(request, temp_path, max_bytes=resolved.max_upload_bytes),
                timeout=TRANSFER_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            temp_path.unlink(missing_ok=True)
            _logger.warning(
                "transfer: upload by %r timed out after %ss",
                resolved.user.username, TRANSFER_TIMEOUT_SECONDS,
            )
            raise web.HTTPRequestTimeout(text="That upload took too long. Ask the BBS for a new link.")
        except OSError as exc:
            # A staging filesystem that is full or unwritable is a
            # resource failure the caller should see as one, not a bare
            # 500 (Codex review).
            temp_path.unlink(missing_ok=True)
            _logger.error("transfer: could not stage an upload: %s", exc)
            raise web.HTTPInsufficientStorage(
                text="This node could not store that file right now. Tell the SysOp."
            ) from exc
        except BaseException:
            temp_path.unlink(missing_ok=True)
            raise
        if received == 0:
            temp_path.unlink(missing_ok=True)
            raise web.HTTPBadRequest(text="No file was sent.")

        target = resolved.grant.sysop_upload
        if target is not None:
            return await self._install_sysop_upload(request, resolved, target, temp_path, filename)
        if resolved.grant.private is not None:
            return await self._receive_private(request, resolved, temp_path, filename, received)

        try:
            sha256, size_bytes = await asyncio.to_thread(hash_and_measure, temp_path)
            description = await read_archive_description(temp_path, filename)
            entry = await self._lane.run(
                _store_upload, resolved.area, resolved.user, filename,
                temp_path=temp_path, sha256=sha256, size_bytes=size_bytes,
                description=description,
                announce_identity=self._announce_identity(),
            )
        except BaseException as exc:
            # `BaseException`, so a cancelled request takes its staging
            # file with it (Codex review): `CancelledError` is not an
            # `Exception`, and until the move into storage this handler
            # is the only thing that owns the file.
            temp_path.unlink(missing_ok=True)
            if isinstance(exc, Exception):
                _logger.warning("transfer: upload by %r failed: %s", resolved.user.username, exc)
                raise web.HTTPBadRequest(text=f"The upload could not be stored: {exc}") from exc
            raise

        _logger.info(
            "transfer: %r uploaded %r (%d bytes) to area %r",
            resolved.user.username, entry.filename, entry.size_bytes, resolved.area.name,
        )
        on_stored = resolved.grant.on_stored
        if on_stored is not None:
            # Best-effort: the file is stored, and a terminal that has
            # gone away must not turn that into a failed upload.
            try:
                on_stored(entry)
            except Exception:
                _logger.warning("transfer: could not tell the terminal about %r", entry.filename, exc_info=True)
        return _upload_response(request, {
            "filename": entry.filename,
            "size_bytes": entry.size_bytes,
            "status": entry.status,
            "description": entry.description,
        }, where=f"[{resolved.area.name}]")


    async def _receive_private(self, request, resolved, temp_path: Path, filename: str, size: int):
        """Issue #1389: hand the caller's own upload -- a QWK reply packet --
        to the screen's `receive`, on this lane, and say what it did. The
        staging file is removed either way: `receive` reads it and keeps
        nothing on disk."""
        from aiohttp import web

        private = resolved.grant.private
        try:
            if private.receive is None:
                raise TransferError("this link takes no upload")
            identity = self._announce_identity()
            result = await self._lane.run(
                lambda db: private.receive(db, resolved.user, temp_path, filename, node_identity=identity)
            )
        except TransferError as exc:
            raise web.HTTPForbidden(text=str(exc)) from exc
        except Exception as exc:
            _logger.warning("transfer: %s from %r failed: %s", private.label, resolved.user.username, exc)
            raise web.HTTPBadRequest(text=f"The upload could not be used: {exc}") from exc
        finally:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError as cleanup_error:
                _logger.warning("transfer: could not remove %s: %s", temp_path, cleanup_error)
        _logger.info("transfer: %r uploaded %s (%d bytes)", resolved.user.username, private.label, size)
        if private.on_received is not None:
            # Best-effort, as for a stored file: the terminal may be gone.
            try:
                private.on_received(result)
            except Exception:
                _logger.warning("transfer: could not tell the terminal about %s", private.label, exc_info=True)
        return _private_upload_response(request, result, filename=filename, size=size)

    async def _install_sysop_upload(self, request, resolved, target: SysOpUploadTarget, temp_path: Path, filename: str):
        """Issue #728: put a SysOp's upload at the destination they chose
        before the link was issued. The sent file's own name is ignored."""
        from aiohttp import web

        # Checked again now the body is in: receiving it can take minutes,
        # and an account demoted or locked out meanwhile must not publish.
        try:
            resolved = await self._lane.run(resolve, resolved.grant)
        except TransferError as exc:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError as cleanup_error:
                # The lockout is what the caller must hear, not a 500 about
                # a staging file.
                _logger.warning("transfer: could not remove %s: %s", temp_path, cleanup_error)
            raise web.HTTPForbidden(text=str(exc)) from exc
        try:
            size = await install_and_record(self._lane, resolved.user, target, temp_path, sent_as=filename)
        except SysOpUploadError as exc:
            raise web.HTTPBadRequest(text=str(exc)) from exc
        except OSError as exc:
            _logger.error("transfer: could not install %s: %s", target.label, exc)
            raise web.HTTPInsufficientStorage(
                text=f"This node could not write {target.label}: {exc.strerror or exc}"
            ) from exc
        _logger.info("transfer: %r uploaded %s (%d bytes)", resolved.user.username, target.label, size)
        return _upload_response(request, {
            "filename": target.destination.name,
            "size_bytes": size,
            "status": "installed",
            "description": None,
        }, where=target.label)


async def install_and_record(lane, user: User, target: SysOpUploadTarget, temp_path: Path, *, sent_as: str) -> int:
    """Install a SysOp upload and audit it as one owned unit (issue #728).

    A running copy cannot be cancelled -- it finishes on its worker thread
    whatever happens to the caller -- so a caller torn down meanwhile (a web
    handler at shutdown, a console session whose SysOp was demoted) must not
    skip the audit record of a file that did land. The work runs as its own
    task, shielded; on cancellation it is waited for, and the cancellation
    then continues. Shared by the browser and the Zmodem routes."""

    async def _work() -> int:
        size = await asyncio.to_thread(install_upload, target, temp_path)
        await lane.run(record_sysop_upload, user, target, size=size, sent_as=sent_as)
        return size

    task = asyncio.ensure_future(_work())
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


def record_sysop_upload(db: Database, user: User, target: SysOpUploadTarget, *, size: int, sent_as: str) -> None:
    """The audit record every SysOp upload leaves, whichever way it came."""
    record_action(
        db, actor=user, action=target.audit_action,
        detail=f"{sent_as!r} ({size} bytes) -> {target.destination}",
    )


async def _stream_file(response, path: Path) -> None:
    """Write one stored file to an already-prepared response, in bounded
    chunks read off the event loop."""
    with path.open("rb") as handle:
        while True:
            chunk = await asyncio.to_thread(handle.read, 64 * 1024)
            if not chunk:
                break
            await response.write(chunk)
    await response.write_eof()


def _store_upload(
    db: Database, area: FileArea, user: User, filename: str, *,
    temp_path: Path, sha256: str, size_bytes: int, description: str | None,
    announce_identity,
) -> FileEntry:
    """Store and announce in one database job -- the same pairing
    `netbbs.net.file_flow._handle_upload` makes for a Zmodem upload, and
    for the same reason (issue #464): a file that lands without its
    catalogue entry is never revisited.

    The two are *not* one transaction, and the announcement failing must
    not be reported as the upload failing (Codex review of #482,
    unaddressed at merge). `upload_file_from_temp` has already moved the
    bytes into content-addressed storage and committed the `files` row
    by the time a descriptor is signed, so a failure there leaves a
    genuinely stored file. Telling the caller it "could not be stored"
    invites them to upload it again -- producing a duplicate of something
    that already exists -- while the real consequence, a Linked area that
    never announces this file, goes unmentioned.

    So the announcement is best-effort and says so. Nothing re-queues it
    afterwards; `has_queued_file_descriptor` can see the gap but nothing
    acts on it, which is worth knowing before relying on this path for a
    Linked area.
    """
    entry = upload_file_from_temp(
        db, area, user, filename,
        temp_path=temp_path, sha256=sha256, size_bytes=size_bytes, description=description,
    )
    if announce_identity is not None:
        try:
            queue_file_descriptor_if_linked(db, entry, area, node_identity=announce_identity)
        except Exception:
            # Rolled back before the failure is swallowed (Codex review of
            # #508). `queue_file_descriptor_if_linked` can fail at its own
            # `commit()`, and this connection is the lane's, shared with
            # every later job: leaving it inside a failed transaction makes
            # the next `BEGIN` fail, or lets an unrelated commit persist the
            # descriptor this log says was never announced.
            try:
                db.connection.rollback()
            except Exception:
                # Rolling back can fail for the same reason the write did
                # (Codex review of #508): a closed or broken connection
                # raises here too, and letting that escape would turn a
                # best-effort announcement into exactly the failed upload
                # this catch exists to prevent -- the caller told to
                # re-upload a file that is already stored, and on the
                # Zmodem path the session dropped.
                _logger.warning(
                    "transfer: could not roll back after a failed descriptor queue",
                    exc_info=True,
                )
            _logger.warning(
                "transfer: stored %r in area %r but could not queue its Link descriptor; "
                "the file is available locally and will not be announced to peers",
                entry.filename, area.name, exc_info=True,
            )
    return entry


async def _receive_upload(request, temp_path: Path, *, max_bytes: int) -> tuple[str, int]:
    """Stream one uploaded file to `temp_path`, bounded.

    Accepts either a `multipart/form-data` part (what a browser's own
    form or `FormData` sends) or a raw request body with the name in a
    query parameter (what `curl --data-binary` sends, which is what a
    caller following a printed URL from a script will reach for). The
    body is never read into memory: it arrives in chunks and is written
    straight through, and the byte count is checked as it goes rather
    than trusted from `Content-Length`, which is a claim.
    """
    from aiohttp import web

    from aiohttp import MultipartReader

    filename = request.query.get("filename") or "unnamed"
    written = 0
    with temp_path.open("wb") as handle:
        if request.content_type == "multipart/form-data":
            # Two counters, deliberately (issue #511): `written` is file
            # bytes and is what `max_bytes` and the caller's empty-file
            # check read; the stream counts the whole request. Built
            # around the counted stream rather than via
            # `request.multipart()`, because `reader.next()` consumes the
            # preamble and a part's headers before it returns, and
            # `client_max_size` bounds only `read()`/`post()`, not a
            # streamed parse.
            counted = _CountingStream(request.content, limit=max_bytes + MULTIPART_FRAMING_ALLOWANCE)
            reader = MultipartReader(request.headers, counted)
            part = await reader.next()
            while part is not None and part.name != "file":
                part = await reader.next()
            if part is None:
                raise web.HTTPBadRequest(text="No 'file' part in that upload.")
            filename = part.filename or filename
            while True:
                chunk = await part.read_chunk()
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise web.HTTPRequestEntityTooLarge(max_size=max_bytes, actual_size=written)
                handle.write(chunk)
            # Whatever follows the file -- the closing boundary, trailing
            # parts, an epilogue -- is read here, through the counted
            # stream, inside this upload's slot, deadline and request bound
            # (Codex review of #702). Left unread, aiohttp reads and
            # discards it anyway after the handler returns, for up to its
            # ten-second lingering time and outside all three.
            while await counted.read(64 * 1024):
                pass
        else:
            async for chunk in request.content.iter_chunked(64 * 1024):
                written += len(chunk)
                if written > max_bytes:
                    raise web.HTTPRequestEntityTooLarge(max_size=max_bytes, actual_size=written)
                handle.write(chunk)
    return safe_filename(filename), written


class _CountingStream:
    """The request body as `MultipartReader` reads it, refusing the request
    once more than `limit` bytes have been taken from the socket (issue #511).

    Counts what the parser actually consumes -- preamble, boundaries, part
    headers, skipped parts and the file alike -- and checks after every
    read. Each read is itself bounded (aiohttp caps a `readline` at the
    stream's high-water mark and a `read` at the size asked for), so
    checking afterwards overshoots by at most one read. Data the parser
    pushes back with `unread_data` is subtracted, so a byte it reads twice
    is counted once.

    The handler drains whatever follows the `file` part through this too,
    so trailing parts count like any other byte of the request.
    """

    def __init__(self, content, *, limit: int) -> None:
        self._content = content
        self._limit = limit
        self.total = 0

    def _count(self, data: bytes) -> bytes:
        from aiohttp import web

        self.total += len(data)
        if self.total > self._limit:
            raise web.HTTPRequestEntityTooLarge(max_size=self._limit, actual_size=self.total)
        return data

    async def read(self, n: int = -1) -> bytes:
        return self._count(await self._content.read(n))

    async def readline(self, **kwargs) -> bytes:
        from aiohttp import web
        from aiohttp.http_exceptions import LineTooLong

        try:
            line = await self._content.readline(**kwargs)
        except (LineTooLong, ValueError) as exc:
            # One line past aiohttp's own per-line ceiling: a request this
            # handler would refuse as too large anyway, so say that rather
            # than let it surface as a 500 (Codex review of #702).
            raise web.HTTPRequestEntityTooLarge(
                max_size=self._limit, actual_size=self.total + 1,
            ) from exc
        return self._count(line)

    def at_eof(self) -> bool:
        return self._content.at_eof()

    def unread_data(self, data: bytes) -> None:
        self.total -= len(data)
        self._content.unread_data(data)


def _head_refusal(status: int, message: str):
    """A HEAD answer carrying its reason in a header, since it has no body.
    Header values are Latin-1 on the wire, so anything else is replaced
    rather than allowed to fail the response."""
    from aiohttp import web

    safe = message.encode("ascii", errors="replace").decode("ascii").replace("\r", " ").replace("\n", " ")
    return web.Response(status=status, headers={
        "X-NetBBS-Transfer-Message": safe,
        "Cache-Control": "no-store",
    })


def _download_name_and_size(resolved: RedeemedTransfer) -> tuple[str, int]:
    private = resolved.grant.private
    if private is not None:
        return private.filename, private.size
    return resolved.entry.filename, resolved.entry.size_bytes


def _private_upload_response(request, result: dict, *, filename: str, size: int):
    """What a caller's own upload answers (issue #1389): `result`'s title
    and lines, as JSON for the terminal page and as a page for a person."""
    from aiohttp import web

    title = str(result.get("title") or "Received")
    lines = [str(line) for line in result.get("lines") or []]
    if "text/html" not in request.headers.get("Accept", ""):
        return web.json_response({
            "filename": filename, "size_bytes": size, "status": "received",
            "description": "\n".join([title, *lines]), "lines": lines,
        })
    body = "".join(f"<p>{html.escape(line)}</p>" for line in lines)
    return web.Response(
        text=_page(title, body + "<p>You can close this tab and go back to your terminal.</p>"),
        content_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


def _content_disposition(filename: str) -> str:
    ascii_name = filename.encode("ascii", errors="replace").decode("ascii").replace('"', "_")
    quoted = quote(filename, safe="")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quoted}"

def _upload_response(request, stored: dict, *, where: str):
    """What a finished upload answers (issue #842): JSON for the browser
    terminal's own upload panel and for scripts, a page for a person.

    A link printed on a terminal is opened in an ordinary browser tab, and
    submitting its form used to leave that person looking at raw JSON. A
    form submission asks for `text/html`; `fetch()` (the terminal page) and
    command-line clients send `*/*` and keep getting the JSON they parse."""
    from aiohttp import web

    if "text/html" not in request.headers.get("Accept", ""):
        return web.json_response(stored)
    if stored["status"] == "pending":
        after = "It waits for approval before other callers can see it."
    elif stored["status"] == "installed":
        after = "It is in place now."
    else:
        after = "Other callers can see it now."
    return web.Response(
        text=_page(
            "Uploaded",
            f"<p><strong>{html.escape(stored['filename'])}</strong> "
            f"({stored['size_bytes']:,} bytes) arrived in {html.escape(where)}. {html.escape(after)}</p>"
            "<p>You can close this tab and go back to your terminal.</p>",
        ),
        content_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


def _page(title: str, body: str) -> str:
    """The plain page shell both transfer pages share."""
    return (
        "<!doctype html>"
        "<html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{html.escape(title)} - NetBBS</title>"
        "<style>body{font-family:system-ui,sans-serif;margin:2rem auto;max-width:32rem;"
        "line-height:1.5;padding:0 1rem}p{color:#555}button{font:inherit;padding:.4rem 1rem}</style>"
        f"</head><body><h1>{html.escape(title)}</h1>{body}</body></html>"
    )


def _upload_form(action: str, grant: TransferGrant) -> str:
    """The page a caller lands on when they open an upload link.

    Deliberately one self-contained page with no scripts, no styling
    beyond a few lines, and no requests anywhere but back to this node:
    it is served to someone who followed a URL off a terminal, and the
    less it does the less there is to go wrong or to trust. A browser
    caller who wants drag-and-drop gets it in the terminal page itself,
    which is a different surface with a different job.
    """
    minutes = max(1, int((grant.expires_at - time.monotonic()) // 60))
    return (
        "<!doctype html>"
        "<html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<title>Upload to NetBBS</title>"
        "<style>body{font-family:system-ui,sans-serif;margin:2rem auto;max-width:32rem;"
        "line-height:1.5}p{color:#555}button{font:inherit;padding:.4rem 1rem}</style>"
        "</head><body>"
        "<h1>Upload a file</h1>"
        f"<form method=\"post\" action=\"{html.escape(action)}\" enctype=\"multipart/form-data\">"
        "<p><input type=\"file\" name=\"file\" required></p>"
        "<p><button type=\"submit\">Upload</button></p>"
        "</form>"
        f"<p>This link works once, and expires in about {minutes} minute"
        f"{'' if minutes == 1 else 's'}.</p>"
        "</body></html>"
    )
