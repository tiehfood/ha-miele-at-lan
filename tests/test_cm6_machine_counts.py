"""Counters a CM6160 keeps itself (DOP2 2/240) and its hours of operation (2/119).

2/240 is a list with one item per counter, addressed by the counter's id. The
values are from a CM6160 (EK037, FW 04.05) that was on and idle. Switched off,
it answered 500 to every DOP2 read.
"""
from __future__ import annotations

import struct
from types import SimpleNamespace

import pytest

from custom_components.miele_lan import coordinator as coordinator_mod
from custom_components.miele_lan import sensor
from custom_components.miele_lan.const import CM6_COUNTERS, CM6_DRINK_COUNTERS
from custom_components.miele_lan.coordinator import LEAF_MAX_MISSES
from custom_components.miele_lan.dop2 import parse_cm6_counter
from tests.support import ScriptedTransport, fake_entry, fixture_bytes

FAB = "000000000001"
HOURS = f"/Devices/{FAB}/DOP2/2/119"
CAPPUCCINO = "001d000200f05fe85fec00030001075fe8000208000001c700030800000000"
NO_SUCH_ITEM = (500, b'{"Error": 20643, "CausedByXkm": 0}')
VALUES = {
    24575: 51, 24576: 152, 24549: 3921, 24550: 5, 24551: 0, 24552: 455, 24553: 14, 24554: 142,
    24555: 1, 24556: 1, 24557: 3291, 24558: 0, 24560: 9, 24562: 0, 24563: 0, 24400: 0, 24564: 0,
    24565: 0, 24566: 4, 24567: 0, 24568: 0, 24569: 0, 24571: 37, 24572: 0, 24573: 1, 24574: 0,
}
ON, OFF, IN_USE = {"Status": 2}, {"Status": 1}, {"Status": 5}


def counter(number: int) -> str:
    return f"/Devices/{FAB}/DOP2/2/240?idx1={number}&idx2={number + 1}"


def item(number: int, value: int) -> bytes:
    fields = struct.pack(">HBHHBIHBI", 1, 7, number, 2, 8, value, 3, 8, 0)
    body = struct.pack(">HHHHH", 2, 240, number, number + 1, 3) + fields + b"\x00"
    return struct.pack(">H", len(body) - 1) + body


ANSWERS = {
    **{("GET", counter(number)): (200, item(number, value)) for number, value in VALUES.items()},
    ("GET", HOURS): (200, fixture_bytes("cm6160_dop2_119.hex")),
}
ROUND = [counter(number) for number in CM6_COUNTERS]


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(coordinator_mod.time, "monotonic", lambda: now["t"])
    return now


@pytest.fixture
def make(new_coordinator, clock):
    def build(answers=None, *, model="CM6160", state=ON):
        client = ScriptedTransport(ANSWERS if answers is None else answers)
        client.host, client.route = "192.0.2.1", FAB
        return new_coordinator(
            client, FAB, entry=fake_entry("e"), state=dict(state), publish=True, register="coffee",
            ident={"device_type": 17, "protocol_version": 4, "tech_type": model},
        )

    return build


def test_parser() -> None:
    assert parse_cm6_counter(bytes.fromhex(CAPPUCCINO)) == (24552, 455)
    assert parse_cm6_counter(item(24552, 455)) == (24552, 455)
    assert parse_cm6_counter(b"") is None
    assert set(VALUES) == set(CM6_COUNTERS)


@pytest.mark.asyncio
async def test_read_once_while_on_and_again_after_use(make, clock) -> None:
    coord = make()
    for state, rounds in ((ON, 1), (ON, 1), (IN_USE, 1), (ON, 2), (ON, 2), (OFF, 2), (ON, 3)):
        clock["t"] += 600
        coord._data.state = dict(state)
        await coord._maybe_refresh_cm6_counters()
        assert coord.client.resources == ROUND * rounds
    assert coord._data.device_context == {CM6_COUNTERS[n]: value for n, value in VALUES.items()}


@pytest.mark.asyncio
async def test_not_read_while_off_or_in_use(make) -> None:
    coord = make()
    for state in (OFF, {}, IN_USE):
        coord._data.state = dict(state)
        await coord._maybe_refresh_cm6_counters()
        await coord._maybe_refresh_hours_of_operation()
    assert coord.client.resources == []
    coord._data.state = dict(ON)
    await coord._maybe_refresh_hours_of_operation()
    assert coord.client.resources == [HOURS]


