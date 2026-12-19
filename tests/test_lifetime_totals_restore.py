"""Lifetime and last-programme totals are there right after a restart.

A washer or dryer is not woken for DOP2 2/1585 (#65), so one asleep at HA
start delivers no device context until its next programme. The totals the
entity registry already knows are created at setup and show their last value
until then. The energy and water forecasts get the same, but drop their
restored value once the first context arrives.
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
LAST_ENERGY = f"{FAB}_last_energy"
LAST_WATER = f"{FAB}_last_water"


@pytest.fixture
def setup(new_coordinator):
    built = []

    async def run(device_type=MieleAppliance.WASHING_MACHINE, registered=(), device_context=None):
        client = SimpleNamespace(wake=AsyncMock(return_value={}), route=FAB)
        unloads = []
        entry = fake_entry("e", unloads)
        coord = new_coordinator(
            client, FAB,
            entry=entry,
            ident={"device_type": int(device_type)},
            state={"Status": 1},
            device_context=device_context or {},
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


CYCLE_ENERGY = f"{FAB}_dop2_energy_consumption"
CYCLE_WATER = f"{FAB}_dop2_water_consumption"


@pytest.mark.asyncio
async def test_registered_cycle_totals_restore_and_accept_a_new_cycle_reset(
    setup, monkeypatch, skip_entity_plumbing
) -> None:
    coord, batches = await setup(registered=("dop2_energy_consumption", "dop2_water_consumption"))
    initial = {e.unique_id: e for e in batches[0]}
    energy, water = initial[CYCLE_ENERGY], initial[CYCLE_WATER]
    assert isinstance(energy, sensor_mod.MieleLanDeviceContextConsumptionSensor)
    assert isinstance(water, sensor_mod.MieleLanDeviceContextConsumptionSensor)

    _restore(monkeypatch, energy, 855)
    _restore(monkeypatch, water, 36)
    await energy.async_added_to_hass()
    await water.async_added_to_hass()
    assert (energy.native_value, water.native_value) == (855, 36)

    coord._data.device_context = parse_global_device_context(WCI660)
    coord.async_update_listeners()
    assert (energy.native_value, water.native_value) == (19, 6)
    by_id = _by_id(batches)
    assert by_id[CYCLE_ENERGY] == [energy]
    assert by_id[CYCLE_WATER] == [water]

    coord._data.device_context = {}
    assert (energy.native_value, water.native_value) == (19, 6)
    coord.client.wake.assert_not_called()


@pytest.mark.asyncio
async def test_unregistered_cycle_totals_need_evidence_then_survive_sleep(setup) -> None:
    coord, batches = await setup()
    coord._data.device_context = parse_global_device_context(WEJ885)
    coord.async_update_listeners()
    assert CYCLE_ENERGY not in _by_id(batches)
    assert CYCLE_WATER not in _by_id(batches)

    coord._data.device_context = parse_global_device_context(WCI660)
    coord.async_update_listeners()
    by_id = _by_id(batches)
    [energy], [water] = by_id[CYCLE_ENERGY], by_id[CYCLE_WATER]
    assert (energy.native_value, water.native_value) == (19, 6)

    coord._data.device_context = {}
    assert (energy.native_value, water.native_value) == (19, 6)
    coord._data.device_context = {
        **parse_global_device_context(WCI660),
        "current_energy_wh": 0,
        "current_water_l": 0,
    }
    assert (energy.native_value, water.native_value) == (0, 0)


@pytest.mark.asyncio
async def test_tagged_zero_creates_dishwasher_cycle_totals(setup) -> None:
    coord, batches = await setup(MieleAppliance.DISHWASHER)
    coord._data.device_context = parse_global_device_context(
        fixture_bytes("g7650_dop2_1585_running_door_closed.hex")
    )
    coord.async_update_listeners()
    by_id = _by_id(batches)
    [energy], [water] = by_id[CYCLE_ENERGY], by_id[CYCLE_WATER]
    assert (energy.native_value, water.native_value) == (0, 0)


@pytest.mark.asyncio
async def test_registered_last_programme_totals_restore_on_an_asleep_washer(
    setup, monkeypatch, skip_entity_plumbing
) -> None:
    coord, batches = await setup(registered=("last_energy", "last_water"))
    initial = {e.unique_id: e for e in batches[0]}
    energy, water = initial[LAST_ENERGY], initial[LAST_WATER]
    assert isinstance(energy, sensor_mod.MieleLanLastProgrammeSensor)
    assert isinstance(water, sensor_mod.MieleLanLastProgrammeSensor)

    _restore(monkeypatch, energy, 170)
    _restore(monkeypatch, water, 29)
    await energy.async_added_to_hass()
    await water.async_added_to_hass()
    assert (energy.native_value, water.native_value) == (170, 29)

    coord._data.device_context = parse_global_device_context(
        fixture_bytes("wci660_dop2_1585_program_ended.hex")
    )
    coord.async_update_listeners()
    assert (energy.native_value, water.native_value) == (855, 36)
    coord._data.device_context = {}
    assert (energy.native_value, water.native_value) == (855, 36)


@pytest.mark.asyncio
async def test_unregistered_last_programme_totals_appear_late_and_restoring(setup) -> None:
    coord, batches = await setup()
    assert LAST_ENERGY not in _by_id(batches)
    assert LAST_WATER not in _by_id(batches)

    coord._data.device_context = parse_global_device_context(
        fixture_bytes("wci660_dop2_1585_program_ended.hex")
    )
    coord.async_update_listeners()
    by_id = _by_id(batches)
    [energy], [water] = by_id[LAST_ENERGY], by_id[LAST_WATER]
    assert isinstance(energy, sensor_mod.MieleLanLastProgrammeSensor)
    assert isinstance(water, sensor_mod.MieleLanLastProgrammeSensor)
    assert (energy.native_value, water.native_value) == (855, 36)
    coord._data.device_context = {}
    assert (energy.native_value, water.native_value) == (855, 36)


@pytest.mark.asyncio
async def test_a_dryer_gets_no_last_programme_water_from_the_registry(setup) -> None:
    _, batches = await setup(
        MieleAppliance.TUMBLE_DRYER, registered=("last_energy", "last_water")
    )
    created = {e.unique_id for e in batches[0]}
    assert LAST_ENERGY in created
    assert LAST_WATER not in created


@pytest.mark.asyncio
async def test_a_dryer_gets_last_programme_energy_but_no_water(setup) -> None:
    coord, batches = await setup(MieleAppliance.TUMBLE_DRYER)
    coord._data.device_context = parse_global_device_context(
        fixture_bytes("tel785wp_dop2_1585.hex")
    )
    coord.async_update_listeners()
    by_id = _by_id(batches)
    [energy] = by_id[LAST_ENERGY]
    assert energy.native_value == 529
    assert LAST_WATER not in by_id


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
        if d.description.key not in (
            *sensor_mod.LIFETIME_TOTALS,
            *sensor_mod.DOP2_CONSUMPTION_KEYS,
            sensor_mod.AVERAGE_POWER,
            *sensor_mod.LAST_PROGRAMME_TOTALS,
        )
    ]
    others.remove("energy_forecast")
    others.remove("water_forecast")
    others += [d.description.key for d in sensor_mod.DOP2_SENSORS]
    others.append("notification")
    _, batches = await setup(device_type, registered=others)
    created = {e.unique_id for e in batches[0]}
    assert not created & {f"{FAB}_{key}" for key in others}


WCI660 = fixture_bytes("wci660_dop2_1585_running.hex")  # energy 40 %, water 30 %
ENERGY_FORECAST = f"{FAB}_energy_forecast"
WATER_FORECAST = f"{FAB}_water_forecast"
FORECASTS = ("energy_forecast", "water_forecast")


@pytest.mark.asyncio
async def test_registered_forecasts_restore_until_the_first_context(
    setup, monkeypatch, skip_entity_plumbing
) -> None:
    coord, batches = await setup(registered=FORECASTS)
    initial = {e.unique_id: e for e in batches[0]}
    energy, water = initial[ENERGY_FORECAST], initial[WATER_FORECAST]
    assert isinstance(energy, sensor_mod.MieleLanForecastSensor)
    assert isinstance(water, sensor_mod.MieleLanForecastSensor)

    _restore(monkeypatch, energy, 40)
    _restore(monkeypatch, water, 20)
    await energy.async_added_to_hass()
    await water.async_added_to_hass()
    assert coord.data.device_context == {}
    assert (energy.native_value, water.native_value) == (40, 20)

    coord._data.device_context = parse_global_device_context(WCI660)
    coord.async_update_listeners()
    assert (energy.native_value, water.native_value) == (40, 30)
    by_id = _by_id(batches)
    assert by_id[ENERGY_FORECAST] == [energy]
    assert by_id[WATER_FORECAST] == [water]

    coord._data.device_context = {}
    assert (energy.native_value, water.native_value) == (None, None)
    coord.client.wake.assert_not_called()


@pytest.mark.asyncio
async def test_a_mask_0_context_drops_the_restored_forecast(
    setup, monkeypatch, skip_entity_plumbing
) -> None:
    coord, batches = await setup(registered=FORECASTS)
    [energy] = [e for e in batches[0] if e.unique_id == ENERGY_FORECAST]
    _restore(monkeypatch, energy, 40)
    await energy.async_added_to_hass()
    assert energy.native_value == 40

    coord._data.device_context = parse_global_device_context(WEJ885)
    coord.async_update_listeners()
    assert energy.native_value is None
    coord._data.device_context = {}
    assert energy.native_value is None


@pytest.mark.asyncio
async def test_a_restored_non_number_forecast_is_ignored(
    setup, monkeypatch, skip_entity_plumbing
) -> None:
    _, batches = await setup(registered=FORECASTS)
    [energy] = [e for e in batches[0] if e.unique_id == ENERGY_FORECAST]
    _restore(monkeypatch, energy, "unknown")
    await energy.async_added_to_hass()
    assert energy.native_value is None


@pytest.mark.asyncio
async def test_registered_forecasts_with_a_context_at_setup_show_it_once(setup) -> None:
    _, batches = await setup(
        registered=FORECASTS, device_context=parse_global_device_context(WCI660)
    )
    by_id = _by_id(batches)
    [energy], [water] = by_id[ENERGY_FORECAST], by_id[WATER_FORECAST]
    assert energy in batches[0] and water in batches[0]
    assert (energy.native_value, water.native_value) == (40, 30)


@pytest.mark.asyncio
async def test_unregistered_forecasts_appear_late_as_forecast_sensors(setup) -> None:
    coord, batches = await setup()
    assert ENERGY_FORECAST not in _by_id(batches)

    coord._data.device_context = parse_global_device_context(WCI660)
    coord.async_update_listeners()
    [energy] = _by_id(batches)[ENERGY_FORECAST]
    assert energy not in batches[0]
    assert isinstance(energy, sensor_mod.MieleLanForecastSensor)
    assert energy.native_value == 40


@pytest.mark.asyncio
@pytest.mark.parametrize(("device_type", "registered", "expected"), [
    (MieleAppliance.TUMBLE_DRYER, FORECASTS, {ENERGY_FORECAST}),
    (MieleAppliance.DISHWASHER, ("energy_forecast",), {ENERGY_FORECAST}),
], ids=["dryer", "dishwasher"])
async def test_registered_forecasts_follow_the_appliance_type(
    setup, device_type, registered, expected
) -> None:
    _, batches = await setup(device_type, registered=registered)
    created = {e.unique_id for e in batches[0]}
    assert created & {ENERGY_FORECAST, WATER_FORECAST} == expected
