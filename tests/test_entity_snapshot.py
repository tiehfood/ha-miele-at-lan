"""Characterisation snapshot of the entities every appliance gets.

For each scenario a data-only coordinator is built and every platform in
`PLATFORMS` runs its `async_setup_entry`. The data the coordinator reads on a
slow cadence (DOP2 2/119, 2/1585, 2/1584, 2/1574, 2/131 and the Dop1 hood
filter grades) arrives afterwards and the coordinator listeners fire, so entities
added late are part of the snapshot too. Each entity is recorded with its
platform, unique_id, translation_key, device_class, entity_category, whether
it is enabled by default, whether it is available, when it was added and the
value it shows for that data.

Scenarios:
  * every MieleAppliance except UNKNOWN on a DOP2 protocol (4), with a
    /State that carries the fields of its family;
  * the same on ProtocolVersion 2 for the types whose entities depend on it
    (hoods, dish warmers, coffee systems, washing machines, tumble dryers);
  * an appliance on protocol 4 whose DeviceType 39 MieleAppliance does not
    map, so it resolves to UNKNOWN;
  * the model captures in tests/fixtures.

Slow data follows the coordinator's own gates: DOP2 leaves only for appliances
off protocol 2, filter grades only for a hood on protocol 2.

A difference to tests/snapshots/entities.json fails the test. After a change
that is meant to alter the entities, regenerate the snapshot on purpose and
review its diff:

    MIELE_UPDATE_SNAPSHOTS=1 virtenv/bin/python -m pytest tests/test_entity_snapshot.py
"""
from __future__ import annotations

import datetime as dt
import importlib
import json
import os
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.miele_lan import PLATFORMS, program_names, sensor as sensor_mod
from custom_components.miele_lan.const import (
    COOLING_FAMILY,
    DISHWASHER_FAMILY,
    DRYER_TYPES,
    HOB_FAMILY,
    LAUNDRY_FAMILY,
    OVEN_FAMILY,
    WASHER_TYPES,
    WINE_FAMILY,
    MieleAppliance,
)
from custom_components.miele_lan.dop2 import (
    Notifications,
    parse_dryer_options,
    parse_global_device_context,
    parse_program_list,
)
from tests.support import fake_entry, fixture_bytes, fixture_json, run_unloads

SNAPSHOT = Path(__file__).parent / "snapshots" / "entities.json"
UPDATE = os.environ.get("MIELE_UPDATE_SNAPSHOTS") == "1"

FAB = "000000000001"
NOW = dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.timezone.utc)
SENTINEL = -32768

WASHERS = (
    MieleAppliance.WASHING_MACHINE,
    MieleAppliance.WASHING_MACHINE_SEMI_PROFESSIONAL,
    MieleAppliance.WASHING_MACHINE_PROFESSIONAL,
    MieleAppliance.WASHER_DRYER,
)
DRYING = (*DRYER_TYPES, MieleAppliance.WASHER_DRYER)
PROGRAMMED = (
    *OVEN_FAMILY, *LAUNDRY_FAMILY, *DISHWASHER_FAMILY,
    MieleAppliance.COFFEE_SYSTEM, MieleAppliance.DISH_WARMER,
    MieleAppliance.ROBOT_VACUUM_CLEANER,
)
LAUNDRY_PROGRAM_SELECT = (
    MieleAppliance.WASHING_MACHINE,
    MieleAppliance.TUMBLE_DRYER,
    MieleAppliance.WASHER_DRYER,
)
PROTOCOL_2_VARIANTS = (
    MieleAppliance.HOOD,
    MieleAppliance.DISH_WARMER,
    MieleAppliance.COFFEE_SYSTEM,
    MieleAppliance.WASHING_MACHINE,
    MieleAppliance.TUMBLE_DRYER,
)

