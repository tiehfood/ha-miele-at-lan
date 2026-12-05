"""Sleep-vs-unsupported handling for the DOP2 2/1585 (device context) poll.

Regression tests for the wake-and-retry path added with the dishwasher
consumable sensors: a sleeping XKM answers HTTP 500 (empty body) to
every DOP2 read, and latching *that* as "unsupported" would permanently
hide AutoDos/salt/rinse-aid entities on an appliance that happened to
be in deep standby at HA startup. Only the first full read wakes; a
later sleeping 500 is skipped like a washer's, and once the leaf has
answered a dishwasher that /State shows off is not read at all.

Coordinator is constructed standalone (no HA imports): a minimal stub
client reports scripted statuses, and the real
`_maybe_refresh_device_context` runs against it.
"""

import asyncio
import importlib.util
import time
from typing import Any
from unittest.mock import AsyncMock

import pytest

import custom_components.miele_lan.coordinator as coordinator_mod
from custom_components.miele_lan.api import ActionRejectedError
from custom_components.miele_lan.const import MieleAppliance
from homeassistant.exceptions import HomeAssistantError
from custom_components.miele_lan.coordinator import DEVICE_CONTEXT_MAX_MISS_CYCLES
from tests.support import fixture_bytes

LEAF_URL_BODY = (200, fixture_bytes("g7655_dop2_1585.hex"))
ERROR_500 = (500, b'{"Error": 20660}')
RUNNING = {"Status": 5}


class _StubRaw:
    """Answers in turn: 200 with the G7655 leaf, another int with an empty
    body, a (status, body) tuple as given, an exception type raised."""

    def __init__(self, statuses: list[Any]) -> None:
        self._statuses = list(statuses)
        self.calls = 0

    async def request(self, method: str, resource: str, **kwargs: Any):
        self.calls += 1
        status = self._statuses.pop(0)
        if isinstance(status, type):
            raise status()
        if isinstance(status, tuple):
            return status
        if status == 200:
            return LEAF_URL_BODY
        return (status, b"")


class _StubClient:
    def __init__(self, statuses: list[int]) -> None:
        self.transport = _StubRaw(statuses)
        self.wake = AsyncMock(return_value={})

    async def request(self, method: str, resource: str, **kwargs: Any):
        return await self.transport.request(method, resource, **kwargs)

    def set_statuses(self, statuses: list[Any]) -> None:
        self.transport._statuses = list(statuses)
        self.transport.calls = 0


def _make_coordinator(statuses: list[int], device_type: MieleAppliance) -> Any:
    """Build a coordinator-shaped object without running DataUpdateCoordinator.__init__."""
    coord = coordinator_mod.MieleLanCoordinator.__new__(  # type: ignore[misc]
        coordinator_mod.MieleLanCoordinator
    )
    coord.client = _StubClient(statuses)  # type: ignore[assignment]
    coord.fab = "000106908768"
    # device_type is a read-only property derived from ident (self._data).
    coord._data = coordinator_mod.MieleLanData()
    coord._data.ident = {"device_type": int(device_type)}
    coord._data.state = dict(RUNNING)
    coord._device_context_unsupported = False
    coord._device_context_last_fetch = float("-inf")  # fresh runners: monotonic() starts ~0
    coord._device_context_miss_cycles = 0
    coord._device_context_answered = False
    coord._device_context_fresh = False
    coord._device_context_tried = False
    return coord


def _reset_throttle(coord: Any) -> None:
    coord._device_context_last_fetch = float("-inf")  # fresh runners: monotonic() starts ~0


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """The wake path sleeps ~3s against a live XKM; tests must not."""
    async def _instant(_delay: float) -> None:  # pragma: no cover - trivial
        return None

    monkeypatch.setattr(coordinator_mod.asyncio, "sleep", _instant)


