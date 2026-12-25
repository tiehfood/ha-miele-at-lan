"""EcoFeedback energy and water forecast from DOP2 2/1585 prog fields 8/9 (#67).

Both are GLOBAL_GenericParameterValueReadOnlyU8 (1 RequestMask, 2 CurrentValue,
3 IntType). The WCI660 washer sends 40 / 30 untagged, in both captures. The
G7655, G7197 and G7650 dishwashers send energy 30 (60 in the G7650 capture
while off) as percent and tag water 44, which is not read. WTW870, WEJ885 and
TEL785WP send mask 0 and get no forecast entities.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.const import EntityCategory

from custom_components.miele_lan import sensor as sensor_mod
from custom_components.miele_lan.const import (
    DISHWASHER_FAMILY,
    DRYER_TYPES,
    WASHER_TYPES,
    MieleAppliance,
)
from custom_components.miele_lan.dop2 import _eco_forecast, parse_global_device_context
from tests.support import fake_entry, fixture_bytes, run_unloads

FAB = "000000000001"


def _ctx(name: str) -> dict:
    return parse_global_device_context(fixture_bytes(name))


@pytest.mark.parametrize("name", [
    "wci660_dop2_1585_running.hex",
    "wci660_dop2_1585_program_ended.hex",
])
def test_wci660_reads_energy_and_water(name) -> None:
    ctx = _ctx(name)
    assert ctx["energy_forecast_pct"] == 40
    assert ctx["water_forecast_pct"] == 30


@pytest.mark.parametrize(("name", "energy"), [
    ("g7655_dop2_1585.hex", 30),
    ("g7655_dop2_1585_20261024.hex", 30),
    ("g7197_dop2_1585_door_closed.hex", 30),
    ("g7197_dop2_1585_door_open.hex", 30),
    ("g7650_dop2_1585_on_door_open.hex", 30),
    ("g7650_dop2_1585_running_door_closed.hex", 30),
    ("g7650_dop2_1585_off_door_closed.hex", 60),
])
def test_dishwashers_read_energy_and_skip_tagged_water(name, energy) -> None:
    ctx = _ctx(name)
    assert ctx["energy_forecast_pct"] == energy
    assert ctx["prog"][9][1][3][1] == 44
    assert ctx["water_forecast_pct"] is None


@pytest.mark.parametrize("name", [
    "wtw870_dop2_1585.hex",
    "wej885_dop2_1585.hex",
    "tel785wp_dop2_1585.hex",
])
def test_mask_0_reads_nothing(name) -> None:
    ctx = _ctx(name)
    assert ctx["energy_forecast_pct"] is None
    assert ctx["water_forecast_pct"] is None


def _prog(mask: int, value: int, int_type: int) -> dict:
    return {8: (0x10, {1: (2, mask), 2: (2, value), 3: (4, int_type)})}


@pytest.mark.parametrize(("mask", "int_type", "expected"), [
    (8, 0, 40),
    (9, 0, 40),
    (8, 1, 40),
    (9, 1, 40),
    (0, 0, None),
    (1, 0, None),
    (10, 1, None),
    (8, 2, None),
    (8, 44, None),
    (9, 121, None),
])
def test_only_mask_8_or_9_and_int_type_0_or_1_is_read(mask, int_type, expected) -> None:
    assert _eco_forecast(_prog(mask, 40, int_type), 8) == expected


def test_missing_prog_or_field_reads_nothing() -> None:
    assert _eco_forecast(None, 8) is None
    assert _eco_forecast({}, 8) is None
    assert _eco_forecast(_prog(8, 40, 0), 9) is None


def test_parsed_context_keys() -> None:
    ctx = _ctx("wci660_dop2_1585_running.hex")
    assert set(ctx) == {
        "device_state", "prog", "device_attributes_dwtdwm", "dos_containers",
        "salt_percent", "rinse_aid_percent", "door_state",
        "lifetime_energy_wh", "lifetime_water_l",
        "current_energy_wh", "current_water_l",
        "last_energy_wh", "last_water_l",
        "energy_forecast_pct", "water_forecast_pct",
        "wash2dry_state",
        "drinks_until_descaling", "drinks_until_brew_unit_degreasing",
        "descaling_cartridge_raw",
    }


def _def(key: str) -> sensor_mod.MieleLanDeviceContextSensorDef:
    return next(d for d in sensor_mod.DEVICE_CONTEXT_SENSORS if d.description.key == key)


def test_sensor_defs() -> None:
    energy, water = _def("energy_forecast"), _def("water_forecast")
    assert set(energy.types) == {*DISHWASHER_FAMILY, *WASHER_TYPES, *DRYER_TYPES, MieleAppliance.WASHER_DRYER}
    assert set(water.types) == {*DISHWASHER_FAMILY, *WASHER_TYPES, MieleAppliance.WASHER_DRYER}
    for d in (energy, water):
        desc = d.description
        assert desc.native_unit_of_measurement == "%"
        assert desc.entity_category == EntityCategory.DIAGNOSTIC
        assert desc.device_class is None
        assert desc.state_class is None
        assert desc.create_when_valued
        assert desc.key not in sensor_mod.LIFETIME_TOTALS
    assert [
        d.description.key for d in sensor_mod.DEVICE_CONTEXT_SENSORS if d.description.create_when_valued
    ] == [
        "last_energy", "last_water", "energy_forecast", "water_forecast",
        "drinks_until_descaling", "drinks_until_brew_unit_degreasing", "descaling_cartridge",
        *sensor_mod.CM6_DRINK_COUNTERS.values(),
    ]


@pytest.fixture
def setup(new_coordinator):
    created = []

    async def run(device_type: MieleAppliance):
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
        added = []
        await sensor_mod.async_setup_entry(coord.hass, entry, added.extend)
        created.append((coord, unloads))
        return coord, added

    yield run
    for coord, unloads in created:
        run_unloads(unloads)
        coord._async_unsub_refresh()


def _forecasts(entities) -> dict[str, object]:
    return {
        e.entity_description.key: (e.unique_id, e.native_value)
        for e in entities
        if isinstance(e, sensor_mod.MieleLanDeviceContextSensor)
        and e.entity_description.key in ("energy_forecast", "water_forecast")
    }


def _deliver(coord, ctx: dict) -> None:
    coord._data.device_context = ctx
    coord.async_update_listeners()


@pytest.mark.asyncio
@pytest.mark.parametrize(("device_type", "fixture", "expected"), [
    (MieleAppliance.WASHING_MACHINE, "wci660_dop2_1585_running.hex", {
        "energy_forecast": (f"{FAB}_energy_forecast", 40),
        "water_forecast": (f"{FAB}_water_forecast", 30),
    }),
    (MieleAppliance.TUMBLE_DRYER, "wci660_dop2_1585_running.hex", {
        "energy_forecast": (f"{FAB}_energy_forecast", 40),
    }),
    (MieleAppliance.DISHWASHER, "g7655_dop2_1585.hex", {
        "energy_forecast": (f"{FAB}_energy_forecast", 30),
    }),
    (MieleAppliance.WASHER_DRYER, "wej885_dop2_1585.hex", {}),
    (MieleAppliance.TUMBLE_DRYER, "tel785wp_dop2_1585.hex", {}),
    (MieleAppliance.WASHER_DRYER, "wtw870_dop2_1585.hex", {}),
], ids=["washer_wci660", "dryer_wci660", "dishwasher_g7655", "wej885", "tel785wp", "wtw870"])
async def test_late_forecast_entities(setup, device_type, fixture, expected) -> None:
    coord, added = await setup(device_type)
    assert _forecasts(added) == {}
    _deliver(coord, _ctx(fixture))
    assert _forecasts(added) == expected


@pytest.mark.asyncio
async def test_empty_device_context_creates_neither(setup) -> None:
    coord, added = await setup(MieleAppliance.WASHING_MACHINE)
    _deliver(coord, {})
    assert _forecasts(added) == {}


@pytest.mark.asyncio
async def test_a_later_readable_forecast_adds_the_entities(setup) -> None:
    coord, added = await setup(MieleAppliance.WASHING_MACHINE)
    _deliver(coord, _ctx("wej885_dop2_1585.hex"))
    assert _forecasts(added) == {}
    assert "lifetime_energy" in {e.entity_description.key for e in added if hasattr(e, "entity_description")}

    _deliver(coord, _ctx("wci660_dop2_1585_program_ended.hex"))
    assert _forecasts(added) == {
        "energy_forecast": (f"{FAB}_energy_forecast", 40),
        "water_forecast": (f"{FAB}_water_forecast", 30),
    }
    _deliver(coord, _ctx("wci660_dop2_1585_running.hex"))
    assert [e.entity_description.key for e in added if hasattr(e, "entity_description")].count("energy_forecast") == 1
