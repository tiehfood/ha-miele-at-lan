"""CM7 coffee machine maintenance counters and descaling cartridge from DOP2
2/1585, GLOBAL_DeviceAttributesCCA at root field 8 (#121).

The reporter's CM7750 dump (on and idle, 517 bytes) holds 51 drinks until
descaling (field 5), 290 drinks until the brew unit needs degreasing (field
6, which then counted down 290 -> 282 -> 279 with drinks) and a full
descaling cartridge (field 7 = 4). It answered 200 in standby too.
"""
import glob
import json
import os
import struct
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.miele_lan import coordinator as coordinator_mod
from custom_components.miele_lan import sensor as sensor_mod
from custom_components.miele_lan.const import MieleAppliance
from custom_components.miele_lan.coordinator import DEVICE_CONTEXT_MAX_MISS_CYCLES
from custom_components.miele_lan.dop2 import parse_global_device_context
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import EntityCategory
from tests.support import ScriptedTransport, fake_entry, fixture_bytes, run_unloads

FAB = "000000000001"
LEAF = f"/Devices/{FAB}/DOP2/2/1585?idx1=0&idx2=0"
CM7750 = fixture_bytes("cm7750_dop2_1585.hex")
NEW_KEYS = ("drinks_until_descaling", "drinks_until_brew_unit_degreasing", "descaling_cartridge_raw")
SENSOR_KEYS = ("drinks_until_descaling", "drinks_until_brew_unit_degreasing", "descaling_cartridge")
TRANSLATIONS = Path(__file__).parents[1] / "custom_components" / "miele_lan" / "translations"


# --- parser ------------------------------------------------------------------

def _payload(*root_fields: bytes) -> bytes:
    body = b"".join(root_fields)
    header = struct.pack(">HHHHHH", 10 + len(body), 2, 1585, 0, 0, len(root_fields))
    return header + body


def _struct(field: int, *inner: bytes) -> bytes:
    return struct.pack(">HBH", field, 0x10, len(inner)) + b"".join(inner)


def _u32(field: int, value: int) -> bytes:
    return struct.pack(">HBI", field, 0x08, value)


def _e8(field: int, value: int) -> bytes:
    return struct.pack(">HBB", field, 0x04, value)


def test_the_reporters_dump() -> None:
    assert len(CM7750) == 517
    ctx = parse_global_device_context(CM7750)
    assert ctx["drinks_until_descaling"] == 51
    assert ctx["drinks_until_brew_unit_degreasing"] == 290
    assert ctx["descaling_cartridge_raw"] == 4
    assert ctx["device_state"] == {"appliance_state": 4, "operation_state": 5, "process_state": 1}
    others = set(ctx) - {*NEW_KEYS, "device_state"}
    assert others and all(ctx[key] is None for key in others)


@pytest.mark.parametrize(
    "name",
    sorted(
        os.path.basename(path)
        for path in glob.glob(str(Path(__file__).parent / "fixtures" / "*_dop2_1585*.hex"))
        if not os.path.basename(path).startswith("cm7750")
    ),
)
def test_other_appliances_have_no_coffee_attributes(name: str) -> None:
    ctx = parse_global_device_context(fixture_bytes(name))
    assert ctx["device_state"] is not None
    assert all(ctx[key] is None for key in NEW_KEYS)


def test_a_short_payload_still_gives_nothing() -> None:
    assert parse_global_device_context(CM7750[:11]) == {}


@pytest.mark.parametrize(
    ("inner", "expected"),
    [
        ((_u32(6, 290), _e8(7, 4)), (None, 290, 4)),
        ((_u32(5, 51), _e8(7, 4)), (51, None, 4)),
        ((_u32(5, 51), _u32(6, 290)), (51, 290, None)),
        ((), (None, None, None)),
    ],
)
def test_a_missing_field_gives_none(inner: tuple[bytes, ...], expected: tuple) -> None:
    ctx = parse_global_device_context(_payload(_struct(8, *inner)))
    assert tuple(ctx[key] for key in NEW_KEYS) == expected


def test_a_root_8_that_is_no_struct_gives_none() -> None:
    ctx = parse_global_device_context(_payload(_e8(8, 4)))
    assert all(ctx[key] is None for key in NEW_KEYS)


# --- coordinator -------------------------------------------------------------

@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(coordinator_mod.time, "monotonic", lambda: now["t"])
    return now


@pytest.fixture
def sleeps(monkeypatch):
    calls: list[float] = []

    async def record(delay: float) -> None:
        calls.append(delay)

    monkeypatch.setattr(coordinator_mod.asyncio, "sleep", record)
    return calls


@pytest.fixture
def make_coordinator(new_coordinator, clock):
    def make(answers, *, model="CM7750", protocol_version=4, state=None,
             device_type=MieleAppliance.COFFEE_SYSTEM):
        transport_ = ScriptedTransport(answers)
        client = SimpleNamespace(
            request=transport_.request, transport=transport_,
            wake=AsyncMock(return_value={}), route=FAB,
        )
        return new_coordinator(
            client, FAB,
            entry=fake_entry("e"),
            ident={
                "device_type": int(device_type),
                "protocol_version": protocol_version,
                "tech_type": model,
            },
            state=dict(state or {"Status": 2, "ProgramID": 24000, "ProgramPhase": 10000}),
            publish=True,
        )

    return make


