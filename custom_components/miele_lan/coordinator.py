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
from enum import StrEnum
from typing import Any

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

from . import program_names
from .api import (
    DOP1_ACK_BUSY,
    DOP1_ACK_NOT_SUCCESSFUL,
    DOP1_ACK_SUCCESS,
    ActionRejectedError,
    MieleLanClient,
    build_dop1_dishwasher_selection_read_request,
    dop1_response_hex,
    parse_dop1_ack,
    parse_dop1_dishwasher_selection,
)
from .const import (
    CM7_MESSAGE_PHASES,
    DOMAIN,
    DISHWASHER_FAMILY,
    DOP1_DISHWASHER_TYPES,
    DOP1_POWER_FAMILY,
    HOB_FAMILY,
    LAUNDRY_FAMILY,
    NO_PROGRAMME_FAMILY,
    NOTIFICATIONS_LEAF,
    OVEN_FAMILY,
    PF_DA_FETTFILTER_GRENZE_AKTUELL,
    PF_DA_KOHLEFILTER_GRENZE_AKTUELL,
    PROGRAM_LIST_LEAF,
    PROGRAM_OPTIONS_LEAF,
    PROGRAM_SELECTABLE_STATUSES,
    STATUS_IN_USE,
    STATUS_OFF,
    STATUS_PAUSE,
    STATUS_PROGRAM_ENDED,
    STATUS_PROGRAMMED,
    STATUS_WAITING_TO_START,
    MieleAppliance,
    is_idle_state,
    usable_status,
)
from .dop2 import (
    DryerOptions,
    Notifications,
    cycle_consumption_advertised,
    parse_dryer_options,
    parse_global_device_context,
    parse_hours_of_operation,
    parse_notifications,
    parse_program_list,
)
from .enrollment import EnrolledDevice
from .polling import POLL_FALLBACK_INTERVAL, PUSH_STALE_AFTER, decide_poll_interval
from .push_listener import PushEvent
from .state_debug_log import render_state_for_log
from .transport import NetworkConnectionError, NetworkTimeoutError

_LOGGER = logging.getLogger(__name__)

DOP2_REFRESH_INTERVAL = 600  # seconds — hours-of-operation barely changes; we
                             # only need to refresh ~once every 10 minutes.
WLAN_REFRESH_INTERVAL = 300  # seconds — RSSI/signal-percentage drift slowly;
                             # 5-minute cadence keeps values roughly current.
DEVICE_CONTEXT_REFRESH_INTERVAL = 600  # seconds — TwinDos fill level and wash2dry
                                       # state evolve on a per-cycle timescale.
# Once 2/1585 is known to work, a running laundry programme benefits from
# finer energy-counter resolution. Other states keep the slow cadence, and
# the existing sleep handling below still ensures laundry is never woken.
DEVICE_CONTEXT_ACTIVE_REFRESH_INTERVAL = 60
# Average power is derived from device-context energy readings. At the active
# cadence one unchanged reading may just reflect the counter's integer-Wh
# resolution, so retain the last average briefly before declaring a zero.
AVERAGE_POWER_ZERO_AFTER = DEVICE_CONTEXT_ACTIVE_REFRESH_INTERVAL * 2
# Five active intervals tolerate a three-minute reading gap and scheduling
# jitter without discarding a valid baseline, while still expiring old power.
AVERAGE_POWER_STALE_AFTER = DEVICE_CONTEXT_ACTIVE_REFRESH_INTERVAL * 5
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
LEAF_MAX_MISSES = 3  # failed reads of an optional DOP2 leaf before giving up
# Reads after an ack 2 or 5 (seen for a few seconds after an option was
# toggled, #125) before the dishwasher options wait for the next trigger.
DISHWASHER_OPTIONS_RETRIES = 2
_DISHWASHER_CHOOSING_STATUSES = (STATUS_PROGRAMMED, STATUS_WAITING_TO_START)
_DISHWASHER_RUN_STATUSES = (STATUS_IN_USE, STATUS_PAUSE, STATUS_PROGRAM_ENDED)
# After a programme or option write a TWH780WP still served the old
# ProgramID on an immediate /State read; two seconds later it had the new one.
WRITE_SETTLE_SECONDS = 2
# Laundry types that get the Programme select (a tumble dryer only with a
# known module other than an EK037, see program_select_supported).
_LAUNDRY_PROGRAM_SELECT_TYPES = (
    MieleAppliance.WASHING_MACHINE,
    MieleAppliance.TUMBLE_DRYER,
    MieleAppliance.WASHER_DRYER,
)


def model_name(ident: dict[str, Any]) -> str:
    """Upper-case TechType of the appliance without whitespace, "" when unknown."""
    return "".join(str(ident.get("tech_type") or "").upper().split())


def appliance_type(ident: dict[str, Any]) -> MieleAppliance:
    """MieleAppliance from /Ident's DeviceType, an int or a digit string."""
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


class ReadOutcome(StrEnum):
    """How an optional DOP2 read was answered, before its body is parsed."""

    OK = "ok"
    UNSUPPORTED = "unsupported"
    EMPTY_500 = "empty_500"
    OTHER = "other"


