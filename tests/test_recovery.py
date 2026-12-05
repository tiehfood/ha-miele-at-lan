"""`MissedApplianceWatcher`: set up an appliance setup missed once it is back.

Driven without Home Assistant: a fake `add` stands in for the entry's
in-place add, a fake mDNS browser replays announcements, and a fake probe
stands in for the signed `GET /Devices`.
"""

import asyncio
import itertools
import logging

import pytest

from custom_components.miele_lan import recovery as recovery_mod
from custom_components.miele_lan.recovery import (
    MAX_RETRY_GAP,
    MIN_RETRY_GAP,
    MissedApplianceWatcher,
)

GROUP = "0123456789ABCDEF"
HA_FAB = "000999000001"
MISSING = "000100000002"
OTHER = "000100000003"
ENROLLED_IP = "203.0.113.116"
MISSING_IP = "203.0.113.232"
OTHER_IP = "203.0.113.233"
SEMIPROF = "_mielesemiprof._tcp.local."


class _Info:
    def __init__(self, ip: str, group: str = GROUP, devicetype: int | None = None) -> None:
        self.properties = {b"group": group.encode()}
        if devicetype is not None:
            self.properties[b"devicetype"] = str(devicetype).encode()
        self._ip = ip

    def parsed_addresses(self) -> list[str]:
        return [self._ip]


class _FakeZeroconf:
    def __init__(self, infos: dict[str, _Info]) -> None:
        self.zeroconf = object()
        self._infos = infos

    async def async_get_service_info(self, service_type, name, timeout):
        return self._infos.get(name)


class _Browsers:
    def __init__(self) -> None:
        self.created = 0
        self.cancelled = 0


def _patch_browser(monkeypatch, names: list[str]) -> _Browsers:
    from zeroconf import ServiceStateChange

    browsers = _Browsers()

    class _Browser:
        def __init__(self, zc, service_types, handlers) -> None:
            browsers.created += 1
            for name in names:
                handlers[0](None, SEMIPROF, name, ServiceStateChange.Added)

        async def async_cancel(self) -> None:
            browsers.cancelled += 1

    monkeypatch.setattr("zeroconf.asyncio.AsyncServiceBrowser", _Browser)
    return browsers


class _Add:
    """Records each add; answers with `address` (None: the add failed)."""

    def __init__(self, address: str | None = MISSING_IP) -> None:
        self.address = address
        self.calls: list[tuple[str, list[str]]] = []
        self.gate: asyncio.Event | None = None

    async def __call__(self, fab: str, addresses: list[str]) -> str | None:
        self.calls.append((fab, list(addresses)))
        if self.gate is not None:
            await self.gate.wait()
        if isinstance(self.address, BaseException):
            raise self.address
        return self.address


def _watcher(*, add=None, probe=None, zeroconf=None, missing=(MISSING,), **kwargs) -> MissedApplianceWatcher:
    async def _no_probe(ip):
        raise AssertionError(f"unexpected probe of {ip}")

    return MissedApplianceWatcher(
        missing_fabs=set(missing),
        enrolled_ips={ENROLLED_IP},
        group_id=GROUP,
        exclude_ha_fab=HA_FAB,
        probe=probe or _no_probe,
        add=add or _Add(),
        zeroconf=zeroconf,
        create_task=lambda coro, name: asyncio.get_running_loop().create_task(coro),
        announce_debounce=0,
        **kwargs,
    )


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_push_from_missed_appliance_adds_it_once() -> None:
    add = _Add()
    watcher = _watcher(add=add)

    assert watcher.notify_push(MISSING) is True
    await _settle()
    assert watcher.notify_push(MISSING) is False  # set up now: no longer missed

    assert add.calls == [(MISSING, [])]
    assert watcher.missing_fabs == set()
    assert MISSING_IP in watcher._enrolled_ips
    await watcher.async_stop()


@pytest.mark.asyncio
async def test_push_from_unknown_fab_is_not_handled() -> None:
    add = _Add()
    watcher = _watcher(add=add)

    assert watcher.notify_push("000000000042") is False
    await _settle()

    assert add.calls == []


