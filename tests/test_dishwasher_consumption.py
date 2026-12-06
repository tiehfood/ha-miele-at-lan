"""Dishwasher energy and water counters decoded from `/State.ExtendedState`.

The captures in fixtures/g6992_dishwasher.json come from a G6992 (EK039W,
firmware 02.72) running a Quick PowerWash and an Automatic cycle. Water
matched the Miele app at 3.7, 3.8, 5.3 and 10.7 litres, energy at 0.4 and
0.5 kWh. The last sample is the programmed dishwasher before the first
cycle. Its 1.3 kWh and 9.8 l were not compared with the app, they are just
what the same layout decodes there and what the counters then reset from.
"""
from types import SimpleNamespace

import pytest

from custom_components.miele_lan import sensor
from custom_components.miele_lan.const import DOMAIN, MieleAppliance
from custom_components.miele_lan.extended_state import (
    is_dop1_dishwasher_extended_state,
    parse_dop1_dishwasher_energy_kwh,
    parse_dop1_dishwasher_water_litres,
)
from homeassistant.helpers import entity_registry as er
from tests.support import fake_entry, fixture_json, run_unloads

SAMPLES = fixture_json("g6992_dishwasher.json")


def _blob(header=7, energy=0, water=0, length=24):
    payload = bytearray(length)
    payload[0:2] = header.to_bytes(2, "big")
    payload[15:17] = energy.to_bytes(2, "big")
    payload[17:19] = water.to_bytes(2, "big")
    return payload.hex()


@pytest.mark.parametrize("sample", SAMPLES, ids=lambda sample: sample["label"])
def test_captured_counters(sample):
    assert parse_dop1_dishwasher_energy_kwh(sample["ExtendedState"]) == sample["energy_kwh"]
    assert parse_dop1_dishwasher_water_litres(sample["ExtendedState"]) == sample["water_litres"]


INVALID = [
    None, 0, "", "xx", "00" * 16, "00" * 23, "00" * 24, "00" * 25, "00" * 53, "00" * 67,
    _blob(header=0x0001), _blob(header=0x0009), _blob(header=0x0012),
    _blob(length=23), _blob(length=25), _blob(length=53),
]
VALID = [sample["ExtendedState"] for sample in SAMPLES] + [_blob(7), _blob(8)]


@pytest.mark.parametrize("value", INVALID)
def test_invalid_or_different_layout_is_unknown(value):
    assert parse_dop1_dishwasher_energy_kwh(value) is None
    assert parse_dop1_dishwasher_water_litres(value) is None


@pytest.mark.parametrize(
    "value,expected", [(v, False) for v in INVALID] + [(v, True) for v in VALID]
)
def test_layout_check_agrees_with_the_decoder(value, expected):
    decoded = parse_dop1_dishwasher_energy_kwh(value) is not None
    assert is_dop1_dishwasher_extended_state(value) is expected is decoded


def test_counters_layout():
    payload = bytearray(24)
    payload[1] = 7
    payload[16] = 17
    payload[17:19] = (1234).to_bytes(2, "big")
    assert parse_dop1_dishwasher_energy_kwh(payload.hex()) == 1.7
    assert parse_dop1_dishwasher_water_litres(payload.hex()) == 123.4


def test_semi_professional_header_reads_like_household():
    for energy, water in ((17, 1234), (0x012C, 38)):
        household, semi = _blob(7, energy, water), _blob(8, energy, water)
        assert parse_dop1_dishwasher_energy_kwh(semi) == parse_dop1_dishwasher_energy_kwh(household)
        assert parse_dop1_dishwasher_water_litres(semi) == parse_dop1_dishwasher_water_litres(household)


def test_energy_is_a_u16():
    blob = _blob(energy=0x012C, water=1234)
    assert parse_dop1_dishwasher_energy_kwh(blob) == 30.0
    assert parse_dop1_dishwasher_water_litres(blob) == 123.4


def test_ext_version_byte_is_not_checked():
    payload = bytearray.fromhex(SAMPLES[4]["ExtendedState"])
    payload[2] = 0xFF
    assert parse_dop1_dishwasher_energy_kwh(payload.hex()) == 0.4
    assert parse_dop1_dishwasher_water_litres(payload.hex()) == 3.8


_UNSET = object()


@pytest.fixture
def make_coordinator(new_coordinator):
    def make(model="G6992", device_type=MieleAppliance.DISHWASHER, extended=None,
             protocol_version=2):
        ident = {"tech_type": model, "device_type": device_type}
        if protocol_version is not _UNSET:
            ident["protocol_version"] = protocol_version
        coord = new_coordinator(
            SimpleNamespace(route="test-dish", host="192.0.2.1"), "test-dish",
            entry=fake_entry(),
            ident=ident,
            state={"Status": 5, "ExtendedState": extended or SAMPLES[4]["ExtendedState"]},
            publish=True,
            register="dish",
        )
        return coord.hass, coord

    return make


