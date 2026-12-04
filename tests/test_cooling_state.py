"""Cooling: both super modes at once (Status 146) and a switched-off zone."""
from custom_components.miele_lan.binary_sensor import BINARY_SENSOR_TYPES
from custom_components.miele_lan.sensor import _temp_or_none


def _is_on(key: str, status: int) -> bool:
    definition = next(d for d in BINARY_SENSOR_TYPES if d.description.key == key)
    return definition.description.is_on_fn({"Status": status})


def test_super_cool_and_super_freeze_follow_the_combined_status() -> None:
    assert [_is_on("super_cool", s) for s in (5, 13, 14, 146)] == [False, False, True, True]
    assert [_is_on("super_freeze", s) for s in (5, 13, 14, 146)] == [False, True, False, True]


def test_switched_off_zone_has_no_temperature() -> None:
    assert _temp_or_none([400, -32767, -32768], 0) == 4.0
    assert _temp_or_none([400, -32767, -32768], 1) is None
