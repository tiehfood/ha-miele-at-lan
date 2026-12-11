"""A coffee system shows whether Mobile Start is armed (#114).

The machine clears the third RemoteEnable slot after every drink; the Miele
app reads it before it offers a remote drink.
"""
import pytest

from custom_components.miele_lan.binary_sensor import BINARY_SENSOR_TYPES
from custom_components.miele_lan.const import MieleAppliance

MOBILE_START = next(d for d in BINARY_SENSOR_TYPES if d.description.key == "mobile_start")


def test_coffee_system_gets_mobile_start() -> None:
    assert MieleAppliance.COFFEE_SYSTEM in MOBILE_START.types


@pytest.mark.parametrize(
    ("remote_enable", "armed"),
    [([15, 0, 1], True), ([15, 0, 0], False), ([7, 0, 0], False)],
)
def test_mobile_start_follows_the_third_slot(remote_enable, armed) -> None:
    assert MOBILE_START.description.is_on_fn({"RemoteEnable": remote_enable}) is armed