async def _consumption(coord):
    entities = []
    await sensor.async_setup_entry(coord.hass, coord.entry, entities.extend)
    by_id = {e.unique_id: e for e in entities}
    return by_id.get("test-dish_energy_consumption"), by_id.get("test-dish_water_consumption")


@pytest.mark.asyncio
@pytest.mark.parametrize("model,device_type,protocol_version,expected", [
    ("G6992", MieleAppliance.DISHWASHER, 2, (0.4, 3.8)),
    ("g 6992", MieleAppliance.DISHWASHER, 2, (0.4, 3.8)),
    ("G6865", MieleAppliance.DISHWASHER, 2, (0.4, 3.8)),
    ("", MieleAppliance.DISHWASHER, 2, (0.4, 3.8)),
    ("G6992", MieleAppliance.DISHWASHER_SEMI_PROFESSIONAL, 2, (0.4, 3.8)),
    ("G6865", MieleAppliance.DISHWASHER_SEMI_PROFESSIONAL, 2, (0.4, 3.8)),
    ("", MieleAppliance.DISHWASHER_SEMI_PROFESSIONAL, 2, (0.4, 3.8)),
    ("G6992", "7", 2, (0.4, 3.8)),
    ("G6992", "8", "2", (0.4, 3.8)),
    ("G7310", MieleAppliance.DISHWASHER, 3, None),
    ("G7310", MieleAppliance.DISHWASHER, 4, None),
    ("G6992", MieleAppliance.DISHWASHER, None, None),
    ("G6992", MieleAppliance.DISHWASHER, _UNSET, None),
    ("G6992", MieleAppliance.DISHWASHER_SEMI_PROFESSIONAL, 3, None),
    ("G6992", MieleAppliance.DISHWASHER_SEMI_PROFESSIONAL, 4, None),
    ("G6992", MieleAppliance.DISHWASHER_SEMI_PROFESSIONAL, _UNSET, None),
    ("G6992", MieleAppliance.DISHWASHER_PROFESSIONAL, 2, None),
    ("G6992", MieleAppliance.OVEN, 2, None),
    ("G6992", "7", 3, None),
    ("G6992", MieleAppliance.WASHING_MACHINE, 2, (None, None)),
])
async def test_real_entity_selection(make_coordinator, model, device_type, protocol_version, expected):
    _, coord = make_coordinator(model, device_type, protocol_version=protocol_version)
    energy, water = await _consumption(coord)
    assert (energy is not None) == (expected is not None)
    assert (water is not None) == (expected is not None)
    if expected is not None:
        assert (energy.native_value, water.native_value) == expected
        assert energy.device_info["identifiers"] == {(DOMAIN, "test-dish")}


@pytest.mark.asyncio
async def test_washer_layout_is_not_used_for_a_dishwasher(make_coordinator):
    """A 67 byte washer blob on a G6992 gives no counters, they could never have a value."""
    washer_blob = "00" * 67
    hass, coord = make_coordinator(extended=washer_blob)
    entities = []
    await sensor.async_setup_entry(hass, coord.entry, entities.extend)
    by_id = {e.unique_id: e for e in entities}
    assert "test-dish_energy_consumption" not in by_id
    assert "test-dish_water_consumption" not in by_id


ENERGY = "test-dish_energy_consumption"
WATER = "test-dish_water_consumption"
CONSUMPTION = (ENERGY, WATER)
OLDER_LAYOUT = _blob(length=53, energy=4, water=38)
ABSENT = object()


@pytest.fixture
def setup(new_coordinator):
    built = []

    async def run(extended=ABSENT, registered=(), device_type=MieleAppliance.DISHWASHER,
                  protocol_version=2):
        unloads = []
        entry = fake_entry("e", unloads)
        state = {"Status": 1}
        if extended is not ABSENT:
            state["ExtendedState"] = extended
        coord = new_coordinator(
            SimpleNamespace(route="test-dish", host="192.0.2.1"), "test-dish",
            entry=entry,
            ident={"tech_type": "G6992", "device_type": device_type,
                   "protocol_version": protocol_version},
            state=state,
            publish=True,
            register="dish",
        )
        registry = er.async_get(coord.hass)
        for key in registered:
            registry.async_get_or_create("sensor", DOMAIN, f"test-dish_{key}")
        batches: list[list] = []
        await sensor.async_setup_entry(coord.hass, entry, batches.append)
        built.append((coord, unloads))
        return coord, batches

    yield run
    for coord, unloads in built:
        run_unloads(unloads)
        coord._async_unsub_refresh()