@pytest.mark.asyncio
async def test_push_tries_the_known_address_first_then_collected_ones() -> None:
    add = _Add(address=None)
    watcher = _watcher(
        add=add, missing=(MISSING, OTHER),
        known_addresses={MISSING: MISSING_IP, OTHER: OTHER_IP},
    )
    watcher._candidates.add("203.0.113.200")

    watcher.notify_push(MISSING)
    await _settle()

    assert add.calls == [(MISSING, [MISSING_IP, "203.0.113.200", OTHER_IP])]
    await watcher.async_stop()


@pytest.mark.asyncio
async def test_two_triggers_at_once_add_once() -> None:
    add = _Add()
    add.gate = asyncio.Event()
    watcher = _watcher(add=add)

    watcher.notify_push(MISSING)
    await _settle()
    watcher.notify_push(MISSING)
    watcher._request_add(MISSING, [MISSING_IP], "announced")
    add.gate.set()
    await _settle()

    assert add.calls == [(MISSING, [])]
    await watcher.async_stop()


@pytest.mark.asyncio
async def test_announcement_of_missed_appliance_adds_it_and_stops_watching(monkeypatch) -> None:
    name = f"Miele PG8133.{SEMIPROF}"
    browsers = _patch_browser(monkeypatch, [name])
    probed: list[str] = []

    async def _probe(ip):
        probed.append(ip)
        return [MISSING]

    add = _Add()
    watcher = _watcher(
        add=add, probe=_probe, zeroconf=_FakeZeroconf({name: _Info(MISSING_IP)}),
    )
    await watcher.async_start()
    await asyncio.sleep(0.05)

    assert probed == [MISSING_IP]
    assert add.calls == [(MISSING, [MISSING_IP])]
    assert MISSING_IP not in watcher._candidates
    assert MISSING_IP in watcher._enrolled_ips
    # Nothing is missing any more: the browser and the periodic check stop.
    assert (browsers.created, browsers.cancelled) == (1, 1)
    assert watcher._periodic is None
    await watcher.async_stop()


def test_announcements_that_cannot_be_a_missed_appliance_are_not_probed(monkeypatch) -> None:
    from custom_components.miele_lan.push_listener import DEFAULT_DEVICE_TYPE

    names = {
        "Miele WWV980._mieleathome._tcp.local.": _Info(ENROLLED_IP),
        f"Miele G7000.{SEMIPROF}": _Info("203.0.113.9", group="AAAAAAAAAAAAAAAA"),
        f"HomeAssistant {HA_FAB}.{SEMIPROF}": _Info("203.0.113.226"),
        # Another Home Assistant's push listener in the same household: not
        # our fab, but it advertises the listener's device type.
        f"HomeAssistant 000999000077.{SEMIPROF}": _Info(
            "203.0.113.227", devicetype=DEFAULT_DEVICE_TYPE,
        ),
    }
    _patch_browser(monkeypatch, list(names))
    probed: list[str] = []

    async def _probe(ip):
        probed.append(ip)
        return []

    add = _Add()

    async def _main():
        watcher = _watcher(add=add, probe=_probe, zeroconf=_FakeZeroconf(names))
        await watcher.async_start()
        await asyncio.sleep(0.05)
        await watcher.async_stop()

    asyncio.run(_main())

    assert probed == []
    assert add.calls == []


def test_periodic_check_retries_an_address_that_did_not_answer(monkeypatch) -> None:
    name = f"Miele PG8133.{SEMIPROF}"
    _patch_browser(monkeypatch, [name])
    answers = [[], [MISSING]]  # asleep on the announcement, awake later

    async def _probe(ip):
        return answers.pop(0) if answers else [MISSING]

    add = _Add()

    async def _main():
        watcher = _watcher(
            add=add, probe=_probe, zeroconf=_FakeZeroconf({name: _Info(MISSING_IP)}),
            check_interval=0.05,
        )
        await watcher.async_start()
        await asyncio.sleep(0.02)
        assert add.calls == []
        await asyncio.sleep(0.1)
        await watcher.async_stop()

    asyncio.run(_main())

    assert add.calls == [(MISSING, [MISSING_IP])]


