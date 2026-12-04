"""Programme names follow the protocol generation, as in the Miele app."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.miele_lan import enums, oven_programs_dop1
from custom_components.miele_lan.const import MieleAppliance
from custom_components.miele_lan.program_names import (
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
    assert program_id_table(MieleAppliance.WASHING_MACHINE, 4, "WWE360") is None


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


def test_every_name_is_translated() -> None:
    names = set(DISHWASHER_NEW.values()) | set(DISHWASHER_OLD.values())
    names |= set(enums.OvenProgramId.values())
    for table in OLD_OVEN_TABLES:
        names |= set(table.values())
    for file in ("strings.json", "translations/en.json", "translations/de.json"):
        sensors = json.loads((ROOT / file).read_text(encoding="utf-8"))["entity"]["sensor"]
        for key in ("program_id", "program_id_raw"):
            missing = names - set(sensors[key]["state"])
            assert not missing, f"{file} {key}: {sorted(missing)[:10]}"
