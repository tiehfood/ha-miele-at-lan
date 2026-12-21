"""An appliance setup missed is added in place once it is back, not by a reload.

`_setup_cloud` runs with a real MissedApplianceWatcher, real coordinators and
real MieleLanClients whose aiohttp sessions are FakeSessions, so every
request is recorded with the address it went to. Enrollment is the real
`enroll_device`; only the mDNS browse, the push listener, the stale-slot
sweep and the parts of Home Assistant that need a running instance are
faked. The platforms are forwarded for real and record what they add.
"""
from __future__ import annotations

import asyncio
import functools
import importlib
import inspect
import json
import logging
from types import MappingProxyType, SimpleNamespace

import pytest
import pytest_asyncio
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send

import custom_components.miele_lan as miele_lan
from custom_components.miele_lan.enrollment_report import issue_id
from custom_components.miele_lan import PLATFORMS, MieleLanRuntimeData
from custom_components.miele_lan import coordinator as coordinator_mod
from custom_components.miele_lan import recovery as recovery_mod
from custom_components.miele_lan import sensor as sensor_mod
from custom_components.miele_lan.api import MieleLanClient
from custom_components.miele_lan.const import DATA_ENROLLED_HOSTS, MieleAppliance
from custom_components.miele_lan.coordinator import MieleLanCoordinator, MieleLanData
from custom_components.miele_lan.entity import appliance_added_signal
from custom_components.miele_lan.push_listener import PushEvent
from custom_components.miele_lan.recovery import MissedApplianceWatcher
from custom_components.miele_lan import transport
from tests import test_entity_snapshot as snapshot
from tests.support import FakeSession, WireRequest, attach_wire, fake_entry, new_hass, run_unloads

GROUP_ID = "00" * 8
GROUP_KEY = "11" * 64
HA_FAB = "000999000001"
GOOD = "000000000001"
MISSED = "000000000002"
GOOD_IP = "203.0.113.1"
MISSED_IP = "203.0.113.2"
SEMIPROF = "_mielesemiprof._tcp.local."
DATE = "Thu, 01 Jan 2026 12:00:00 GMT"
ANNOUNCED = f"Miele G7655.{SEMIPROF}"


def _host(request: WireRequest) -> str:
    return request.url.split("://", 1)[1].split("/", 1)[0]


class _Wire:
    """One FakeSession per client (a client closes its own), one log."""

    def __init__(self) -> None:
        self.appliances = {GOOD_IP: GOOD, MISSED_IP: MISSED}
        self.state_status = {GOOD: 200, MISSED: 200}
        self.ident = {GOOD: True, MISSED: True}
        self.requests: list[WireRequest] = []
        self.sessions: dict[str, list[FakeSession]] = {}

    def respond(self, request: WireRequest) -> tuple[int, bytes]:
        fab = self.appliances.get(_host(request))
        if fab is None:
            return 404, b""
        path, method = request.path, request.method
        if (method, path) == ("GET", "/Devices/"):
            return 200, json.dumps({fab: {}}).encode()
        if (method, path) == ("GET", f"/Devices/{fab}/State"):
            return self.state_status[fab], json.dumps({"Status": 1}).encode()
        if (method, path) == ("GET", f"/Devices/{fab}/Ident"):
            ident = {
                "DeviceType": int(MieleAppliance.DISHWASHER),
                "ProtocolVersion": 4,
                "DeviceIdentLabel": {"TechType": "G7655", "FabNumber": fab},
            } if self.ident[fab] else {}
            return 200, json.dumps(ident).encode()
        if (method, path) == ("GET", "/WLAN/"):
            return 200, json.dumps({"RSSI": -60}).encode()
        if method == "PUT" and path.startswith(f"/Devices/{fab}/SuperVision/"):
            return 204, b""
        if (method, path) == ("POST", "/Subscriptions"):
            return 201, b""
        return 404, b""

    def session(self, host: str) -> FakeSession:
        session = FakeSession(self.respond)
        session.requests = self.requests
        self.sessions.setdefault(host, []).append(session)
        return session

    def since(self, mark: int) -> list[WireRequest]:
        return self.requests[mark:]


class _Listener:
    hostname = "Miele-fake.local."

    def __init__(self, *, on_push, is_known_peer=None, **kwargs) -> None:
        self.on_push = on_push
        self.is_known_peer = is_known_peer

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None


