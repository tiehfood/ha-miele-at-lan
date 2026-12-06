"""Protocol-2 oven cavity temperature from `/State.ExtendedState` bytes 45-46.

The app reads this field from the ExtendedState of every DOP1 oven. The
captures in fixtures/h6800bmx_oven.json come from a H6800BMX (XKM3100W,
firmware 02.72) heating to 30 C and then to 100 C. The values matched the
Miele app on the way up and at the 100 C target, and /State.Temperature
stayed at the -32768 sentinel the whole time.
"""
from types import SimpleNamespace

import pytest

from custom_components.miele_lan.extended_state import parse_dop1_oven_cavity_temperature
from custom_components.miele_lan.sensor import SENSOR_TYPES, _oven_cavity_temperature
from tests.support import fixture_json

SAMPLES = fixture_json("h6800bmx_oven.json")
SENTINEL_TEMPERATURE = [-32768, -32768, -32768]


@pytest.mark.parametrize("sample", SAMPLES, ids=lambda sample: sample["label"])
def test_captured_temperatures(sample):
    assert parse_dop1_oven_cavity_temperature(sample["ExtendedState"]) == sample["expected"]


@pytest.mark.parametrize("value", [None, 0, "", "xx", "00" * 16, "00" * 48])
def test_invalid_or_too_short_is_unknown(value):
    assert parse_dop1_oven_cavity_temperature(value) is None


@pytest.mark.parametrize("length", [49, 50, 66])
def test_payloads_of_49_bytes_and_longer_decode(length):
    payload = bytearray(length)
    payload[45:47] = (10000).to_bytes(2, "big", signed=True)
    assert parse_dop1_oven_cavity_temperature(payload.hex()) == 100.0


def test_temperature_is_a_signed_big_endian_s16_in_hundredths():
    payload = bytearray(49)
    payload[45:47] = (23456).to_bytes(2, "big", signed=True)
    assert parse_dop1_oven_cavity_temperature(payload.hex()) == 234.56
    payload[45:47] = (-500).to_bytes(2, "big", signed=True)
    assert parse_dop1_oven_cavity_temperature(payload.hex()) == -5.0


@pytest.mark.parametrize("raw", [-32768, -32767])
def test_sentinels_are_unknown(raw):
    payload = bytearray(49)
    payload[45:47] = raw.to_bytes(2, "big", signed=True)
    assert parse_dop1_oven_cavity_temperature(payload.hex()) is None


def _data(model, extended, temperature=None, protocol_version=2):
    return SimpleNamespace(
        ident={"tech_type": model, "protocol_version": protocol_version},
        state={"Temperature": temperature or SENTINEL_TEMPERATURE, "ExtendedState": extended},
    )


@pytest.mark.parametrize("protocol_version", [2, "2"])
def test_protocol_2_oven_falls_back_to_the_extended_state(protocol_version):
    extended = SAMPLES[3]["ExtendedState"]
    assert _oven_cavity_temperature(_data("H6800BMX", extended, protocol_version=protocol_version)) == 100.0


def test_off_is_unknown():
    assert _oven_cavity_temperature(_data("H6800BMX", SAMPLES[-1]["ExtendedState"])) is None


@pytest.mark.parametrize("model", ["H6860BP", ""])
def test_other_protocol_2_models_decode_the_same(model):
    assert _oven_cavity_temperature(_data(model, SAMPLES[3]["ExtendedState"])) == 100.0


@pytest.mark.parametrize("protocol_version", [4, 3, None])
def test_other_protocols_do_not_use_the_extended_state(protocol_version):
    data = _data("H6800BMX", SAMPLES[3]["ExtendedState"], protocol_version=protocol_version)
    assert _oven_cavity_temperature(data) is None


def test_missing_protocol_version_does_not_use_the_extended_state():
    data = SimpleNamespace(
        ident={"tech_type": "H6800BMX"},
        state={"Temperature": SENTINEL_TEMPERATURE, "ExtendedState": SAMPLES[3]["ExtendedState"]},
    )
    assert _oven_cavity_temperature(data) is None


@pytest.mark.parametrize("protocol_version", [2, "2", 3, 4, None])
@pytest.mark.parametrize("model", ["H6800BMX", "H7560BP"])
@pytest.mark.parametrize("extended", [SAMPLES[3]["ExtendedState"], None])
def test_state_temperature_wins_when_present(protocol_version, model, extended):
    data = _data(model, extended, temperature=[18000, 5500, -32768], protocol_version=protocol_version)
    assert _oven_cavity_temperature(data) == 180.0


def test_cavity_temperature_sensor_reads_through_the_protocol_aware_function():
    d = [x.description for x in SENSOR_TYPES if x.description.key == "cavity_temperature"]
    assert len(d) == 1
    assert d[0].data_value_fn is not None
