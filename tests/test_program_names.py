"""Programme names follow the protocol generation, as in the Miele app."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.miele_lan import enums, laundry_programs, oven_programs_dop1
from custom_components.miele_lan.const import MieleAppliance
from custom_components.miele_lan.program_names import (
    CM7_PROGRAMS,
    DISHWASHER_NEW,
    DISHWASHER_OLD,
    program_id_table,
)
from custom_components.miele_lan.sensor import _program_name

ROOT = Path(__file__).parents[1] / "custom_components/miele_lan"
OLD_OVEN_TABLES = (
    oven_programs_dop1.OVEN,
    oven_programs_dop1.OVEN_CLASS_1_2,
    oven_programs_dop1.OVEN_MICROWAVE,
    oven_programs_dop1.STEAM_OVEN,
    oven_programs_dop1.STEAM_OVEN_COMBI,
    oven_programs_dop1.STEAM_OVEN_COMBI_CLASS_3_4,
    oven_programs_dop1.STEAM_OVEN_MICRO,
)

LAUNDRY_TABLES = (
    laundry_programs.WASHER_OLD_PROTOCOL,
    laundry_programs.WASHER_NEW_PROTOCOL,
    laundry_programs.WASHER_SEMI_PROFESSIONAL,
    laundry_programs.DRYER_NEW_PROTOCOL,
    laundry_programs.DRYER_SEMI_PROFESSIONAL,
    laundry_programs.DRYER_OLD_PROTOCOL_TENS,
)


def _name(device_type, protocol, model, program_id):
    return program_id_table(device_type, protocol, model).get(program_id)


@pytest.mark.parametrize(
    ("device_type", "model", "program_id", "name"),
    [
        (MieleAppliance.OVEN, "H6660BP", 10, "conventional_heat"),
        (MieleAppliance.OVEN, "H6660BP", 11, "pyrolytic"),
        (MieleAppliance.OVEN, "H6660BP", 4, "full_grill"),
        (MieleAppliance.OVEN, "H6160B", 4, "economy_grill"),
        (MieleAppliance.OVEN, "H6260B", 7, "conventional_heat"),
        (MieleAppliance.OVEN_MICROWAVE, "H6800BM", 8, "fan_grill"),
        (MieleAppliance.STEAM_OVEN, "DG6600", 1, "steam_cooking"),
        (MieleAppliance.STEAM_OVEN_COMBI, "DGC6660", 13, "steam_cooking"),
        (MieleAppliance.STEAM_OVEN_COMBI, "DGC6400", 14, "sous_vide"),
    ],
)
def test_older_ovens_use_the_table_of_their_type(device_type, model, program_id, name):
    assert _name(device_type, 2, model, program_id) == name


def test_owner_reported_tables_agree_with_the_older_oven_tables() -> None:
    for model_table, table, skip in (
        (enums.H6860BPProgramId, oven_programs_dop1.OVEN, ()),
        (enums.H6800BMXProgramId, oven_programs_dop1.OVEN_MICROWAVE, (15,)),
        (enums.DGC6860DProgramId, oven_programs_dop1.STEAM_OVEN_COMBI, (61,)),
    ):
        for program_id, name in model_table.items():
            if program_id not in skip:
                assert table[program_id] == name, program_id


def test_newer_ovens_share_one_id_space() -> None:
    assert _name(MieleAppliance.OVEN, 4, "H7860BP", 8) == "steam_cooking"
    assert _name(MieleAppliance.OVEN, 4, "H7860BP", 13) == "fan_plus"
    assert _name(MieleAppliance.OVEN, 4, "H7860BP", 26) == "pyrolytic"
    assert _name(MieleAppliance.STEAM_OVEN_COMBI, 4, "DGC7860", 2031) == "artichokes_small"
    assert _name(MieleAppliance.STEAM_OVEN_COMBI, 4, "DGC7860", 54) == "quick_microwave"
    assert _name(MieleAppliance.STEAM_OVEN_MICRO, 4, "DGM7840", 54) == "quick_mw"


def test_dishwasher_ids_that_differ_by_generation() -> None:
    assert _name(MieleAppliance.DISHWASHER, 4, "G7655", 44) == "power_wash"
    assert _name(MieleAppliance.DISHWASHER, 2, "G6992", 44) == "glasses_warm"
    assert _name(MieleAppliance.DISHWASHER, 4, "G7310", 8) == "automatic"
    assert _name(MieleAppliance.DISHWASHER, 2, "G6992", 9) == "automatic"
    assert _name(MieleAppliance.DISHWASHER, 4, "G7310", 9) == "solar_save"
    assert _name(MieleAppliance.DISHWASHER_SEMI_PROFESSIONAL, 2, "PG8133", 28) == "eco"
    assert _name(MieleAppliance.DISHWASHER, 4, "G7655", 205) == "intensive"


def test_no_generation_table_for_other_cases() -> None:
    assert program_id_table(MieleAppliance.OVEN, None, "H6660BP") is None
    assert program_id_table(MieleAppliance.DIALOG_OVEN, 2, "DO7860") is None
    assert program_id_table(MieleAppliance.WASHING_MACHINE, None, "WWE360") is None
    assert program_id_table(MieleAppliance.DRYER_PROFESSIONAL, 4, "PDR908") is None
    assert program_id_table(MieleAppliance.HOB_INDUCTION, 2, "KM7897") is None


def test_washer_ids_that_differ_by_generation() -> None:
    newer = program_id_table(MieleAppliance.WASHING_MACHINE, 4, "WWE360")
    older = program_id_table(MieleAppliance.WASHER_DRYER, 2, "WTZH730")
    assert (newer[1], older[1]) == ("cottons", "cottons")
    assert (newer[2], older[2]) == ("normal", "cottons")
    assert (newer[61], older[61]) == ("down_duvets", "bed_linen")
    assert (newer[128], older[128]) == ("baby_towels", "bathrobes")
    assert older[7] == "express_20" and 7 not in newer
    semi = program_id_table(MieleAppliance.WASHING_MACHINE_SEMI_PROFESSIONAL, 4, "PWM507")
    assert (semi[1], semi[153], semi[49]) == ("white_items", "pro_cotton", "express")


def test_newer_dryers_report_the_programme_number() -> None:
    table = program_id_table(MieleAppliance.TUMBLE_DRYER, 4, "TWR780WP")
    assert table[2] == "cottons"
    assert table[20] == "large_pillows"
    assert table[25] == "extra_quiet"
    assert table[60] == "dry_fresh"
    assert 21 not in table and 90 not in table
    semi = program_id_table(MieleAppliance.TUMBLE_DRYER_SEMI_PROFESSIONAL, 4, "PDR507")
    assert (semi[26], semi[30], semi[2]) == ("pro_cotton", "synthetic_bedding", "cottons")


# 25 and 26 were read from a TMV840WP (Cottons, and Cottons with Eco), 31 from
# a TMR840WP (Minimum iron).
def test_older_dryers_report_ten_times_the_programme_number() -> None:
    table = program_id_table(MieleAppliance.TUMBLE_DRYER, 2, "TMR840WP")
    assert (table[25], table[26], table[31]) == ("cottons", "cottons_eco", "minimum_iron")
    assert (table[20], table[66], table[200], table[255]) == (
        "cottons", "warm_air", "large_pillows", "extra_quiet",
    )
    assert table[24] == "cottons"
    assert table[9] == "cottons_eco"
    tmv = program_id_table(MieleAppliance.TUMBLE_DRYER, 2, "TMV840WP")
    assert (tmv[24], tmv[25]) == ("cottons_hygiene", "cottons")


def _coordinator(device_type, protocol, tech_type):
    return SimpleNamespace(
        device_type=device_type,
        protocol_version=protocol,
        data=SimpleNamespace(ident={"tech_type": tech_type}),
    )


def test_sensor_prefers_model_then_generation_then_type() -> None:
    older = _coordinator(MieleAppliance.OVEN, 2, "H 6660 BP")
    assert _program_name(older, {"ProgramID": 10}) == "conventional_heat"
    assert _program_name(older, {"ProgramID": 60000}) == "60000"
    reported = _coordinator(MieleAppliance.OVEN_MICROWAVE, 2, "H6800BMX")
    assert _program_name(reported, {"ProgramID": 15}) == "browning"
    unknown = _coordinator(MieleAppliance.OVEN, None, "")
    assert _program_name(unknown, {"ProgramID": 10}) == "full_grill"
    washer = _coordinator(MieleAppliance.WASHING_MACHINE, 4, "WWE360")
    assert _program_name(washer, {"ProgramID": 1}) == "cottons"
    dryer = _coordinator(MieleAppliance.TUMBLE_DRYER, None, "")
    assert _program_name(dryer, {"ProgramID": 31}) == "bed_linen"


def test_every_name_is_translated() -> None:
    names = set(DISHWASHER_NEW.values()) | set(DISHWASHER_OLD.values())
    names |= set(enums.OvenProgramId.values()) | set(CM7_PROGRAMS.values())
    for table in OLD_OVEN_TABLES + LAUNDRY_TABLES:
        names |= set(table.values())
    for file in ("strings.json", "translations/en.json", "translations/de.json"):
        sensors = json.loads((ROOT / file).read_text(encoding="utf-8"))["entity"]["sensor"]
        for key in ("program_id", "program_id_raw"):
            missing = names - set(sensors[key]["state"])
            assert not missing, f"{file} {key}: {sorted(missing)[:10]}"
