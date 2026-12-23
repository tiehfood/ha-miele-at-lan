"""Programme, phase and state entities of CM6 coffee machines."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.miele_lan import binary_sensor, sensor
from custom_components.miele_lan.const import MieleAppliance
from custom_components.miele_lan.coordinator import model_name
from custom_components.miele_lan.program_names import (
    CM6_PHASES,
    CM6_PROGRAMS,
    is_cm6,
    program_id_table,
    program_phase_table,
)
from tests.support import fake_entry

COFFEE = MieleAppliance.COFFEE_SYSTEM
ROOT = Path(__file__).parents[1] / "custom_components/miele_lan"
NEW_KEYS = {"program_id", "program_phase", "program_type", "coffee_remaining_time"}


@pytest.mark.parametrize(
    ("tech_type", "protocol", "expected"),
    [
        ("CM6160", 4, True),
        ("cm 6160", 3, True),
        ("CM6160", 2, False),
        ("CM6160", None, False),
        ("CM7750", 4, False),
        ("CVA6805", 4, False),
        ("", 4, False),
    ],
)
def test_cm6_gate(tech_type, protocol, expected) -> None:
    assert is_cm6(COFFEE, protocol, model_name({"tech_type": tech_type})) is expected


def test_cm6_tables() -> None:
    assert program_id_table(COFFEE, 4, "CM6160") is CM6_PROGRAMS
    assert program_phase_table(COFFEE, 4, "CM6160") is CM6_PHASES
    assert not is_cm6(MieleAppliance.OVEN, 4, "CM6160")


def test_cm6_names_are_translated() -> None:
    for file in ("strings.json", "translations/en.json", "translations/de.json"):
        sensors = json.loads((ROOT / file).read_text(encoding="utf-8"))["entity"]["sensor"]
        assert sensors["coffee_remaining_time"]["name"]
        for key in ("program_id", "program_id_raw"):
            assert set(CM6_PROGRAMS.values()) <= set(sensors[key]["state"]), (file, key)
        for key in ("program_phase", "program_phase_raw"):
            assert set(CM6_PHASES.values()) <= set(sensors[key]["state"]), (file, key)


@pytest.fixture
def coffee(new_coordinator):
    async def build(platform, tech_type, state, protocol=4):
        coord = new_coordinator(
            SimpleNamespace(route="000000000001", host="192.0.2.1"),
            entry=fake_entry(),
            ident={"device_type": 17, "protocol_version": protocol, "tech_type": tech_type},
            state=state,
            publish=True,
            register="coffee",
        )
        out = []
        await platform.async_setup_entry(coord.hass, coord.entry, out.extend)
        return {e.unique_id.removeprefix("000000000001_"): e for e in out}

    return build


def _state(**kwargs):
    # /State of a CM6160 (EK037, FW 04.05) that is switched off.
    return {
        "Status": 1, "ProgramType": 0, "ProgramID": 0, "ProgramPhase": 4352,
        "RemainingTime": [0, 0], "SignalInfo": False, "SignalFailure": False,
        "RemoteEnable": [15, 0, 0],
    } | kwargs


@pytest.mark.asyncio
async def test_cm6_switched_off(coffee) -> None:
    entities = await coffee(sensor, "CM6160", _state())
    assert {key: entities[key].native_value for key in NEW_KEYS} == dict.fromkeys(NEW_KEYS)
    assert entities["program_id_raw"].native_value == "no_program"
    assert entities["program_phase_raw"].native_value == "not_running"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("program_id", "phase", "expected"),
    [
        (24001, 4377, ("espresso", "grinding")),
        (24036, 4354, ("cappuccino", "hot_milk")),
        (24751, 4405, ("descaling", "rinse")),
        (24999, 4999, ("24999", "4999")),
    ],
)
async def test_cm6_running(coffee, program_id, phase, expected) -> None:
    entities = await coffee(sensor, "CM6160", _state(
        Status=5, ProgramID=program_id, ProgramPhase=phase, RemainingTime=[1, 12],
    ))
    assert (entities["program_id"].native_value, entities["program_phase"].native_value) == expected
    assert entities["coffee_remaining_time"].native_value == 72


@pytest.mark.asyncio
async def test_cm6_info_and_running(coffee) -> None:
    entities = await coffee(binary_sensor, "CM6160", _state(Status=5, SignalInfo=True))
    assert entities["info"].is_on
    assert entities["running"].is_on


@pytest.mark.asyncio
@pytest.mark.parametrize(("tech_type", "protocol"), [("CVA7440", 4), ("CM6160", 2)])
async def test_other_coffee_machines_unchanged(coffee, tech_type, protocol) -> None:
    entities = await coffee(sensor, tech_type, _state(), protocol)
    assert not NEW_KEYS & set(entities)
