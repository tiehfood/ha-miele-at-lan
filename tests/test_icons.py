"""Icon translations of the hob power level sensors (#120)."""
import json
from pathlib import Path

import pytest

from custom_components.miele_lan import enums

COMPONENT = Path(__file__).parent.parent / "custom_components" / "miele_lan"
ICONS = json.loads((COMPONENT / "icons.json").read_text())["entity"]["sensor"]
STRINGS = json.loads((COMPONENT / "strings.json").read_text())["entity"]["sensor"]
PLATES = [f"plate_{n}_step" for n in range(1, 7)]


def _icon(key: str, state: str) -> str:
    """Pick the icon the way the frontend does: state, then range, then default."""
    entry = ICONS[key]
    if state in entry.get("state", {}):
        return entry["state"][state]
    try:
        value = float(state)
    except ValueError:
        return entry["default"]
    below = [float(k) for k in entry["range"] if float(k) <= value]
    return entry["range"][_canonical(max(below))] if below else entry["default"]


def _canonical(value: float) -> str:
    return str(int(value)) if value.is_integer() else str(value)


def test_every_zone_has_the_same_icons() -> None:
    assert all(ICONS[key] == ICONS["plate_1_step"] for key in PLATES)


@pytest.mark.parametrize("key", PLATES)
def test_state_icons_name_real_states(key) -> None:
    assert set(ICONS[key]["state"]) <= set(STRINGS[key]["state"])


def test_range_keys_are_written_as_the_frontend_looks_them_up() -> None:
    assert all(k == _canonical(float(k)) for k in ICONS["plate_1_step"]["range"])


@pytest.mark.parametrize(
    ("state", "icon"),
    [
        ("off", "mdi:circle-outline"),
        ("residual_heat_high", "mdi:circle-outline"),
        ("1", "mdi:circle-slice-1"),
        ("1.5", "mdi:circle-slice-1"),
        ("6", "mdi:circle-slice-6"),
        ("7.5", "mdi:circle-slice-6"),
        ("8", "mdi:circle-slice-7"),
        ("9", "mdi:circle-slice-8"),
        ("12", "mdi:circle-slice-8"),
        ("boost_1", "mdi:alpha-b-circle-outline"),
        ("boost_2", "mdi:alpha-b-circle"),
        ("keep_warm", "mdi:alpha-w-circle-outline"),
    ],
)
def test_icon_follows_the_level(state, icon) -> None:
    assert _icon("plate_1_step", state) == icon


def test_every_level_the_hob_reports_gets_a_slice() -> None:
    levels = [v for v in enums.HobPlateStep.values() if v.replace(".", "").isdigit()]
    assert all(_icon("plate_1_step", v).startswith("mdi:circle-slice-") for v in levels)
