"""Setup brings the push listener up in the right place, pushes reach the
coordinators, and unload takes everything down again.

Characterisation tests through `async_setup_entry` and `async_unload_entry`
with the network parts faked as in test_setup_concurrency.py, but with the
real MielePushListener on 127.0.0.1, so a push travels the whole way from a
socket to a coordinator's `apply_push`.
"""
import asyncio
import json
import logging
from types import MappingProxyType, SimpleNamespace

import aiohttp
import pytest

import custom_components.miele_lan as miele_lan
from custom_components.miele_lan import enrollment
from custom_components.miele_lan.const import DOMAIN, MIELE_SERVICE_TYPES
from custom_components.miele_lan.enrollment import EnrolledDevice, EnrollmentResult
from custom_components.miele_lan.enrollment_report import FailedDevice
from custom_components.miele_lan.push_listener import PushEvent, synthetic_mac_hostname
from custom_components.miele_lan.services import (
    SERVICE_DUMP_DOP1_OBJECT,
    SERVICE_DUMP_DOP2_LEAF,
    SERVICE_DUMP_REST_RESOURCE,
    SERVICE_SELECT_PROGRAM,
)
from tests.support import _RecordingZeroconf
from tests.test_push_receive import (
    APPLIANCE_HOST,
    GROUP_ID,
    GROUP_KEY,
    HA_FAB,
    appliance_push,
    bind_loopback,
    free_port,
    push_document,
    push_path,
)

FAB = "000000000001"
MISSED = "000000000002"
STRANGER = "000000000009"
FAB_IP = "203.0.113.1"
WAIT = 5.0


class _Services:
    def __init__(self) -> None:
        self.registered: set[tuple[str, str]] = set()

    def has_service(self, domain: str, service: str) -> bool:
        return (domain, service) in self.registered

    def async_register(self, domain, service, handler, **kwargs) -> None:
        self.registered.add((domain, service))

    def async_remove(self, domain: str, service: str) -> None:
        self.registered.discard((domain, service))


class _ConfigEntries:
    def __init__(self) -> None:
        self.unload_ok = True
        self.loaded: list = []

    async def async_forward_entry_setups(self, entry, platforms) -> None:
        return None

    async def async_unload_platforms(self, entry, platforms) -> bool:
        return self.unload_ok

    def async_loaded_entries(self, domain: str) -> list:
        return self.loaded


class _Entry:
    entry_id = "entry1"

    def __init__(self, port: int, devices: list[str], options: dict | None = None) -> None:
        self.data = {
            "flow_kind": "cloud",
            "group_id": GROUP_ID,
            "group_key": GROUP_KEY,
            "devices": [{"fabNr": fab, "deviceType": 1, "deviceName": ""} for fab in devices],
            "ha_fab": HA_FAB,
            "ha_port": port,
        }
        self.options = MappingProxyType(options or {})
        self.unsubscribed: list = []
        self.background: list[asyncio.Task] = []

    def add_update_listener(self, callback):
        return lambda: self.unsubscribed.append(callback)

    def async_create_background_task(self, hass, coro, name):
        task = asyncio.get_running_loop().create_task(coro)
        self.background.append(task)
        return task


async def _accepts(port: int) -> bool:
    try:
        _reader, writer = await asyncio.open_connection("127.0.0.1", port)
    except OSError:
        return False
    writer.close()
    await writer.wait_closed()
    return True


