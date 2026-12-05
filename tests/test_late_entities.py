"""Entities fed by slow reads appear once their data does, not only at setup.

Since washers and dryers are no longer woken for DOP2 2/1585 (#65, #69), one
asleep at HA start has no device context at platform setup. Its TwinDos and
Wash2Dry entities must still appear when the leaf first answers.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.miele_lan import binary_sensor as binary_sensor_mod
from custom_components.miele_lan import sensor as sensor_mod
from custom_components.miele_lan.const import MieleAppliance
from custom_components.miele_lan.dop2 import parse_global_device_context
from tests.support import fixture_bytes

FAB = "000000000001"
WTW870 = fixture_bytes("wtw870_dop2_1585.hex")


@pytest.fixture
def setup(new_coordinator):
    async def run(device_context: dict | None = None):
        client = SimpleNamespace(raw=None, wake=AsyncMock(return_value={}), route=FAB)
        coord = new_coordinator(
            client, FAB,
            entry=SimpleNamespace(entry_id="e"),
            ident={"device_type": int(MieleAppliance.WASHING_MACHINE)},
            state={"Status": 1},
            device_context=device_context or {},
            publish=True,
            register=FAB,
        )
        hass = coord.hass
        unloads = []
        entry = SimpleNamespace(entry_id="e", async_on_unload=unloads.append)
        added = []
        await sensor_mod.async_setup_entry(hass, entry, added.extend)
        await binary_sensor_mod.async_setup_entry(hass, entry, added.extend)
        return coord, added, unloads

    return run


def _device_context_keys(entities) -> list[str]:
    return sorted(
        e.entity_description.key for e in entities
        if isinstance(e, (sensor_mod.MieleLanDeviceContextSensor,
                          binary_sensor_mod.MieleLanDeviceContextBinarySensor))
    )


@pytest.mark.asyncio
async def test_device_context_entities_follow_the_first_answer(setup) -> None:
    coord, added, unloads = await setup()
    assert _device_context_keys(added) == []

    coord._data.device_context = parse_global_device_context(WTW870)
    coord.async_update_listeners()
    keys = _device_context_keys(added)
    assert keys
    assert any("twindos" in k for k in keys)

    coord.async_update_listeners()
    assert _device_context_keys(added) == keys  # no duplicates

    for unsub in unloads:
        unsub()
    coord._async_unsub_refresh()


@pytest.mark.asyncio
async def test_present_at_setup_is_added_once(setup) -> None:
    coord, added, unloads = await setup(parse_global_device_context(WTW870))
    first = _device_context_keys(added)
    assert first
    coord.async_update_listeners()
    assert _device_context_keys(added) == first
    for unsub in unloads:
        unsub()
    coord._async_unsub_refresh()