def classify_read(result: tuple[int, bytes] | BaseException) -> ReadOutcome:
    """Sort a (status, body) answer or the exception a read raised.

    A 403/404 is firmware without the leaf. A 500 with an empty body is a
    network module that is asleep (G7655); one with a body comes from a unit
    that answers 500 while awake (#16), so it falls under OTHER.
    """
    if isinstance(result, BaseException):
        return ReadOutcome.OTHER
    status, body = result
    if status == 200:
        return ReadOutcome.OK
    if status in (403, 404):
        return ReadOutcome.UNSUPPORTED
    if status == 500 and not body:
        return ReadOutcome.EMPTY_500
    return ReadOutcome.OTHER


@dataclass
class LeafState:
    """Failed reads of an optional DOP2 leaf, counted until it first answers."""

    misses: int = 0
    answered: bool = False

    @property
    def stopped(self) -> bool:
        return self.misses >= LEAF_MAX_MISSES

    def miss(self) -> None:
        if not self.answered:
            self.misses += 1

    def unsupported(self) -> None:
        self.misses = LEAF_MAX_MISSES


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
    # Active notifications from DOP2 2/131; None until the leaf has answered,
    # except on a CM7 coffee machine, which has them from setup.
    notifications: Notifications | None = None
    # A dryer's drying steps and extras from DOP2 2/1574; None until read,
    # and again once the dryer is off or without a programme to choose.
    dryer_options: DryerOptions | None = None
    # Options chosen on a dishwasher on the old protocol (Dop1 0x8907) as a
    # bit mask; None until read or cleared. `dishwasher_options_seen` holds
    # every option bit it has shown as chosen or selectable in this run.
    dishwasher_options: int | None = None
    dishwasher_options_seen: int = 0