async def _run(coord: Any) -> None:
    # 1585 was already fetched once at patch time... no: throttle only
    # applies to the timestamp, which _reset_throttle clears.
    t0 = time.monotonic()
    await coord._maybe_refresh_device_context()
    assert time.monotonic() - t0 < 10


def test_sleep_500_does_not_latch_unsupported() -> None:
    coord = _make_coordinator([500], MieleAppliance.DISHWASHER)
    coord.client.set_statuses([500])
    asyncio.run(_run(coord))
    assert coord._device_context_unsupported is False


def test_sleep_500_wakes_and_retries() -> None:
    coord = _make_coordinator([500], MieleAppliance.DISHWASHER)
    coord.client.set_statuses([500, 200])
    asyncio.run(_run(coord))
    assert coord.client.transport.calls == 2
    # device context decoded from the retried read
    assert coord._data.device_context.get("salt_percent") == 77


def test_404_latches_unsupported() -> None:
    coord = _make_coordinator([500], MieleAppliance.DISHWASHER)
    coord.client.set_statuses([404])
    asyncio.run(_run(coord))
    assert coord._device_context_unsupported is True


def test_still_500_after_wake_stays_transient() -> None:
    coord = _make_coordinator([500], MieleAppliance.DISHWASHER)
    coord.client.set_statuses([500, 500])
    asyncio.run(_run(coord))
    assert coord._device_context_unsupported is False
    assert coord._device_context_miss_cycles == 1
    assert coord.client.transport.calls == 2


def test_miss_cycles_latch_after_three_without_200() -> None:
    """PR-review bound: 3 consecutive cycles ending without a 200 latch the leaf."""
    # Cycle 1: 500 -> wake -> still 500. Cycles 2 and 3: a 500 with a body.
    coord = _make_coordinator([500], MieleAppliance.DISHWASHER)
    coord.client.set_statuses([500, 500])
    asyncio.run(_run(coord))
    coord.client.set_statuses([ERROR_500])
    _reset_throttle(coord)
    asyncio.run(_run(coord))
    assert coord._device_context_unsupported is False
    coord.client.set_statuses([ERROR_500])
    _reset_throttle(coord)
    asyncio.run(_run(coord))
    assert coord._device_context_unsupported is True
    coord.client.wake.assert_awaited_once()


def test_miss_latch_clears_cached_device_context() -> None:
    """Latch must not leave frozen stale levels behind (review note)."""
    coord = _make_coordinator([200], MieleAppliance.DISHWASHER)
    coord.client.set_statuses([200])
    asyncio.run(_run(coord))
    assert coord._data.device_context.get("salt_percent") == 77
    # Already 2 seeded misses; one more miss cycle latches + clears.
    coord._device_context_miss_cycles = 2
    coord.client.set_statuses([ERROR_500])
    _reset_throttle(coord)
    asyncio.run(_run(coord))
    assert coord._device_context_unsupported is True
    assert coord._data.device_context == {}


def test_404_latch_clears_cached_device_context() -> None:
    coord = _make_coordinator([200], MieleAppliance.DISHWASHER)
    coord.client.set_statuses([200])
    asyncio.run(_run(coord))
    assert coord._data.device_context
    coord.client.set_statuses([404])
    _reset_throttle(coord)
    asyncio.run(_run(coord))
    assert coord._device_context_unsupported is True
    assert coord._data.device_context == {}


def test_first_and_second_miss_never_latch() -> None:
    coord = _make_coordinator([500], MieleAppliance.DISHWASHER)
    coord.client.set_statuses([500, 500])
    asyncio.run(_run(coord))
    assert coord._device_context_unsupported is False
    coord.client.set_statuses([ERROR_500])
    _reset_throttle(coord)
    asyncio.run(_run(coord))
    assert coord._device_context_unsupported is False