def test_nothing_missing_starts_nothing(monkeypatch) -> None:
    def _browser(*args, **kwargs):
        raise AssertionError("no browser expected")

    monkeypatch.setattr("zeroconf.asyncio.AsyncServiceBrowser", _browser)

    async def _main():
        watcher = _watcher(missing=(), zeroconf=_FakeZeroconf({}))
        await watcher.async_start()
        assert watcher._periodic is None
        await watcher.async_stop()

    asyncio.run(_main())


def test_known_address_is_checked_without_mdns() -> None:
    """Addresses configured by hand because mDNS does not reach Home
    Assistant: no announcement will ever come, so the watcher has to check
    the address setup already knows."""
    probed: list[str] = []

    async def _probe(ip):
        probed.append(ip)
        return [MISSING]

    add = _Add()

    async def _main():
        watcher = _watcher(
            add=add, probe=_probe, zeroconf=None, check_interval=0.05,
            known_addresses={
                MISSING: MISSING_IP,
                "000100000009": "203.0.113.9",  # not missing: never probed
            },
        )
        await watcher.async_start()
        await asyncio.sleep(0.1)
        await watcher.async_stop()

    asyncio.run(_main())

    assert probed == [MISSING_IP]
    assert add.calls == [(MISSING, [MISSING_IP])]


def test_known_address_of_a_working_appliance_is_not_checked() -> None:
    add = _Add()

    async def _main():
        # _no_probe fails the test if the enrolled address is probed.
        watcher = _watcher(
            add=add, zeroconf=None, check_interval=0.02,
            known_addresses={MISSING: ENROLLED_IP},
        )
        await watcher.async_start()
        await asyncio.sleep(0.05)
        watcher.notify_push(MISSING)
        await asyncio.sleep(0)
        await watcher.async_stop()

    asyncio.run(_main())

    assert add.calls == [(MISSING, [])]


# ------------------------------------------------------------ per-fab backoff

class _Clock:
    def __init__(self, monkeypatch) -> None:
        self.now = 1000.0
        monkeypatch.setattr(recovery_mod.time, "monotonic", lambda: self.now)


async def _push_every_minute(watcher, add, clock, fab: str, attempts: int) -> list[float]:
    """Push from `fab` once a minute until `attempts` adds ran; their times."""
    times: list[float] = []
    for _ in range(3 * 24 * 60):
        before = len(add.calls)
        watcher.notify_push(fab)
        await _settle()
        if len(add.calls) > before:
            times.append(clock.now)
            if len(times) == attempts:
                return times
        clock.now += 60
    raise AssertionError("not enough adds within three days")


@pytest.mark.asyncio
async def test_a_failing_appliance_cannot_hammer_itself(monkeypatch) -> None:
    """Seen with a dryer that pushes but answers `GET /State` with 404 during
    every first refresh: each push used to reload the entry every 5 minutes,
    taking every appliance unavailable each time. Now only that appliance is
    tried again, and less often each time it fails."""
    clock = _Clock(monkeypatch)
    add = _Add(address=None)
    watcher = _watcher(add=add)

    times = await _push_every_minute(watcher, add, clock, MISSING, 10)

    gaps = [b - a for a, b in itertools.pairwise(times)]
    assert gaps == [
        MIN_RETRY_GAP, 2 * MIN_RETRY_GAP, 4 * MIN_RETRY_GAP, 8 * MIN_RETRY_GAP,
        16 * MIN_RETRY_GAP, 32 * MIN_RETRY_GAP, 64 * MIN_RETRY_GAP,
        MAX_RETRY_GAP, MAX_RETRY_GAP,
    ]
    assert watcher.missing_fabs == {MISSING}


@pytest.mark.asyncio
async def test_an_add_that_raises_backs_off_like_a_failed_one(monkeypatch) -> None:
    clock = _Clock(monkeypatch)
    add = _Add(address=RuntimeError("broken"))
    watcher = _watcher(add=add)

    times = await _push_every_minute(watcher, add, clock, MISSING, 2)

    assert times[1] - times[0] == MIN_RETRY_GAP