class _Harness:
    """Fakes for everything `_setup_cloud` reaches beyond the listener, and
    what they saw."""

    def __init__(self, monkeypatch, *, enrolled: list[str], failed: list[str] = ()) -> None:
        bind_loopback(monkeypatch)
        self.port = free_port()
        self.zc = _RecordingZeroconf([])
        self.events: list[tuple] = []
        self.coordinators: dict[str, object] = {}
        self.clients: list = []
        self.watchers: list = []
        self.refresh_gate: asyncio.Event | None = None
        self.refresh_started: asyncio.Event | None = None
        self.enroll_error: BaseException | None = None
        self.ident_error: BaseException | None = None
        harness = self

        async def _shared_zc(hass):
            return harness.zc

        async def _browse(**kwargs):
            harness.events.append(("browse", len(harness.zc.live), await _accepts(harness.port)))
            return []

        async def _enroll_all(devices, *, ha_hostname, push, **kwargs):
            harness.events.append((
                "enroll", len(harness.zc.live), await _accepts(harness.port), ha_hostname, push,
            ))
            if harness.enroll_error is not None:
                raise harness.enroll_error
            return EnrollmentResult(
                enrolled=[
                    EnrolledDevice(
                        fab=fab, host_ip=FAB_IP, route=fab, supervision_ok=True,
                        subscriptions_ok=["/State/"], enrolled_at=0.0,
                    )
                    for fab in enrolled
                ],
                failed=[FailedDevice(fab=fab, reason="no LAN IP found", transient=True) for fab in failed],
            )

        async def _no_cleanup(**kwargs):
            return 0

        async def _no_other_households(**kwargs):
            return set()

        class _Client:
            def __init__(self, host: str) -> None:
                self.host = host
                self.exited = False
                harness.clients.append(self)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc) -> None:
                self.exited = True

        class _Coordinator:
            def __init__(self, hass, entry, client, *, fab, enrollment) -> None:
                self.fab = fab
                self.pushes: list[PushEvent] = []
                harness.coordinators[fab] = self

            async def async_config_entry_first_refresh(self) -> None:
                if harness.refresh_gate is not None:
                    harness.refresh_started.set()
                    await harness.refresh_gate.wait()

            async def async_ensure_ident_ready(self) -> None:
                if harness.ident_error is not None:
                    raise harness.ident_error

            def apply_push(self, event: PushEvent) -> None:
                self.pushes.append(event)

        class _Watcher:
            def __init__(self, *, missing_fabs, **kwargs) -> None:
                self.missing = set(missing_fabs)
                self.notified: list[str] = []
                self.stopped = False
                harness.watchers.append(self)

            async def async_start(self) -> None:
                return None

            async def async_stop(self) -> None:
                self.stopped = True

            def notify_push(self, fab: str) -> bool:
                self.notified.append(fab)
                return fab in self.missing

        monkeypatch.setattr(miele_lan, "detect_lan_ip", lambda target: "127.0.0.1")
        monkeypatch.setattr(miele_lan.ha_zeroconf, "async_get_async_instance", _shared_zc)
        monkeypatch.setattr(miele_lan, "mdns_discover_household", _browse)
        monkeypatch.setattr(miele_lan, "mdns_household_ids", _no_other_households)
        monkeypatch.setattr(miele_lan, "enroll_all", _enroll_all)
        monkeypatch.setattr(miele_lan, "cleanup_stale_subscriptions", _no_cleanup)
        monkeypatch.setattr(miele_lan, "async_get_clientsession", lambda hass: None)
        monkeypatch.setattr(
            miele_lan.MieleLanClient, "from_hex",
            classmethod(lambda cls, *, host, **kwargs: _Client(host)),
        )
        monkeypatch.setattr(miele_lan, "MieleLanCoordinator", _Coordinator)
        monkeypatch.setattr(miele_lan, "MissedApplianceWatcher", _Watcher)
        monkeypatch.setattr(miele_lan.ir, "async_create_issue", lambda *a, **k: None)
        monkeypatch.setattr(miele_lan.ir, "async_delete_issue", lambda *a, **k: None)
        monkeypatch.setattr(miele_lan, "registered_appliance_name", lambda hass, entry_id, fab: None)

        self.hass = SimpleNamespace(data={}, services=_Services(), config_entries=_ConfigEntries())

    def entry(self, devices: list[str], options: dict | None = None) -> _Entry:
        return _Entry(self.port, devices, options)

    async def push(self, fab: str, suffix: str = "State/") -> PushEvent:
        """Send an appliance-signed push for `fab` and return the event it
        should become."""
        resource = "/" + suffix
        document = push_document(resource, {"Status": 5})
        path = push_path(suffix, peer=fab)
        headers, body = appliance_push(path, document)
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"http://127.0.0.1:{self.port}{path}", headers=headers, data=body,
            ) as resp:
                assert resp.status == 204
        return PushEvent(
            peer_fab=fab, resource=resource, content={"Status": 5},
            host_name=APPLIANCE_HOST, raw_plain=_raw_plain(document),
        )


