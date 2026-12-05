"""Entries of version 2.1 stored the Miele refresh token, which nothing ever
used; 2.2 drops it. Version 1 entries stay unloaded, as before."""
import asyncio
from types import MappingProxyType, SimpleNamespace

import pytest

from custom_components.miele_lan import async_migrate_entry
from custom_components.miele_lan.config_flow import MieleLanConfigFlow

DATA = {
    "flow_kind": "cloud",
    "country": "de",
    "region": "EU",
    "group_id": "0A" * 8,
    "group_key": "AB" * 64,
    "devices": [{"fabNr": "000000000001", "deviceType": 1, "deviceName": "Oven"}],
    "ha_fab": "000999000001",
    "ha_port": 18082,
}
OPTIONS = {"static_ips": {"000000000001": "192.0.2.1"}, "push_updates": False}


class _ConfigEntries:
    def async_update_entry(self, entry, **changes) -> bool:
        for key, value in changes.items():
            setattr(entry, key, MappingProxyType(value) if key == "data" else value)
        return True


def _entry(version: int, minor_version: int, data: dict) -> SimpleNamespace:
    return SimpleNamespace(
        version=version,
        minor_version=minor_version,
        data=MappingProxyType(dict(data)),
        options=MappingProxyType(dict(OPTIONS)),
    )


def _migrate(entry) -> bool:
    hass = SimpleNamespace(config_entries=_ConfigEntries())
    return asyncio.run(async_migrate_entry(hass, entry))


def test_flow_versions() -> None:
    assert (MieleLanConfigFlow.VERSION, MieleLanConfigFlow.MINOR_VERSION) == (2, 2)


@pytest.mark.parametrize(
    "stored",
    [{"refresh_token": "refresh-1"}, {"refresh_token": ""}, {}],
    ids=["token", "empty-token", "no-token"],
)
def test_minor_1_drops_the_refresh_token(stored) -> None:
    entry = _entry(2, 1, {**DATA, **stored})

    assert _migrate(entry) is True

    assert entry.minor_version == 2
    assert dict(entry.data) == DATA
    assert dict(entry.options) == OPTIONS


def test_version_1_is_not_migrated() -> None:
    old = {"flow_kind": "manual", "host": "192.0.2.1", "refresh_token": "refresh-1"}
    entry = _entry(1, 1, old)

    assert _migrate(entry) is False

    assert (entry.version, entry.minor_version) == (1, 1)
    assert dict(entry.data) == old