@pytest.mark.asyncio
async def test_a_failing_appliance_does_not_hold_back_another(monkeypatch) -> None:
    clock = _Clock(monkeypatch)

    class _AddOnlyOther(_Add):
        async def __call__(self, fab, addresses):
            self.calls.append((fab, list(addresses)))
            return OTHER_IP if fab == OTHER else None

    add = _AddOnlyOther()
    watcher = _watcher(add=add, missing=(MISSING, OTHER))

    watcher.notify_push(MISSING)
    await _settle()
    clock.now += 60
    watcher.notify_push(MISSING)  # inside MISSING's gap: not tried
    watcher.notify_push(OTHER)
    await _settle()

    assert [fab for fab, _ in add.calls] == [MISSING, OTHER]
    assert watcher.missing_fabs == {MISSING}
    await watcher.async_stop()


@pytest.mark.asyncio
async def test_the_probe_skips_appliances_waiting_out_their_gap(monkeypatch) -> None:
    """Probing costs a signed request to an appliance that just failed; with
    every missed appliance inside its gap there is nothing to probe for."""
    _Clock(monkeypatch)
    probed: list[str] = []

    async def _probe(ip):
        probed.append(ip)
        return [MISSING]

    add = _Add(address=None)
    watcher = _watcher(add=add, probe=_probe, known_addresses={MISSING: MISSING_IP})

    await watcher._check_candidates()
    await _settle()
    await watcher._check_candidates()
    await _settle()

    assert probed == [MISSING_IP]
    assert add.calls == [(MISSING, [MISSING_IP])]


@pytest.mark.asyncio
async def test_success_after_failures_ends_the_backoff(monkeypatch) -> None:
    clock = _Clock(monkeypatch)
    add = _Add(address=None)
    watcher = _watcher(add=add)

    await _push_every_minute(watcher, add, clock, MISSING, 2)
    add.address = MISSING_IP
    clock.now += 2 * MIN_RETRY_GAP
    watcher.notify_push(MISSING)
    await _settle()

    assert len(add.calls) == 3
    assert watcher.missing_fabs == set()
    assert watcher._gap == {} and watcher._retry_at == {}


# ------------------------------------------------------------ stop and logging

@pytest.mark.asyncio
async def test_stop_cancels_an_add_in_flight_and_starts_no_more() -> None:
    cancelled = asyncio.Event()

    class _BlockingAdd(_Add):
        async def __call__(self, fab, addresses):
            self.calls.append((fab, list(addresses)))
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

    add = _BlockingAdd()
    watcher = _watcher(add=add)
    watcher.notify_push(MISSING)
    await _settle()

    await watcher.async_stop()

    assert cancelled.is_set()
    assert watcher._adding == {}
    assert watcher.notify_push(MISSING) is True
    await _settle()
    assert len(add.calls) == 1
    assert watcher.missing_fabs == {MISSING}


@pytest.mark.asyncio
async def test_failures_log_at_debug_and_a_success_once_at_info(monkeypatch, caplog) -> None:
    clock = _Clock(monkeypatch)
    caplog.set_level(logging.DEBUG, logger=recovery_mod.__name__)

    async def _probe(ip):
        raise OSError("no route")

    add = _Add(address=None)
    watcher = _watcher(add=add, probe=_probe, known_addresses={OTHER: OTHER_IP}, missing=(MISSING, OTHER))
    await watcher._check_candidates()
    watcher.notify_push(MISSING)
    await _settle()
    clock.now += MIN_RETRY_GAP
    add.address = MISSING_IP
    watcher.notify_push(MISSING)
    await _settle()

    above_debug = [
        (r.levelno, r.getMessage()) for r in caplog.records
        if r.name == recovery_mod.__name__ and r.levelno > logging.DEBUG
    ]
    assert above_debug == [
        (logging.INFO, f"missed appliance {MISSING} is reachable at {MISSING_IP} and now set up"),
    ]
    await watcher.async_stop()