PROGRAM_PHASE: dict[MieleAppliance, int] = {
    **{t: 257 for t in WASHERS},
    **{t: 514 for t in DRYER_TYPES},
    **{t: 1795 for t in DISHWASHER_FAMILY},
    MieleAppliance.OVEN: 3074,
    MieleAppliance.STEAM_OVEN_COMBI: 3074,
    MieleAppliance.DIALOG_OVEN: 3074,
    MieleAppliance.OVEN_MICROWAVE: 3330,
    MieleAppliance.MICROWAVE: 3330,
    MieleAppliance.STEAM_OVEN_MICRO: 3330,
    MieleAppliance.STEAM_OVEN: 7938,
    MieleAppliance.STEAM_OVEN_MK2: 7938,
    MieleAppliance.DISH_WARMER: 3094,
    MieleAppliance.COFFEE_SYSTEM: 4353,
    MieleAppliance.ROBOT_VACUUM_CLEANER: 5889,
}

# DAS 4630 hood on protocol 2, light at its first button step: dimmable light
# and a second booster level (same capture as test_hood_extended_state.py).
HOOD_EXTENDED_STATE = (
    "001201010400000055550000000000000032002900B4002900000000000009000100C013"
    "1001C0000000000000000000000000000000000000000000000009000000"
)


def _sample(fixture: str, label: str) -> str:
    return next(s for s in fixture_json(fixture) if s["label"] == label)["ExtendedState"]


def generic_state(device_type: MieleAppliance) -> dict[str, Any]:
    state: dict[str, Any] = {
        "Status": 5,
        "SignalInfo": False,
        "SignalFailure": False,
        "SignalDoor": False,
        "RemoteEnable": [15, 0, 0],
        "StandbyState": 1,
    }
    if device_type in PROGRAMMED:
        state |= {
            "ProgramID": 24000 if device_type is MieleAppliance.COFFEE_SYSTEM else 1,
            "ProgramPhase": PROGRAM_PHASE[device_type],
            "ProgramType": 1,
            "RemainingTime": [0, 42],
            "ElapsedTime": [0, 18],
            "StartTime": [0, 0],
            "ProcessAction": 0,
            "DeviceAction": 0,
        }
    if device_type in LAUNDRY_FAMILY:
        state |= {
            "RemoteEnable": [15, 1, 0],
            "Temperature": [SENTINEL] * 3,
            "TargetTemperature": [4000, SENTINEL, SENTINEL],
        }
    if device_type in WASHERS:
        state["SpinningSpeed"] = 1400
    if device_type in DRYING:
        state["DryingStep"] = 2
    if device_type in OVEN_FAMILY:
        state |= {
            "Temperature": [18050, 4500, SENTINEL],
            "TargetTemperature": [18000, 6000, SENTINEL],
            "Light": 2,
            "SyncState": 1,
        }
    if device_type in HOB_FAMILY:
        state |= {
            "PlateStep": [0, 4, 10, 0, 0, 0],
            "PlateRemainingHeat": [0, 0, 0, 2, 0, 0],
            "PlateRemainingMinutes": [0, 5, 0, 0, 0, 0],
            "SyncState": 1,
        }
    if device_type in COOLING_FAMILY:
        state |= {
            "Temperature": [500, -1807, SENTINEL],
            "TargetTemperature": [400, -1800, SENTINEL],
            "DoorStates": [[2, 0], [1, 0], [0, 0]],
        }
    if device_type in WINE_FAMILY:
        state |= {
            "Temperature": [1200, 800, SENTINEL],
            "TargetTemperature": [1100, 900, SENTINEL],
            "DoorStates": [[2, 0], [2, 0], [0, 0]],
            "Light": 2,
        }
    if device_type is MieleAppliance.COFFEE_SYSTEM:
        state["Light"] = 1
    if device_type is MieleAppliance.HOOD:
        state |= {
            "Light": 1,
            "VentilationStep": 2,
            "ExtendedState": HOOD_EXTENDED_STATE,
        }
    return state


def ident(device_type: MieleAppliance, protocol_version: int, model: str = "") -> dict[str, Any]:
    result = {
        "device_type": int(device_type),
        "protocol_version": protocol_version,
        "xkm_tech_type": "EK057",
        "xkm_release_version": "09.14",
        "mat_number": "11111111",
        "fab_number": FAB,
    }
    if model:
        result["tech_type"] = model
    return result


