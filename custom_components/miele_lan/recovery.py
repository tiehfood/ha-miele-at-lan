"""Set up appliances that setup could not enrol, in place, once they answer.

Setup enrols what answers while it runs. An appliance that is switched off
(a PG8133 leaves the network entirely), in deep standby, or on flaky Wi-Fi
misses that window, and before this module it stayed unavailable until the
user reloaded the integration by hand.

After setup, `MissedApplianceWatcher` watches for any sign that a missed
appliance is reachable, and then has the entry add that one appliance: it is
enrolled, gets its coordinator, and every platform adds its entities. The
appliances already working are left alone: their entities stay available and
nothing is registered on them again. The signs it watches for:

  * a push from the appliance (it still holds our `/Subscriptions` slots from
    an earlier run, so it pushes as soon as it is back);
  * an mDNS announcement of a household appliance at an address that is not
    enrolled, confirmed with one signed `GET /Devices` naming a missed fab;
  * a periodic re-check of those unenrolled addresses, for an appliance that
    announced itself but did not answer at that moment. The addresses setup
    already knows for the missed appliances (configured statically, found by
    mDNS, or where an earlier setup enrolled them) are checked from the
    start, so recovery also works where mDNS does not reach Home Assistant.

Each appliance has one add at a time and its own backoff, kept for the
lifetime of the entry. After a failed add it waits `MIN_RETRY_GAP` before the
next, and the gap doubles after every further failure, up to `MAX_RETRY_GAP`;
a successful add ends it. An appliance that pushes but keeps failing its
first refresh therefore cannot have itself enrolled again with every push,
and does not hold back another missed appliance, which has a gap of its own.

The watcher never wakes an appliance; it only reacts to one that is awake.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from .const import DOMAIN, MIELE_SERVICE_TYPES
from .push_listener import DEFAULT_DEVICE_TYPE

_LOGGER = logging.getLogger(__name__)

CHECK_INTERVAL = 600.0  # seconds between re-checks of unenrolled addresses
MIN_RETRY_GAP = 300.0  # seconds after an appliance's first failed add
MAX_RETRY_GAP = 6 * 3600.0  # the gap stops growing here
ANNOUNCE_DEBOUNCE = 5.0  # seconds to collect announcements before probing

Probe = Callable[[str], Awaitable[list[str]]]
"""Signed `GET /Devices` against an IP; returns the fab numbers it lists."""

AddAppliance = Callable[[str, list[str]], Awaitable[str | None]]
"""Set up one missed appliance in place, trying the given addresses first.
Returns the address it was set up at, or None if it could not be."""


class MissedApplianceWatcher:
    """Add an appliance that setup missed once it is reachable."""

    def __init__(
        self,
        *,
        missing_fabs: set[str],
        enrolled_ips: set[str],
        known_addresses: dict[str, str] | None = None,
        group_id: str,
        exclude_ha_fab: str,
        probe: Probe,
        add: AddAppliance,
        zeroconf: Any | None,
        create_task: Callable[[Coroutine[Any, Any, Any], str], asyncio.Task],
        check_interval: float = CHECK_INTERVAL,
        min_retry_gap: float = MIN_RETRY_GAP,
        max_retry_gap: float = MAX_RETRY_GAP,
        announce_debounce: float = ANNOUNCE_DEBOUNCE,
    ) -> None:
        self._missing = set(missing_fabs)
        self._enrolled_ips = set(enrolled_ips)
        self._group_id = group_id.upper()
        self._exclude_ha_fab = exclude_ha_fab
        self._probe = probe
        self._add = add
        self._zc = zeroconf
        self._create_task = create_task
        self._check_interval = check_interval
        self._min_retry_gap = min_retry_gap
        self._max_retry_gap = max_retry_gap
        self._announce_debounce = announce_debounce
        # Where setup last knew each missed appliance to be.
        self._known: dict[str, str] = {
            fab: ip for fab, ip in (known_addresses or {}).items()
            if fab in self._missing and ip not in self._enrolled_ips
        }
        # Unenrolled household IPs to probe: those known addresses, plus
        # whatever announces itself on mDNS later.
        self._candidates: set[str] = set(self._known.values())
        self._browser: Any | None = None
        self._periodic: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()
        self._adding: dict[str, asyncio.Task] = {}
        self._gap: dict[str, float] = {}
        self._retry_at: dict[str, float] = {}
        self._probe_scheduled = False
        self._stopped = False

    @property
    def missing_fabs(self) -> set[str]:
        return set(self._missing)

    async def async_start(self) -> None:
        if not self._missing:
            return
        _LOGGER.info(
            "watching for missed appliance(s) %s — each is set up once it is "
            "reachable%s", ", ".join(sorted(self._missing)),
            f" (checking {', '.join(sorted(self._candidates))} every "
            f"{self._check_interval / 60:.0f} min)" if self._candidates else "",
        )
        self._periodic = self._spawn(self._periodic_checks(), "periodic re-check")
        if self._zc is None:
            return
        try:
            from zeroconf import ServiceStateChange
            from zeroconf.asyncio import AsyncServiceBrowser
        except ImportError:
            return

        def _on_state(zeroconf, service_type, name, state_change):  # type: ignore[no-untyped-def]
            if state_change in (ServiceStateChange.Added, ServiceStateChange.Updated):
                self._spawn(self._on_announcement(service_type, name), "mDNS announcement")

        self._browser = AsyncServiceBrowser(
            self._zc.zeroconf, list(MIELE_SERVICE_TYPES), handlers=[_on_state]
        )

    async def async_stop(self) -> None:
        """Stop watching and cancel every add in flight, waiting until each
        has released what it opened. Safe to call more than once."""
        self._stopped = True
        await self._stop_watching()
        adds = list(self._adding.values())
        for task in self._tasks | set(adds):
            task.cancel()
        self._tasks.clear()
        if adds:
            await asyncio.gather(*adds, return_exceptions=True)

    def notify_push(self, fab: str) -> bool:
        """A push arrived for a fab with no coordinator. True if it was a
        missed appliance; the watcher then sets it up if its backoff allows."""
        if fab not in self._missing:
            return False
        known = self._known.get(fab)
        addresses = [known] if known and known not in self._enrolled_ips else []
        addresses += sorted(self._candidates.difference(addresses))
        self._request_add(fab, addresses, f"appliance {fab} pushed an update")
        return True

    # ------------------------------------------------------------ internals

    def _spawn(self, coro: Coroutine[Any, Any, Any], what: str) -> asyncio.Task:
        task = self._create_task(coro, f"{DOMAIN} recovery: {what}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _stop_watching(self) -> None:
        if self._browser is not None:
            browser, self._browser = self._browser, None
            try:
                await browser.async_cancel()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("recovery browser cancel failed: %s", err)
        if self._periodic is not None:
            periodic, self._periodic = self._periodic, None
            periodic.cancel()

    def _may_try(self, fab: str) -> bool:
        return (
            fab not in self._adding
            and time.monotonic() >= self._retry_at.get(fab, float("-inf"))
        )

    def _request_add(self, fab: str, addresses: list[str], reason: str) -> None:
        if self._stopped or fab in self._adding:
            return
        if not self._may_try(fab):
            _LOGGER.debug(
                "%s, but setting it up failed %.0f min ago — not trying again "
                "before %.0f min have passed",
                reason, (time.monotonic() - self._retry_at[fab] + self._gap[fab]) / 60,
                self._gap[fab] / 60,
            )
            return
        _LOGGER.debug("%s — setting it up", reason)
        task = self._create_task(self._add_one(fab, addresses), f"{DOMAIN} recovery: add {fab}")
        if not task.done():
            self._adding[fab] = task
            task.add_done_callback(
                lambda t: self._adding.pop(fab) if self._adding.get(fab) is t else None
            )

    async def _add_one(self, fab: str, addresses: list[str]) -> None:
        try:
            address = await self._add(fab, addresses)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("setting up missed appliance %s failed: %s", fab, err)
            address = None
        if address is None:
            gap = (
                min(self._gap[fab] * 2, self._max_retry_gap)
                if fab in self._gap else self._min_retry_gap
            )
            self._gap[fab] = gap
            self._retry_at[fab] = time.monotonic() + gap
            _LOGGER.debug(
                "missed appliance %s could not be set up — the next attempt "
                "waits at least %.0f min", fab, gap / 60,
            )
            return
        self._missing.discard(fab)
        self._known.pop(fab, None)
        self._gap.pop(fab, None)
        self._retry_at.pop(fab, None)
        self._enrolled_ips.add(address)
        self._candidates.discard(address)
        _LOGGER.info("missed appliance %s is reachable at %s and now set up", fab, address)
        if not self._missing:
            await self._stop_watching()

    async def _on_announcement(self, service_type: str, name: str) -> None:
        if not self._missing:
            return
        if self._exclude_ha_fab and self._exclude_ha_fab in name:
            return  # our own push listener
        if self._zc is None:
            return  # only reachable through the browser, which needs zeroconf
        info = await self._zc.async_get_service_info(service_type, name, timeout=2000)
        if info is None:
            return
        props = {
            (k.decode("ascii", errors="ignore") if isinstance(k, bytes) else k):
            (v.decode("utf-8", errors="ignore") if isinstance(v, bytes) else v)
            for k, v in (info.properties or {}).items()
        }
        if (props.get("group") or "").upper() != self._group_id:
            return
        if props.get("devicetype") == str(DEFAULT_DEVICE_TYPE):
            # Another Home Assistant's push listener in this household: not
            # our fab, but never an appliance either (same check as discovery).
            return
        ips = [ip for ip in info.parsed_addresses() if ip not in self._enrolled_ips]
        if not ips:
            return
        self._candidates.update(ips)
        if self._probe_scheduled:
            return
        self._probe_scheduled = True
        # Appliances announce in bursts; probe once per burst.
        await asyncio.sleep(self._announce_debounce)
        self._probe_scheduled = False
        await self._check_candidates()

    async def _periodic_checks(self) -> None:
        while True:
            await asyncio.sleep(self._check_interval)
            await self._check_candidates()

    async def _check_candidates(self) -> None:
        for ip in sorted(self._candidates):
            if not any(self._may_try(fab) for fab in self._missing):
                return
            if ip in self._enrolled_ips:
                continue
            try:
                fabs = await self._probe(ip)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("recovery probe of %s failed: %s", ip, err)
                continue
            for fab in sorted(self._missing.intersection(fabs)):
                if self._may_try(fab):
                    self._request_add(fab, [ip], f"appliance {fab} answers at {ip}")
