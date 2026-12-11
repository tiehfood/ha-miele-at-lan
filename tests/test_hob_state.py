"""Tests for hob state fallbacks used by newer Miele hob firmware."""

import json
from pathlib import Path

from custom_components.miele_lan import enums
from custom_components.miele_lan.sensor import (
    _hob_plate_step,
    _hob_remaining_heat,
    _hob_remaining_minutes,
)
from custom_components.miele_lan.extended_state import (
    hob_zone_count,
    parse_hob_extended_state,
)

_STRINGS_PATH = (
    Path(__file__).resolve().parents[1]
    / "custom_components" / "miele_lan" / "strings.json"
)


KM8684_ACTIVE = (
    "050000000200100B6600000D080065000000000000000000000000000000000001"
    "0000000000000000000000000000000000000000000000000100000000FF000000"
    "4925000000000000020A191A1A0000000000000000000000000000000000000000"
    "000000001A00"
)


def test_km8684_power_falls_back_to_extended_state() -> None:
    state = {"ExtendedState": KM8684_ACTIVE}

    assert _hob_plate_step(state, 0) == "residual_heat_medium"
    assert _hob_plate_step(state, 1) == "7"
    assert _hob_plate_step(state, 2) == "residual_heat_low"


def test_km8684_residual_heat_falls_back_to_extended_state() -> None:
    state = {"ExtendedState": KM8684_ACTIVE}

    assert _hob_remaining_heat(state, 0) == "medium"
    assert _hob_remaining_heat(state, 1) == "none"
    assert _hob_remaining_heat(state, 2) == "low"


def test_existing_state_arrays_take_precedence() -> None:
    state = {
        "PlateStep": [9],
        "PlateRemainingHeat": [3],
        "ExtendedState": KM8684_ACTIVE,
    }

    assert _hob_plate_step(state, 0) == "5"
    assert _hob_remaining_heat(state, 0) == "high"


def test_km8684_has_five_zones() -> None:
    # Byte 7 (Kochfeldinformationen) = 0x0B: (0x0B >> 1) & 0xF == 5 stations.
    assert hob_zone_count({"ExtendedState": KM8684_ACTIVE}) == 5
    ext = parse_hob_extended_state(KM8684_ACTIVE)
    assert len(ext.zones) == 5


def test_zone_count_defaults_to_six_without_extended_state() -> None:
    assert hob_zone_count({}) == 6


def test_zone_count_falls_back_to_six_when_byte_is_zero() -> None:
    blob = bytearray(56)
    blob[7] = 0x00
    state = {"ExtendedState": bytes(blob).hex()}

    assert hob_zone_count(state) == 6
    assert len(parse_hob_extended_state(state["ExtendedState"]).zones) == 6


def test_zone_count_falls_back_to_six_when_out_of_range() -> None:
    blob = bytearray(56)
    blob[7] = 0x3F  # (0x3F >> 1) & 0xF == 15, > 6
    state = {"ExtendedState": bytes(blob).hex()}

    assert hob_zone_count(state) == 6
    assert len(parse_hob_extended_state(state["ExtendedState"]).zones) == 6


def test_km8684_timer_falls_back_to_extended_state() -> None:
    state = {
        "ExtendedState": (
            "050000000200120B000000660000010800660000660000000000000000000000"
            "0000000004000000000000000000000000000000000000000001000000FF000000"
            "492500000000000000000000000000000000000000000000000000000000000000"
            "000000000000000000000000000000000000000000000000000000000000000000"
            "000000000000000000000000000000000000000000000000000000000000000000"
        )
    }
    assert _hob_remaining_minutes(state, 2) == 4


def test_existing_timer_array_takes_precedence() -> None:
    assert _hob_remaining_minutes(
        {"PlateRemainingMinutes": [12], "ExtendedState": ""},
        0,
    ) == 12


def test_zero_timer_is_none() -> None:
    assert _hob_remaining_minutes({"PlateRemainingMinutes": [0]}, 0) is None


def test_residual_heat_codes_defined_once() -> None:
    # HobPlateStep's "residual_heat_*" labels must derive from the exact same
    # code->severity table the plain plate_N_remaining_heat vocabulary uses,
    # so the two families of sensor can never disagree about a given code.
    for code, level in enums.RESIDUAL_HEAT_LEVELS.items():
        assert enums.HobPlateStep[code] == f"residual_heat_{level}"


def test_residual_heat_matches_declared_sensor_states() -> None:
    strings = json.loads(_STRINGS_PATH.read_text())
    declared = set(
        strings["entity"]["sensor"]["plate_1_remaining_heat"]["state"]
    )
    assert declared == {"none", "low", "medium", "high"}
    assert set(enums.RESIDUAL_HEAT_LEVELS.values()) <= declared


def test_zone_timer_reads_hours_and_minutes() -> None:
    blob = bytearray(56)
    blob[7] = 4 << 1
    blob[28:30] = bytes([30, 1])
    blob[32:34] = bytes([0x40 | 5, 0])
    zones = parse_hob_extended_state(bytes(blob).hex()).zones
    assert zones[0].duration_minutes == 90
    assert zones[1].duration_minutes == 5


def _undoubled(blob: str, **zones: int) -> str:
    """KM8684 blob with power-level doubling cleared and zone codes set."""
    raw = bytearray(bytes.fromhex(blob))
    raw[6] &= ~0x10
    for name, code in zones.items():
        raw[8 + 3 * (int(name.removeprefix("z")) - 1)] = code
    return raw.hex()


def test_km8684_counts_half_steps() -> None:
    assert parse_hob_extended_state(KM8684_ACTIVE).power_levels_doubled


def test_whole_levels_without_power_level_doubling() -> None:
    """A hob with nine whole levels sends code n for level n (#115)."""
    state = {"ExtendedState": _undoubled(KM8684_ACTIVE, z1=1, z2=9, z3=12)}
    assert not parse_hob_extended_state(state["ExtendedState"]).power_levels_doubled
    assert [_hob_plate_step(state, i) for i in range(3)] == ["1", "9", "12"]


def test_codes_past_twelve_have_no_whole_level() -> None:
    state = {"ExtendedState": _undoubled(KM8684_ACTIVE, z1=13, z2=0, z3=102)}
    assert [_hob_plate_step(state, i) for i in range(3)] == [None, "off", "residual_heat_medium"]


def test_plate_step_follows_power_level_doubling() -> None:
    undoubled = {"PlateStep": [2, 9], "ExtendedState": _undoubled(KM8684_ACTIVE)}
    doubled = {"PlateStep": [2, 9], "ExtendedState": KM8684_ACTIVE}
    assert [_hob_plate_step(undoubled, i) for i in range(2)] == ["2", "9"]
    assert [_hob_plate_step(doubled, i) for i in range(2)] == ["1.5", "5"]
    assert [_hob_plate_step({"PlateStep": [2, 9]}, i) for i in range(2)] == ["1.5", "5"]