class _ConfigEntries:
    def __init__(self, harness: "_Harness") -> None:
        self._harness = harness
        self.reloads: list[str] = []

    async def async_forward_entry_setups(self, entry, platforms) -> None:
        for platform in platforms:
            module = importlib.import_module(f"custom_components.miele_lan.{platform.value}")

            def add(entities, update_before_add=False, _platform=platform.value):
                self._harness.added.extend((_platform, e) for e in entities)

            await module.async_setup_entry(self._harness.hass, entry, add)

    async def async_unload_platforms(self, entry, platforms) -> bool:
        adding = self._harness.wire.sessions.get(MISSED_IP, [])
        self._harness.events.append(
            ("unload platforms", "add released" if all(s.closed for s in adding) else "add open")
        )
        return True

    def async_loaded_entries(self, domain: str) -> list:
        return [object()]

    def async_schedule_reload(self, entry_id: str) -> None:
        self.reloads.append(entry_id)

    async def async_reload(self, entry_id: str) -> bool:
        self.reloads.append(entry_id)
        return True


class _Harness:
    def __init__(self, monkeypatch, hass: HomeAssistant, *, options: dict | None = None) -> None:
        self.hass = hass
        self.wire = _Wire()
        self.added: list[tuple[str, object]] = []
        self.events: list[tuple[str, str]] = []
        self.browses: list[list[dict]] = []
        self.browse_finds: list[dict] = []
        self.enrolls: list[tuple[str, str]] = []
        self.enroll_gate: asyncio.Event | None = None
        self.sweeps: list[dict] = []
        self.deleted_issues: list[str] = []
        self.listener: _Listener | None = None
        self.unloads: list = []
        self.background: list[asyncio.Task] = []
        self.browser_handlers: list = []
        self.browser_cancelled = 0
        harness = self

        hass.config_entries = _ConfigEntries(self)

        real_from_hex = MieleLanClient.from_hex.__func__

        def _from_hex(cls, *args, **kwargs):
            client = real_from_hex(cls, *args, **kwargs)
            return attach_wire(client, harness.wire.session(client.host))

        async def _shared_zc(hass):
            return harness.zc

        async def _browse(**kwargs):
            if not harness.browses:
                harness.browses.append([])
                return [{"fabNr": GOOD, "deviceType": 7, "host": GOOD_IP}]
            harness.browses.append(list(harness.browse_finds))
            return list(harness.browse_finds)

        real_enroll = miele_lan.enroll_device

        async def _enroll_device(**kwargs):
            harness.enrolls.append((kwargs["fab"], kwargs["host_ip"]))
            if harness.enroll_gate is not None:
                await harness.enroll_gate.wait()
            return await real_enroll(**kwargs)

        async def _sweep(**kwargs):
            harness.sweeps.append(kwargs)
            return 0

        async def _no_other_households(**kwargs):
            return set()

        def _listener(**kwargs):
            harness.listener = _Listener(**kwargs)
            return harness.listener

        class _Browser:
            def __init__(self, zc, service_types, handlers) -> None:
                harness.browser_handlers.extend(handlers)

            async def async_cancel(self) -> None:
                harness.browser_cancelled += 1

        class _Zeroconf:
            zeroconf = object()

            async def async_get_service_info(self, service_type, name, timeout):
                return SimpleNamespace(
                    properties={b"group": GROUP_ID.encode()},
                    parsed_addresses=lambda: [MISSED_IP],
                )

        self.zc = _Zeroconf()
        monkeypatch.setattr(transport, "http_date", lambda: DATE)
        monkeypatch.setattr("zeroconf.asyncio.AsyncServiceBrowser", _Browser)
        monkeypatch.setattr(MieleLanClient, "from_hex", classmethod(_from_hex))
        monkeypatch.setattr(miele_lan, "detect_lan_ip", lambda target: "203.0.113.226")
        monkeypatch.setattr(miele_lan, "detect_lan_ip_toward", lambda ips: None)
        monkeypatch.setattr(miele_lan.ha_zeroconf, "async_get_async_instance", _shared_zc)
        monkeypatch.setattr(miele_lan, "mdns_discover_household", _browse)
        monkeypatch.setattr(miele_lan, "mdns_household_ids", _no_other_households)
        monkeypatch.setattr(miele_lan, "enroll_device", _enroll_device)
        monkeypatch.setattr(miele_lan, "cleanup_stale_subscriptions", _sweep)
        monkeypatch.setattr(miele_lan, "MielePushListener", _listener)
        monkeypatch.setattr(
            miele_lan, "async_get_clientsession", lambda hass: harness.wire.session("enrollment")
        )
        monkeypatch.setattr(
            miele_lan, "MissedApplianceWatcher",
            functools.partial(MissedApplianceWatcher, announce_debounce=0),
        )
        monkeypatch.setattr(miele_lan.ir, "async_create_issue", lambda *a, **k: None)
        monkeypatch.setattr(
            miele_lan.ir, "async_delete_issue",
            lambda hass, domain, issue_id: harness.deleted_issues.append(issue_id),
        )
        monkeypatch.setattr(miele_lan, "registered_appliance_name", lambda hass, entry_id, fab: None)
        # A short ident retry: the add waits for it before telling the platforms.
        real_ensure = MieleLanCoordinator.async_ensure_ident_ready
        monkeypatch.setattr(
            MieleLanCoordinator, "async_ensure_ident_ready",
            lambda self: real_ensure(self, attempts=1, delay=0),
        )

        self.entry = fake_entry("entry1", self.unloads)
        self.entry.data = {
            "flow_kind": "cloud",
            "group_id": GROUP_ID,
            "group_key": GROUP_KEY,
            "devices": [{"fabNr": GOOD, "deviceType": 7}, {"fabNr": MISSED, "deviceType": 7}],
            "ha_fab": HA_FAB,
        }
        self.entry.options = MappingProxyType(options or {})
        self.entry.state = ConfigEntryState.SETUP_IN_PROGRESS
        self.entry.add_update_listener = lambda cb: (lambda: None)
        self.entry.async_create_background_task = self._background

    def _background(self, hass, coro, name):
        task = asyncio.get_running_loop().create_task(coro)
        self.background.append(task)
        return task

    async def setup(self) -> MieleLanRuntimeData:
        self.wire.appliances.pop(MISSED_IP)  # off while Home Assistant starts
        assert await miele_lan._setup_cloud(self.hass, self.entry) is True
        self.entry.state = ConfigEntryState.LOADED
        self.wire.appliances[MISSED_IP] = MISSED
        await self.settle()
        return self.entry.runtime_data

    async def settle(self) -> None:
        for _ in range(20):
            await asyncio.sleep(0)

    async def push(self, fab: str) -> None:
        await self.listener.on_push(PushEvent(
            peer_fab=fab, resource="/State/", content={"Status": 1},
            host_name=None, raw_plain="",
        ))
        await self.settle()

    async def announce(self) -> None:
        from zeroconf import ServiceStateChange

        for handler in self.browser_handlers:
            handler(None, SEMIPROF, ANNOUNCED, ServiceStateChange.Added)
        await self.settle()

    def unique_ids(self, fab: str) -> list[str]:
        return [e.unique_id for _, e in self.added if e.unique_id.startswith(f"{fab}_")]

    async def close(self) -> None:
        await miele_lan._async_teardown(self.entry.runtime_data)
        await asyncio.gather(*self.background, return_exceptions=True)
        for unsub in self.unloads:
            if inspect.isawaitable(result := unsub()):
                await result