@pytest.mark.parametrize(
    "state",
    [
        {"Status": 2, "ProgramID": 24000, "ProgramPhase": 10000},
        {"Status": 1},
        {},
    ],
)
@pytest.mark.asyncio
async def test_read_every_ten_minutes_also_when_off(make_coordinator, clock, state) -> None:
    coord = make_coordinator((200, CM7750), state=state)
    await coord._maybe_refresh_device_context()
    assert coord.client.transport.resources == [LEAF]
    assert coord._data.device_context["drinks_until_descaling"] == 51
    assert coord._data.door_state is None

    for _ in range(59):
        clock["t"] += 10
        await coord._maybe_refresh_device_context()
    assert coord.client.transport.resources == [LEAF]

    clock["t"] += 10
    await coord._maybe_refresh_device_context()
    assert coord.client.transport.resources == [LEAF] * 2
    coord.client.wake.assert_not_called()


@pytest.mark.parametrize("body", [b"", b'{"Error": 20660}'])
@pytest.mark.asyncio
async def test_a_500_is_skipped_without_waking(make_coordinator, clock, sleeps, body) -> None:
    coord = make_coordinator([(500, body)] * (DEVICE_CONTEXT_MAX_MISS_CYCLES + 1) + [(200, CM7750)])
    coord._device_context_miss_cycles = 2
    await coord._maybe_refresh_device_context()
    coord.client.wake.assert_not_called()
    assert sleeps == []
    assert coord._device_context_miss_cycles == 0
    assert not coord._device_context_unsupported
    assert coord._data.device_context == {}

    clock["t"] += 10
    await coord._maybe_refresh_device_context()
    assert coord.client.transport.resources == [LEAF]

    for _ in range(DEVICE_CONTEXT_MAX_MISS_CYCLES + 1):
        clock["t"] += 600
        await coord._maybe_refresh_device_context()
        assert not coord._device_context_unsupported
    coord.client.wake.assert_not_called()
    assert sleeps == []
    assert coord.client.transport.resources == [LEAF] * (DEVICE_CONTEXT_MAX_MISS_CYCLES + 2)
    assert coord._data.device_context["drinks_until_brew_unit_degreasing"] == 290


@pytest.mark.parametrize("status", [403, 404])
@pytest.mark.asyncio
async def test_a_leaf_the_firmware_does_not_have_is_latched(make_coordinator, clock, status) -> None:
    coord = make_coordinator([(200, CM7750), (status, b"")])
    await coord._maybe_refresh_device_context()
    clock["t"] += 600
    await coord._maybe_refresh_device_context()
    assert coord._device_context_unsupported
    assert coord._data.device_context == {}
    clock["t"] += 600
    await coord._maybe_refresh_device_context()
    assert coord.client.transport.resources == [LEAF] * 2


@pytest.mark.asyncio
async def test_three_timeouts_latch(make_coordinator, clock) -> None:
    coord = make_coordinator([TimeoutError()] * DEVICE_CONTEXT_MAX_MISS_CYCLES)
    for _ in range(DEVICE_CONTEXT_MAX_MISS_CYCLES):
        assert not coord._device_context_unsupported
        await coord._maybe_refresh_device_context()
        clock["t"] += 600
    assert coord._device_context_unsupported
    coord.client.wake.assert_not_called()


@pytest.mark.parametrize(
    ("model", "protocol_version"), [("CVA7440", 4), ("CM7750", 2), ("CM6350", 4)]
)
@pytest.mark.asyncio
async def test_other_coffee_machines_are_not_read(make_coordinator, clock, model, protocol_version) -> None:
    coord = make_coordinator([], model=model, protocol_version=protocol_version)
    for _ in range(2):
        await coord._maybe_refresh_device_context()
        clock["t"] += 600
    assert coord.client.transport.resources == []
    assert coord._data.device_context == {}


@pytest.mark.asyncio
async def test_an_answer_starts_no_programme_reads(make_coordinator) -> None:
    coord = make_coordinator((200, CM7750))
    await coord._maybe_refresh_device_context()
    await coord._maybe_fetch_program_list()
    await coord._maybe_refresh_dryer_options()
    await coord._maybe_refresh_dishwasher_options()
    assert coord.client.transport.resources == [LEAF]
    assert coord._data.program_list is None
    assert coord._data.dryer_options is None


# --- sensors -----------------------------------------------------------------