def test_200_resets_the_miss_counter() -> None:
    coord = _make_coordinator([500], MieleAppliance.DISHWASHER)
    coord.client.set_statuses([500, 500])
    asyncio.run(_run(coord))  # miss 1
    coord.client.set_statuses([ERROR_500])
    _reset_throttle(coord)
    asyncio.run(_run(coord))  # miss 2
    assert coord._device_context_miss_cycles == 2
    # A 200 on one cycle clears the streak entirely…
    coord.client.set_statuses([200])
    _reset_throttle(coord)
    asyncio.run(_run(coord))
    assert coord._device_context_miss_cycles == 0
    assert coord._device_context_unsupported is False
    # …so two further misses (not one) are needed to latch.
    coord.client.set_statuses([ERROR_500])
    _reset_throttle(coord)
    asyncio.run(_run(coord))
    coord.client.set_statuses([ERROR_500])
    _reset_throttle(coord)
    asyncio.run(_run(coord))
    assert coord._device_context_unsupported is False
    coord.client.set_statuses([ERROR_500])
    _reset_throttle(coord)
    asyncio.run(_run(coord))
    assert coord._device_context_unsupported is True


def test_wake_failure_counts_as_a_miss() -> None:
    coord = _make_coordinator([500], MieleAppliance.DISHWASHER)
    coord.client.wake = AsyncMock(side_effect=RuntimeError("no route"))
    coord.client.set_statuses([500])
    asyncio.run(_run(coord))
    assert coord._device_context_miss_cycles == 1
    assert coord._device_context_unsupported is False


def test_fetch_failure_counts_as_a_miss() -> None:
    """A timeout on the first read is a cycle that ended without a 200."""

    class _BoomRaw(_StubRaw):
        async def request(self, method: str, resource: str, **kwargs: Any):
            raise TimeoutError()

    coord = _make_coordinator([500], MieleAppliance.DISHWASHER)
    coord.client.transport = _BoomRaw([])  # type: ignore[assignment]
    coord.client.transport.calls = 0
    asyncio.run(_run(coord))
    assert coord._device_context_miss_cycles == 1
    assert coord._device_context_unsupported is False


def test_non_dw_family_never_polls() -> None:
    coord = _make_coordinator([500], MieleAppliance.OVEN)
    coord.client.set_statuses([500, 200])
    asyncio.run(_run(coord))
    assert coord.client.transport.calls == 0


def test_laundry_family_still_polls() -> None:
    """Gate extension must not regress the original TwinDos consumers."""
    coord = _make_coordinator([500], MieleAppliance.WASHING_MACHINE)
    coord.client.set_statuses([200])
    asyncio.run(_run(coord))
    assert coord.client.transport.calls == 1
    assert coord._data.device_context.get("dos_containers") is not None

@pytest.mark.parametrize(
    "device_type",
    [MieleAppliance.TUMBLE_DRYER, MieleAppliance.WASHING_MACHINE],
)
def test_sleeping_laundry_appliance_is_not_woken(device_type: MieleAppliance) -> None:
    """Waking a washer or dryer switches it on (#65); skip the cycle instead."""
    coord = _make_coordinator([500], device_type)
    coord.client.set_statuses([500])
    asyncio.run(_run(coord))
    coord.client.wake.assert_not_awaited()
    assert coord.client.transport.calls == 1
    assert coord._device_context_miss_cycles == 0
    assert coord._device_context_unsupported is False


def test_laundry_sleep_ends_a_streak_of_fetch_failures() -> None:
    """Isolated timeouts weeks apart must not add up to a latch (#70)."""

    class _BoomRaw(_StubRaw):
        async def request(self, method: str, resource: str, **kwargs: Any):
            raise TimeoutError()

    coord = _make_coordinator([], MieleAppliance.TUMBLE_DRYER)
    sleeping = coord.client.transport
    for _ in range(DEVICE_CONTEXT_MAX_MISS_CYCLES):
        coord.client.transport = _BoomRaw([])  # type: ignore[assignment]
        _reset_throttle(coord)
        asyncio.run(_run(coord))
        assert coord._device_context_miss_cycles == 1
        coord.client.transport = sleeping
        coord.client.set_statuses([500])
        _reset_throttle(coord)
        asyncio.run(_run(coord))
        assert coord._device_context_miss_cycles == 0
    assert coord._device_context_unsupported is False