def _raw_plain(document: dict) -> str:
    return enrollment._miele_pad(json.dumps(document).encode()).rstrip(b" ").decode()


async def _settle(entry: _Entry) -> None:
    await asyncio.gather(*entry.background, return_exceptions=True)


# --- setup order and push dispatch ----------------------------------------------

@pytest.mark.asyncio
async def test_setup_browses_then_binds_then_enrolls_with_the_listener_hostname(
    monkeypatch,
) -> None:
    h = _Harness(monkeypatch, enrolled=[FAB])
    entry = h.entry([FAB])

    assert await miele_lan.async_setup_entry(h.hass, entry) is True
    await _settle(entry)
    listener = entry.runtime_data.listener
    try:
        assert h.events == [
            ("browse", 0, False),
            ("enroll", len(MIELE_SERVICE_TYPES), True, listener.hostname, True),
        ]
        assert listener.hostname == synthetic_mac_hostname(HA_FAB)
        assert [address[0] for address in listener._runner.addresses] == ["127.0.0.1"]
    finally:
        await listener.stop()


@pytest.mark.asyncio
async def test_push_for_an_enrolled_appliance_reaches_its_coordinator(monkeypatch) -> None:
    h = _Harness(monkeypatch, enrolled=[FAB])
    entry = h.entry([FAB])
    assert await miele_lan.async_setup_entry(h.hass, entry) is True
    await _settle(entry)
    try:
        sent = await h.push(FAB, "State/Light/")

        assert h.coordinators[FAB].pushes == [sent]
    finally:
        await entry.runtime_data.listener.stop()


@pytest.mark.asyncio
async def test_push_for_a_missed_appliance_goes_to_the_watcher_and_a_stranger_warns(
    monkeypatch, caplog,
) -> None:
    caplog.set_level(logging.DEBUG, logger=miele_lan.__name__)
    h = _Harness(monkeypatch, enrolled=[FAB], failed=[MISSED])
    entry = h.entry([FAB, MISSED])
    assert await miele_lan.async_setup_entry(h.hass, entry) is True
    await _settle(entry)
    try:
        await h.push(MISSED)
        await h.push(STRANGER)

        [watcher] = h.watchers
        assert watcher.notified == [MISSED, STRANGER]
        assert h.coordinators[FAB].pushes == []
        assert set(h.coordinators) == {FAB}
        warnings = [
            r.getMessage() for r in caplog.records
            if r.name == miele_lan.__name__ and r.levelno == logging.WARNING
            and r.getMessage().startswith("push for")
        ]
        assert warnings == [f"push for unknown fab {STRANGER} — no coordinator (known: ['{FAB}'])"]
    finally:
        await entry.runtime_data.listener.stop()


@pytest.mark.asyncio
async def test_push_during_the_first_refresh_is_dropped_at_debug(monkeypatch, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger=miele_lan.__name__)
    h = _Harness(monkeypatch, enrolled=[FAB])
    h.refresh_gate = asyncio.Event()
    h.refresh_started = asyncio.Event()
    entry = h.entry([FAB])

    setup = asyncio.create_task(miele_lan.async_setup_entry(h.hass, entry))
    await asyncio.wait_for(h.refresh_started.wait(), WAIT)
    await h.push(FAB)
    h.refresh_gate.set()
    assert await asyncio.wait_for(setup, WAIT) is True
    await _settle(entry)
    try:
        assert h.coordinators[FAB].pushes == []
        dropped = [
            r for r in caplog.records
            if r.name == miele_lan.__name__ and r.getMessage().startswith("push for")
        ]
        assert [(r.levelno, r.getMessage()) for r in dropped] == [(
            logging.DEBUG,
            f"push for fab {FAB} ignored — setup still in progress, no coordinator "
            f"yet (expected: ['{FAB}'])",
        )]

        sent = await h.push(FAB)

        assert h.coordinators[FAB].pushes == [sent]
    finally:
        await entry.runtime_data.listener.stop()