async def _sensors(new_coordinator, device_context: dict, *, model="CM7750",
                   device_type=MieleAppliance.COFFEE_SYSTEM) -> tuple[list, list]:
    """The sensors added at setup, and those added once `device_context` arrives."""
    unloads: list = []
    entry = fake_entry("e", unloads)
    coord = new_coordinator(
        SimpleNamespace(route=FAB), FAB, entry=entry, register=FAB, publish=True,
        ident={"device_type": int(device_type), "protocol_version": 4, "tech_type": model},
        state={"Status": 2, "ProgramID": 24000, "ProgramPhase": 10000},
    )
    added: list = []
    await sensor_mod.async_setup_entry(coord.hass, entry, added.extend)
    at_setup = list(added)
    coord._data.device_context = device_context
    coord.async_update_listeners()
    late = added[len(at_setup):]
    run_unloads(unloads)
    await coord.hass.async_stop(force=True)
    return at_setup, late


def _keyed(entities: list) -> dict:
    found = {e.unique_id.removeprefix(f"{FAB}_"): e for e in entities}
    return {key: found[key] for key in SENSOR_KEYS if key in found}


@pytest.mark.asyncio
async def test_three_late_diagnostic_sensors(new_coordinator) -> None:
    at_setup, late = await _sensors(new_coordinator, parse_global_device_context(CM7750))
    assert _keyed(at_setup) == {}
    sensors = _keyed(late)
    assert list(sensors) == list(SENSOR_KEYS)
    for key, sensor in sensors.items():
        assert sensor.unique_id == f"{FAB}_{key}"
        assert type(sensor) is sensor_mod.MieleLanDeviceContextSensor
        assert sensor.entity_description.entity_category is EntityCategory.DIAGNOSTIC
        assert sensor.entity_description.entity_registry_enabled_default
    assert [sensors[key].native_value for key in SENSOR_KEYS] == [51, 290, "full"]


@pytest.mark.parametrize("key", SENSOR_KEYS[:2])
def test_the_counters_are_plain_measurements(key: str) -> None:
    desc = next(d for d in sensor_mod.DEVICE_CONTEXT_SENSORS if d.description.key == key)
    assert desc.types == (MieleAppliance.COFFEE_SYSTEM,)
    assert desc.description.state_class is SensorStateClass.MEASUREMENT
    assert desc.description.device_class is None
    assert desc.description.native_unit_of_measurement is None
    assert desc.description.create_when_valued


def _cartridge() -> sensor_mod.MieleLanDeviceContextSensorDescription:
    return next(
        d.description for d in sensor_mod.DEVICE_CONTEXT_SENSORS
        if d.description.key == "descaling_cartridge"
    )


def test_the_cartridge_is_an_enum() -> None:
    desc = _cartridge()
    assert desc.device_class is SensorDeviceClass.ENUM
    assert desc.options == ["not_detected", "preparing", "full", "soon_empty", "empty", "expired"]
    assert desc.state_class is None
    assert desc.create_when_valued


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0, "not_detected"), (1, "not_detected"),
        (2, "preparing"), (3, "preparing"),
        (4, "full"), (5, "soon_empty"), (6, "empty"), (7, "expired"),
        (8, None), (255, None), (None, None),
    ],
)
def test_cartridge_states_follow_the_app_card_but_an_unknown_value_is_unknown(raw, expected) -> None:
    """Grouped like the app's consumables card on a CM7. The app shows any
    other raw value as not detected (MapStateDescalingCartridgeForCm7
    `_ => 0`); Home Assistant shows unknown instead."""
    ctx = {} if raw is None else {"descaling_cartridge_raw": raw}
    assert _cartridge().value_fn(ctx) == expected


@pytest.mark.asyncio
async def test_no_sensors_without_root_8(new_coordinator) -> None:
    ctx = parse_global_device_context(
        _payload(_struct(1, _e8(1, 4), _e8(2, 5), _e8(3, 1)))
    )
    assert ctx["device_state"] is not None
    _, late = await _sensors(new_coordinator, ctx)
    assert _keyed(late) == {}


@pytest.mark.asyncio
async def test_no_sensors_on_other_appliances(new_coordinator) -> None:
    for device_type, model in (
        (MieleAppliance.DISHWASHER, "G7655"),
        (MieleAppliance.WASHING_MACHINE, "WCI660"),
    ):
        _, late = await _sensors(
            new_coordinator, parse_global_device_context(CM7750),
            model=model, device_type=device_type,
        )
        assert _keyed(late) == {}


@pytest.mark.parametrize(
    ("lang", "names", "states"),
    [
        (
            "en",
            ["Drinks until descaling", "Drinks until brew unit degreasing", "Descaling cartridge"],
            ["Not detected", "Preparing for use", "Full", "Soon empty", "Empty", "Expired"],
        ),
        (
            "de",
            ["Bezüge bis Entkalkung", "Bezüge bis Brüheinheit entfetten", "Entkalkungskartusche"],
            ["Nicht erkannt", "Wird vorbereitet", "Voll", "Bald leer", "Leer", "Abgelaufen"],
        ),
    ],
)
def test_translations(lang: str, names: list[str], states: list[str]) -> None:
    sensors = json.loads((TRANSLATIONS / f"{lang}.json").read_text())["entity"]["sensor"]
    assert [sensors[key]["name"] for key in SENSOR_KEYS] == names
    cartridge = sensors["descaling_cartridge"]["state"]
    assert list(cartridge) == _cartridge().options
    assert list(cartridge.values()) == states
