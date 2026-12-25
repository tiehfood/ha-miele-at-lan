"""Counts a CM6160 keeps itself: drinks until descaling and brew unit
degreasing (DOP2 1/1585, laid out like a CM7's 2/1585), latte macchiatos
(2/291) and hours of operation (2/119).

The captures are from a CM6160 (EK037, FW 04.05) that was on and idle. Its
display showed more than 50 drinks until both care programmes and 3291 latte
macchiatos. Switched off, it answered 500 to every DOP2 read.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.miele_lan import coordinator as coordinator_mod
from custom_components.miele_lan import sensor
from custom_components.miele_lan.coordinator import LEAF_MAX_MISSES
from custom_components.miele_lan.dop2 import parse_cm6_statistics, parse_global_device_context
from tests.support import ScriptedTransport, fake_entry, fixture_bytes

FAB = "000000000001"
CONTEXT = f"/Devices/{FAB}/DOP2/1/1585?idx1=0&idx2=0"
STATISTICS = f"/Devices/{FAB}/DOP2/2/291?idx1=0&idx2=0"
HOURS = f"/Devices/{FAB}/DOP2/2/119"
BODIES = {
    ("GET", CONTEXT): (200, fixture_bytes("cm6160_dop2_unit1_1585.hex")),
    ("GET", STATISTICS): (200, fixture_bytes("cm6160_dop2_291.hex")),
    ("GET", HOURS): (200, fixture_bytes("cm6160_dop2_119.hex")),
}
COUNTS = {
    "drinks_until_descaling": 51,
    "drinks_until_brew_unit_degreasing": 152,
    "latte_macchiato_count": 3291,
}
ON, OFF, IN_USE = {"Status": 2}, {"Status": 1}, {"Status": 5}


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(coordinator_mod.time, "monotonic", lambda: now["t"])
    return now


@pytest.fixture
def make(new_coordinator, clock):
    def build(answers=None, *, model="CM6160", state=ON):
        client = ScriptedTransport(BODIES if answers is None else answers)
        client.host, client.route = "192.0.2.1", FAB
        return new_coordinator(
            client, FAB, entry=fake_entry("e"), state=dict(state), publish=True, register="coffee",
            ident={"device_type": 17, "protocol_version": 4, "tech_type": model},
        )

    return build


def test_parsers() -> None:
    context = parse_global_device_context(BODIES["GET", CONTEXT][1])
    assert context["drinks_until_descaling"] == 51
    assert context["drinks_until_brew_unit_degreasing"] == 152
    assert parse_cm6_statistics(BODIES["GET", STATISTICS][1]) == {"latte_macchiato_count": 3291}
    assert parse_cm6_statistics(b"") == {}
    assert parse_cm6_statistics(BODIES["GET", HOURS][1]) == {}


@pytest.mark.asyncio
async def test_read_every_ten_minutes_while_on(make, clock) -> None:
    coord = make()
    await coord._maybe_refresh_cm6_context()
    assert coord.client.resources == [CONTEXT, STATISTICS]
    assert {k: coord._data.device_context[k] for k in COUNTS} == COUNTS
    assert coord._data.device_context["descaling_cartridge_raw"] is None
    clock["t"] += 599
    await coord._maybe_refresh_cm6_context()
    assert len(coord.client.calls) == 2
    clock["t"] += 1
    await coord._maybe_refresh_cm6_context()
    assert len(coord.client.calls) == 4


@pytest.mark.asyncio
async def test_not_read_while_off_and_the_slot_is_kept(make) -> None:
    coord = make()
    for state in (OFF, {}):
        coord._data.state = dict(state)
        await coord._maybe_refresh_cm6_context()
        await coord._maybe_refresh_hours_of_operation()
    assert coord.client.resources == []
    coord._data.state = dict(ON)
    await coord._maybe_refresh_cm6_context()
    await coord._maybe_refresh_hours_of_operation()
    assert coord.client.resources == [CONTEXT, STATISTICS, HOURS]
    assert coord._data.dop2["hours_of_operation"]["total"] == 42182


@pytest.mark.asyncio
async def test_read_once_after_a_drink_but_not_during_it(make, clock) -> None:
    coord = make()
    await coord._maybe_refresh_cm6_context()
    for state, reads in ((IN_USE, 2), (IN_USE, 2), (ON, 4), (ON, 4)):
        clock["t"] += 10
        coord._data.state = dict(state)
        await coord._maybe_refresh_cm6_context()
        assert len(coord.client.calls) == reads


@pytest.mark.asyncio
async def test_a_failed_read_keeps_the_values(make, clock) -> None:
    coord = make()
    await coord._maybe_refresh_cm6_context()
    for answer in ((500, b""), (500, b'{"Error": 20660}'), TimeoutError()):
        coord.client.script = answer
        for _ in range(LEAF_MAX_MISSES):
            clock["t"] += 600
            await coord._maybe_refresh_cm6_context()
    assert {k: coord._data.device_context[k] for k in COUNTS} == COUNTS
    assert not coord._cm6_context_leaf.stopped


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "cycles"),
    [((404, b""), 1), (TimeoutError(), LEAF_MAX_MISSES), ((500, b"{}"), LEAF_MAX_MISSES), ((500, b""), None)],
)
async def test_a_leaf_that_never_answers_is_given_up(make, clock, answer, cycles) -> None:
    coord = make(answer)
    for _ in range(LEAF_MAX_MISSES + 2):
        await coord._maybe_refresh_cm6_context()
        clock["t"] += 600
    assert len(coord.client.calls) == 2 * (cycles or LEAF_MAX_MISSES + 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["CM7750", "CVA7440"])
async def test_other_coffee_machines_are_not_read(make, model) -> None:
    coord = make([], model=model)
    await coord._maybe_refresh_cm6_context()
    await coord._maybe_refresh_hours_of_operation()
    assert coord.client.resources == []


@pytest.mark.asyncio
async def test_entities(make) -> None:
    coord = make()
    await coord._maybe_refresh_cm6_context()
    await coord._maybe_refresh_hours_of_operation()
    out = []
    await sensor.async_setup_entry(coord.hass, coord.entry, out.extend)
    entities = {e.entity_description.key: e for e in out if hasattr(e, "entity_description")}
    assert {key: entities[key].native_value for key in COUNTS} == COUNTS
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