@pytest.mark.asyncio
async def test_a_drink_ends_the_round(make) -> None:
    coord = make()
    request = coord.client.request

    async def start_drink(*args, **kwargs):
        coord._data.state = dict(IN_USE)
        return await request(*args, **kwargs)

    coord.client.request = start_drink
    await coord._maybe_refresh_cm6_counters()
    assert coord.client.resources == ROUND[:1]
    coord.client.request = request
    coord._data.state = dict(ON)
    await coord._maybe_refresh_cm6_counters()
    assert coord.client.resources == ROUND[:1] + ROUND


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [TimeoutError(), (500, b""), (500, b'{"Error": 20660}')])
async def test_a_failed_read_ends_the_round_and_keeps_the_values(make, clock, answer) -> None:
    coord = make()
    await coord._maybe_refresh_cm6_counters()
    before = dict(coord._data.device_context)
    coord._data.state = dict(IN_USE)
    await coord._maybe_refresh_cm6_counters()
    coord._data.state = dict(ON)
    coord.client.script = answer
    for wait, reads in ((0, 1), (599, 1), (1, 2)):
        clock["t"] += wait
        await coord._maybe_refresh_cm6_counters()
        assert len(coord.client.calls) == len(ROUND) + reads
    assert coord._data.device_context == before
    assert not coord._cm6_counters_leaf.stopped


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "reads"),
    [((404, b""), 1), (TimeoutError(), LEAF_MAX_MISSES), ((500, b"{}"), LEAF_MAX_MISSES), ((500, b""), 6)],
)
async def test_a_leaf_that_never_answers_is_given_up(make, clock, answer, reads) -> None:
    coord = make(answer)
    for _ in range(6):
        await coord._maybe_refresh_cm6_counters()
        clock["t"] += 600
    assert len(coord.client.calls) == reads


@pytest.mark.asyncio
async def test_a_counter_the_machine_lacks_is_skipped(make) -> None:
    coord = make({**ANSWERS, ("GET", counter(24400)): NO_SUCH_ITEM})
    for state in (ON, IN_USE, ON):
        coord._data.state = dict(state)
        await coord._maybe_refresh_cm6_counters()
    assert coord.client.resources == ROUND + [r for r in ROUND if r != counter(24400)]
    assert "coffee_pot_count" not in coord._data.device_context
    assert coord._data.device_context["very_hot_water_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["CM7750", "CVA7440"])
async def test_other_coffee_machines_are_not_read(make, model) -> None:
    coord = make([], model=model)
    await coord._maybe_refresh_cm6_counters()
    await coord._maybe_refresh_hours_of_operation()
    assert coord.client.resources == []


@pytest.mark.asyncio
async def test_entities(make) -> None:
    coord = make()
    await coord._maybe_refresh_cm6_counters()
    await coord._maybe_refresh_hours_of_operation()
    out = []
    await sensor.async_setup_entry(coord.hass, coord.entry, out.extend)
    entities = {e.entity_description.key: e for e in out if hasattr(e, "entity_description")}
    # A drink the machine never made gets no entity.
    assert {key: entities[key].native_value for key in CM6_COUNTERS.values() if key in entities} == {
        CM6_COUNTERS[number]: value for number, value in VALUES.items() if value
    }
    assert set(CM6_DRINK_COUNTERS.values()) - set(entities)
    assert entities["hours_of_operation"].native_value == 703.0
    assert "descaling_cartridge" not in entities


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "saved", "data", "new"),
    [
        ("latte_macchiato_count", 3291, {"device_context": {"latte_macchiato_count": 3292}}, 3292),
        ("hours_of_operation", 703.0, {"dop2": {"hours_of_operation": {"total": 42240}}}, 704.0),
    ],
)
async def test_known_counts_come_back_before_the_machine_is_on(
    make, monkeypatch, key, saved, data, new
) -> None:
    monkeypatch.setattr(sensor, "registered", lambda _hass, _coord, _platform, known: known == key)
    coord = make(state=OFF)
    out = []
    await sensor.async_setup_entry(coord.hass, coord.entry, out.extend)
    [entity] = [e for e in out if e.unique_id == f"{FAB}_{key}"]

    async def last():
        return SimpleNamespace(native_value=saved)

    entity.hass, entity.async_get_last_sensor_data = coord.hass, last
    await entity.async_added_to_hass()
    assert entity.native_value == saved
    for field, value in data.items():
        setattr(coord.data, field, value)
    assert entity.native_value == new
    assert not [e for e in sensor._new_late_entities(coord, {key}) if e.unique_id == f"{FAB}_{key}"]