def test_wake_answered_with_failure_still_retries() -> None:
    """A wake the appliance answers with a `Failure` entry is ignored, like the app does."""
    coord = _make_coordinator([500], MieleAppliance.DISHWASHER)
    coord.client.set_statuses([500, 200])
    coord.client.wake = AsyncMock(side_effect=ActionRejectedError("DeviceAction was rejected"))
    asyncio.run(_run(coord))
    assert coord.client.transport.calls == 2
    assert coord._data.device_context.get("salt_percent") == 77
    assert coord._device_context_miss_cycles == 0


def test_wake_connection_error_counts_a_miss() -> None:
    coord = _make_coordinator([500], MieleAppliance.DISHWASHER)
    coord.client.set_statuses([500])
    coord.client.wake = AsyncMock(side_effect=HomeAssistantError("Could not connect to the appliance."))
    asyncio.run(_run(coord))
    assert coord.client.transport.calls == 1
    assert coord._device_context_miss_cycles == 1


def _record_sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []

    async def _record(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(coordinator_mod.asyncio, "sleep", _record)
    return sleeps


@pytest.mark.parametrize(
    ("wake", "first_cycle"),
    [
        (AsyncMock(return_value={}), [500, 200]),
        (AsyncMock(return_value={}), [500, 500]),
        (AsyncMock(side_effect=ActionRejectedError("DeviceAction was rejected")), [500, 500]),
        (AsyncMock(side_effect=HomeAssistantError("Could not connect")), [500]),
    ],
    ids=["answered", "still_500", "rejected", "failed"],
)
def test_only_the_first_full_read_wakes(
    monkeypatch: pytest.MonkeyPatch, wake: AsyncMock, first_cycle: list[int]
) -> None:
    sleeps = _record_sleeps(monkeypatch)
    coord = _make_coordinator([], MieleAppliance.DISHWASHER)
    coord.client.wake = wake
    coord.client.set_statuses(first_cycle)
    asyncio.run(_run(coord))
    sleeps.clear()
    for _ in range(5):
        coord.client.set_statuses([500])
        _reset_throttle(coord)
        asyncio.run(_run(coord))
        assert coord.client.transport.calls == 1
    wake.assert_awaited_once()
    assert sleeps == []
    assert coord._device_context_miss_cycles == 0
    assert coord._device_context_unsupported is False


def test_first_read_answering_200_never_wakes() -> None:
    coord = _make_coordinator([], MieleAppliance.DISHWASHER)
    coord.client.set_statuses([200])
    asyncio.run(_run(coord))
    coord.client.set_statuses([500])
    _reset_throttle(coord)
    asyncio.run(_run(coord))
    coord.client.wake.assert_not_awaited()


def test_later_sleeping_500_ends_a_miss_streak() -> None:
    coord = _make_coordinator([], MieleAppliance.DISHWASHER)
    coord.client.set_statuses([TimeoutError])
    asyncio.run(_run(coord))
    coord.client.set_statuses([ERROR_500])
    _reset_throttle(coord)
    asyncio.run(_run(coord))
    assert coord._device_context_miss_cycles == 2
    coord.client.set_statuses([500])
    _reset_throttle(coord)
    asyncio.run(_run(coord))
    assert coord._device_context_miss_cycles == 0
    coord.client.wake.assert_not_awaited()


@pytest.mark.parametrize(
    "failure",
    [ERROR_500, TimeoutError, ConnectionError],
    ids=["500_with_body", "timeout", "connection_error"],
)
def test_later_failures_still_count_and_latch(failure: Any) -> None:
    coord = _make_coordinator([], MieleAppliance.DISHWASHER)
    coord.client.set_statuses([200])
    asyncio.run(_run(coord))
    for miss in range(1, DEVICE_CONTEXT_MAX_MISS_CYCLES + 1):
        assert coord._device_context_unsupported is False
        coord.client.set_statuses([failure])
        _reset_throttle(coord)
        asyncio.run(_run(coord))
        assert coord._device_context_miss_cycles == miss
    assert coord._device_context_unsupported is True
    assert coord._data.device_context == {}
    coord.client.wake.assert_not_awaited()


@pytest.mark.parametrize("status", [403, 404])
def test_later_403_404_latch_at_once(status: int) -> None:
    coord = _make_coordinator([], MieleAppliance.DISHWASHER)
    coord.client.set_statuses([200])
    asyncio.run(_run(coord))
    coord.client.set_statuses([status])
    _reset_throttle(coord)
    asyncio.run(_run(coord))
    assert coord._device_context_unsupported is True
    assert coord._data.device_context == {}


OFF_STATES = [{"Status": 1}, {"Status": 0}, {}]


@pytest.mark.parametrize("state", OFF_STATES, ids=["off", "reserved", "missing"])
def test_answered_dishwasher_is_not_read_while_off(state: dict[str, Any]) -> None:
    coord = _make_coordinator([], MieleAppliance.DISHWASHER)
    coord.client.set_statuses([200])
    asyncio.run(_run(coord))
    coord._data.state = state
    coord.client.set_statuses([])
    asyncio.run(_run(coord))  # quick read due
    _reset_throttle(coord)
    asyncio.run(_run(coord))  # full read due
    assert coord.client.transport.calls == 0
    assert coord._device_context_last_fetch == float("-inf")
    assert coord._data.device_context.get("salt_percent") == 77


@pytest.mark.parametrize("state", OFF_STATES, ids=["off", "reserved", "missing"])
def test_first_poll_on_again_does_the_full_read(
    monkeypatch: pytest.MonkeyPatch, state: dict[str, Any]
) -> None:
    now = [1000.0]
    monkeypatch.setattr(coordinator_mod.time, "monotonic", lambda: now[0])
    coord = _make_coordinator([], MieleAppliance.DISHWASHER)
    coord.client.set_statuses([200])
    asyncio.run(coord._maybe_refresh_device_context())
    coord._data.state = state
    for _ in range(20):
        now[0] += 60
        asyncio.run(coord._maybe_refresh_device_context())
    assert coord.client.transport.calls == 1
    coord._data.state = dict(RUNNING)
    coord.client.set_statuses([TimeoutError])
    now[0] += 60
    asyncio.run(coord._maybe_refresh_device_context())
    # Only the full read counts a miss; a quick read would not.
    assert coord._device_context_last_fetch == now[0]
    assert coord._device_context_miss_cycles == 1


@pytest.mark.parametrize("state", OFF_STATES, ids=["off", "reserved", "missing"])
def test_status_does_not_gate_before_the_leaf_answered(state: dict[str, Any]) -> None:
    """An EK037 that times out still latches after three slow-cadence misses."""
    coord = _make_coordinator([], MieleAppliance.DISHWASHER)
    coord._data.state = state
    for _ in range(DEVICE_CONTEXT_MAX_MISS_CYCLES):
        coord.client.set_statuses([TimeoutError])
        _reset_throttle(coord)
        asyncio.run(_run(coord))
    assert coord._device_context_unsupported is True


def test_laundry_is_read_while_off() -> None:
    coord = _make_coordinator([], MieleAppliance.WASHING_MACHINE)
    coord.client.set_statuses([200])
    asyncio.run(_run(coord))
    coord._data.state = {"Status": 1}
    coord.client.set_statuses([200])
    _reset_throttle(coord)
    asyncio.run(_run(coord))
    assert coord.client.transport.calls == 1
