"""Phase tables cover the app's GLOBAL_PHASE_DW_* (1792-1811), GLOBAL_PHASE_TD_* (512-539)
and the four oven-family ranges (OVEN, MICROWAVEOVEN, STEAMOVEN, STEAMOVENCOMBI)."""
import json
from pathlib import Path

import pytest

from custom_components.miele_lan import enums
from custom_components.miele_lan.enums import (
    ProgramPhaseDishwasher,
    ProgramPhaseMicrowave,
    ProgramPhaseMicrowaveOvenCombo,
    ProgramPhaseOven,
    ProgramPhaseSteamOven,
    ProgramPhaseSteamOvenCombi,
    ProgramPhaseSteamOvenMicro,
    ProgramPhaseTumbleDryer,
    ProgramPhaseWasherDryer,
)

COMPONENT_ROOT = Path(__file__).parents[1] / "custom_components/miele_lan"

OVEN_FAMILY_TABLES = {
    "ProgramPhaseOven": ProgramPhaseOven,
    "ProgramPhaseMicrowaveOvenCombo": ProgramPhaseMicrowaveOvenCombo,
    "ProgramPhaseSteamOven": ProgramPhaseSteamOven,
    "ProgramPhaseSteamOvenCombi": ProgramPhaseSteamOvenCombi,
    "ProgramPhaseSteamOvenMicro": ProgramPhaseSteamOvenMicro,
    "ProgramPhaseMicrowave": ProgramPhaseMicrowave,
}

APP_OVEN_FAMILY_PHASE_IDS = (
    3072, 3073, 3074, 3075, 3076, 3077, 3078, 3079, 3080, 3081, 3082, 3083, 3084,
    3094, 3098, 3099,
    3328, 3329, 3330, 3331, 3332, 3333, 3334, 3335, 3336, 3337, 3338, 3339, 3340,
    3350, 3354,
    3840, 3842, 3843, 3844, 3845, 3846, 3861, 3862, 3863, 3866,
    7936, 7938, 7939, 7940, 7941, 7942,
    7957, 7958, 7959, 7960, 7961, 7962, 7963, 7964, 7965, 7966, 7967,
)

PHASE_TABLES = {
    name: getattr(enums, name) for name in dir(enums) if name.startswith("ProgramPhase")
}


def test_every_dishwasher_phase_is_named() -> None:
    assert [p for p in range(1792, 1812) if p not in ProgramPhaseDishwasher] == []


def test_dishwasher_tail_phases() -> None:
    assert ProgramPhaseDishwasher[1807] == "post_rinse"
    assert ProgramPhaseDishwasher[1810] == "fan_run"
    assert ProgramPhaseDishwasher[1811] == "auto_open"


def test_every_dryer_phase_is_named() -> None:
    for table in (ProgramPhaseTumbleDryer, ProgramPhaseWasherDryer):
        assert [p for p in range(512, 540) if p not in table] == []
        assert table[525] == "hygiene"


def test_app_oven_family_id_list() -> None:
    assert len(APP_OVEN_FAMILY_PHASE_IDS) == len(set(APP_OVEN_FAMILY_PHASE_IDS)) == 58


@pytest.mark.parametrize("name", OVEN_FAMILY_TABLES)
def test_every_app_oven_family_phase_is_named(name: str) -> None:
    table = OVEN_FAMILY_TABLES[name]
    assert [p for p in APP_OVEN_FAMILY_PHASE_IDS if p not in table] == []


@pytest.mark.parametrize("name", OVEN_FAMILY_TABLES)
def test_oven_family_names_follow_the_app(name: str) -> None:
    table = OVEN_FAMILY_TABLES[name]
    assert table[7942] == "process_finished"
    assert table[3336] == "searing"
    assert table[3337] == "roasting"
    assert table[3840] == "not_running"
    assert table[7936] == "not_running"
    assert table[0] == "not_running"
    assert table[65535] == "not_running"


def test_oven_family_per_type_names_are_kept() -> None:
    assert ProgramPhaseMicrowave[3329] == "heating"
    assert ProgramPhaseSteamOvenMicro[3329] == "heating"
    assert ProgramPhaseMicrowaveOvenCombo[3339] == "cooling_phase"
    assert ProgramPhaseOven[3073] == "heating_up"
    assert ProgramPhaseOven[3074] == "process_running"
    assert ProgramPhaseOven[3330] == "process_running"
    assert ProgramPhaseOven[3329] == "heating_up_phase"
    for table in (
        ProgramPhaseMicrowaveOvenCombo,
        ProgramPhaseSteamOven,
        ProgramPhaseSteamOvenCombi,
        ProgramPhaseSteamOvenMicro,
    ):
        assert table[3863] == "steam_reduction"


@pytest.mark.parametrize(
    "path", ["translations/en.json", "translations/de.json", "strings.json"]
)
@pytest.mark.parametrize("sensor", ["program_phase", "program_phase_raw"])
def test_every_phase_name_has_a_label(path: str, sensor: str) -> None:
    states = json.loads((COMPONENT_ROOT / path).read_text(encoding="utf-8"))[
        "entity"
    ]["sensor"][sensor]["state"]
    missing = {
        f"{name}[{phase}]={value}"
        for name, table in PHASE_TABLES.items()
        for phase, value in table.items()
        if value not in states
    }
    assert missing == set()