WLAN = {
    "IP": "203.0.113.10",
    "SSID": "example",
    "RSSI": -61,
    "Percentage": 78,
    "Gateway": "203.0.113.1",
    "DNS1": "203.0.113.1",
}


def late_data(
    device_type: MieleAppliance, protocol_version: int, model: str = ""
) -> dict[str, Any]:
    """What the slow reads deliver, gated like the coordinator reads them."""
    data: dict[str, Any] = {"dop2": {}}
    if protocol_version == 2:
        if device_type is MieleAppliance.HOOD:
            data["dop2"] = {"grease_filter_grade": 2, "charcoal_filter_grade": 1}
        return data
    if device_type in (*OVEN_FAMILY, *LAUNDRY_FAMILY):
        data["dop2"] = {"hours_of_operation": {"total": 754}}
    if device_type in DISHWASHER_FAMILY:
        data["device_context"] = parse_global_device_context(fixture_bytes("g7655_dop2_1585.hex"))
        data["program_list"] = parse_program_list(fixture_bytes("g7655_dop2_1584.hex"))
        data["notifications"] = Notifications(info_ids=(170,))
    elif device_type in DRYER_TYPES:
        data["device_context"] = parse_global_device_context(fixture_bytes("tel785wp_dop2_1585.hex"))
    elif device_type in WASHER_TYPES:
        data["device_context"] = parse_global_device_context(fixture_bytes("wej885_dop2_1585.hex"))
    elif device_type is MieleAppliance.WASHER_DRYER:
        # The WTW870 is a washer-dryer, so its capture only fits that type.
        data["device_context"] = parse_global_device_context(fixture_bytes("wtw870_dop2_1585.hex"))
    elif program_names.is_cm7(device_type, protocol_version, model):
        data["device_context"] = parse_global_device_context(fixture_bytes("cm7750_dop2_1585.hex"))
    if "device_context" in data:
        data["door_state"] = data["device_context"].get("door_state")
    # The module in ident() is an EK057, so a tumble dryer passes the
    # coordinator's EK037 gate for the programme list and its options.
    if device_type in LAUNDRY_PROGRAM_SELECT:
        data["program_list"] = parse_program_list(fixture_bytes("twh780wp_dop2_1584.hex"))
    if device_type is MieleAppliance.TUMBLE_DRYER:
        data["dryer_options"] = parse_dryer_options(
            fixture_bytes("twh780wp_dop2_1574_cottons_hand_iron.hex")
        )
    return data


def scenario(
    device_type: MieleAppliance,
    protocol_version: int,
    *,
    model: str = "",
    **state: Any,
) -> dict[str, Any]:
    return {
        "ident": ident(device_type, protocol_version, model),
        "state": generic_state(device_type) | state,
        "late": late_data(device_type, protocol_version, model),
    }