def _update(coord, extended):
    coord._data.state["ExtendedState"] = extended
    coord.async_update_listeners()


def _consumption_entities(batches):
    return [e for batch in batches for e in batch if e.unique_id in CONSUMPTION]


@pytest.mark.asyncio
async def test_counters_are_in_the_setup_batch_when_the_layout_is_known(setup):
    coord, batches = await setup(SAMPLES[4]["ExtendedState"])
    by_id = {e.unique_id: e for e in batches[0]}
    assert isinstance(by_id[ENERGY], sensor.MieleLanConsumptionSensor)
    assert isinstance(by_id[WATER], sensor.MieleLanConsumptionSensor)
    assert (by_id[ENERGY].native_value, by_id[WATER].native_value) == (0.4, 3.8)
    _update(coord, SAMPLES[5]["ExtendedState"])
    assert len(_consumption_entities(batches)) == 2


@pytest.mark.asyncio
async def test_older_layout_never_gets_counters(setup):
    coord, batches = await setup(OLDER_LAYOUT)
    for _ in range(3):
        _update(coord, OLDER_LAYOUT)
    assert _consumption_entities(batches) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("extended", ["", ABSENT], ids=["empty", "absent"])
async def test_counters_appear_with_the_first_known_layout(setup, extended):
    coord, batches = await setup(extended)
    assert _consumption_entities(batches) == []
    _update(coord, "")
    assert _consumption_entities(batches) == []

    _update(coord, SAMPLES[4]["ExtendedState"])
    late = batches[-1]
    by_id = {e.unique_id: e for e in late}
    assert set(by_id) == set(CONSUMPTION)
    assert isinstance(by_id[ENERGY], sensor.MieleLanConsumptionSensor)
    assert (by_id[ENERGY].native_value, by_id[WATER].native_value) == (0.4, 3.8)

    count = len(batches)
    _update(coord, SAMPLES[5]["ExtendedState"])
    _update(coord, "")
    assert len(batches) == count
    assert len(_consumption_entities(batches)) == 2


def _restore(monkeypatch, entity, value):
    async def _last():
        return SimpleNamespace(native_value=value)

    async def _noop(self):
        return None

    monkeypatch.setattr(entity, "async_get_last_sensor_data", _last)
    monkeypatch.setattr(sensor.MieleLanSensor, "async_added_to_hass", _noop, raising=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("extended", ["", ABSENT], ids=["empty", "absent"])
async def test_registered_counters_restore_on_a_dishwasher_that_is_off(
    setup, monkeypatch, extended
):
    coord, batches = await setup(extended, registered=("energy_consumption", "water_consumption"))
    by_id = {e.unique_id: e for e in batches[0]}
    energy, water = by_id[ENERGY], by_id[WATER]
    assert isinstance(energy, sensor.MieleLanConsumptionSensor)
    assert isinstance(water, sensor.MieleLanConsumptionSensor)
    _restore(monkeypatch, energy, 0.5)
    _restore(monkeypatch, water, 9.8)
    await energy.async_added_to_hass()
    await water.async_added_to_hass()
    assert (energy.native_value, water.native_value) == (0.5, 9.8)

    _update(coord, SAMPLES[4]["ExtendedState"])
    assert _consumption_entities(batches) == [energy, water]
    assert (energy.native_value, water.native_value) == (0.4, 3.8)


@pytest.mark.asyncio
@pytest.mark.parametrize("extended", [OLDER_LAYOUT, "00" * 67], ids=["older", "washer"])
async def test_registered_counters_stay_away_with_another_layout(setup, extended):
    coord, batches = await setup(extended, registered=("energy_consumption", "water_consumption"))
    _update(coord, extended)
    assert _consumption_entities(batches) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("device_type,protocol_version", [
    (MieleAppliance.DISHWASHER, 3),
    (MieleAppliance.DISHWASHER, 4),
    (MieleAppliance.DISHWASHER, None),
    (MieleAppliance.DISHWASHER_SEMI_PROFESSIONAL, 4),
    (MieleAppliance.DISHWASHER_PROFESSIONAL, 2),
    (MieleAppliance.OVEN, 2),
])
async def test_unsupported_appliances_get_no_counters_on_update(
    setup, device_type, protocol_version
):
    coord, batches = await setup(
        "", registered=("energy_consumption", "water_consumption"),
        device_type=device_type, protocol_version=protocol_version,
    )
    _update(coord, SAMPLES[4]["ExtendedState"])
    assert _consumption_entities(batches) == []
