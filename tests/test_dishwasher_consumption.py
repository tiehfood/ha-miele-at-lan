"""Dishwasher energy and water counters decoded from `/State.ExtendedState`.

The captures in fixtures/g6992_dishwasher.json come from a G6992 (EK039W,
firmware 02.72) running a Quick PowerWash and an Automatic cycle. Water
matched the Miele app at 3.7, 3.8, 5.3 and 10.7 litres, energy at 0.4 and
0.5 kWh. The last sample is the programmed dishwasher before the first
cycle. Its 1.3 kWh and 9.8 l were not compared with the app, they are just
what the same layout decodes there and what the counters then reset from.
"""
from types import SimpleNamespace

import pytest

from custom_components.miele_lan import sensor
from custom_components.miele_lan.const import DOMAIN, MieleAppliance
from custom_components.miele_lan.extended_state import (
    parse_dop1_dishwasher_energy_kwh,
    parse_dop1_dishwasher_water_litres,
)
from tests.support import fake_entry, fixture_json

SAMPLES = fixture_json("g6992_dishwasher.json")


def _blob(header=7, energy=0, water=0, length=24):
    payload = bytearray(length)
    payload[0:2] = header.to_bytes(2, "big")
    payload[15:17] = energy.to_bytes(2, "big")
    payload[17:19] = water.to_bytes(2, "big")
    return payload.hex()


@pytest.mark.parametrize("sample", SAMPLES, ids=lambda sample: sample["label"])
def test_captured_counters(sample):
    assert parse_dop1_dishwasher_energy_kwh(sample["ExtendedState"]) == sample["energy_kwh"]
    assert parse_dop1_dishwasher_water_litres(sample["ExtendedState"]) == sample["water_litres"]


@pytest.mark.parametrize("value", [
    None, 0, "", "xx", "00" * 16, "00" * 23, "00" * 24, "00" * 25, "00" * 53, "00" * 67,
    _blob(header=0x0001), _blob(header=0x0009), _blob(header=0x0012),
    _blob(length=23), _blob(length=25), _blob(length=53),
])
def test_invalid_or_different_layout_is_unknown(value):
    assert parse_dop1_dishwasher_energy_kwh(value) is None
    assert parse_dop1_dishwasher_water_litres(value) is None


def test_counters_layout():
    payload = bytearray(24)
    payload[1] = 7
    payload[16] = 17
    payload[17:19] = (1234).to_bytes(2, "big")
    assert parse_dop1_dishwasher_energy_kwh(payload.hex()) == 1.7
    assert parse_dop1_dishwasher_water_litres(payload.hex()) == 123.4


def test_semi_professional_header_reads_like_household():
    for energy, water in ((17, 1234), (0x012C, 38)):
        household, semi = _blob(7, energy, water), _blob(8, energy, water)
        assert parse_dop1_dishwasher_energy_kwh(semi) == parse_dop1_dishwasher_energy_kwh(household)
        assert parse_dop1_dishwasher_water_litres(semi) == parse_dop1_dishwasher_water_litres(household)


def test_energy_is_a_u16():
    blob = _blob(energy=0x012C, water=1234)
    assert parse_dop1_dishwasher_energy_kwh(blob) == 30.0
    assert parse_dop1_dishwasher_water_litres(blob) == 123.4


def test_ext_version_byte_is_not_checked():
    payload = bytearray.fromhex(SAMPLES[4]["ExtendedState"])
    payload[2] = 0xFF
    assert parse_dop1_dishwasher_energy_kwh(payload.hex()) == 0.4
    assert parse_dop1_dishwasher_water_litres(payload.hex()) == 3.8


_UNSET = object()


@pytest.fixture
def make_coordinator(new_coordinator):
    def make(model="G6992", device_type=MieleAppliance.DISHWASHER, extended=None,
             protocol_version=2):
        ident = {"tech_type": model, "device_type": device_type}
        if protocol_version is not _UNSET:
            ident["protocol_version"] = protocol_version
        coord = new_coordinator(
            SimpleNamespace(route="test-dish", host="192.0.2.1"), "test-dish",
            entry=fake_entry(),
            ident=ident,
            state={"Status": 5, "ExtendedState": extended or SAMPLES[4]["ExtendedState"]},
            publish=True,
            register="dish",
        )
        return coord.hass, coord

    return make


async def _consumption(coord):
    entities = []
    await sensor.async_setup_entry(coord.hass, coord.entry, entities.extend)
    by_id = {e.unique_id: e for e in entities}
    return by_id.get("test-dish_energy_consumption"), by_id.get("test-dish_water_consumption")


@pytest.mark.asyncio
@pytest.mark.parametrize("model,device_type,protocol_version,expected", [
    ("G6992", MieleAppliance.DISHWASHER, 2, (0.4, 3.8)),
    ("g 6992", MieleAppliance.DISHWASHER, 2, (0.4, 3.8)),
    ("G6865", MieleAppliance.DISHWASHER, 2, (0.4, 3.8)),
    ("", MieleAppliance.DISHWASHER, 2, (0.4, 3.8)),
    ("G6992", MieleAppliance.DISHWASHER_SEMI_PROFESSIONAL, 2, (0.4, 3.8)),
    ("G6865", MieleAppliance.DISHWASHER_SEMI_PROFESSIONAL, 2, (0.4, 3.8)),
    ("", MieleAppliance.DISHWASHER_SEMI_PROFESSIONAL, 2, (0.4, 3.8)),
    ("G6992", "7", 2, (0.4, 3.8)),
    ("G6992", "8", "2", (0.4, 3.8)),
    ("G7310", MieleAppliance.DISHWASHER, 3, None),
    ("G7310", MieleAppliance.DISHWASHER, 4, None),
    ("G6992", MieleAppliance.DISHWASHER, None, None),
    ("G6992", MieleAppliance.DISHWASHER, _UNSET, None),
    ("G6992", MieleAppliance.DISHWASHER_SEMI_PROFESSIONAL, 3, None),
    ("G6992", MieleAppliance.DISHWASHER_SEMI_PROFESSIONAL, 4, None),
    ("G6992", MieleAppliance.DISHWASHER_SEMI_PROFESSIONAL, _UNSET, None),
    ("G6992", MieleAppliance.DISHWASHER_PROFESSIONAL, 2, None),
    ("G6992", MieleAppliance.OVEN, 2, None),
    ("G6992", "7", 3, None),
    ("G6992", MieleAppliance.WASHING_MACHINE, 2, (None, None)),
])
async def test_real_entity_selection(make_coordinator, model, device_type, protocol_version, expected):
    _, coord = make_coordinator(model, device_type, protocol_version=protocol_version)
    energy, water = await _consumption(coord)
    assert (energy is not None) == (expected is not None)
    assert (water is not None) == (expected is not None)
    if expected is not None:
        assert (energy.native_value, water.native_value) == expected
        assert energy.device_info["identifiers"] == {(DOMAIN, "test-dish")}


@pytest.mark.asyncio
async def test_washer_layout_is_not_used_for_a_dishwasher(make_coordinator):
    """A 67 byte washer blob on a G6992 must read as unknown, not as counters."""
    washer_blob = "00" * 67
    hass, coord = make_coordinator(extended=washer_blob)
    entities = []
    await sensor.async_setup_entry(hass, coord.entry, entities.extend)
    by_id = {e.unique_id: e for e in entities}
    assert by_id["test-dish_energy_consumption"].native_value is None
    assert by_id["test-dish_water_consumption"].native_value is None
