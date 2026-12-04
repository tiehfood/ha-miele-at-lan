"""Washer programme ids the app names for DOP2 washers and washer-dryers."""
import json
from pathlib import Path

from custom_components.miele_lan.enums import WashingMachineProgramId

STRINGS = Path(__file__).parents[1] / "custom_components/miele_lan/strings.json"


def test_app_named_programmes_are_named() -> None:
    assert WashingMachineProgramId[49] == "express"
    assert WashingMachineProgramId[56] == "white_items"
    assert WashingMachineProgramId[177] == "quick_intense_wash"
    assert WashingMachineProgramId[215] == "sneaker_wash"
    assert WashingMachineProgramId[45] == "cool_air"
    assert WashingMachineProgramId[46] == "warm_air"


def test_every_programme_name_has_a_translation() -> None:
    states = json.loads(STRINGS.read_text())["entity"]["sensor"]["program_id"]["state"]
    assert set(WashingMachineProgramId.values()) <= set(states)
