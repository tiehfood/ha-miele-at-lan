"""Last-programme energy and water from DOP2 2/1585 attrs 3/4.

The fields share the lifetime counters' layout. Captures show WCI660 values
changing from the previous wash (170 Wh / 29 L) to the just-completed wash
(855 Wh / 36 L), plus WEJ885 (375 Wh / 52 L) and TEL785WP dryer energy
(529 Wh). Untagged zeros do not advertise unsupported counters.
"""

import pytest
from homeassistant.const import EntityCategory, UnitOfEnergy, UnitOfVolume

from custom_components.miele_lan.const import (
    DISHWASHER_FAMILY,
    DRYER_TYPES,
    WASHER_TYPES,
    MieleAppliance,
)
from custom_components.miele_lan.dop2 import parse_global_device_context
from custom_components.miele_lan.sensor import DEVICE_CONTEXT_SENSORS
from tests.support import fixture_bytes


def _ctx(name: str) -> dict:
    return parse_global_device_context(fixture_bytes(name))


@pytest.mark.parametrize(("name", "energy_wh", "water_l"), [
    ("wci660_dop2_1585_running.hex", 170, 29),
    ("wci660_dop2_1585_program_ended.hex", 855, 36),
    ("wej885_dop2_1585.hex", 375, 52),
    ("tel785wp_dop2_1585.hex", 529, None),
])
def test_last_programme_values(name, energy_wh, water_l) -> None:
    ctx = _ctx(name)
    assert ctx["last_energy_wh"] == energy_wh
    assert ctx["last_water_l"] == water_l


def test_untagged_zero_does_not_advertise_last_programme_support() -> None:
    ctx = _ctx("g7655_dop2_1585.hex")
    assert ctx["last_energy_wh"] is None
    assert ctx["last_water_l"] is None


def _def(key: str):
    return next(d for d in DEVICE_CONTEXT_SENSORS if d.description.key == key)


def test_last_programme_sensor_defs() -> None:
    energy = _def("last_energy")
    water = _def("last_water")
    assert set(energy.types) == {
        *DISHWASHER_FAMILY, *WASHER_TYPES, *DRYER_TYPES, MieleAppliance.WASHER_DRYER,
    }
    assert set(water.types) == {*DISHWASHER_FAMILY, *WASHER_TYPES, MieleAppliance.WASHER_DRYER}
    assert energy.description.native_unit_of_measurement == UnitOfEnergy.WATT_HOUR
    assert energy.description.suggested_unit_of_measurement == UnitOfEnergy.KILO_WATT_HOUR
    assert energy.description.device_class == "energy"
    assert water.description.native_unit_of_measurement == UnitOfVolume.LITERS
    assert water.description.device_class == "water"
    for definition in (energy, water):
        assert definition.description.state_class is None
        assert definition.description.entity_category == EntityCategory.DIAGNOSTIC
        assert definition.description.create_when_valued
        assert definition.description.translation_key == definition.description.key


def test_last_programme_value_fns() -> None:
    energy = _def("last_energy")
    water = _def("last_water")
    ctx = _ctx("wci660_dop2_1585_program_ended.hex")
    assert energy.description.value_fn(ctx) == 855
    assert water.description.value_fn(ctx) == 36