SCENARIOS: dict[str, dict[str, Any]] = {
    **{
        f"{t.name.lower()}.pv4": scenario(t, 4)
        for t in MieleAppliance
        if t is not MieleAppliance.UNKNOWN
    },
    **{f"{t.name.lower()}.pv2": scenario(t, 2) for t in PROTOCOL_2_VARIANTS},
    "unmapped_type_39.pv4": {
        "ident": ident(MieleAppliance.UNKNOWN, 4) | {"device_type": 39},
        "state": generic_state(MieleAppliance.UNKNOWN),
        "late": late_data(MieleAppliance.UNKNOWN, 4),
    },
    "model.g6992_dishwasher": scenario(
        MieleAppliance.DISHWASHER, 2, model="G6992",
        ExtendedState=_sample("g6992_dishwasher.json", "Automatic, 0.4 kWh and 3.8 l"),
    ),
    "model.g6865_dishwasher": scenario(
        MieleAppliance.DISHWASHER, 2, model="G6865",
        ExtendedState=_sample("g6992_dishwasher.json", "Automatic, 0.4 kWh and 3.8 l"),
    ),
    # Dop1 0x8907 after the #125 captures: Short, Energy save, Extra dry and
    # Intensive lower basket shown, Short chosen.
    "model.g6840_dishwasher": scenario(MieleAppliance.DISHWASHER, 2, model="G6840") | {
        "late": {"dop2": {}, "dishwasher_options": 0x01, "dishwasher_options_seen": 0x0F},
    },
    # Device type 13 as the captures' ExtendedState header (0x0D) says;
    # ProgramIDs 4 and 2 are the ones the oven reported for Fan plus and
    # Auto roast (test_oven_program_id.py).
    "model.h6800bmx_oven": scenario(
        MieleAppliance.OVEN_MICROWAVE, 2, model="H6800BMX",
        ProgramID=4,
        Temperature=[SENTINEL] * 3,
        TargetTemperature=[10000, SENTINEL, SENTINEL],
        Light=0,
        ExtendedState=_sample("h6800bmx_oven.json", "heating toward target, 72.25 C"),
    ),
    "model.h6800bmx_oven_probe": scenario(
        MieleAppliance.OVEN_MICROWAVE, 2, model="H6800BMX",
        ProgramID=2,
        Temperature=[SENTINEL] * 3,
        TargetTemperature=[18000, 6000, SENTINEL],
        Light=0,
        ExtendedState=_sample("h6800bmx_oven_probe.json", "Auto roasting, probe 26 C on the display"),
    ),
    # Identifies as an ordinary induction hob, see hob_extractor_speed_supported.
    "model.kmda7876_extractor": scenario(
        MieleAppliance.HOB_INDUCTION, 2, model="KMDA7876",
        ExtendedState=_sample("kmda7876_extractor.json", "level_2"),
    ),
    "model.cm7750_coffee": scenario(
        MieleAppliance.COFFEE_SYSTEM, 4, model="CM7750",
        ProgramID=24030,
        ProgramPhase=24002,
    ),
    "model.cm6160_coffee": scenario(
        MieleAppliance.COFFEE_SYSTEM, 4, model="CM6160",
        ProgramID=24001,
        ProgramPhase=4377,
    ),
    "model.wmv960_washer": scenario(
        MieleAppliance.WASHING_MACHINE, 2, model="WMV960",
        ExtendedState=_sample("wmv960_washer.json", "main wash, 1.4 kWh and 23 l"),
    ),
}


def _value(platform: str, entity: Any) -> Any:
    if platform in ("sensor", "number"):
        return entity.native_value
    if platform in ("binary_sensor", "switch"):
        return entity.is_on
    if platform == "select":
        return entity.current_option
    if platform == "fan":
        return {
            "is_on": entity.is_on,
            "percentage": entity.percentage,
            "preset_mode": entity.preset_mode,
            "preset_modes": entity.preset_modes,
        }
    if platform == "light":
        return {
            "is_on": entity.is_on,
            "brightness": entity.brightness,
            "color_mode": entity.color_mode,
        }
    return None


def _record(platform: str, added: str, entity: Any) -> dict[str, Any]:
    try:
        value = _value(platform, entity)
    except Exception as err:  # noqa: BLE001
        value = {"raises": type(err).__name__}
    return {
        "platform": platform,
        "unique_id": entity.unique_id,
        "translation_key": entity.translation_key,
        "device_class": entity.device_class,
        "entity_category": entity.entity_category,
        "enabled_default": entity.entity_registry_enabled_default,
        "available": entity.available,
        "added": added,
        "value": value,
    }


def _json_default(value: Any) -> Any:
    if isinstance(value, dt.datetime):
        return value.isoformat()
    raise TypeError(f"not JSON serialisable: {value!r}")


def _normalise(data: Any) -> Any:
    return json.loads(json.dumps(data, default=_json_default))


