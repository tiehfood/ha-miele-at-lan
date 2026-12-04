"""Miele@LAN coordinator — push-first with polling fallback.

Push lands via `push_listener.MielePushListener.on_push` and gets dispatched
here through `apply_push()`. Polling on a 60s cadence reconciles drift (lost
pushes, listener restarts, devices that don't enrol for some reason). Devices
that never actually receive push (see `polling.py`) get a faster poll cadence
while a programme is running, reverting to 60s once idle.

One coordinator per device; the integration spawns N coordinators per
household.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from asyncmiele.exceptions.network import NetworkConnectionError, NetworkTimeoutError
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import update_coordinator
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

# Home Assistant's log-when-unavailable rule asks integrations to raise
# UpdateFailedUnreachable when the device can't be reached; the coordinator
# then logs the outage once at info, and the recovery once at info. Releases
# before it existed get plain UpdateFailed, which the coordinator logs once
# at error instead.
# https://contributors.home-assistant.io/core/quality-scale/log-when-unavailable/
UpdateFailedUnreachable: type[UpdateFailed] = getattr(
    update_coordinator, "UpdateFailedUnreachable", UpdateFailed
)

from .api import ActionRejectedError, MieleLanClient
from .const import (
    DOMAIN,
    DISHWASHER_FAMILY,
    DRYER_OPTIONS_FAMILY,
    HOB_FAMILY,
    LAUNDRY_FAMILY,
    NOTIFICATIONS_LEAF,
    OVEN_FAMILY,
    PF_DA_FETTFILTER_GRENZE_AKTUELL,
    PF_DA_KOHLEFILTER_GRENZE_AKTUELL,
    PROGRAM_LIST_LEAF,
    PROGRAM_OPTIONS_LEAF,
    PROGRAM_SELECT_FAMILY,
    PROGRAM_SELECTABLE_STATUSES,
    STATUS_IN_USE,
    STATUS_OFF,
    STATUS_PAUSE,
    STATUS_WAITING_TO_START,
    MieleAppliance,
    is_idle_state,
)
from .dop2 import (
    DryerOptions,
    Notifications,
    parse_global_device_context,
    parse_hours_of_operation,
    parse_dryer_options,
    parse_notifications,
    parse_program_list,
)
from .enrollment import EnrolledDevice
from .polling import POLL_FALLBACK_INTERVAL, PUSH_STALE_AFTER, decide_poll_interval
from .push_listener import PushEvent
from .state_debug_log import render_state_for_log

_LOGGER = logging.getLogger(__name__)

DOP2_REFRESH_INTERVAL = 600  # seconds — hours-of-operation barely changes; we
                             # only need to refresh ~once every 10 minutes.
WLAN_REFRESH_INTERVAL = 300  # seconds — RSSI/signal-percentage drift slowly;
                             # 5-minute cadence keeps values roughly current.
DEVICE_CONTEXT_REFRESH_INTERVAL = 600  # seconds — TwinDos fill level and wash2dry
                                       # state evolve on a per-cycle timescale.
DEVICE_CONTEXT_MAX_MISS_CYCLES = 3  # consecutive poll cycles allowed to end
                                    # without a 200 (500 after wake, or a
                                    # fetch failure) before the leaf is
                                    # latched unsupported — see
                                    # _maybe_refresh_device_context.
HOOD_FILTER_REFRESH_INTERVAL = 3600  # seconds — grease/charcoal filter saturation
                                     # creeps up over weeks, so hourly is ample.
IDENT_MAX_ATTEMPTS = 5  # /Ident is fetched once; these are the retries allowed
                        # when it comes back without the fields entities gate on.
IDENT_SETUP_RETRY_ATTEMPTS = 3  # bounded retries given to /Ident before platform
                                # setup forwards entities — see async_ensure_ident_ready.
IDENT_SETUP_RETRY_DELAY = 1.0  # seconds between those retries.
POLL_FAILURE_TOLERANCE = 2  # consecutive failed polls tolerated before UpdateFailed
PROGRAM_LIST_MAX_MISSES = 3  # 2/1584 reads without a list before giving up
# After a programme or option write, a TWH780WP still served the old
# ProgramID on an immediate /State read; two seconds later it had the new one.
WRITE_SETTLE_SECONDS = 2
NOTIFICATIONS_MAX_MISSES = 3  # 2/131 reads without an answer before giving up


def model_name(ident: dict[str, Any]) -> str:
    """Upper-case TechType of the appliance without whitespace, "" when unknown."""
    return "".join(str(ident.get("tech_type") or "").upper().split())


def _describe_update_error(err: Exception) -> str:
    """Name the exception type, appending its message when it has one.

    `str(err)` alone can be empty — a bare `TimeoutError()` is the common
    case — which renders the coordinator's "Error fetching ... data:" log
    line with nothing after the colon.

    The OS error code is appended when one is in the cause chain. aiohttp's
    "Connect call failed" message drops it, and it is what tells a device
    that left the network (EHOSTUNREACH) from one whose web server is not
    listening (ECONNREFUSED).
    """
    msg = str(err)
    text = f"{type(err).__name__}: {msg}" if msg else type(err).__name__
    code = _os_errno(err)
    if code is not None:
        text += f" [{errno.errorcode.get(code, f'errno {code}')}]"
    return text


def _os_errno(err: BaseException) -> int | None:
    """First OS error code found in `err` or the exceptions that caused it."""
    seen: set[int] = set()
    current: BaseException | None = err
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, OSError) and current.errno is not None:
            return current.errno
        current = current.__cause__ or current.__context__
    return None


@dataclass
class MieleLanData:
    """Last-known state for a single device. Mutable on each push/poll."""

    state: dict[str, Any] = field(default_factory=dict)
    ident: dict[str, Any] = field(default_factory=dict)
    wlan: dict[str, Any] = field(default_factory=dict)
    dop2: dict[str, Any] = field(default_factory=dict)
    device_context: dict[str, Any] = field(default_factory=dict)
    # 2/1585 DoorState read during the latest poll, None if that poll did not
    # read it — a value from before the appliance fell asleep must not linger.
    door_state: int | None = None
    # Programme ids from DOP2 2/1584, read once; None until then.
    program_list: list[int] | None = None
    # Active notifications from DOP2 2/131; None until the leaf has answered.
    notifications: Notifications | None = None
    # A dryer's drying steps and extras from DOP2 2/1574; None while it is
    # off or until the leaf has answered.
    dryer_options: DryerOptions | None = None


class MieleLanCoordinator(DataUpdateCoordinator[MieleLanData]):
    """Per-device coordinator.

    Two refresh paths:
      * `apply_push(event)` — synchronous, fires on each SuperVision push
      * `_async_update_data()` — polled fallback every POLL_FALLBACK_INTERVAL
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: MieleLanClient,
        fab: str,
        enrollment: EnrolledDevice | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}_{fab}",
            update_interval=timedelta(seconds=POLL_FALLBACK_INTERVAL),
        )
        self.client = client
        self.entry = entry
        self.fab = fab
        self.enrollment = enrollment
        self._data = MieleLanData()
        self._ident_loaded = False
        self._ident_attempts = 0
        self._ident_setup_attempts = 0
        # -inf, not 0.0: time.monotonic() counts from boot on Linux, so on a
        # freshly booted host 0.0 would throttle the first read of each leaf.
        self._dop2_last_fetch: float = float("-inf")
        self._hours_unsupported = False
        self._wlan_last_fetch: float = float("-inf")
        self._device_context_last_fetch: float = float("-inf")
        self._device_context_unsupported: bool = False
        self._device_context_miss_cycles: int = 0
        self._device_context_answered = False
        self._device_context_fresh = False
        self._program_list_misses = 0
        self._dryer_options_misses = 0
        self._dryer_options_answered = False
        self._notifications_last_try: float = float("-inf")
        self._notifications_misses = 0
        self._hood_filters_last_fetch: float = float("-inf")
        self._hood_filters_unsupported: bool = False
        self._last_push_at: float | None = None
        self._push_count = 0
        self._consecutive_poll_failures = 0
        self._poll_ever_succeeded = False

    # ------------------------------------------------------------- identity
    @property
    def device_type(self) -> MieleAppliance:
        """Best-effort MieleAppliance enum for this device.

        Sources, in order: cached value from ident, raw `DeviceType` string,
        or UNKNOWN as fallback. Stable across refreshes once ident loads.
        """
        ident = self._data.ident or {}
        raw = ident.get("device_type")
        if isinstance(raw, int):
            try:
                return MieleAppliance(raw)
            except ValueError:
                return MieleAppliance.UNKNOWN
        if isinstance(raw, str) and raw.isdigit():
            try:
                return MieleAppliance(int(raw))
            except ValueError:
                return MieleAppliance.UNKNOWN
        return MieleAppliance.UNKNOWN

    @property
    def protocol_version(self) -> int | None:
        """Miele's DOP-generation enum from /Ident (2 = legacy Dop1, 3/4 = DOP2).

        None until /Ident has loaded. Coerced the same way as `device_type`
        above, because /Ident is inconsistent about whether its numeric
        fields arrive as ints or as digit strings.
        """
        raw = (self._data.ident or {}).get("protocol_version")
        if isinstance(raw, int):
            return raw
        if isinstance(raw, str) and raw.isdigit():
            return int(raw)
        return None

    @property
    def hob_extractor_speed_supported(self) -> bool:
        """Whether this model has a verified extractor ExtendedState layout.

        KMDA7876 can identify as an ordinary induction hob, so device type
        74 alone is insufficient. Do not enable this for unverified models.
        """
        return self.device_type in HOB_FAMILY and model_name(self._data.ident) == "KMDA7876"

    @property
    def washer_consumption_supported(self) -> bool:
        """Whether this washer sends the energy/water ExtendedState layout.

        The Miele app reads one layout for every washing machine on the old
        protocol (ProtocolVersion 2), washer-dryers excepted. Washing
        machines on DOP2 are read through 2/1585 instead.
        """
        return (
            self.device_type is MieleAppliance.WASHING_MACHINE
            and self.protocol_version == 2
        )

    @property
    def dishwasher_consumption_supported(self) -> bool:
        """Whether this model has a verified energy/water ExtendedState layout.

        Only G6992 has been captured. Other dishwashers can use a different
        payload, so do not enable this for unverified models.
        """
        model = model_name(self._data.ident)
        return self.device_type is MieleAppliance.DISHWASHER and model == "G6992"

    @property
    def hood_dop1_supported(self) -> bool:
        """Whether this appliance takes the hood Dop1 writes (fan, light, settings).

        Mirrors the gate the official Miele app applies: the Dop1 action
        variants declare themselves supported for ProtocolVersion == 2, and
        the struct layouts in const.py are hood-specific. On a 3/4 hood the
        app would route to a DOP2 mechanism we haven't confirmed, so those
        appliances keep read-only ventilation telemetry and the /State light.
        """
        return self.device_type is MieleAppliance.HOOD and self.protocol_version == 2

    @property
    def hours_of_operation_supported(self) -> bool:
        """Whether DOP2 leaf 2/119 (HoursOfOperation) answered 200 at least once.

        This is a read-only statistics leaf and says nothing about whether
        DOP2 *writes* (leaf 2/1583 — power, stop-program, etc.) work on this
        appliance. The two are independent capabilities; do not use this flag
        to gate control entities.
        """
        return not self._hours_unsupported

    # --------- diagnostic helpers (used by the diagnostic sensor) ---------
    @property
    def last_push_at(self) -> float | None:
        return self._last_push_at

    @property
    def push_count(self) -> int:
        return self._push_count

    @property
    def push_mode(self) -> str:
        """Human-readable summary of how this device is currently fed.

        Values:
          "push:active"   — SV+subs ok AND we've received ≥1 push
          "push:ready"    — SV+subs ok but no push received yet
          "subs:ready"    — only /Subscriptions/ accepted; SV missing — uncertain
          "polling"       — no push channels — pure polling fallback
        """
        if self.enrollment is None:
            return "polling"
        sv = self.enrollment.supervision_ok
        subs = bool(self.enrollment.subscriptions_ok)
        if not sv and not subs:
            return "polling"
        if sv and subs:
            return "push:active" if self._push_count else "push:ready"
        if subs:
            return "push:active" if self._push_count else "subs:ready"
        return "polling"

    async def async_ensure_ident_ready(
        self,
        attempts: int = IDENT_SETUP_RETRY_ATTEMPTS,
        delay: float = IDENT_SETUP_RETRY_DELAY,
    ) -> None:
        """Give a transient first-refresh /Ident failure a few seconds to heal
        before platform setup forwards entities.

        `hob_extractor_speed_supported` and `hood_dop1_supported` are read once
        at forward time — a config-entry reload is the only thing that ever
        re-evaluates them. If the very first /Ident fetch (during
        `async_config_entry_first_refresh`) came back empty, the coordinator's
        own retry-on-empty logic in `_async_update_data` would eventually fix
        `self._data.ident`, but only on a later poll, long after entities were
        already forwarded without the gated ones. This closes that window by
        retrying here, synchronously, before the caller forwards platforms.

        No-op (no sleep, no request) when ident already has what the gates
        need. Bounded and non-recursive: gives up after `attempts` tries and
        lets setup proceed — appliances that genuinely never populate ident
        must keep working exactly as before, just without the gated entities.

        Counts against its own `_ident_setup_attempts`, not `_ident_attempts`
        — the poll-time budget `_async_update_data` uses against
        `IDENT_MAX_ATTEMPTS`. A slow-to-answer appliance (10-20s to bring up
        its HTTP stack) is exactly the case this method exists for; spending
        the poll-time budget on this burst would leave it fewer, not more,
        chances to recover before `_ident_loaded` latches `True` for good.
        """
        if self._data.ident.get("device_type") or self._data.ident.get("protocol_version") is not None:
            return
        for attempt in range(1, attempts + 1):
            await asyncio.sleep(delay)
            ident = await self._fetch_full_ident()
            self._ident_setup_attempts += 1
            if ident.get("device_type") or ident.get("protocol_version") is not None:
                self._data.ident = ident
                self._ident_loaded = True
                _LOGGER.info(
                    "[%s] /Ident was empty on first refresh but populated on "
                    "setup retry %d/%d — capability-gated entities will be created",
                    self.fab, attempt, attempts,
                )
                return
        _LOGGER.debug(
            "[%s] /Ident still empty after %d setup retries — proceeding "
            "without capability-gated entities for this run",
            self.fab, attempts,
        )

    async def _async_update_data(self) -> MieleLanData:
        """Polled fallback: refresh /State and (once) /Ident; WLAN on slow cadence."""
        try:
            state = await self.client.get_state()
            self._data.state = dict(state.raw_state)
            _LOGGER.debug(
                "[%s] polled /State: %s",
                self.fab, render_state_for_log(self._data.state),
            )
            if not self._ident_loaded:
                ident = await self._fetch_full_ident()
                self._data.ident = ident
                self._ident_attempts += 1
                # Retry-on-empty, same reasoning as _maybe_refresh_wlan: a
                # transient failure on the very first fetch would otherwise
                # latch a permanently-empty ident, and entities gated on
                # device_type / protocol_version (the hood fan) would never
                # be created for the rest of the HA run. Give up after a few
                # tries so an appliance that simply never reports these
                # fields doesn't re-fetch /Ident on every poll forever.
                if (
                    ident.get("device_type")
                    or ident.get("protocol_version") is not None
                    or self._ident_attempts >= IDENT_MAX_ATTEMPTS
                ):
                    self._ident_loaded = True
            await self._maybe_refresh_wlan()
            # The first refresh runs inside setup, which waits for it. The
            # optional DOP2 and filter reads can take a full timeout there
            # (2/1585 times out on some washers and dryers on every start),
            # so they start with the next poll, at most a minute later. Their
            # entities are added once their data arrives (see
            # sensor._new_late_entities and its binary_sensor/select
            # counterparts).
            if self._poll_ever_succeeded:
                await self._maybe_refresh_hours_of_operation()
                await self._maybe_refresh_device_context()
                await self._maybe_fetch_program_list()
                await self._maybe_refresh_dryer_options()
                await self._maybe_refresh_notifications()
                await self._maybe_refresh_hood_filters()
        except Exception as err:  # noqa: BLE001
            self._consecutive_poll_failures += 1
            # Never-succeeded appliances raise immediately so first refresh
            # still maps to ConfigEntryNotReady.
            if (
                self._consecutive_poll_failures <= POLL_FAILURE_TOLERANCE
                and self._poll_ever_succeeded
            ):
                # Debug, not warning: entities still show last-known state,
                # nobody can act on it, and it usually clears on its own. If
                # it doesn't, the coordinator logs the outage once when we
                # raise below (HA's log-when-unavailable rule).
                _LOGGER.debug(
                    "[%s] poll failed (%d/%d tolerated): %s — keeping last-known state",
                    self.fab,
                    self._consecutive_poll_failures,
                    POLL_FAILURE_TOLERANCE,
                    _describe_update_error(err),
                )
                return self._data
            if isinstance(err, NetworkConnectionError | NetworkTimeoutError):
                raise UpdateFailedUnreachable(_describe_update_error(err)) from err
            raise UpdateFailed(_describe_update_error(err)) from err
        self._consecutive_poll_failures = 0
        self._poll_ever_succeeded = True
        self._apply_adaptive_poll_interval()
        return self._data

    def _apply_adaptive_poll_interval(self) -> None:
        """Speed up polling for appliances push never actually reaches.

        `push_mode == "push:active"` means we've genuinely received at
        least one push, not merely that SuperVision/Subscriptions enrolled
        — that's the distinction that matters here, since some appliances
        enrol successfully but never deliver a real push (the reason this
        adaptive cadence exists at all). Idle appliances have nothing to
        catch either way, so they stay on the slow interval regardless.
        A channel that has gone quiet for PUSH_STALE_AFTER no longer counts.
        """
        is_push_active = (
            self.push_mode == "push:active"
            and self._last_push_at is not None
            and time.time() - self._last_push_at < PUSH_STALE_AFTER
        )
        is_idle = is_idle_state(self._data.state)
        new_interval = decide_poll_interval(is_push_active=is_push_active, is_idle=is_idle)
        current_interval = self.update_interval.total_seconds()
        if new_interval == current_interval:
            return
        _LOGGER.debug(
            "[%s] poll interval %ss -> %ss (push_active=%s, idle=%s, last_push_at=%s)",
            self.fab, current_interval, new_interval, is_push_active, is_idle, self._last_push_at,
        )
        self.update_interval = timedelta(seconds=new_interval)

    async def _maybe_refresh_wlan(self) -> None:
        """Refresh /WLAN/ on a slow cadence, and immediately when data is absent.

        Retry-on-empty is why this is separate from the one-shot _ident_loaded
        gate: a transient failure at first refresh must self-heal on the next
        poll without waiting WLAN_REFRESH_INTERVAL.
        """
        now = time.monotonic()
        if self._data.wlan and now - self._wlan_last_fetch < WLAN_REFRESH_INTERVAL:
            return
        result = await self._fetch_wlan()
        if result:
            self._data.wlan = result
            self._wlan_last_fetch = now

    async def _maybe_refresh_hours_of_operation(self) -> None:
        """Refresh the HoursOfOperation statistics leaf (DOP2 2/119) for ovens,
        washers and dryers.

        This is a read-only stats probe, unrelated to whether DOP2 *writes*
        (power, stop-program — leaf 2/1583) work on this device; it must
        never be used to gate control-entity creation.

        The leaf only updates when a program runs, so we throttle to
        DOP2_REFRESH_INTERVAL — much slower than the /State poll. A 403/404
        is a genuine "this firmware doesn't expose this leaf" signal, so we
        latch off after the first one to avoid steady log noise. Any other
        failure (timeouts, 500s — seen on some FW 09.14 units) is treated as
        transient and retried next cycle rather than latched, since it says
        nothing about whether the leaf is actually supported. A sleeping
        washer or dryer answers 500, which lands in that transient path, so
        the read never wakes it (#65).
        """
        if self._hours_unsupported:
            return
        if self.device_type not in (*OVEN_FAMILY, *LAUNDRY_FAMILY):
            return
        now = time.monotonic()
        if now - self._dop2_last_fetch < DOP2_REFRESH_INTERVAL:
            return
        self._dop2_last_fetch = now
        try:
            st, body = await self.client.raw._request_bytes(
                "GET", f"/Devices/{self.fab}/DOP2/2/119",
                allowed_status=(200, 403, 404),
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("[%s] DOP2 2/119 fetch failed (transient, will retry): %s", self.fab, err)
            return
        if st != 200:
            self._hours_unsupported = True
            _LOGGER.debug(
                "[%s] DOP2 2/119 returned %d — disabling hours-of-operation reads on this device",
                self.fab, st,
            )
            return
        try:
            self._data.dop2["hours_of_operation"] = parse_hours_of_operation(body)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("[%s] DOP2 2/119 parse failed: %s", self.fab, err)

    async def _maybe_refresh_device_context(self) -> None:
        """Refresh GLOBAL_DeviceContext (DOP2 2/1585) for laundry-family devices.

        Carries TwinDos fill-level and dosage plus Wash2DryState (laundry),
        and the dishwasher's consumables: AutoDos PowerDisk cartridge,
        salt %, and rinse aid % (fields 8/9 of
        GLOBAL_DeviceAttributesDWTDWM — verified live on a G7655 against
        the values the Miele cloud API reports for the same machine).

        Only available at HAN tier on devices whose firmware routes DOP2
        unit 2. Unsupportedness and sleep are two different things here:

        - A 403/404 is a genuine "this firmware doesn't expose this leaf"
          signal → latch off, never retry.
        - A 500 is usually the XKM being asleep (observed on a G7655,
          XKM EK057S / FW 09.14: it answers 500 with an **empty body**
          to every DOP2 read in that state, while /Ident still answers
          200 — confirmed against XKMIdentLabel in /Ident). But a 500
          does not *mean* asleep: other EK037-class units (issue #16,
          FW 04.05) answer 500 {"Error": 20660} or 28701 on unrelated
          leaves while awake, every time — and time out on 2/1585.
          So the 500-path is transient (one wake-and-retry round per
          poll cycle) but *bounded*: if 3 consecutive poll cycles end
          without a 200 (500 after wake, or a fetch failure/timeout),
          the leaf is latched unsupported just like a 403/404. Any 200
          resets the counter.
        - A latch (403/404, or 3 misses) also clears the cached
          device_context so device-context consumers see empty data
          (entities go `unknown`) instead of frozen stale levels.
        """
        self._data.door_state = None
        self._device_context_fresh = False
        if self._device_context_unsupported:
            return
        if self.device_type not in (*LAUNDRY_FAMILY, *DISHWASHER_FAMILY):
            return
        now = time.monotonic()
        if now - self._device_context_last_fetch < DEVICE_CONTEXT_REFRESH_INTERVAL:
            # The door needs poll cadence, not the 10-minute one (#59). Only
            # once the leaf has answered, so a unit that times out on it is
            # not stalled every poll; never wakes and never counts a miss,
            # so a dishwasher sleeping through a few polls is not latched.
            if self._device_context_answered and self.device_type in DISHWASHER_FAMILY:
                await self._quick_refresh_device_context()
            return
        self._device_context_last_fetch = now

        def _miss(context: str) -> None:
            """Count a cycle that ended without a 200 and latch at the bound."""
            self._device_context_miss_cycles += 1
            if self._device_context_miss_cycles >= DEVICE_CONTEXT_MAX_MISS_CYCLES:
                self._device_context_unsupported = True
                # Clear the cached context so consumers report unknown
                # rather than frozen stale levels until the next reload.
                self._data.device_context = {}
                _LOGGER.debug(
                    "[%s] DOP2 2/1585 latched unsupported after %d consecutive "
                    "cycles without a 200 (last: %s)",
                    self.fab, self._device_context_miss_cycles, context,
                )
            else:
                _LOGGER.debug(
                    "[%s] DOP2 2/1585 %s — miss %d/%d before latching unsupported",
                    self.fab, context, self._device_context_miss_cycles,
                    DEVICE_CONTEXT_MAX_MISS_CYCLES,
                )

        try:
            st, body = await self.client.raw._request_bytes(
                "GET",
                f"/Devices/{self.fab}/DOP2/2/1585?idx1=0&idx2=0",
                allowed_status=(200, 403, 404, 500),
            )
            if st == 500 and self.device_type in LAUNDRY_FAMILY:
                # Waking a washer or dryer switches it on (door light and
                # display, #65), so a background read must not do it. Skip
                # this cycle without counting a miss; the leaf is read on
                # the next cycle the appliance is awake. The answer also ends
                # a streak of timeouts, so isolated ones cannot add up to a
                # latch across weeks of sleep.
                self._device_context_miss_cycles = 0
                _LOGGER.debug(
                    "[%s] DOP2 2/1585 got 500 (asleep), not waking laundry appliance",
                    self.fab,
                )
                return
            if st == 500:
                # Sleeping XKM — wake it, give it the same ~3s the app
                # allows, and retry once before the next poll cycle.
                try:
                    await self.client.wake()
                except ActionRejectedError as err:
                    # Some appliances answer the wake with a `Failure` entry.
                    # The app ignores the answer and retries after 3 s, so
                    # only real connection errors count as a miss.
                    _LOGGER.debug(
                        "[%s] DOP2 2/1585 got 500 (asleep), wake answered %s, retrying anyway",
                        self.fab, err,
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug(
                        "[%s] DOP2 2/1585 got 500 (asleep), wake failed: %s",
                        self.fab, err,
                    )
                    _miss("500, wake failed")
                    return
                await asyncio.sleep(3)
                st, body = await self.client.raw._request_bytes(
                    "GET",
                    f"/Devices/{self.fab}/DOP2/2/1585?idx1=0&idx2=0",
                    allowed_status=(200, 403, 404, 500),
                )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("[%s] DOP2 2/1585 fetch failed: %s", self.fab, err)
            _miss(f"fetch failed ({type(err).__name__})")
            return
        if st in (403, 404):
            self._device_context_unsupported = True
            # Same reason as the miss-latch above: stale data out.
            self._data.device_context = {}
            _LOGGER.debug(
                "[%s] DOP2 2/1585 returned %d — disabling device-context reads on this device",
                self.fab, st,
            )
            return
        if st != 200:
            # Still 500 after the wake-and-retry (or a 500 from a unit that
            # answers 500 while awake). Transient but bounded: after
            # DEVICE_CONTEXT_MAX_MISS_CYCLES consecutive misses the leaf is
            # latched unsupported so we stop waking a machine that won't
            # cooperate (review note on #16/G7310: FW 04.05 answers 500 on
            # unrelated DOP2 reads every time while awake, and 2/1585 times
            # out — this bound keeps that from blocking the connection).
            _miss(f"HTTP {st} after wake")
            return
        self._device_context_miss_cycles = 0
        self._store_device_context(body)

    async def _quick_refresh_device_context(self) -> None:
        """Plain 2/1585 read between full refreshes: no wake, no latch."""
        try:
            st, body = await self.client.raw._request_bytes(
                "GET",
                f"/Devices/{self.fab}/DOP2/2/1585?idx1=0&idx2=0",
                allowed_status=(200, 403, 404, 500),
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("[%s] DOP2 2/1585 quick read failed: %s", self.fab, err)
            return
        if st != 200:
            _LOGGER.debug("[%s] DOP2 2/1585 quick read returned %d", self.fab, st)
            return
        self._store_device_context(body)

    def _store_device_context(self, body: bytes) -> None:
        self._device_context_answered = True
        self._device_context_fresh = True
        try:
            self._data.device_context = parse_global_device_context(body)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("[%s] DOP2 2/1585 parse failed: %s", self.fab, err)
            return
        self._data.door_state = self._data.device_context.get("door_state")

    async def _maybe_fetch_program_list(self) -> None:
        """Read the programme list (DOP2 2/1584) of a dishwasher, washing
        machine or dryer once per HA run.

        Only in a poll where 2/1585 just answered 200: the appliance is awake
        and serves unit 2 leaves above 1000. A sleeping washer or dryer is
        never woken for 2/1585 (#65), so its list is read the first time it
        is switched on while Home Assistant runs. EK037 firmware times out on
        those and a timeout stalls its whole HTTP server (#15), so a unit
        that never answered 2/1585 is never probed. Gives up after
        PROGRAM_LIST_MAX_MISSES reads without a usable list.
        """
        if (
            self.device_type not in PROGRAM_SELECT_FAMILY
            or not self._device_context_fresh
            or self._data.program_list is not None
            or self._program_list_misses >= PROGRAM_LIST_MAX_MISSES
        ):
            return
        try:
            st, body = await self.client.raw._request_bytes(
                "GET",
                f"/Devices/{self.fab}/DOP2/2/{PROGRAM_LIST_LEAF}?idx1=0&idx2=0",
                allowed_status=(200, 403, 404, 500),
            )
        except Exception as err:  # noqa: BLE001
            self._program_list_misses += 1
            _LOGGER.debug("[%s] DOP2 2/1584 read failed: %s", self.fab, err)
            return
        ids = parse_program_list(body) if st == 200 else []
        if not ids:
            self._program_list_misses += 1
            if st in (403, 404):
                self._program_list_misses = PROGRAM_LIST_MAX_MISSES
            _LOGGER.debug(
                "[%s] DOP2 2/1584 gave no programme list (HTTP %d, %d bytes)",
                self.fab, st, len(body),
            )
            return
        self._data.program_list = ids

    async def _maybe_refresh_dryer_options(self) -> None:
        """Read a dryer's drying steps and extras (DOP2 2/1574) on every poll
        while a programme can be chosen.

        They follow the selected programme, so the read repeats while the
        dryer is on or programmed. While it waits to start, runs or is
        paused the last read stays; otherwise it is cleared. Only once 2/1585
        has answered, for the same EK037 reason as the programme list, and
        never on the old protocol. A 403/404, or PROGRAM_LIST_MAX_MISSES
        failed reads before the first answer, stop the reads for this run.
        """
        if (
            self.device_type not in DRYER_OPTIONS_FAMILY
            or self.protocol_version == 2  # the old protocol has no DOP2
            or not self._device_context_answered
            or self._dryer_options_misses >= PROGRAM_LIST_MAX_MISSES
        ):
            return
        status = self._data.state.get("Status")
        if status in (STATUS_WAITING_TO_START, STATUS_IN_USE, STATUS_PAUSE):
            return
        if status not in PROGRAM_SELECTABLE_STATUSES:
            self._data.dryer_options = None
            return
        try:
            st, body = await self.client.raw._request_bytes(
                "GET",
                f"/Devices/{self.fab}/DOP2/2/{PROGRAM_OPTIONS_LEAF}?idx1=0&idx2=0",
                allowed_status=(200, 403, 404, 500),
            )
        except Exception as err:  # noqa: BLE001
            self._dryer_options_miss(f"read failed: {err}")
            return
        options = parse_dryer_options(body) if st == 200 else None
        if options is None:
            if st in (403, 404):
                self._dryer_options_misses = PROGRAM_LIST_MAX_MISSES
            self._dryer_options_miss(f"HTTP {st}, {len(body)} bytes")
            return
        self._dryer_options_answered = True
        self._data.dryer_options = options

    def _dryer_options_miss(self, context: str) -> None:
        """Count a failed 2/1574 read until the leaf has answered once."""
        if not self._dryer_options_answered:
            self._dryer_options_misses += 1
        _LOGGER.debug("[%s] DOP2 2/1574 gave no dryer options (%s)", self.fab, context)

    async def _maybe_refresh_notifications(self) -> None:
        """Read the dishwasher's active notifications (DOP2 2/131, #15).

        Only while /State shows the dishwasher switched on: it empties the
        list when it switches off, and a sleeping one is not woken for it.
        Once the leaf has answered it is read on every poll, and a read that
        fails keeps the last list. Until then it is tried on the slow cadence
        and given up after NOTIFICATIONS_MAX_MISSES, since a DOP2 timeout
        stalls an EK037's whole HTTP server for up to a minute.
        """
        if (
            self.device_type not in DISHWASHER_FAMILY
            or self.protocol_version == 2  # the old protocol has no DOP2
            or self._notifications_misses >= NOTIFICATIONS_MAX_MISSES
        ):
            return
        answered = self._data.notifications is not None
        # Status 0 is the all-zero /State of an appliance on its way to standby.
        if self._data.state.get("Status") in (None, 0, STATUS_OFF):
            if answered:
                self._data.notifications = Notifications()
            return
        now = time.monotonic()
        if not answered:
            if now - self._notifications_last_try < DEVICE_CONTEXT_REFRESH_INTERVAL:
                return
            self._notifications_last_try = now
        try:
            st, body = await self.client.raw._request_bytes(
                "GET",
                f"/Devices/{self.fab}/DOP2/2/{NOTIFICATIONS_LEAF}?idx1=0&idx2=0",
                allowed_status=(200, 403, 404, 500),
            )
        except Exception as err:  # noqa: BLE001
            st, body = 0, b""
            _LOGGER.debug("[%s] DOP2 2/131 read failed: %s", self.fab, err)
        parsed = parse_notifications(body) if st == 200 else None
        if parsed is not None:
            self._data.notifications = parsed
            return
        if answered or (st == 500 and not body):
            # An empty 500 is a network module that is asleep (G7655); it
            # costs no stall and says nothing about the leaf.
            return
        self._notifications_misses += 1
        if st in (403, 404):
            self._notifications_misses = NOTIFICATIONS_MAX_MISSES
        _LOGGER.debug(
            "[%s] DOP2 2/131 gave no notifications (HTTP %d, %d bytes), miss %d/%d",
            self.fab, st, len(body), self._notifications_misses, NOTIFICATIONS_MAX_MISSES,
        )

    async def _maybe_refresh_hood_filters(self) -> None:
        """Read the hood's grease/charcoal filter saturation grades.

        Both come from the generic Dop1 Programmierfunktion object rather than
        DOP2, so this is gated on `hood_dop1_supported`. Grades are 0..4
        against the appliance's own DA_*FILTER_BST_GRENZE thresholds.

        Results land in `dop2` to reuse the existing DOP2 sensor plumbing.
        A hood with no charcoal filter fitted simply won't answer for that
        one; only when *neither* grade comes back do we latch off, since that
        means this firmware doesn't expose filter grades at all and further
        reads would be pure noise.
        """
        if self._hood_filters_unsupported or not self.hood_dop1_supported:
            return
        now = time.monotonic()
        # Throttle once we hold *either* grade — a hood with no charcoal
        # filter fitted only ever reports the grease one, and keying the
        # throttle on grease alone would re-read every poll on a hood that
        # happens to report only charcoal.
        have_grade = any(
            self._data.dop2.get(k) is not None
            for k in ("grease_filter_grade", "charcoal_filter_grade")
        )
        if have_grade and now - self._hood_filters_last_fetch < HOOD_FILTER_REFRESH_INTERVAL:
            return
        self._hood_filters_last_fetch = now
        try:
            grease = await self.client.read_setting_pf(PF_DA_FETTFILTER_GRENZE_AKTUELL)
            charcoal = await self.client.read_setting_pf(PF_DA_KOHLEFILTER_GRENZE_AKTUELL)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("[%s] hood filter settings read failed: %s", self.fab, err)
            return
        if grease is None and charcoal is None:
            self._hood_filters_unsupported = True
            _LOGGER.debug(
                "[%s] hood exposes no filter saturation grades — disabling those reads",
                self.fab,
            )
            return
        if grease is not None:
            self._data.dop2["grease_filter_grade"] = grease
        if charcoal is not None:
            self._data.dop2["charcoal_filter_grade"] = charcoal

    async def _fetch_wlan(self) -> dict[str, Any]:
        """Read `/WLAN/` once at first refresh. The device exposes its current
        WiFi config + RSSI/signal-strength here (no auth needed beyond the
        usual MieleH256 — host-scoped, not device-scoped).
        """
        import json as _json
        try:
            _, raw = await self.client.raw._request_bytes(
                "GET", "/WLAN/", allowed_status=(200,),
            )
            data = _json.loads(raw.decode("utf-8", errors="replace"))
            if isinstance(data, dict):
                # Don't keep the masked password
                data.pop("Key", None)
                return data
        except Exception as err:
            _LOGGER.debug("[%s] /WLAN/ fetch failed: %s", self.fab, err)
        return {}

    async def async_fresh_state(self) -> dict[str, Any]:
        """Read /State now and share it, for a check right before a write
        that the last known state would refuse."""
        state = await self.client.get_state()
        self._data.state = dict(state.raw_state)
        self.async_update_listeners()
        return self._data.state

    async def async_refresh_after_write(self) -> None:
        """Refresh once the appliance has taken a write over, so entities
        do not show the old value until the next poll."""
        await asyncio.sleep(WRITE_SETTLE_SECONDS)
        await self.async_request_refresh()

    def apply_push(self, event: PushEvent) -> None:
        """Called by the push listener — merge a decoded push into our state."""
        if event.peer_fab != self.fab:
            _LOGGER.debug(
                "[%s] push fab mismatch — peer=%s — ignored",
                self.fab, event.peer_fab,
            )
            return
        # Resource as parsed from the encrypted body is the *peer's own* path
        # (e.g. "/Devices/000000000000/State/"), not the dispatch-side suffix.
        # Classify by substring rather than prefix.
        merged = False
        res = event.resource or ""
        is_ident = "/Ident" in res
        is_state = "/State" in res and not is_ident
        if is_state:
            if isinstance(event.content, dict) and event.content:
                before = dict(self._data.state)
                self._data.state = {**before, **event.content}
                changed = {
                    k: (before.get(k), v)
                    for k, v in event.content.items()
                    if before.get(k) != v
                }
                _LOGGER.info(
                    "[%s] push merged %d field(s) into /State; changed=%s",
                    self.fab, len(event.content), list(changed.keys()),
                )
                _LOGGER.debug(
                    "[%s] push /State content: %s",
                    self.fab, render_state_for_log(event.content),
                )
                merged = True
            else:
                _LOGGER.warning(
                    "[%s] push for /State had empty/non-dict Content "
                    "(content_type=%s, raw_head=%s) — entities not updated",
                    self.fab, type(event.content).__name__,
                    event.raw_plain[:200] if event.raw_plain else "<none>",
                )
        elif is_ident:
            if isinstance(event.content, dict) and event.content:
                self._data.ident = {**self._data.ident, **event.content}
                merged = True
        else:
            _LOGGER.info(
                "[%s] push resource %r matched neither /State nor /Ident — skipping",
                self.fab, res,
            )
        if merged:
            self._push_count += 1
            self._last_push_at = time.time()
            # Not async_set_updated_data: that re-arms the refresh timer, so
            # pushes arriving faster than the interval would starve the poll
            # and everything only it reads (2/1585 door, device context, WLAN).
            self.data = self._data
            self.last_update_success = True
            self.async_update_listeners()

    async def _fetch_full_ident(self) -> dict[str, Any]:
        """Read raw /Devices/{fab}/Ident and extract appliance + XKM fields."""
        import json as _json

        result: dict[str, Any] = {
            "tech_type": "",
            "fab_number": self.fab,
            "device_type": "",
            "device_name": "",
            "mat_number": "",
            "fab_index": "",
            "xkm_tech_type": "",
            "xkm_fab_number": "",
            "xkm_release_version": "",
            "protocol_version": None,
        }
        try:
            _, raw = await self.client.raw._request_bytes(
                "GET", f"/Devices/{self.fab}/Ident", allowed_status=(200,)
            )
            data = _json.loads(raw.decode("utf-8", errors="replace"))
            dev_label = data.get("DeviceIdentLabel") or {}
            xkm_label = data.get("XKMIdentLabel") or {}
            result.update(
                {
                    "device_type": str(data.get("DeviceType", "")),
                    "device_name": data.get("DeviceName", ""),
                    "tech_type": dev_label.get("TechType", ""),
                    "fab_number": dev_label.get("FabNumber", self.fab),
                    "mat_number": dev_label.get("MatNumber", ""),
                    "fab_index": dev_label.get("FabIndex", ""),
                    "xkm_tech_type": xkm_label.get("TechType", ""),
                    "xkm_fab_number": xkm_label.get("FabNumber", ""),
                    "xkm_release_version": xkm_label.get("ReleaseVersion", ""),
                    "protocol_version": data.get("ProtocolVersion"),
                }
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("[%s] full ident fetch failed: %s", self.fab, err)
        return result


__all__ = ["MieleLanCoordinator", "MieleLanData"]