@pytest_asyncio.fixture
async def harness(monkeypatch, tmp_path):
    hass = new_hass(tmp_path)
    built: list[_Harness] = []

    def build(**kwargs) -> _Harness:
        built.append(_Harness(monkeypatch, hass, **kwargs))
        return built[-1]

    yield build
    for h in built:
        await h.close()


# --- adding in place ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_push_from_a_missed_appliance_adds_it_without_a_reload(harness, caplog) -> None:
    """No known address: the push leads to one browse, which finds it."""
    h = harness()
    runtime = await h.setup()
    caplog.set_level(logging.DEBUG)
    good = runtime.coordinators[GOOD]
    good_client = runtime.clients[0]
    assert set(runtime.coordinators) == {GOOD}
    assert not h.listener.is_known_peer(MISSED)
    assert h.unique_ids(MISSED) == []
    h.browse_finds = [{"fabNr": MISSED, "deviceType": 7, "host": MISSED_IP}]
    mark = len(h.wire.requests)

    # Outside the entry's setup: whatever entry the context names, the
    # coordinator is bound to this one.
    token = config_entries.current_entry.set(SimpleNamespace(entry_id="another"))
    try:
        await h.push(MISSED)
    finally:
        config_entries.current_entry.reset(token)

    assert h.hass.config_entries.reloads == []
    assert list(runtime.coordinators) == [GOOD, MISSED]
    # Its pushes are counted from now on: the listener asks the live dict.
    assert h.listener.is_known_peer(MISSED) and h.listener.is_known_peer(GOOD)
    assert runtime.coordinators[GOOD] is good
    assert runtime.clients[0] is good_client
    assert runtime.clients[1].host == MISSED_IP
    added = runtime.coordinators[MISSED]
    assert added.config_entry is h.entry
    assert added.ident_ready
    assert added.async_shutdown in h.unloads
    assert h.enrolls == [(MISSED, MISSED_IP)]
    assert len(h.browses) == 2
    assert {_host(r) for r in h.wire.since(mark)} == {MISSED_IP}
    # Enrolled with push: the SuperVision PUT, then the Subscriptions POSTs.
    assert [r.method for r in h.wire.since(mark)][:2] == ["GET", "PUT"]
    assert any(r.method == "POST" for r in h.wire.since(mark))
    ids = h.unique_ids(MISSED)
    assert ids and len(ids) == len(set(ids))
    assert issue_id("entry1", MISSED) in h.deleted_issues
    assert h.hass.data[DATA_ENROLLED_HOSTS]["entry1"][MISSED] == MISSED_IP
    assert [(s["fab"], s["host_ip"], s["remove_ours"]) for s in h.sweeps] == [
        (GOOD, GOOD_IP, False), (MISSED, MISSED_IP, False),
    ]
    watcher = runtime.recovery
    assert watcher.missing_fabs == set()
    assert MISSED_IP in watcher._enrolled_ips
    assert h.browser_cancelled == 1 and watcher._periodic is None
    assert [
        (r.levelno, r.name) for r in caplog.records
        if r.name in (coordinator_mod.__name__, recovery_mod.__name__)
        and r.levelno > logging.DEBUG
    ] == [(logging.INFO, recovery_mod.__name__)]


