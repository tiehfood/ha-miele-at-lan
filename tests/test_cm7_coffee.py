"""Programme and phase names for CM7 coffee machines (#121)."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.const import EntityCategory

from custom_components.miele_lan import sensor
from custom_components.miele_lan.const import CYCLE_FAMILY, MieleAppliance
from custom_components.miele_lan.coordinator import model_name
from custom_components.miele_lan.program_names import (
    CM7_PHASES,
    CM7_PROGRAMS,
    is_cm7,
    program_id_table,
    program_phase_table,
)
from tests.support import fake_entry

COFFEE = MieleAppliance.COFFEE_SYSTEM
ROOT = Path(__file__).parents[1] / "custom_components/miele_lan"
PROGRAM_KEYS = ("program_id", "program_phase", "program_id_raw", "program_phase_raw")


@pytest.mark.parametrize(
    ("tech_type", "protocol", "expected"),
    [
        ("CM7750", 4, True),
        ("CM7750", 3, True),
        ("cm7750", 4, True),
        ("CM 7750", 4, True),
        ("CM7750", 2, False),
        ("CM7750", None, False),
        ("CVA7440", 4, False),
        ("CM6360", 4, False),
        ("CVA6xxx", 4, False),
    ],
)
def test_cm7_gate_follows_the_app(tech_type, protocol, expected) -> None:
    assert is_cm7(COFFEE, protocol, model_name({"tech_type": tech_type})) is expected


def test_cm7_gate_needs_a_coffee_machine() -> None:
    assert not is_cm7(MieleAppliance.OVEN, 4, "CM7750")


def test_cm7_tables_only_for_cm7() -> None:
    assert program_id_table(COFFEE, 4, "CM7750") is CM7_PROGRAMS
    assert program_phase_table(COFFEE, 3, "CM7750") is CM7_PHASES
    for protocol, model in ((2, "CM7750"), (None, "CM7750"), (4, "CVA7440"), (4, "")):
        assert program_id_table(COFFEE, protocol, model) is None
        assert program_phase_table(COFFEE, protocol, model) is None
    for device_type in MieleAppliance:
        if device_type is not COFFEE:
            assert program_phase_table(device_type, 4, "CM7750") is None


def test_cm7_programme_table() -> None:
    assert CM7_PROGRAMS == {
        24000: "no_program",
        24001: "ristretto",
        24002: "espresso",
        24003: "coffee",
        24004: "long_coffee",
        24005: "cappuccino",
        24006: "cappuccino_italiano",
        24007: "latte_macchiato",
        24008: "caffe_latte",
        24009: "caffe_americano",
        24010: "espresso_macchiato",
        24011: "long_black",
        24012: "flat_white",
        24013: "cafe_au_lait",
        24014: "green_tea",
        24015: "black_tea",
        24016: "herbal_tea",
        24017: "fruit_tea",
        24018: "hot_water",
        24019: "milk_froth",
        24020: "hot_milk",
        24030: "coffee_pot",
        24031: "teapot",
        24060: "waiting_at_appliance",
    }


def test_cm7_phase_table() -> None:
    assert CM7_PHASES == {
        10000: "not_running",
        10001: "waiting_at_appliance",
        10003: "waiting_at_appliance",
        24001: "heating_up",
        24002: "espresso",
        24003: "espresso",
        24004: "hot_milk",
        24005: "milk_froth",
        24006: "hot_water",
    }


def test_cm7_names_are_translated() -> None:
    for file in ("strings.json", "translations/en.json", "translations/de.json"):
        sensors = json.loads((ROOT / file).read_text(encoding="utf-8"))["entity"]["sensor"]
        for key in ("program_id", "program_id_raw"):
            assert set(CM7_PROGRAMS.values()) <= set(sensors[key]["state"]), (file, key)
        for key in ("program_phase", "program_phase_raw"):
            assert set(CM7_PHASES.values()) <= set(sensors[key]["state"]), (file, key)


@pytest.mark.parametrize(
    ("lang", "texts"),
    [
        ("en", ("Coffee pot", "Espresso", "Waiting at the appliance", "No program", "Not running")),
        ("de", ("Kaffeekanne", "Espresso", "Wartet am Gerät", "Kein Programm", "Außer Betrieb")),
    ],
)
def test_cm7_texts(lang, texts) -> None:
    sensors = json.loads((ROOT / f"translations/{lang}.json").read_text(encoding="utf-8"))
    sensors = sensors["entity"]["sensor"]
    programme, phase = sensors["program_id"]["state"], sensors["program_phase"]["state"]
    assert (
        programme["coffee_pot"],
        phase["espresso"],
        phase["waiting_at_appliance"],
        programme["no_program"],
        phase["not_running"],
    ) == texts


def test_cycle_family_always_shows_programmes() -> None:
    defs = [d for d in sensor.SENSOR_TYPES if d.description.key in PROGRAM_KEYS]
    assert len(defs) == 4
    for d in defs:
        assert set(d.types) == {*CYCLE_FAMILY, COFFEE}
        for device_type in CYCLE_FAMILY:
            coord = SimpleNamespace(
                device_type=device_type,
                protocol_version=4,
                data=SimpleNamespace(ident={"tech_type": "CM7750"}),
            )
            assert d.supported_fn(coord)


@pytest.fixture
def coffee(new_coordinator):
    async def build(tech_type, protocol, state):
        ident = {"device_type": 17, "protocol_version": protocol}
        if tech_type:
            ident["tech_type"] = tech_type
        coord = new_coordinator(
            SimpleNamespace(route="000000000001", host="192.0.2.1"),
            entry=fake_entry(),
            ident=ident,
            state=state,
            publish=True,
            register="coffee",
        )
        out = []
        await sensor.async_setup_entry(coord.hass, coord.entry, out.extend)
        return coord, {e.unique_id.removeprefix("000000000001_"): e for e in out}

    return build


def _state(status, program_id, phase):
    return {"Status": status, "ProgramID": program_id, "ProgramPhase": phase}


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", [3, 4])
async def test_cm7_gets_programme_sensors(coffee, protocol) -> None:
    _, entities = await coffee("CM7750", protocol, _state(5, 24030, 24002))
    for key in ("program_id", "program_phase"):
        assert entities[key].entity_registry_enabled_default is not False
        assert entities[key].entity_category is None
    for key in ("program_id_raw", "program_phase_raw"):
        assert entities[key].entity_registry_enabled_default is False
        assert entities[key].entity_category is EntityCategory.DIAGNOSTIC
    assert "program_type" not in entities
    assert "remaining_time" not in entities


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tech_type", "protocol"),
    [("CVA7440", 4), ("", 4), ("CM7750", 2), ("CM7750", None)],
)
async def test_other_coffee_machines_get_no_programme_sensors(coffee, tech_type, protocol) -> None:
    _, entities = await coffee(tech_type, protocol, _state(5, 24030, 24002))
    assert not set(PROGRAM_KEYS) & set(entities)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "program_id", "phase", "expected"),
    [
        (5, 24030, 24002, ("coffee_pot", "espresso", "coffee_pot", "espresso")),
        (5, 24031, 24001, ("teapot", "heating_up", "teapot", "heating_up")),
        (5, 24031, 24006, ("teapot", "hot_water", "teapot", "hot_water")),
        (
            5, 24060, 10001,
            ("waiting_at_appliance", "waiting_at_appliance")
            + ("waiting_at_appliance", "waiting_at_appliance"),
        ),
        (2, 24000, 10000, (None, None, "no_program", "not_running")),
        (5, 24050, 10002, ("24050", "10002", "24050", "10002")),
    ],
)
async def test_cm7_reported_states(coffee, status, program_id, phase, expected) -> None:
    _, entities = await coffee("CM7750", 4, _state(status, program_id, phase))
    assert tuple(entities[key].native_value for key in PROGRAM_KEYS) == expected
