"""
The QWKnet mailer: this node's calls to its QWKnet hubs (issue #1481,
design doc §6.11).

One `QwknetMailer` per node, started and closed by `netbbs.__main__` like
the FTN mailer. Every `CHECK_INTERVAL` it looks at each enabled network
that has a hub and calls it when

- the network's poll interval has passed since the last call, or
- posts wait to go up and the last call was at least `MIN_CALL_GAP` ago,
  so a new post leaves within the quarter hour without calling a hub
  every minute, or
- the SysOp asked for a call now (`poll_now`).

A call uploads the reply packet of what waits, then fetches and tosses the
hub's packet (`netbbs.qwknet.transport.call_hub`). The upload's cursor
moves only once the hub has taken it, and a fetched packet is tossed before
the hub is told it arrived, so a call cut off part way loses nothing; the
duplicate checks absorb what comes twice. A failed call is retried after 1,
2, 4 ... minutes, never later than the poll interval. What each call came to
is stored on the network for the console. Once a day the stores are pruned
(`netbbs.qwknet.exchange.prune`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from netbbs.inbound_spool import details_of, keep, leftovers, read_content, settle, spool_dir
from netbbs.qwknet.exchange import (
    MAX_REP_TEXT_BYTES,
    UplinkRep,
    build_uplink_rep,
    confirm_uplink,
    hold_oversized_upload,
    pending_for_uplink,
    prune,
    toss_hub_packet,
)
from netbbs.qwknet.networks import QwknetNetwork, get_network, list_networks, record_poll
from netbbs.qwknet.transport import CallOutcome, PacketTooLarge, TransportError, call_hub

_logger = logging.getLogger(__name__)

CHECK_INTERVAL = 60.0
MIN_CALL_GAP = 900.0
MAINTENANCE_INTERVAL = 24 * 3600.0
MAX_UPLOAD_TRIES = 8  # smaller packets offered in one call to a hub that refuses the size


def retry_after(failures: int, ceiling: float) -> float:
    return min(60.0 * 2 ** min(max(failures - 1, 0), 16), ceiling)


class QwknetMailer:
    def __init__(self, lane, *, clock=time.monotonic, check_interval: float = CHECK_INTERVAL, call=call_hub):
        self._lane = lane
        self._clock = clock
        self._check_interval = check_interval
        self._call = call
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._last_maintenance: float | None = None
        self._leftovers: list = []
        self._last_attempt: dict[int, float] = {}
        self._failures: dict[int, int] = {}
        # What a hub that refused a packet for its size is offered from then on.
        self._upload_budget: dict[int, int] = {}
        self._requested: set[int] = set()
        self._calling: set[int] = set()

    async def start(self) -> None:
        if self._task is None:
            self._leftovers = leftovers(await self._lane.run(spool_dir, "qwknet"))
            self._task = asyncio.create_task(self._run(), name="qwknet-mailer")

    async def close(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def poll_now(self, network_id: int) -> None:
        """The console's [P]oll now: call that network's hub at once."""
        self._requested.add(network_id)
        self._wake.set()

    def is_calling(self, network_id: int) -> bool:
        return network_id in self._calling

    async def _resume(self) -> None:
        """Toss the packets an earlier run fetched and did not finish."""
        for path in self._leftovers:
            details = await asyncio.to_thread(details_of, path)
            network = await self._lane.run(get_network, details["network"]) if details else None
            if details is not None and network is None:
                _logger.warning("QWKnet: a packet left in %s belongs to a network that was removed; deleted", path)
            elif network is not None:
                # The network may have a new hub since, or be another one with
                # this number: a packet names its hub, and is held if that is
                # not this network's.
                result = await self._lane.run(toss_hub_packet, network, await asyncio.to_thread(read_content, path))
                _logger.warning("QWKnet %s: tossed a packet an earlier run had fetched -- %s", network.name,
                                result.summary())
            if details is not None:
                await asyncio.to_thread(settle, path)

    async def _run(self) -> None:
        try:
            await self._resume()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 -- calls must go on; the packets stay for the next start
            _logger.exception("QWKnet: packets left by the last run could not all be tossed")
        while True:
            try:
                await self.check_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 -- the loop must outlive one bad pass
                _logger.exception("QWKnet mailer pass failed")
            self._wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self._check_interval)

    async def check_once(self) -> None:
        now = self._clock()
        if self._last_maintenance is None or now - self._last_maintenance >= MAINTENANCE_INTERVAL:
            self._last_maintenance = now
            await self._lane.run(prune)
        for network in await self._lane.run(list_networks):
            if not network.enabled or not network.has_uplink or not network.host:
                self._requested.discard(network.id)
                continue
            if network.id in self._requested or await self._due(network, now):
                self._requested.discard(network.id)
                await self.poll(network)

    async def _due(self, network: QwknetNetwork, now: float) -> bool:
        last = self._last_attempt.get(network.id)
        if last is None:
            return True
        interval = network.poll_minutes * 60.0
        failures = self._failures.get(network.id, 0)
        if failures:
            return now - last >= retry_after(failures, interval)
        if now - last >= interval:
            return True
        if now - last >= MIN_CALL_GAP:
            return await self._lane.run(pending_for_uplink, network) > 0
        return False

    async def poll(self, network: QwknetNetwork) -> str:
        """Call `network`'s hub once; returns the outcome line stored for the
        console."""
        self._last_attempt[network.id] = self._clock()
        self._calling.add(network.id)
        try:
            return await self._poll(network)
        except Exception as exc:  # noqa: BLE001 -- an outcome is stored whatever happens (issue #1621)
            _logger.exception("QWKnet %s: call to %s failed", network.name, network.hub_id)
            self._failures[network.id] = self._failures.get(network.id, 0) + 1
            line = f"failed: {type(exc).__name__}: {exc}"[:300]
            await self._lane.run(record_poll, network.id, line)
            return line
        finally:
            self._calling.discard(network.id)

    async def _poll(self, network: QwknetNetwork) -> str:
        # A smaller packet goes in the same call: the hub took nothing (issue #1633).
        known_budget = self._upload_budget.get(network.id, MAX_REP_TEXT_BYTES)
        size_is_known = False  # the hub took a packet, or refused one for its size and nothing else
        held = 0
        # Single messages refused by a hub that may only be out of room. They
        # are held once it takes a packet behind them: it has room, if perhaps
        # little.
        passed: list[UplinkRep] = []

        async def taken(outgoing: UplinkRep) -> None:
            nonlocal size_is_known, held
            size_is_known = True

            def record(db) -> None:
                for rep in passed:
                    hold_oversized_upload(db, network, rep)
                confirm_uplink(db, network.id, outgoing.upto)

            # Done even if the call is cancelled now: the hub has the packet,
            # and it must not be sent again.
            recording = asyncio.ensure_future(self._lane.run(record))
            try:
                await asyncio.shield(recording)
            except asyncio.CancelledError:
                while not recording.done():  # cancelled again, too
                    with contextlib.suppress(asyncio.CancelledError):
                        await asyncio.wait([recording])
                if not recording.cancelled() and recording.exception() is not None:
                    _logger.error("QWKnet %s: could not record what %s took; it is sent again", network.name,
                                  network.hub_id, exc_info=recording.exception())
                raise
            held += len(passed)
            passed.clear()

        tries = 0
        while True:
            budget = self._upload_budget.get(network.id, MAX_REP_TEXT_BYTES)
            after = passed[-1].upto if passed else 0
            outgoing = await self._lane.run(lambda db: build_uplink_rep(db, network, budget=budget, after=after))
            try:
                line = await self._exchange(network, outgoing, taken, confirm_empty=not passed)
                break
            except PacketTooLarge as exc:
                _logger.warning("QWKnet %s: %s refused a packet of %d messages for its size", network.name,
                                network.hub_id, outgoing.messages)
                single = outgoing.messages == 1
                self._upload_budget[network.id] = min(budget, outgoing.text_bytes) // (1 if single else 2)
                size_is_known = size_is_known or not exc.maybe_full
                if single and exc.maybe_full:
                    passed.append(outgoing)
                else:
                    tries += 1
                    if single:
                        await self._lane.run(hold_oversized_upload, network, outgoing)
                        held += 1
                        network = await self._lane.run(get_network, network.id) or network
                if tries >= MAX_UPLOAD_TRIES:
                    line = self._failed(network, exc)
                    break
            except TransportError as exc:
                line = self._failed(network, exc)
                break
        if not size_is_known:
            self._upload_budget[network.id] = known_budget
        if passed and not line.startswith("failed"):
            line = f"{len(passed)} refused, offered again next time; {line}"
        if held:
            line = f"{held} too large for the hub, not sent; {line}"
        await self._lane.run(record_poll, network.id, line)
        return line

    def _failed(self, network: QwknetNetwork, exc: TransportError) -> str:
        self._failures[network.id] = self._failures.get(network.id, 0) + 1
        _logger.warning("QWKnet %s: call to %s failed: %s", network.name, network.hub_id, exc)
        return f"failed: {exc}"

    async def _exchange(self, network: QwknetNetwork, outgoing: UplinkRep, taken, *, confirm_empty: bool) -> str:
        """One call: `outgoing` up, the hub's packet down. The outcome line.
        `taken(outgoing)` runs once the hub has it. `confirm_empty` moves the
        cursor past rows that had nothing to send."""
        if outgoing.data is None and outgoing.upto > network.uplink_seq and confirm_empty:
            await self._lane.run(confirm_uplink, network.id, outgoing.upto)

        async def uploaded() -> None:
            await taken(outgoing)

        async def toss(data: bytes) -> str:
            # Kept on disk first: an FTP hub counts the packet as
            # delivered once it is fetched (issue #1621).
            directory = await self._lane.run(spool_dir, "qwknet")
            path = await asyncio.to_thread(keep, directory, {"network": network.id}, data)
            current = await self._lane.run(get_network, network.id) or network
            summary = (await self._lane.run(toss_hub_packet, current, data)).summary()
            await asyncio.to_thread(settle, path)
            return summary

        result: CallOutcome = await self._call(network, outgoing.data, toss, on_uploaded=uploaded)
        self._failures.pop(network.id, None)
        parts = [f"sent {outgoing.messages}" if result.uploaded else "sent nothing"]
        parts.append(f"received {result.toss_summary}" if result.received else "nothing waiting")
        line = "; ".join(parts)
        _logger.info("QWKnet %s: called %s: %s", network.name, network.hub_id, line)
        return line