@dataclass
class _AveragePowerSample:
    """Counter-change baseline and latest result for average power.

    `changed_at` normally stays at the last energy increment while repeated
    unchanged readings arrive. Declaring a zero rebases it, preventing a later
    increase from averaging across an arbitrarily long idle period. The result
    fields retain one previous average for a single short unchanged interval.
    """

    energy_wh: int
    changed_at: float
    last_seen_at: float
    unchanged_since: float | None = None
    power_w: float | None = None
    period_s: float | None = None
    calculated_at: float | None = None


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
            config_entry=entry,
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
        self._device_context_tried = False
        # Set once when a running laundry programme ends. The next ordinary
        # coordinator refresh then reads 2/1585 despite the slow cadence, so
        # last-programme consumption is captured before the appliance sleeps.
        self._device_context_program_end_refresh = False
        # Sticky once a tagged zero or nonzero running energy value arrives.
        # Entity creation uses the same parser-level support check.
        self._current_energy_supported = False
        # Energy-counter baseline and monotonic timestamps used for interval-
        # average power. Deliberately not restored: a value spanning an HA
        # restart would cover an unknown period of appliance activity.
        self._average_power_sample: _AveragePowerSample | None = None
        self._program_list_leaf = LeafState()
        self._dryer_options_leaf = LeafState()
        # (ProgramID, DryingStep) of the last 2/1574 attempt; None when there
        # was none since the options were last cleared.
        self._dryer_options_tried_for: tuple[Any, Any] | None = None
        self._dryer_options_forced = False
        self._dishwasher_options_leaf = LeafState()
        # (Status, ProgramID, RemainingTime) of the last 0x8907 attempt; None
        # when there was none since the options were last cleared.
        self._dishwasher_options_tried_for: tuple[Any, Any, Any] | None = None
        self._dishwasher_options_in_run = False
        self._dishwasher_options_retries = 0
        self._dishwasher_options_retry = False
        self._notifications_last_try: float = float("-inf")
        self._notifications_leaf = LeafState()
        self._hood_filters_last_fetch: float = float("-inf")
        self._hood_filters_unsupported: bool = False
        self._last_push_at: float | None = None
        self._push_count = 0
        self._consecutive_poll_failures = 0
        self._poll_ever_succeeded = False
        # /State pushes merged while the poll's GET is in flight; the poll
        # answer may predate them, so they are laid over it. None outside it.
        self._pushed_during_poll: dict[str, Any] | None = None

    # ------------------------------------------------------------- identity
    @property
    def device_type(self) -> MieleAppliance:
        """Best-effort MieleAppliance enum for this device.

        Sources, in order: cached value from ident, raw `DeviceType` string,
        or UNKNOWN as fallback. Stable across refreshes once ident loads.
        """
        return appliance_type(self._data.ident or {})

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
    def is_cm7(self) -> bool:
        return program_names.is_cm7(
            self.device_type, self.protocol_version, model_name(self._data.ident)
        )

    def _start_cm7_notifications(self) -> None:
        """Give a CM7 an empty notification list once /Ident names it.

        Its messages come and go within one drink, so the entities exist from
        setup; added with the first message, they would come from unavailable
        on the first one after each restart.
        """
        if self._data.notifications is None and self.is_cm7:
            self._data.notifications = Notifications()

    @property
    def hob_extractor_speed_supported(self) -> bool:
        """Whether this model has a verified extractor ExtendedState layout.

        Both models can identify as ordinary induction hobs. Their EK039W
        modules report the extractor in byte 62 of the 66-byte layout.
        """
        return self.device_type in HOB_FAMILY and model_name(self._data.ident) in (
            "KMDA7634",
            "KMDA7876",
        )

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
        """Whether this dishwasher sends the energy/water ExtendedState layout.

        The Miele app reads one layout for every household and
        semi-professional dishwasher on the old protocol (ProtocolVersion 2).
        Dishwashers on DOP2 are read through 2/1585 instead.
        """
        return (
            self.device_type in DOP1_DISHWASHER_TYPES
            and self.protocol_version == 2
        )

    @property
    def dishwasher_options_supported(self) -> bool:
        """Whether the options chosen on this dishwasher are read from Dop1
        0x8907, as the app does for every household and semi-professional
        dishwasher on the old protocol (ProtocolVersion 2), whose /State
        does not carry them (#125)."""
        return (
            self.device_type in DOP1_DISHWASHER_TYPES
            and self.protocol_version == 2
        )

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
    def program_select_supported(self) -> bool:
        """Whether the programme list (DOP2 2/1584) is read and offered as a
        Programme select: dishwashers, washing machines, washer-dryers, and
        tumble dryers whose network module is known and not an EK037.

        On FW 04.05 a TCR870WP dryer dropped off Wi-Fi for about a minute on
        a plain read of 2/1577, and a WCR890 washer's 2/1577 did not follow
        its panel (#61). A WTR870 washer-dryer with the same module took a
        programme from the select, so only dryers are left out.
        """
        device_type = self.device_type
        if device_type in DISHWASHER_FAMILY:
            return True
        if device_type not in _LAUNDRY_PROGRAM_SELECT_TYPES:
            return False
        if device_type is not MieleAppliance.TUMBLE_DRYER:
            return True
        module = "".join(str(self._data.ident.get("xkm_tech_type") or "").upper().split())
        return bool(module) and not module.startswith("EK037")

    @property
    def device_context_answered(self) -> bool:
        """Whether DOP2 2/1585 has answered with a device context.

        Gates the laundry Power switch: a TWC660WP dryer (EK057 FW 08.32)
        answers 404 on 2/1586 and every other DOP2 leaf, W2/T2 machines
        (#90) 404 on all of DOP2, and the old protocol has none, while a
        WTR870 washer-dryer that answers 2/1585 takes the power write.
        """
        return bool(self._data.device_context)

    @property
    def dryer_options_supported(self) -> bool:
        """Whether a tumble dryer's drying steps and extras (DOP2 2/1574)
        are read and offered: decoded on a TWH780WP, never on the old
        protocol, which has no DOP2."""
        return (
            self.device_type is MieleAppliance.TUMBLE_DRYER
            and self.program_select_supported
            and self.protocol_version != 2
        )

    @property
    def power_dop1_supported(self) -> bool:
        """Whether power is switched with the Dop1 DeviceAction write: a
        warming drawer or coffee machine on the older protocol, which has
        no DOP2 to take the usual power write."""
        return self.device_type in DOP1_POWER_FAMILY and self.protocol_version == 2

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

    @property
    def ident_ready(self) -> bool:
        """Whether /Ident has what the capability gates read."""
        ident = self._data.ident
        return bool(ident.get("device_type")) or ident.get("protocol_version") is not None

    async def async_late_first_refresh(self) -> None:
        """First refresh of an appliance added to an entry that is loaded.

        `async_config_entry_first_refresh` raises outside setup, and
        `async_refresh` logs every failed add attempt at ERROR. This is the
        refresh the former runs, without raising: the caller checks
        `last_update_success` and the watcher logs the failure at DEBUG.
        """
        await self._async_refresh(log_failures=False)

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
        if self.ident_ready:
            return
        for attempt in range(1, attempts + 1):
            await asyncio.sleep(delay)
            ident = await self._fetch_full_ident()
            self._ident_setup_attempts += 1
            if ident.get("device_type") or ident.get("protocol_version") is not None:
                self._data.ident = ident
                self._ident_loaded = True
                self._start_cm7_notifications()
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

    def _arm_programme_end_refresh(self, state: dict[str, Any]) -> None:
        """Arm one context read when a running laundry programme ends."""
        if (
            usable_status(self._data.state) == STATUS_IN_USE
            and usable_status(state) == STATUS_PROGRAM_ENDED
            and self.device_type in LAUNDRY_FAMILY
            and self._device_context_answered
            and not self._device_context_unsupported
        ):
            self._device_context_program_end_refresh = True

    def _set_state(self, state: dict[str, Any]) -> None:
        """Store /State and discard calculated power when Off is confirmed."""
        self._data.state = state
        if usable_status(state) == STATUS_OFF:
            self._invalidate_average_power()

    def _invalidate_average_power(self) -> None:
        """Forget the baseline and published result after a confirmed Off."""
        self._average_power_sample = None
        context = self._data.device_context
        if not context:
            return
        context["average_power_w"] = None
        context["average_power_period_s"] = None
        context["average_power_calculated_at"] = None

    async def _async_update_data(self) -> MieleLanData:
        """Polled fallback: refresh /State and (once) /Ident; WLAN on slow cadence."""
        try:
            self._pushed_during_poll = {}
            try:
                polled = await self.client.get_state()
                pushed = self._pushed_during_poll
            finally:
                self._pushed_during_poll = None
            state = {**polled, **pushed}
            self._arm_programme_end_refresh(state)
            self._set_state(state)
            _LOGGER.debug(
                "[%s] polled /State: %s",
                self.fab, render_state_for_log(polled),
            )
            if not self._ident_loaded:
                ident = await self._fetch_full_ident()
                self._data.ident = ident
                self._ident_attempts += 1
                # Retry-on-empty: a transient failure on the very first fetch
                # would otherwise latch a permanently-empty ident, and
                # entities gated on device_type / protocol_version (the hood
                # fan) would never be created for the rest of the HA run.
                # Give up after a few tries so an appliance that simply never
                # reports these fields doesn't re-fetch /Ident on every poll
                # forever.
                if (
                    ident.get("device_type")
                    or ident.get("protocol_version") is not None
                    or self._ident_attempts >= IDENT_MAX_ATTEMPTS
                ):
                    self._ident_loaded = True
            self._start_cm7_notifications()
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
                await self._maybe_refresh_dishwasher_options()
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
        adaptive cadence exists at all). Idle appliances, and fridges,
        freezers and wine cabinets that never run a programme, have nothing
        to catch either way, so they stay on the slow interval regardless.
        A channel that has gone quiet for PUSH_STALE_AFTER no longer counts.
        """
        is_push_active = (
            self.push_mode == "push:active"
            and self._last_push_at is not None
            and time.time() - self._last_push_at < PUSH_STALE_AFTER
        )
        is_idle = self.device_type in NO_PROGRAMME_FAMILY or is_idle_state(self._data.state)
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
        """Refresh /WLAN/ every WLAN_REFRESH_INTERVAL, starting at first refresh.

        Every attempt, failed or not, restarts the 5-minute interval: a module
        that is struggling on Wi-Fi must not be asked again on every poll. A
        failed read keeps the last answer.
        """
        now = time.monotonic()
        if now - self._wlan_last_fetch < WLAN_REFRESH_INTERVAL:
            return
        self._wlan_last_fetch = now
        result = await self._fetch_wlan()
        if result:
            self._data.wlan = result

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
            st, body = await self.client.request(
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
        """Refresh GLOBAL_DeviceContext (DOP2 2/1585) for washers, dryers,
        washer-dryers, dishwashers and CM7 coffee machines.

        Carries TwinDos fill-level and dosage plus Wash2DryState (laundry),
        the dishwasher's consumables: AutoDos PowerDisk cartridge,
        salt %, and rinse aid % (fields 8/9 of
        GLOBAL_DeviceAttributesDWTDWM — verified live on a G7655 against
        the values the Miele cloud API reports for the same machine), and a
        CM7's drinks until descaling and brew unit degreasing and its
        descaling cartridge (#121). Other coffee machines are not read.

        Full reads normally use the 10-minute cadence. Once a laundry device
        has advertised its running energy counter, Status 5 shortens that to
        60 seconds for Average power; all other states keep the slow cadence.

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
        - Only the first full read after setup wakes a dishwasher that
          answers 500, so its consumable levels appear after an HA start
          without waking a sleeping machine every 10 minutes around the
          clock. Every later empty 500 is a sleeping module and is skipped
          like laundry's. Washers and dryers are never woken.
        - A CM7 is never woken either: every 500, with or without a body,
          is skipped like laundry's. It answers 200 in standby, so it is
          read every 10 minutes whether on or off, with no quick refresh.
        - Misses are bounded: if 3 consecutive cycles end without a 200
          (a 500 after the wake, a 500 with a body, or a fetch
          failure/timeout), the leaf is latched unsupported just like a
          403/404. Any 200 or sleeping 500 resets the counter.
        - A latch (403/404, or 3 misses) also clears the cached
          device_context so device-context consumers see empty data
          (entities go `unknown`) instead of frozen stale levels.
        - Once the leaf has answered, a dishwasher that /State shows off
          (or without a usable Status) is not read at all. The skip does
          not use up the 10-minute slot, so the first poll that sees it on
          again does the full read.
        - A running laundry programme ending arms one read on the next
          ordinary refresh, bypassing the 10-minute throttle. This captures
          the completed programme's consumption before the appliance sleeps.
        """
        self._data.door_state = None
        self._device_context_fresh = False
        if self._device_context_unsupported:
            return
        if self.device_type not in (*LAUNDRY_FAMILY, *DISHWASHER_FAMILY) and not self.is_cm7:
            return
        if (
            self._device_context_answered
            and self.device_type in DISHWASHER_FAMILY
            and usable_status(self._data.state) in (None, STATUS_OFF)
        ):
            return
        now = time.monotonic()
        refresh_interval = DEVICE_CONTEXT_REFRESH_INTERVAL
        if (
            self._device_context_answered
            and self._current_energy_supported
            and self.device_type in LAUNDRY_FAMILY
            and usable_status(self._data.state) == STATUS_IN_USE
        ):
            # Finer energy-counter resolution for Average power. Requiring a
            # previous answer and an advertised energy counter keeps other
            # units on the slow path even when they expose 2/1585.
            refresh_interval = DEVICE_CONTEXT_ACTIVE_REFRESH_INTERVAL
        program_end_refresh = getattr(self, "_device_context_program_end_refresh", False)
        if (
            now - self._device_context_last_fetch < refresh_interval
            and not program_end_refresh
        ):
            # The door needs poll cadence, not the 10-minute one (#59). Only
            # once the leaf has answered, so a unit that times out on it is
            # not stalled every poll; never wakes and never counts a miss,
            # so a dishwasher sleeping through a few polls is not latched.
            if self._device_context_answered and self.device_type in DISHWASHER_FAMILY:
                await self._quick_refresh_device_context()
            return
        # One attempt only: repeated Programme ended updates must not create
        # a faster cadence, and a sleeping laundry appliance is never woken.
        self._device_context_program_end_refresh = False
        self._device_context_last_fetch = now
        first_read = not self._device_context_tried
        self._device_context_tried = True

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
            st, body = await self.client.request(
                "GET",
                f"/Devices/{self.fab}/DOP2/2/1585?idx1=0&idx2=0",
                allowed_status=(200, 403, 404, 500),
            )
            if st == 500 and (
                self.device_type in LAUNDRY_FAMILY
                or self.is_cm7
                or (not first_read and not body)
            ):
                # Waking a washer or dryer switches it on (door light and
                # display, #65), so a background read must not do it, and a
                # dishwasher is woken only on the first read. Skip
                # this cycle without counting a miss; the leaf is read on
                # the next cycle the appliance is awake. The answer also ends
                # a streak of timeouts, so isolated ones cannot add up to a
                # latch across weeks of sleep.
                self._device_context_miss_cycles = 0
                _LOGGER.debug("[%s] DOP2 2/1585 got 500 (asleep), not waking", self.fab)
                return
            if st == 500 and first_read:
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
                st, body = await self.client.request(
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
            # Still 500 after the wake-and-retry, or a 500 with a body from
            # a unit that answers 500 while awake. Transient but bounded:
            # after DEVICE_CONTEXT_MAX_MISS_CYCLES consecutive misses the
            # leaf is latched unsupported (review note on #16/G7310: FW 04.05
            # answers 500 on unrelated DOP2 reads every time while awake, and
            # 2/1585 times out — this bound keeps that from blocking the
            # connection).
            _miss(f"HTTP {st} after wake" if first_read else f"HTTP {st}")
            return
        self._device_context_miss_cycles = 0
        self._store_device_context(body)

    async def _quick_refresh_device_context(self) -> None:
        """Plain 2/1585 read between full refreshes: no wake, no latch."""
        try:
            st, body = await self.client.request(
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
            context = parse_global_device_context(body)
            self._roll_over_programme_consumption(context)
            if cycle_consumption_advertised(context, "current_energy_wh", 10):
                self._current_energy_supported = True
            self._update_average_power(context, time.monotonic())
            self._data.device_context = context
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("[%s] DOP2 2/1585 parse failed: %s", self.fab, err)
            return
        self._data.door_state = self._data.device_context.get("door_state")

    def _roll_over_programme_consumption(self, context: dict[str, Any]) -> None:
        """Reset current totals once the appliance confirms them as completed.

        At Programme ended the WCI660 reports the same final energy/water in
        the current and last-programme fields. Keep the completed value under
        Last programme and show the current counter as zero. Equality is the
        appliance's confirmation; Status 7 alone does not invent a reset.
        """
        if usable_status(self._data.state) != STATUS_PROGRAM_ENDED:
            return
        for current_key, last_key in (
            ("current_energy_wh", "last_energy_wh"),
            ("current_water_l", "last_water_l"),
        ):
            current = context.get(current_key)
            last = context.get(last_key)
            if isinstance(current, int) and current > 0 and current == last:
                context[current_key] = 0

    def _update_average_power(self, context: dict[str, Any], now: float) -> None:
        """Derive watts from current-programme energy-counter changes.

        The first reading only establishes a baseline. A lower counter is a
        programme reset, while a zero or stale baseline cannot be paired with
        a later wash. Rising values use the actual time since the last counter
        change, never an assumed polling interval.

        One unchanged 60-second reading may only mean that the integer-Wh
        counter has not advanced yet, so it briefly holds the previous result.
        After AVERAGE_POWER_ZERO_AFTER it reports 0 W and establishes a fresh
        baseline. This avoids alternating zero and spike readings without
        allowing a later increment to average across an arbitrary idle period.
        All timestamps are monotonic and are never restored across a restart.
        """
        energy_wh = (
            None
            if usable_status(self._data.state) == STATUS_OFF
            else context.get("current_energy_wh")
        )
        previous = getattr(self, "_average_power_sample", None)
        valid = isinstance(energy_wh, int) and not isinstance(energy_wh, bool)
        sample: _AveragePowerSample | None = None

        if valid:
            if (
                previous is None
                or energy_wh <= 0
                or previous.energy_wh <= 0
                or energy_wh < previous.energy_wh
                or now - previous.last_seen_at > AVERAGE_POWER_STALE_AFTER
            ):
                # Initial, zero, falling or stale sample: baseline only.
                sample = _AveragePowerSample(energy_wh, now, now)
            elif energy_wh > previous.energy_wh:
                period_s = now - previous.changed_at
                power_w = None
                calculated_at = None
                if 0 < period_s <= AVERAGE_POWER_STALE_AFTER:
                    power_w = round(
                        (energy_wh - previous.energy_wh) * 3600 / period_s, 1
                    )
                    calculated_at = now
                else:
                    period_s = None
                sample = _AveragePowerSample(
                    energy_wh,
                    now,
                    now,
                    power_w=power_w,
                    period_s=period_s,
                    calculated_at=calculated_at,
                )
            else:
                unchanged_since = (
                    previous.unchanged_since
                    if previous.unchanged_since is not None
                    else previous.last_seen_at
                )
                if now - unchanged_since >= AVERAGE_POWER_ZERO_AFTER:
                    # A sustained unchanged nonzero counter is a real zero-
                    # energy interval. Rebase so the next increment cannot
                    # include the whole quiet period in its averaging window.
                    sample = _AveragePowerSample(
                        energy_wh,
                        now,
                        now,
                        power_w=0.0,
                        period_s=now - previous.changed_at,
                        calculated_at=now,
                    )
                else:
                    # Too early to distinguish counter quantisation from no
                    # consumption. Hold the last result, if there was one.
                    sample = _AveragePowerSample(
                        energy_wh,
                        previous.changed_at,
                        now,
                        unchanged_since=unchanged_since,
                        power_w=previous.power_w,
                        period_s=previous.period_s,
                        calculated_at=previous.calculated_at,
                    )

        self._average_power_sample = sample
        context["average_power_w"] = sample.power_w if sample else None
        context["average_power_period_s"] = sample.period_s if sample else None
        context["average_power_calculated_at"] = sample.calculated_at if sample else None

    async def _maybe_fetch_program_list(self) -> None:
        """Read the programme list (DOP2 2/1584) once per HA run, where
        `program_select_supported` offers it.

        Only in a poll where 2/1585 just answered 200: the appliance is awake
        and serves unit 2 leaves above 1000. EK037 firmware times out on
        those and a timeout stalls its whole HTTP server (#15), so a unit
        that never answered 2/1585 is never probed. A sleeping washer or
        dryer is never woken for 2/1585 (#65), so its list is read the
        first time it is on while Home Assistant runs. Gives up after
        LEAF_MAX_MISSES reads without a usable list.
        """
        if (
            not self.program_select_supported
            or not self._device_context_fresh
            or self._data.program_list is not None
            or self._program_list_leaf.stopped
        ):
            return
        try:
            st, body = await self.client.request(
                "GET",
                f"/Devices/{self.fab}/DOP2/2/{PROGRAM_LIST_LEAF}?idx1=0&idx2=0",
                allowed_status=(200, 403, 404, 500),
            )
        except Exception as err:  # noqa: BLE001
            self._program_list_leaf.miss()
            _LOGGER.debug("[%s] DOP2 2/1584 read failed: %s", self.fab, err)
            return
        outcome = classify_read((st, body))
        ids = parse_program_list(body) if outcome is ReadOutcome.OK else []
        if not ids:
            if outcome is ReadOutcome.UNSUPPORTED:
                self._program_list_leaf.unsupported()
            else:
                self._program_list_leaf.miss()
            _LOGGER.debug(
                "[%s] DOP2 2/1584 gave no programme list (HTTP %d, %d bytes)",
                self.fab, st, len(body),
            )
            return
        self._data.program_list = ids

    async def _maybe_refresh_dryer_options(self) -> None:
        """Read a dryer's drying steps and extras (DOP2 2/1574) when they can
        have changed.

        Only once 2/1585 has answered, for the EK037 reason of the programme
        list, and only while a programme can be chosen (Status 2 or 3). Each
        read needs a trigger: 2/1585 answered in this poll (the 10-minute
        cadence, which a sleeping dryer never meets, #65 #69), ProgramID or
        DryingStep differ from the last attempt or there was none since the
        options were cleared, or one of our own writes asked for it. Every
        attempt uses up its trigger, so a failed read is not repeated on the
        next poll. While the dryer waits to start, runs or is paused the last
        options stay; otherwise they are cleared. Never wakes the dryer. A
        403/404, which also clears the options, or LEAF_MAX_MISSES failed
        reads before the first answer, stop the reads for this run.
        """
        forced = self._dryer_options_forced
        self._dryer_options_forced = False
        if (
            not self.dryer_options_supported
            or not self._device_context_answered
            or self._dryer_options_leaf.stopped
        ):
            return
        state = self._data.state
        status = usable_status(state)
        if status in (STATUS_WAITING_TO_START, STATUS_IN_USE, STATUS_PAUSE):
            return
        if status not in PROGRAM_SELECTABLE_STATUSES:
            self._data.dryer_options = None
            self._dryer_options_tried_for = None
            return
        selection = (state.get("ProgramID"), state.get("DryingStep"))
        triggers = []
        if self._device_context_fresh:
            triggers.append("2/1585 answered")
        if self._dryer_options_tried_for is None:
            triggers.append("first read")
        elif selection != self._dryer_options_tried_for:
            triggers.append("selection changed")
        if forced:
            triggers.append("after a write")
        if not triggers:
            return
        self._dryer_options_tried_for = selection
        trigger = ", ".join(triggers)
        try:
            st, body = await self.client.request(
                "GET",
                f"/Devices/{self.fab}/DOP2/2/{PROGRAM_OPTIONS_LEAF}?idx1=0&idx2=0",
                allowed_status=(200, 403, 404, 500),
            )
        except Exception as err:  # noqa: BLE001
            self._dryer_options_miss(trigger, f"read failed: {err}")
            return
        outcome = classify_read((st, body))
        options = parse_dryer_options(body) if outcome is ReadOutcome.OK else None
        if options is None:
            if outcome is ReadOutcome.UNSUPPORTED:
                self._dryer_options_leaf.unsupported()
                self._data.dryer_options = None
            self._dryer_options_miss(trigger, f"HTTP {st}, {len(body)} bytes, no options")
            return
        self._dryer_options_leaf.answered = True
        self._data.dryer_options = options
        _LOGGER.debug("[%s] DOP2 2/1574 read (%s): %s", self.fab, trigger, options)

    def _dryer_options_miss(self, trigger: str, outcome: str) -> None:
        """Count a failed 2/1574 read until the leaf has answered once."""
        self._dryer_options_leaf.miss()
        _LOGGER.debug("[%s] DOP2 2/1574 read (%s): %s", self.fab, trigger, outcome)

    async def async_refresh_after_laundry_write(self) -> None:
        """Refresh once a washer or dryer has taken a programme or option
        write over, and have a dryer read its options again."""
        await asyncio.sleep(WRITE_SETTLE_SECONDS)
        self._dryer_options_forced = self.dryer_options_supported
        await self.async_request_refresh()

    async def _maybe_refresh_notifications(self) -> None:
        """Read the dishwasher's active notifications (DOP2 2/131, #15), or
        a CM7 coffee machine's (#121, see _refresh_cm7_notifications).

        Only while /State shows the dishwasher switched on: it empties the
        list when it switches off, and a sleeping one is not woken for it.
        Once the leaf has answered it is read on every poll, and a read that
        fails keeps the last list. Until then it is tried on the slow cadence
        and given up after LEAF_MAX_MISSES, since a DOP2 timeout stalls an
        EK037's whole HTTP server for up to a minute.
        """
        if self.is_cm7:
            await self._refresh_cm7_notifications()
            return
        if (
            self.device_type not in DISHWASHER_FAMILY
            or self.protocol_version == 2  # the old protocol has no DOP2
            or self._notifications_leaf.stopped
        ):
            return
        answered = self._data.notifications is not None
        if usable_status(self._data.state) in (None, STATUS_OFF):
            if answered:
                self._data.notifications = Notifications()
            return
        now = time.monotonic()
        if not answered:
            if now - self._notifications_last_try < DEVICE_CONTEXT_REFRESH_INTERVAL:
                return
            self._notifications_last_try = now
        st, body, outcome, parsed = await self._read_notifications()
        if parsed is not None:
            self._data.notifications = parsed
            return
        if answered or outcome is ReadOutcome.EMPTY_500:
            # An empty 500 is a network module that is asleep (G7655); it
            # costs no stall and says nothing about the leaf.
            return
        if outcome is ReadOutcome.UNSUPPORTED:
            self._notifications_leaf.unsupported()
        else:
            self._notifications_leaf.miss()
        _LOGGER.debug(
            "[%s] DOP2 2/131 gave no notifications (HTTP %d, %d bytes), miss %d/%d",
            self.fab, st, len(body), self._notifications_leaf.misses, LEAF_MAX_MISSES,
        )

    async def _refresh_cm7_notifications(self) -> None:
        """Read the message a CM7 coffee machine waits on (DOP2 2/131, #121).

        /State only says that it waits at the appliance (ProgramPhase 10001
        or 10003), not for what, so the leaf is read on every poll in those
        phases while the machine is on, and nowhere else. Outside them the
        list is emptied without a read. A 403 or 404 stops the reads for this
        run; any other failed read keeps the last list.
        """
        state = self._data.state
        if (
            state.get("ProgramPhase") not in CM7_MESSAGE_PHASES
            or usable_status(state) in (None, STATUS_OFF)
        ):
            self._data.notifications = Notifications()
            return
        if self._notifications_leaf.stopped:
            return
        st, body, outcome, parsed = await self._read_notifications()
        if parsed is not None:
            self._data.notifications = parsed
            return
        if outcome is ReadOutcome.UNSUPPORTED:
            self._notifications_leaf.unsupported()
        _LOGGER.debug(
            "[%s] DOP2 2/131 gave no notifications (HTTP %d, %d bytes)%s",
            self.fab, st, len(body),
            ", not read again" if self._notifications_leaf.stopped else "",
        )

    async def _read_notifications(
        self,
    ) -> tuple[int, bytes, ReadOutcome, Notifications | None]:
        try:
            st, body = await self.client.request(
                "GET",
                f"/Devices/{self.fab}/DOP2/2/{NOTIFICATIONS_LEAF}?idx1=0&idx2=0",
                allowed_status=(200, 403, 404, 500),
            )
        except Exception as err:  # noqa: BLE001
            st, body = 0, b""
            _LOGGER.debug("[%s] DOP2 2/131 read failed: %s", self.fab, err)
        outcome = classify_read((st, body))
        parsed = parse_notifications(body) if outcome is ReadOutcome.OK else None
        return st, body, outcome, parsed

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
        if now - self._hood_filters_last_fetch < HOOD_FILTER_REFRESH_INTERVAL:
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

    async def _maybe_refresh_dishwasher_options(self) -> None:
        """Read the programme options chosen on an old-protocol dishwasher
        (Dop1 0x8907) when they can have changed.

        Never while it is off or has no programme (Status outside 3-7): the
        options are cleared to off instead, without a request. In Status 3
        and 4 a read needs a change of (Status, ProgramID, RemainingTime)
        since the last attempt; every option changes RemainingTime. Entering
        5, 6 or 7 reads once more to latch what started, which can differ
        when Start follows a toggle within one poll. Every attempt uses up
        its trigger. Ack 2 or 5 re-arms it up to DISHWASHER_OPTIONS_RETRIES
        times. Until the first ack 1 answer every other outcome counts as a
        miss and LEAF_MAX_MISSES stop the reads; after it they keep the
        last options. A 403/404 stops the reads for this run.
        """
        if not self.dishwasher_options_supported or self._dishwasher_options_leaf.stopped:
            return
        state = self._data.state
        status = usable_status(state)
        if status is None:
            return
        selection = (status, state.get("ProgramID"), state.get("RemainingTime"))
        if status in _DISHWASHER_CHOOSING_STATUSES:
            self._dishwasher_options_in_run = False
            trigger = (
                "selection changed"
                if selection != self._dishwasher_options_tried_for
                else None
            )
        elif status in _DISHWASHER_RUN_STATUSES:
            trigger = None if self._dishwasher_options_in_run else "programme started"
            self._dishwasher_options_in_run = True
        else:
            self._data.dishwasher_options = 0
            self._dishwasher_options_tried_for = None
            self._dishwasher_options_in_run = False
            self._dishwasher_options_retry = False
            return
        if trigger is not None:
            self._dishwasher_options_retries = DISHWASHER_OPTIONS_RETRIES
        elif self._dishwasher_options_retry:
            trigger = "retry"
        else:
            return
        self._dishwasher_options_retry = False
        self._dishwasher_options_tried_for = selection
        try:
            http, body = await self.client.request(
                "POST",
                f"/Devices/{self.fab}/DOP/",
                body={"Request": build_dop1_dishwasher_selection_read_request()},
                allowed_status=(200, 400, 403, 404, 500),
            )
            ack = parse_dop1_ack(body) if http == 200 else None
            parsed = (
                parse_dop1_dishwasher_selection(dop1_response_hex(body))
                if ack == DOP1_ACK_SUCCESS
                else None
            )
        except Exception as err:  # noqa: BLE001
            self._dishwasher_options_miss(trigger, f"read failed: {err}")
            return
        if http in (403, 404):
            self._dishwasher_options_leaf.unsupported()
            self._dishwasher_options_miss(trigger, f"HTTP {http}")
            return
        if parsed is None:
            if (
                ack in (DOP1_ACK_NOT_SUCCESSFUL, DOP1_ACK_BUSY)
                and self._dishwasher_options_retries > 0
            ):
                # Busy for a few seconds after an option is toggled (#125), so
                # only a trigger that stays busy through its retries is a miss.
                self._dishwasher_options_retries -= 1
                self._dishwasher_options_retry = True
                _LOGGER.debug(
                    "[%s] Dop1 0x8907 read (%s): ack %d, retrying", self.fab, trigger, ack,
                )
                return
            self._dishwasher_options_miss(trigger, f"HTTP {http}, ack {ack}, no options")
            return
        self._dishwasher_options_leaf.answered = True
        if parsed.program_id:
            self._data.dishwasher_options = parsed.selected
            self._data.dishwasher_options_seen |= parsed.selected | parsed.selectable
        else:
            self._data.dishwasher_options = 0
        _LOGGER.debug("[%s] Dop1 0x8907 read (%s): %s", self.fab, trigger, parsed)

    def _dishwasher_options_miss(self, trigger: str, outcome: str) -> None:
        """Count a 0x8907 read without options until it has answered once;
        once the reads stop, the options are no longer known."""
        self._dishwasher_options_leaf.miss()
        if self._dishwasher_options_leaf.stopped:
            self._data.dishwasher_options = None
        _LOGGER.debug("[%s] Dop1 0x8907 read (%s): %s", self.fab, trigger, outcome)

    async def _fetch_wlan(self) -> dict[str, Any]:
        """Read `/WLAN/` once. The device exposes its current
        WiFi config + RSSI/signal-strength here (no auth needed beyond the
        usual MieleH256 — host-scoped, not device-scoped).
        """
        import json as _json
        try:
            _, raw = await self.client.request(
                "GET", "/WLAN/", allowed_status=(200,),
            )
            data = _json.loads(raw.decode("utf-8", errors="replace"))
            if isinstance(data, dict):
                # Don't keep the masked password
                data.pop("Key", None)
                _LOGGER.debug("[%s] /WLAN/ read, RSSI %s", self.fab, data.get("RSSI"))
                return data
        except Exception as err:
            _LOGGER.debug("[%s] /WLAN/ fetch failed: %s", self.fab, err)
        return {}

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
                state = {**before, **event.content}
                self._arm_programme_end_refresh(state)
                self._set_state(state)
                if self._pushed_during_poll is not None:
                    self._pushed_during_poll.update(event.content)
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
                if self.is_cm7:
                    self._push_cm7_phase(before.get("ProgramPhase"))
                merged = True
            else:
                _LOGGER.warning(
                    "[%s] push for /State had empty/non-dict Content "
                    "(content_type=%s, raw_head=%s) — entities not updated",
                    self.fab, type(event.content).__name__,
                    event.raw_plain[:200] if event.raw_plain else "<none>",
                )
        elif is_ident:
            # Not merged: Content carries the appliance's raw /Ident keys, but
            # data.ident holds _fetch_full_ident's normalised ones, and it
            # gates entities (device_type, protocol_version). Nor is it push
            # activity: it changes nothing an entity shows.
            _LOGGER.debug("[%s] push for %r ignored", self.fab, res)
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

    def _push_cm7_phase(self, old_phase: Any) -> None:
        """Empty a CM7's message list when a push leaves the message phases,
        and refresh once when one enters them: with push active the next poll,
        which reads 2/131, is up to a minute away (#121)."""
        if self._data.state.get("ProgramPhase") not in CM7_MESSAGE_PHASES:
            self._data.notifications = Notifications()
        elif old_phase not in CM7_MESSAGE_PHASES and not self._notifications_leaf.stopped:
            self.entry.async_create_background_task(
                self.hass,
                self.async_request_refresh(),
                f"{DOMAIN} {self.fab} message refresh",
            )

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
            _, raw = await self.client.request(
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