async def _entities(new_coordinator, spec: dict[str, Any]) -> list[dict[str, Any]]:
    unloads: list = []
    entry = fake_entry("snapshot", unloads)
    coord = new_coordinator(
        SimpleNamespace(route=FAB, host="203.0.113.10"),
        FAB,
        entry=entry,
        ident=spec["ident"],
        state=spec["state"],
        wlan=WLAN,
        publish=True,
        register=FAB,
    )
    # What the first refresh does once /Ident is in.
    coord._start_cm7_notifications()
    collected: list[tuple[str, str, Any]] = []
    phase = "setup"
    for platform in PLATFORMS:
        module = importlib.import_module(f"custom_components.miele_lan.{platform.value}")

        def add(entities, update_before_add=False, _platform=platform.value):
            collected.extend((_platform, phase, e) for e in entities)

        await module.async_setup_entry(coord.hass, entry, add)

    phase = "late"
    for field, value in spec["late"].items():
        setattr(coord._data, field, value)
    coord.async_update_listeners()

    records = [_record(platform, added, e) for platform, added, e in collected]
    run_unloads(unloads)
    return sorted(records, key=lambda r: (r["platform"], r["unique_id"]))


@pytest.fixture
def actual(new_coordinator, monkeypatch):
    monkeypatch.setattr(sensor_mod, "_utcnow", lambda: NOW)

    async def build() -> dict[str, list[dict[str, Any]]]:
        return _normalise(
            {name: await _entities(new_coordinator, spec) for name, spec in sorted(SCENARIOS.items())}
        )

    return build


def _write(snapshot: dict[str, list[dict[str, Any]]]) -> None:
    """One entity per line, so a diff of the snapshot reads per entity."""
    lines = ["{"]
    names = sorted(snapshot)
    for i, name in enumerate(names):
        lines.append(f"  {json.dumps(name)}: [")
        rows = snapshot[name]
        for j, row in enumerate(rows):
            comma = "," if j < len(rows) - 1 else ""
            lines.append(f"    {json.dumps(row, sort_keys=True)}{comma}")
        lines.append("  ]" + ("," if i < len(names) - 1 else ""))
    lines.append("}")
    SNAPSHOT.parent.mkdir(exist_ok=True)
    SNAPSHOT.write_text("\n".join(lines) + "\n")


def _differences(expected: dict, actual: dict) -> list[str]:
    out = []
    for name in sorted(expected.keys() - actual.keys()):
        out.append(f"{name}: scenario gone")
    for name in sorted(actual.keys() - expected.keys()):
        out.append(f"{name}: new scenario")
    for name in sorted(expected.keys() & actual.keys()):
        old = {(r["platform"], r["unique_id"]): r for r in expected[name]}
        new = {(r["platform"], r["unique_id"]): r for r in actual[name]}
        for key in sorted(old.keys() - new.keys()):
            out.append(f"{name}: {key[0]} {key[1]} gone")
        for key in sorted(new.keys() - old.keys()):
            out.append(f"{name}: {key[0]} {key[1]} new: {new[key]}")
        for key in sorted(old.keys() & new.keys()):
            out.extend(
                f"{name}: {key[0]} {key[1]} {field}: {old[key].get(field)!r} -> {new[key].get(field)!r}"
                for field in sorted(old[key].keys() | new[key].keys())
                if old[key].get(field) != new[key].get(field)
            )
    return out


@pytest.mark.asyncio
async def test_entities_match_snapshot(actual) -> None:
    result = await actual()
    if UPDATE:
        _write(result)
        return
    assert SNAPSHOT.exists(), "no snapshot yet: run with MIELE_UPDATE_SNAPSHOTS=1"
    expected = json.loads(SNAPSHOT.read_text())
    differences = _differences(expected, result)
    assert not differences, (
        "entities differ from tests/snapshots/entities.json; if intended, "
        "regenerate with MIELE_UPDATE_SNAPSHOTS=1:\n" + "\n".join(differences)
    )


@pytest.mark.asyncio
async def test_unique_ids_are_unique_per_platform(actual) -> None:
    result = await actual()
    duplicates = {
        name: [key for key, n in Counter((r["platform"], r["unique_id"]) for r in rows).items() if n > 1]
        for name, rows in result.items()
    }
    assert {name: d for name, d in duplicates.items() if d} == {}