@pytest.mark.asyncio
async def test_with_push_off_the_added_appliance_gets_nothing_registered(harness) -> None:
    """Found by an announcement the probe confirms; polled only (#104)."""
    h = harness(options={"push_updates": False})
    runtime = await h.setup()
    assert h.listener is None
    mark = len(h.wire.requests)

    await h.announce()

    assert h.hass.config_entries.reloads == []
    assert set(runtime.coordinators) == {GOOD, MISSED}
    assert h.enrolls == [(MISSED, MISSED_IP)]
    sent = [(r.method, r.path) for r in h.wire.since(mark)]
    assert not any(m == "PUT" and "/SuperVision/" in p for m, p in sent)
    assert not any(m == "POST" for m, _ in sent)
    assert {_host(r) for r in h.wire.since(mark)} == {MISSED_IP}
    assert [(s["fab"], s["remove_ours"]) for s in h.sweeps] == [(GOOD, True), (MISSED, True)]
    assert len(h.browses) == 1  # the probe confirmed the address: no browse


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["no address", "enrolment", "refresh", "ident"])
async def test_a_failed_add_changes_nothing_and_backs_off(harness, failure, caplog) -> None:
    h = harness()
    runtime = await h.setup()
    coordinators, clients = dict(runtime.coordinators), list(runtime.clients)
    entities = len(h.added)
    h.browse_finds = [{"fabNr": MISSED, "deviceType": 7, "host": MISSED_IP}]
    if failure == "no address":
        h.browse_finds = []
    elif failure == "enrolment":
        h.wire.appliances[MISSED_IP] = "000000000077"  # lists another fab
    elif failure == "refresh":
        h.wire.state_status[MISSED] = 500
    else:
        h.wire.ident[MISSED] = False

    caplog.set_level(logging.DEBUG)
    await h.push(MISSED)
    attempts = (len(h.enrolls), len(h.browses))
    await h.push(MISSED)  # inside its gap: no new attempt

    assert (len(h.enrolls), len(h.browses)) == attempts
    assert runtime.coordinators == coordinators
    assert runtime.clients == clients
    assert len(h.added) == entities
    assert all(s.closed for s in h.wire.sessions.get(MISSED_IP, []))
    assert runtime.recovery.missing_fabs == {MISSED}
    assert issue_id("entry1", MISSED) not in h.deleted_issues
    assert h.hass.config_entries.reloads == []
    if failure in ("refresh", "ident"):
        assert [
            (r.name, r.getMessage()) for r in caplog.records
            if r.name in (coordinator_mod.__name__, recovery_mod.__name__)
            and r.levelno > logging.DEBUG
        ] == []


