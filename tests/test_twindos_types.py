"""TwinDos entities exist on washing machines and washer-dryers, not on dryers.

The TEL785WP dryer's 2/1585 carries one dos_containers slot that is neither
inserted nor supported. TwinDos entities built from it never had a value, so
dryers get none, at setup or when the leaf first answers.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.miele_lan import binary_sensor as binary_sensor_mod
from custom_components.miele_lan import sensor as sensor_mod
from custom_components.miele_lan.const import DRYER_TYPES, MieleAppliance
from custom_components.miele_lan.dop2 import parse_global_device_context
from tests.support import fixture_bytes

FAB = "000000000001"
TEL785WP = fixture_bytes("tel785wp_dop2_1585.hex")
WTW870 = fixture_bytes("wtw870_dop2_1585.hex")


@pytest.fixture
def setup(new_coordinator):
    created = []

    async def run(device_type: MieleAppliance, device_context: dict | None = None):
        client = SimpleNamespace(wake=AsyncMock(return_value={}), route=FAB)
        coord = new_coordinator(
            client, FAB,
            entry=SimpleNamespace(entry_id="e"),
            ident={"device_type": int(device_type)},
            state={"Status": 1},
            device_context=device_context or {},
            publish=True,
            register=FAB,
        )
        unloads = []
        entry = SimpleNamespace(entry_id="e", async_on_unload=unloads.append)
        added = []
        await sensor_mod.async_setup_entry(coord.hass, entry, added.extend)
        await binary_sensor_mod.async_setup_entry(coord.hass, entry, added.extend)
        created.append((coord, unloads))
        return coord, added

    yield run
    for coord, unloads in created:
        for unsub in unloads:
            unsub()
        coord._async_unsub_refresh()


def _device_context(entities) -> dict[str, object]:
    out = {}
    for e in entities:
        if isinstance(e, sensor_mod.MieleLanDeviceContextSensor):
            out[e.entity_description.key] = (e.unique_id, e.native_value)
        elif isinstance(e, binary_sensor_mod.MieleLanDeviceContextBinarySensor):
            out[e.entity_description.key] = (e.unique_id, e.is_on)
    return out


def _twindos(entities) -> dict[str, object]:
    return {k: v for k, v in _device_context(entities).items() if k.startswith("twindos_")}


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [False, True], ids=["at_setup", "late"])
@pytest.mark.parametrize("device_type", DRYER_TYPES, ids=lambda t: t.name.lower())
async def test_dryers_get_no_twindos(setup, device_type, late) -> None:
    ctx = parse_global_device_context(TEL785WP)
    assert ctx["dos_containers"]
    coord, added = await setup(device_type, None if late else ctx)
    if late:
        coord._data.device_context = ctx
        coord.async_update_listeners()

    assert _twindos(added) == {}
    entities = _device_context(added)
    assert entities["lifetime_energy"] == (f"{FAB}_lifetime_energy", 59868)
    assert entities["wash2dry_state"] == (f"{FAB}_wash2dry_state", "active")


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [False, True], ids=["at_setup", "late"])
async def test_washer_dryer_keeps_twindos(setup, late) -> None:
    ctx = parse_global_device_context(WTW870)
    coord, added = await setup(MieleAppliance.WASHER_DRYER, None if late else ctx)
    if late:
        coord._data.device_context = ctx
        coord.async_update_listeners()

    assert _twindos(added) == {
        "twindos_1_level": (f"{FAB}_twindos_1_level", 100),
        "twindos_2_level": (f"{FAB}_twindos_2_level", 100),
        "twindos_1_dosage": (f"{FAB}_twindos_1_dosage", 120),
        "twindos_2_dosage": (f"{FAB}_twindos_2_dosage", 115),
        "twindos_1_empty": (f"{FAB}_twindos_1_empty", False),
        "twindos_2_empty": (f"{FAB}_twindos_2_empty", False),
    }