# --- unload ------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_unload_takes_down_everything_setup_started(monkeypatch) -> None:
    h = _Harness(monkeypatch, enrolled=[FAB], failed=[MISSED])
    entry = h.entry([FAB, MISSED])
    assert await miele_lan.async_setup_entry(h.hass, entry) is True
    await _settle(entry)
    assert await _accepts(h.port)
    assert len(h.zc.live) == len(MIELE_SERVICE_TYPES)
    assert h.hass.services.registered == {
        (DOMAIN, SERVICE_DUMP_DOP1_OBJECT),
        (DOMAIN, SERVICE_DUMP_DOP2_LEAF),
        (DOMAIN, SERVICE_DUMP_REST_RESOURCE),
        (DOMAIN, SERVICE_SELECT_PROGRAM),
    }

    assert await miele_lan.async_unload_entry(h.hass, entry) is True

    assert not await _accepts(h.port)
    assert h.zc.live == []
    assert [c.exited for c in h.clients] == [True]
    assert len(entry.unsubscribed) == 1
    assert [w.stopped for w in h.watchers] == [True]
    assert entry.runtime_data.listener is None
    assert entry.runtime_data.clients == []
    assert entry.runtime_data.recovery is None
    assert h.hass.services.registered == set()


@pytest.mark.asyncio
async def test_unload_with_push_switched_off(monkeypatch) -> None:
    h = _Harness(monkeypatch, enrolled=[FAB])
    entry = h.entry([FAB], options={"push_updates": False})
    assert await miele_lan.async_setup_entry(h.hass, entry) is True
    await _settle(entry)
    assert h.events == [("browse", 0, False), ("enroll", 0, False, "", False)]
    assert entry.runtime_data.listener is None

    assert await miele_lan.async_unload_entry(h.hass, entry) is True

    assert h.zc.live == []
    assert [c.exited for c in h.clients] == [True]
    assert entry.runtime_data.clients == []


@pytest.mark.asyncio
async def test_teardown_again_after_unload_releases_nothing_twice(monkeypatch) -> None:
    h = _Harness(monkeypatch, enrolled=[FAB], failed=[MISSED])
    entry = h.entry([FAB, MISSED])
    assert await miele_lan.async_setup_entry(h.hass, entry) is True
    await _settle(entry)
    assert await miele_lan.async_unload_entry(h.hass, entry) is True

    await miele_lan._async_teardown(entry.runtime_data)

    assert entry.unsubscribed == [miele_lan._async_options_updated]
    assert [c.exited for c in h.clients] == [True]
    assert [w.stopped for w in h.watchers] == [True]


@pytest.mark.asyncio
async def test_unload_stops_nothing_when_the_platforms_refuse(monkeypatch) -> None:
    h = _Harness(monkeypatch, enrolled=[FAB])
    entry = h.entry([FAB])
    assert await miele_lan.async_setup_entry(h.hass, entry) is True
    await _settle(entry)
    h.hass.config_entries.unload_ok = False
    try:
        assert await miele_lan.async_unload_entry(h.hass, entry) is False

        assert await _accepts(h.port)
        assert len(h.zc.live) == len(MIELE_SERVICE_TYPES)
        assert entry.runtime_data.listener is not None
        assert [c.exited for c in h.clients] == [False]
    finally:
        await entry.runtime_data.listener.stop()


# --- failed setup ------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "where,error",
    [
        ("enroll", RuntimeError("enrollment broke")),
        ("enroll", asyncio.CancelledError()),
        ("ident", RuntimeError("ident gate broke")),
    ],
    ids=["enroll-error", "enroll-cancelled", "ident-error"],
)
async def test_failed_setup_releases_what_it_started(monkeypatch, where, error) -> None:
    h = _Harness(monkeypatch, enrolled=[FAB])
    if where == "enroll":
        h.enroll_error = error
    else:
        h.ident_error = error
    entry = h.entry([FAB])

    with pytest.raises(type(error)) as raised:
        await miele_lan.async_setup_entry(h.hass, entry)

    assert raised.value is error
    # The listener was up and advertising when the failure hit.
    assert h.events[1][1:3] == (len(MIELE_SERVICE_TYPES), True)
    assert not await _accepts(h.port)
    assert h.zc.live == []
    assert all(c.exited for c in h.clients)
    assert len(h.clients) == (1 if where == "ident" else 0)
    assert entry.unsubscribed == (
        [miele_lan._async_options_updated] if where == "ident" else []
    )
    assert entry.runtime_data.listener is None
    assert entry.runtime_data.clients == []
