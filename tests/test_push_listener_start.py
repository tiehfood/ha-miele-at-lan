"""A push listener that fails to start leaves nothing on the shared zeroconf.

An advertisement left behind by a failed start blocks the next setup with
ServiceNameAlreadyRegistered until Home Assistant restarts, so the port is
bound before anything is advertised, and a failed start undoes what it did.
"""
import asyncio
import errno
from types import MappingProxyType

import pytest
from aiohttp import web

import custom_components.miele_lan as miele_lan
from custom_components.miele_lan.push_listener import MielePushListener

GROUP = "AA" * 8
HA_FAB = "000999000001"
FAB = "000000000001"


class _RecordingZeroconf:
    def __init__(self, events: list[str], fail_on: int | None = None) -> None:
        self.events = events
        self.fail_on = fail_on
        self.live: list = []

    async def async_register_service(self, info, allow_name_change=False):
        if self.fail_on is not None and len(self.live) == self.fail_on:
            raise RuntimeError("zeroconf refused the registration")
        self.events.append("advertise")
        self.live.append(info)

    async def async_unregister_service(self, info):
        self.live.remove(info)


async def _noop(_event) -> None:
    return None


def _listener(zc) -> MielePushListener:
    return MielePushListener(
        our_fab=HA_FAB, group_id=GROUP, group_key="00" * 64,
        host_ip="203.0.113.226", port=18082, on_push=_noop, zeroconf=zc,
    )


@pytest.fixture
def sites(monkeypatch):
    """TCPSite.start without a real socket; `fail` makes the bind fail."""
    state = {"fail": False, "events": [], "cleaned": 0}

    async def _start(self):
        if state["fail"]:
            raise OSError(errno.EADDRINUSE, "address already in use")
        state["events"].append("bind")

    original_cleanup = web.AppRunner.cleanup

    async def _cleanup(self):
        state["cleaned"] += 1
        await original_cleanup(self)

    monkeypatch.setattr(web.TCPSite, "start", _start)
    monkeypatch.setattr(web.AppRunner, "cleanup", _cleanup)
    return state


def test_port_is_bound_before_anything_is_advertised(sites) -> None:
    zc = _RecordingZeroconf(sites["events"])
    listener = _listener(zc)

    async def _run() -> None:
        await listener.start()
        await listener.stop()

    asyncio.run(_run())

    assert sites["events"][0] == "bind"
    assert "advertise" in sites["events"]


def test_failed_bind_leaves_no_mdns_registration(sites) -> None:
    sites["fail"] = True
    zc = _RecordingZeroconf(sites["events"])

    with pytest.raises(OSError):
        asyncio.run(_listener(zc).start())

    assert "advertise" not in sites["events"]
    assert zc.live == []
    assert sites["cleaned"] == 1


def test_failed_advertisement_withdraws_the_others_and_frees_the_port(sites) -> None:
    zc = _RecordingZeroconf(sites["events"], fail_on=1)

    with pytest.raises(RuntimeError):
        asyncio.run(_listener(zc).start())

    assert sites["events"][:2] == ["bind", "advertise"]
    assert zc.live == []
    assert sites["cleaned"] == 1


class _Entry:
    entry_id = "entry"
    data = {
        "group_id": GROUP,
        "group_key": "BB" * 64,
        "devices": [{"fabNr": FAB, "deviceType": 1, "deviceName": ""}],
        "ha_fab": HA_FAB,
    }
    options = MappingProxyType({})


def _setup(monkeypatch, zc):
    monkeypatch.setattr(miele_lan, "detect_lan_ip", lambda target: "203.0.113.226")

    async def _shared_zc(hass):
        return zc

    async def _no_appliances_on_mdns(**kwargs):
        return []

    async def _never(*args, **kwargs):
        raise AssertionError("setup must stop before enrolling")

    monkeypatch.setattr(miele_lan.ha_zeroconf, "async_get_async_instance", _shared_zc)
    monkeypatch.setattr(miele_lan, "mdns_discover_household", _no_appliances_on_mdns)
    monkeypatch.setattr(miele_lan, "enroll_all", _never)

    hass = type("Hass", (), {"data": {}})()
    return asyncio.run(miele_lan._setup_cloud(hass, _Entry()))


def test_setup_with_the_port_in_use_leaves_no_mdns_registration(monkeypatch, sites) -> None:
    sites["fail"] = True
    zc = _RecordingZeroconf(sites["events"])

    assert _setup(monkeypatch, zc) is False
    assert zc.live == []


def test_setup_stops_the_listener_when_its_start_fails_with_oserror(monkeypatch) -> None:
    stopped: list[bool] = []

    class _Listener:
        hostname = "Miele-x.local."

        def __init__(self, **kwargs) -> None:
            pass

        async def start(self) -> None:
            raise OSError(errno.EADDRINUSE, "address already in use")

        async def stop(self) -> None:
            stopped.append(True)

    monkeypatch.setattr(miele_lan, "MielePushListener", _Listener)

    assert _setup(monkeypatch, _RecordingZeroconf([])) is False
    assert stopped == [True]
