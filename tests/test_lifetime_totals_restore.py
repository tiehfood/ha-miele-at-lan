"""Lifetime energy and water totals are there right after a restart.

A washer or dryer is not woken for DOP2 2/1585 (#65), so one asleep at HA
start delivers no device context until its next programme. The totals the
entity registry already knows are created at setup and show their last value
until then, so the Energy dashboard keeps them.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.miele_lan import sensor as sensor_mod
from custom_components.miele_lan.const import DOMAIN, MieleAppliance
from custom_components.miele_lan.dop2 import parse_global_device_context
from homeassistant.helpers import entity_registry as er
from tests.support import fake_entry, fixture_bytes, run_unloads

FAB = "000000000001"
WEJ885 = fixture_bytes("wej885_dop2_1585.hex")  # 114805 Wh / 9052 L
LIFETIME_ENERGY = f"{FAB}_lifetime_energy"
LIFETIME_WATER = f"{FAB}_lifetime_water"


@pytest.fixture
def setup(new_coordinator):
    built = []

    async def run(device_type=MieleAppliance.WASHING_MACHINE, registered=()):
        client = SimpleNamespace(wake=AsyncMock(return_value={}), route=FAB)
        unloads = []
        entry = fake_entry("e", unloads)
        coord = new_coordinator(
            client, FAB,
            entry=entry,
            ident={"device_type": int(device_type)},
            state={"Status": 1},
            device_context={},
            publish=True,
            register=FAB,
        )
        registry = er.async_get(coord.hass)
        for key in registered:
            registry.async_get_or_create("sensor", DOMAIN, f"{FAB}_{key}")
        batches: list[list] = []
        await sensor_mod.async_setup_entry(coord.hass, entry, batches.append)
        built.append((coord, unloads))
        return coord, batches

    yield run
    for coord, unloads in built:
        run_unloads(unloads)
        coord._async_unsub_refresh()


def _by_id(batches) -> dict[str, list]:
    out: dict[str, list] = {}
    for batch in batches:
        for e in batch:
            out.setdefault(e.unique_id, []).append(e)
    return out


def _restore(monkeypatch, entity, value) -> None:
    async def _last():
        return SimpleNamespace(native_value=value)

    monkeypatch.setattr(entity, "async_get_last_sensor_data", _last)


@pytest.fixture
def skip_entity_plumbing(monkeypatch):
    """Only the restore step matters, not the registry and state machine."""

    async def _noop(self):
        return None

    monkeypatch.setattr(
        sensor_mod.MieleLanDeviceContextSensor, "async_added_to_hass", _noop, raising=False
    )


@pytest.mark.asyncio
async def test_registered_totals_restore_on_an_asleep_washer(
    setup, monkeypatch, skip_entity_plumbing
) -> None:
    coord, batches = await setup(registered=("lifetime_energy", "lifetime_water"))
    initial = {e.unique_id: e for e in batches[0]}
    energy, water = initial[LIFETIME_ENERGY], initial[LIFETIME_WATER]
    assert isinstance(energy, sensor_mod.MieleLanLifetimeTotalSensor)
    assert isinstance(water, sensor_mod.MieleLanLifetimeTotalSensor)

    _restore(monkeypatch, energy, 182600)
    _restore(monkeypatch, water, 2447)
    await energy.async_added_to_hass()
    await water.async_added_to_hass()
    assert coord.data.device_context == {}
    assert (energy.native_value, water.native_value) == (182600, 2447)

    coord._data.device_context = parse_global_device_context(WEJ885)
    coord.async_update_listeners()
    assert (energy.native_value, water.native_value) == (114805, 9052)
    by_id = _by_id(batches)
    assert by_id[LIFETIME_ENERGY] == [energy]
    assert by_id[LIFETIME_WATER] == [water]

    coord._data.device_context = {}
    assert (energy.native_value, water.native_value) == (114805, 9052)
    coord.client.wake.assert_not_called()


@pytest.mark.asyncio
async def test_a_restored_non_number_is_ignored(setup, monkeypatch, skip_entity_plumbing) -> None:
    _, batches = await setup(registered=("lifetime_energy",))
    [energy] = [e for e in batches[0] if e.unique_id == LIFETIME_ENERGY]
    _restore(monkeypatch, energy, "unknown")
    await energy.async_added_to_hass()
    assert energy.native_value is None


@pytest.mark.asyncio
async def test_unregistered_totals_appear_late_and_restoring(setup) -> None:
    coord, batches = await setup()
    assert LIFETIME_ENERGY not in _by_id(batches)
    assert LIFETIME_WATER not in _by_id(batches)

    coord._data.device_context = parse_global_device_context(WEJ885)
    coord.async_update_listeners()
    by_id = _by_id(batches)
    [energy], [water] = by_id[LIFETIME_ENERGY], by_id[LIFETIME_WATER]
    assert energy not in batches[0] and water not in batches[0]
    assert isinstance(energy, sensor_mod.MieleLanLifetimeTotalSensor)
    assert isinstance(water, sensor_mod.MieleLanLifetimeTotalSensor)
    assert (energy.native_value, water.native_value) == (114805, 9052)

    coord._data.device_context = {}
    assert (energy.native_value, water.native_value) == (114805, 9052)


@pytest.mark.asyncio
async def test_a_dryer_gets_no_water_total_from_the_registry(setup) -> None:
    _, batches = await setup(
        MieleAppliance.TUMBLE_DRYER, registered=("lifetime_energy", "lifetime_water")
    )
    created = {e.unique_id for e in batches[0]}
    assert LIFETIME_ENERGY in created
    assert LIFETIME_WATER not in created


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "device_type",
    [MieleAppliance.WASHING_MACHINE, MieleAppliance.TUMBLE_DRYER, MieleAppliance.DISHWASHER],
)
async def test_other_late_entities_are_not_created_from_the_registry(setup, device_type) -> None:
    others = [
        d.description.key for d in sensor_mod.DEVICE_CONTEXT_SENSORS
        if d.description.key not in sensor_mod.LIFETIME_TOTALS
    ]
    others += [d.description.key for d in sensor_mod.DOP2_SENSORS]
    others.append("notification")
    _, batches = await setup(device_type, registered=others)
    created = {e.unique_id for e in batches[0]}
    assert not created & {f"{FAB}_{key}" for key in others}