@pytest.mark.asyncio
async def test_a_push_during_an_announced_add_adds_once(harness) -> None:
    h = harness()
    runtime = await h.setup()
    h.enroll_gate = asyncio.Event()

    await h.announce()
    await h.push(MISSED)
    h.enroll_gate.set()
    await h.settle()

    assert h.enrolls == [(MISSED, MISSED_IP)]
    assert set(runtime.coordinators) == {GOOD, MISSED}
    ids = [(p, e.unique_id) for p, e in h.added]
    assert len(ids) == len(set(ids))


@pytest.mark.asyncio
async def test_unload_cancels_an_add_in_flight(harness, monkeypatch) -> None:
    h = harness()
    runtime = await h.setup()
    started, never = asyncio.Event(), asyncio.Event()

    async def _blocked(self):
        started.set()
        await never.wait()

    monkeypatch.setattr(MieleLanCoordinator, "async_ensure_ident_ready", _blocked)
    h.browse_finds = [{"fabNr": MISSED, "deviceType": 7, "host": MISSED_IP}]
    entities = len(h.added)
    asyncio.get_running_loop().create_task(h.push(MISSED))
    await asyncio.wait_for(started.wait(), 5)

    assert await miele_lan.async_unload_entry(h.hass, h.entry) is True

    assert h.events == [("unload platforms", "add released")]
    assert all(s.closed for s in h.wire.sessions[MISSED_IP])
    assert MISSED not in runtime.coordinators
    run_unloads(h.unloads)
    h.unloads.clear()
    async_dispatcher_send(h.hass, appliance_added_signal("entry1"), runtime.coordinators.get(GOOD))
    await h.settle()
    assert len(h.added) == entities


# --- the platforms ------------------------------------------------------------------

async def _entity_set(tmp_path, spec, *, late_add: bool) -> set[tuple[str, str, str]]:
    unloads: list = []
    entry = fake_entry("snapshot", unloads)
    hass = new_hass(tmp_path)
    coord = MieleLanCoordinator(
        hass, entry, SimpleNamespace(route=snapshot.FAB, host="203.0.113.10"), snapshot.FAB,
    )
    coord._data = MieleLanData(ident=spec["ident"], state=spec["state"], wlan=snapshot.WLAN)
    coord.data = coord._data
    entry.runtime_data = MieleLanRuntimeData(
        coordinators={} if late_add else {snapshot.FAB: coord}
    )
    collected: list[tuple[str, object]] = []
    for platform in PLATFORMS:
        module = importlib.import_module(f"custom_components.miele_lan.{platform.value}")

        def add(entities, update_before_add=False, _platform=platform.value):
            collected.extend((_platform, e) for e in entities)

        await module.async_setup_entry(hass, entry, add)
    if late_add:
        assert collected == []
        entry.runtime_data.coordinators[snapshot.FAB] = coord
        async_dispatcher_send(hass, appliance_added_signal("snapshot"), coord)
    for field, value in spec["late"].items():
        setattr(coord._data, field, value)
    coord.async_update_listeners()
    run_unloads(unloads)
    coord._async_unsub_refresh()
    await hass.async_stop(force=True)
    return {(p, e.unique_id, type(e).__name__) for p, e in collected}


@pytest.mark.asyncio
async def test_a_late_add_creates_the_entities_setup_creates(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(sensor_mod, "_utcnow", lambda: snapshot.NOW)
    for name, spec in sorted(snapshot.SCENARIOS.items()):
        at_setup = await _entity_set(tmp_path, spec, late_add=False)
        added_later = await _entity_set(tmp_path, spec, late_add=True)
        assert added_later == at_setup, name


@pytest.mark.asyncio
async def test_after_unload_an_added_signal_reaches_no_platform(tmp_path) -> None:
    unloads: list = []
    entry = fake_entry("e", unloads)
    entry.runtime_data = MieleLanRuntimeData()
    hass = new_hass(tmp_path)
    collected: list = []
    for platform in PLATFORMS:
        module = importlib.import_module(f"custom_components.miele_lan.{platform.value}")
        await module.async_setup_entry(hass, entry, collected.extend)
    assert len(unloads) == len(PLATFORMS)

    run_unloads(unloads)
    coord = SimpleNamespace()  # would fail any platform that got it
    async_dispatcher_send(hass, appliance_added_signal("e"), coord)

    assert collected == []
    await hass.async_stop(force=True)
