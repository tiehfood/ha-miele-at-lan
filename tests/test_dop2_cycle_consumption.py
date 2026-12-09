"""Current-programme energy and water from DOP2 2/1585 fields 10/11 (#67).

WCI660 captures show the untagged form progressing from 19 Wh / 6 L to
785 Wh / 16 L and ending at 855 Wh / 36 L. DOP2 dishwashers carry the same
values with explicit Wh / litre IntTypes, including a genuine zero at the
start of a programme.
"""

import pytest
from homeassistant.const import EntityCategory, UnitOfEnergy, UnitOfVolume

from custom_components.miele_lan import sensor as sensor_mod
from custom_components.miele_lan.const import (
    DISHWASHER_FAMILY,
    DRYER_TYPES,
    WASHER_TYPES,
    MieleAppliance,
)
from custom_components.miele_lan.dop2 import _eco_current, parse_global_device_context
from tests.support import fixture_bytes


def _ctx(name: str) -> dict:
    return parse_global_device_context(fixture_bytes(name))


@pytest.mark.parametrize(("name", "energy_wh", "water_l"), [
    ("wci660_dop2_1585_running.hex", 19, 6),
    ("wci660_dop2_1585_running_27min.hex", 785, 16),
    ("wci660_dop2_1585_program_ended.hex", 855, 36),
])
def test_wci660_current_cycle_progression(name, energy_wh, water_l) -> None:
    ctx = _ctx(name)
    assert ctx["current_energy_wh"] == energy_wh
    assert ctx["current_water_l"] == water_l


@pytest.mark.parametrize(("name", "energy_wh", "water_l"), [
    ("g7655_dop2_1585.hex", 600, 8),
    ("g7650_dop2_1585_running_door_closed.hex", 0, 0),
])
def test_dishwasher_tagged_current_cycle_values(name, energy_wh, water_l) -> None:
    ctx = _ctx(name)
    assert ctx["current_energy_wh"] == energy_wh
    assert ctx["current_water_l"] == water_l


def test_untagged_zero_is_decoded_but_does_not_advertise_support() -> None:
    ctx = _ctx("wej885_dop2_1585.hex")
    assert ctx["current_energy_wh"] == 0
    assert ctx["current_water_l"] == 0
    assert not sensor_mod._cycle_consumption_advertised(ctx, "dop2_energy_consumption")
    assert not sensor_mod._cycle_consumption_advertised(ctx, "dop2_water_consumption")
    assert sensor_mod._cycle_consumption_advertised(_ctx("wci660_dop2_1585_running.hex"), "dop2_energy_consumption")
    assert sensor_mod._cycle_consumption_advertised(
        _ctx("g7650_dop2_1585_running_door_closed.hex"), "dop2_energy_consumption"
    )


def test_cycle_consumption_rejects_an_unknown_entity_key() -> None:
    with pytest.raises(KeyError):
        sensor_mod._cycle_consumption_advertised({}, "energy_consumption")


def _prog(field: int, mask: int, value: int, int_type: int) -> dict:
    return {field: (0x10, {1: (2, mask), 2: (5, value), 3: (4, int_type)})}


@pytest.mark.parametrize(("field", "int_type", "expected"), [
    (10, 0, 19),
    (10, 121, 19),
    (10, 46, 19),
    (10, 45, None),
    (11, 0, 19),
    (11, 44, 19),
    (11, 121, None),
])
def test_current_cycle_only_accepts_known_units(field, int_type, expected) -> None:
    accepted = (121, 46) if field == 10 else 44
    assert _eco_current(_prog(field, 0, 19, int_type), field, accepted) == expected


@pytest.mark.parametrize(("mask", "expected"), [(0, 19), (8, 19), (9, 19), (1, None), (10, None)])
def test_current_cycle_request_mask(mask, expected) -> None:
    assert _eco_current(_prog(10, mask, 19, 0), 10, 121) == expected


def test_current_cycle_rejects_missing_and_boolean_values() -> None:
    assert _eco_current(None, 10, 121) is None
    assert _eco_current({}, 10, 121) is None
    prog = _prog(10, 0, 1, 0)
    prog[10][1][2] = (1, True)
    assert _eco_current(prog, 10, 121) is None


def _def(key: str) -> sensor_mod.MieleLanDeviceContextSensorDef:
    return next(d for d in sensor_mod.DEVICE_CONTEXT_SENSORS if d.description.key == key)


def test_current_cycle_sensor_defs_match_cloud_and_existing_entities() -> None:
    energy = _def("dop2_energy_consumption")
    water = _def("dop2_water_consumption")
    assert set(energy.types) == {
        *DISHWASHER_FAMILY, *WASHER_TYPES, *DRYER_TYPES, MieleAppliance.WASHER_DRYER,
    }
    assert set(water.types) == {*DISHWASHER_FAMILY, *WASHER_TYPES, MieleAppliance.WASHER_DRYER}
    assert energy.description.native_unit_of_measurement == UnitOfEnergy.WATT_HOUR
    assert energy.description.suggested_unit_of_measurement == UnitOfEnergy.KILO_WATT_HOUR
    assert energy.description.device_class == sensor_mod.SensorDeviceClass.ENERGY
    assert energy.description.state_class is None
    assert water.description.native_unit_of_measurement == UnitOfVolume.LITERS
    assert water.description.device_class == sensor_mod.SensorDeviceClass.WATER
    assert water.description.state_class is None
    for definition in (energy, water):
        assert definition.description.entity_category == EntityCategory.DIAGNOSTIC
        assert definition.description.translation_key == definition.description.key.removeprefix("dop2_")
