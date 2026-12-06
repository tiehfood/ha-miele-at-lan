"""Protocol-2 oven food probe temperature from `/State.ExtendedState` bytes 47-48.

The app reads this field from the ExtendedState of every DOP1 oven. The
captures in fixtures/h6800bmx_oven_probe.json come from a H6800BMX (XKM3100W,
firmware 02.72) on the Auto roasting programme. The probe followed the oven
display at 21, 22, 23, 24, 26 and 27 C, the 26 C capture is stored here. With
no probe plugged in the bytes hold the s16 sentinel -32768. The probe target
(40 and 60 C were tried) is not in the blob.
"""
from types import SimpleNamespace

import pytest

from custom_components.miele_lan.extended_state import (
    parse_dop1_oven_cavity_temperature,
    parse_dop1_oven_core_temperature,
)
from custom_components.miele_lan.sensor import SENSOR_TYPES, _oven_core_temperature
from tests.support import fixture_json

SAMPLES = fixture_json("h6800bmx_oven_probe.json")
SENTINEL = [-32768, -32768, -32768]


@pytest.mark.parametrize("sample", SAMPLES, ids=lambda sample: sample["label"])
def test_captured_probe_and_cavity(sample):
    assert parse_dop1_oven_core_temperature(sample["ExtendedState"]) == sample["probe"]
    assert parse_dop1_oven_cavity_temperature(sample["ExtendedState"]) == sample["cavity"]


@pytest.mark.parametrize("probe", [21, 22, 23, 24, 26, 27])
def test_probe_follows_whole_degrees_on_the_display(probe):
    payload = bytearray(bytes.fromhex(SAMPLES[1]["ExtendedState"]))
    payload[47:49] = (probe * 100).to_bytes(2, "big", signed=True)
    assert parse_dop1_oven_core_temperature(payload.hex()) == float(probe)


@pytest.mark.parametrize("value", [None, 0, "", "xx", "00" * 16, "00" * 48])
def test_invalid_or_too_short_is_unknown(value):
    assert parse_dop1_oven_core_temperature(value) is None


@pytest.mark.parametrize("length", [49, 50, 66])
def test_payloads_of_49_bytes_and_longer_decode(length):
    payload = bytearray(length)
    payload[47:49] = (2600).to_bytes(2, "big", signed=True)
    assert parse_dop1_oven_core_temperature(payload.hex()) == 26.0


@pytest.mark.parametrize("raw", [-32768, -32767])
def test_sentinels_are_unknown(raw):
    payload = bytearray(49)
    payload[47:49] = raw.to_bytes(2, "big", signed=True)
    assert parse_dop1_oven_core_temperature(payload.hex()) is None


def _data(model, extended, temperature=None, protocol_version=2):
    return SimpleNamespace(
        ident={"tech_type": model, "protocol_version": protocol_version},
        state={"Temperature": temperature or SENTINEL, "ExtendedState": extended},
    )


@pytest.mark.parametrize("protocol_version", [2, "2"])
def test_protocol_2_oven_falls_back_to_the_probe_bytes(protocol_version):
    extended = SAMPLES[1]["ExtendedState"]
    assert _oven_core_temperature(_data("H6800BMX", extended, protocol_version=protocol_version)) == 26.0


def test_no_probe_is_unknown():
    assert _oven_core_temperature(_data("H6800BMX", SAMPLES[0]["ExtendedState"])) is None


@pytest.mark.parametrize("model", ["H6860BP", ""])
def test_other_protocol_2_models_decode_the_same(model):
    assert _oven_core_temperature(_data(model, SAMPLES[1]["ExtendedState"])) == 26.0


@pytest.mark.parametrize("protocol_version", [4, 3, None])
def test_other_protocols_do_not_use_the_extended_state(protocol_version):
    data = _data("H6800BMX", SAMPLES[1]["ExtendedState"], protocol_version=protocol_version)
    assert _oven_core_temperature(data) is None


def test_missing_protocol_version_does_not_use_the_extended_state():
    data = SimpleNamespace(
        ident={"tech_type": "H6800BMX"},
        state={"Temperature": SENTINEL, "ExtendedState": SAMPLES[1]["ExtendedState"]},
    )
    assert _oven_core_temperature(data) is None


@pytest.mark.parametrize("protocol_version", [2, "2", 3, 4, None])
@pytest.mark.parametrize("model", ["H6800BMX", "H7560BP"])
@pytest.mark.parametrize("extended", [SAMPLES[1]["ExtendedState"], None])
def test_state_temperature_wins_when_present(protocol_version, model, extended):
    data = _data(model, extended, temperature=[18000, 5500, -32768], protocol_version=protocol_version)
    assert _oven_core_temperature(data) == 55.0


def test_core_temperature_sensor_reads_through_the_protocol_aware_function():
    d = [x.description for x in SENSOR_TYPES if x.description.key == "core_temperature"]
    assert len(d) == 1 and d[0].data_value_fn is not None
