"""Drying step 7: Hygiene dry on the newer protocol (app table, TWH780WP)."""
from types import SimpleNamespace

import pytest

from custom_components.miele_lan.sensor import SENSOR_TYPES


def _value(key: str, protocol, step: int):
    definition = next(d for d in SENSOR_TYPES if d.description.key == key)
    data = SimpleNamespace(
        ident={"protocol_version": protocol}, state={"Status": 5, "DryingStep": step}
    )
    return definition.description.data_value_fn(data)


@pytest.mark.parametrize("key", ["drying_step", "drying_step_raw"])
def test_step_7_follows_the_protocol(key) -> None:
    assert _value(key, 4, 7) == "hygiene_dry"
    assert _value(key, "3", 7) == "hygiene_dry"
    assert _value(key, 2, 7) == "smoothing"
    assert _value(key, None, 7) == "smoothing"
    assert _value(key, 4, 2) == "normal"
