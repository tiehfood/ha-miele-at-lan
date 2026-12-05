"""Value functions that raise: the entity shows unknown and says why at debug.

Every description-driven entity reads its value through
MieleLanEntity._miele_read. A raising function gives None, as before, and the
first failure per entity is logged at DEBUG. What goes into that record
depends on where the value comes from: /State reads log the exception (the
`polled /State:` line carries the input), DOP2 and device-context reads also
log the dict, and /Ident and /WLAN reads only log the exception type, because
an SSID or IP must not end up in a log pasted into a public issue.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any, Callable

import pytest
import pytest_asyncio

from custom_components.miele_lan import binary_sensor as binary_sensor_mod
from custom_components.miele_lan import sensor as sensor_mod
from custom_components.miele_lan.binary_sensor import (
    BINARY_SENSOR_TYPES,
    DEVICE_CONTEXT_BINARY_SENSORS,
    MieleLanBinarySensor,
    MieleLanBinarySensorDescription,
    MieleLanDeviceContextBinarySensor,
    MieleLanDeviceContextBinarySensorDescription,
)
from custom_components.miele_lan.sensor import (
    REMOTE_LABELS,
    SENSOR_TYPES,
    MieleLanDeviceContextSensor,
    MieleLanDeviceContextSensorDescription,
    MieleLanDop2Sensor,
    MieleLanDop2SensorDescription,
    MieleLanIdentSensor,
    MieleLanIdentSensorDescription,
    MieleLanSensor,
    MieleLanSensorDescription,
    MieleLanWlanSensor,
    MieleLanWlanSensorDescription,
)
from custom_components.miele_lan.state_debug_log import render_state_for_log
from custom_components.miele_lan.switch import MieleLanSwitch, MieleLanSwitchDescription
from tests.test_entity_snapshot import NOW, SCENARIOS, _entities

FAB = "000000000042"
KEY = "probe"
LOGGER = "custom_components.miele_lan"
FAILED = "value read failed"
MESSAGE = "boom-message"

STATE = {"Status": 5, "Marker": "state-marker"}
DOP2 = {"hours_of_operation": {"total": 754}, "marker": "dop2-marker"}
CONTEXT = {"dos_containers": [{"bitmask_empty": True}], "marker": "context-marker"}
IDENT = {"device_type": 1, "fab_number": "ident-marker"}
WLAN = {"SSID": "test-ssid", "IP": "203.0.113.5"}


def _raise(message: str = MESSAGE) -> Callable[[Any], Any]:
    def fn(_: Any) -> Any:
        raise ValueError(message)

    return fn


async def _noop(_: Any) -> None:
    return None


def _sensor(coord, fn):
    return MieleLanSensor(coord, MieleLanSensorDescription(key=KEY, value_fn=fn))


def _data_sensor(coord, fn):
    return MieleLanSensor(
        coord, MieleLanSensorDescription(key=KEY, value_fn=lambda s: 1, data_value_fn=fn)
    )


def _binary(coord, fn):
    return MieleLanBinarySensor(coord, MieleLanBinarySensorDescription(key=KEY, is_on_fn=fn))


def _data_binary(coord, fn):
    return MieleLanBinarySensor(
        coord, MieleLanBinarySensorDescription(key=KEY, is_on_fn=lambda s: True, data_is_on_fn=fn)
    )


def _switch(coord, fn):
    return MieleLanSwitch(
        coord,
        MieleLanSwitchDescription(key=KEY, is_on_fn=fn, turn_on_fn=_noop, turn_off_fn=_noop),
    )


def _ident(coord, fn):
    return MieleLanIdentSensor(coord, MieleLanIdentSensorDescription(key=KEY, value_fn=fn))


def _wlan(coord, fn):
    return MieleLanWlanSensor(coord, MieleLanWlanSensorDescription(key=KEY, value_fn=fn))


def _dop2(coord, fn):
    return MieleLanDop2Sensor(coord, MieleLanDop2SensorDescription(key=KEY, value_fn=fn))


def _context_sensor(coord, fn):
    return MieleLanDeviceContextSensor(
        coord, MieleLanDeviceContextSensorDescription(key=KEY, value_fn=fn)
    )


def _context_binary(coord, fn):
    return MieleLanDeviceContextBinarySensor(
        coord,
        MieleLanDeviceContextBinarySensorDescription(key=KEY, is_on_fn=fn, container_index=0),
    )


STATE_READS = {
    "value_fn": _sensor,
    "data_value_fn": _data_sensor,
    "is_on_fn": _binary,
    "data_is_on_fn": _data_binary,
    "switch": _switch,
}
INPUT_READS = {
    "dop2": (_dop2, DOP2),
    "device_context_sensor": (_context_sensor, CONTEXT),
    "device_context_binary": (_context_binary, CONTEXT),
}
PRIVATE_READS = {"ident": _ident, "wlan": _wlan}
ALL_READS = {
    **STATE_READS,
    **{name: build for name, (build, _) in INPUT_READS.items()},
    **PRIVATE_READS,
}


def _value(entity: Any) -> Any:
    if isinstance(entity, (MieleLanBinarySensor, MieleLanDeviceContextBinarySensor, MieleLanSwitch)):
        return entity.is_on
    return entity.native_value


def _failures(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if FAILED in r.getMessage()]


@pytest_asyncio.fixture
async def coord(new_coordinator):
    return new_coordinator(
        SimpleNamespace(route=FAB, host="192.0.2.1"),
        FAB,
        state=STATE,
        ident=IDENT,
        wlan=WLAN,
        dop2=DOP2,
        device_context=CONTEXT,
        publish=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [logging.DEBUG, logging.INFO])
@pytest.mark.parametrize("build", ALL_READS.values(), ids=ALL_READS.keys())
async def test_raising_value_function_reads_as_unknown(coord, caplog, build, level):
    entity = build(coord, _raise())
    with caplog.at_level(level, logger=LOGGER):
        assert _value(entity) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("build", ALL_READS.values(), ids=ALL_READS.keys())
async def test_first_failure_is_logged_once_at_debug(coord, caplog, build):
    entity = build(coord, _raise())
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        _value(entity)
        records = _failures(caplog)
        assert len(records) == 1
        record = records[0]
        assert record.levelno == logging.DEBUG
        assert record.name.startswith(f"{LOGGER}.")
        assert FAB in record.getMessage()
        assert KEY in record.getMessage()

        _value(entity)
        assert len(_failures(caplog)) == 1
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.asyncio
async def test_failure_with_debug_off_is_logged_once_debug_is_on(coord, caplog):
    entity = _sensor(coord, _raise())
    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert _value(entity) is None
    assert _failures(caplog) == []

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert _value(entity) is None
        assert len(_failures(caplog)) == 1
        _value(entity)
        assert len(_failures(caplog)) == 1


@pytest.mark.asyncio
async def test_each_entity_logs_its_own_first_failure(coord, caplog):
    first, second = _sensor(coord, _raise()), _binary(coord, _raise())
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        _value(first)
        _value(second)
        _value(first)
    assert len(_failures(caplog)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("build", STATE_READS.values(), ids=STATE_READS.keys())
async def test_state_read_logs_the_exception_but_not_the_input(coord, caplog, build):
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        _value(build(coord, _raise()))
    [record] = _failures(caplog)
    message = record.getMessage()
    assert "ValueError" in message
    assert MESSAGE in message
    assert record.exc_info is not None
    assert "state-marker" not in message
    assert "input:" not in message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "build,data", INPUT_READS.values(), ids=INPUT_READS.keys()
)
async def test_dop2_and_device_context_reads_log_the_dict(coord, caplog, build, data):
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        _value(build(coord, _raise()))
    [record] = _failures(caplog)
    message = record.getMessage()
    assert "ValueError" in message
    assert MESSAGE in message
    assert record.exc_info is not None
    assert render_state_for_log(data) in message


@pytest.mark.asyncio
@pytest.mark.parametrize("build", PRIVATE_READS.values(), ids=PRIVATE_READS.keys())
async def test_ident_and_wlan_reads_log_only_the_exception_type(coord, caplog, build):
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        _value(build(coord, _raise()))
    [record] = _failures(caplog)
    message = record.getMessage()
    assert KEY in message
    assert "ValueError" in message
    assert MESSAGE not in message
    assert not record.exc_info
    assert "ident-marker" not in logging.Formatter().format(record)


@pytest.mark.asyncio
async def test_wlan_failure_keeps_ssid_and_ip_out_of_the_log(coord, caplog):
    entity = _wlan(coord, _raise("test-ssid 203.0.113.5"))
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert _value(entity) is None
    [record] = _failures(caplog)
    for text in (record.getMessage(), logging.Formatter().format(record), caplog.text):
        assert "test-ssid" not in text
        assert "203.0.113.5" not in text


def _binary_fn(key: str) -> Callable[[dict[str, Any]], Any]:
    [d] = [d for d in BINARY_SENSOR_TYPES if d.description.key == key]
    return d.description.is_on_fn


def _context_fn(key: str) -> Callable[[dict[str, Any]], Any]:
    [d] = [d for d in DEVICE_CONTEXT_BINARY_SENSORS if d.description.key == key]
    return d.description.is_on_fn


def _remote_control(state: dict[str, Any]) -> Any:
    [d] = [d for d in SENSOR_TYPES if d.description.key == "remote_control"]
    return d.description.value_fn(state)


MISSING = object()


def _remote_enable_state(value: Any) -> dict[str, Any]:
    return {} if value is MISSING else {"RemoteEnable": value}


@pytest.mark.parametrize("value,smart_grid,mobile_start", [
    (MISSING, False, False),
    (None, False, False),
    ([], False, False),
    ({}, False, False),
    ([15, 1, 0], True, False),
    ([15, 0, 1], False, True),
    ([15, 0, 0], False, False),
    ([15, 1, 1], True, True),
    ([15], None, None),
    ([15, 1], True, None),
    ([15, 0], False, None),
    (15, None, None),
    ({"a": 1}, None, None),
    ("not-a-list", None, None),
])
def test_remote_enable_flags(value, smart_grid, mobile_start):
    state = _remote_enable_state(value)
    assert _binary_fn("smart_grid")(state) is smart_grid
    assert _binary_fn("mobile_start")(state) is mobile_start


@pytest.mark.parametrize("value,expected", [
    ([15, 0, 0], REMOTE_LABELS[15]),
    ([7, 0, 0], REMOTE_LABELS[7]),
    ([0, 0, 0], REMOTE_LABELS[0]),
    ([3, 0, 0], "unknown"),
    ([None, 0, 0], None),
    ([], None),
    (MISSING, None),
    (None, None),
    (15, None),
    ("not-a-list", None),
    ({"a": 1}, None),
])
def test_remote_control(value, expected):
    assert _remote_control(_remote_enable_state(value)) == expected


@pytest.mark.parametrize("ctx,first,second", [
    ({}, None, None),
    ({"dos_containers": None}, None, None),
    ({"dos_containers": []}, None, None),
    ({"dos_containers": [{"bitmask_empty": True}]}, True, None),
    ({"dos_containers": [None]}, None, None),
    ({"dos_containers": [{"bitmask_empty": False}, {"bitmask_empty": True}]}, False, True),
    ({"dos_containers": [{"bitmask_empty": True}, {"bitmask_empty": False}]}, True, False),
    ({"dos_containers": [{"bitmask_empty": True}, None]}, True, None),
    ({"dos_containers": [{}, {}]}, None, None),
])
def test_twindos_empty(ctx, first, second):
    assert _context_fn("twindos_1_empty")(ctx) is first
    assert _context_fn("twindos_2_empty")(ctx) is second


async def _read_all_scenarios(new_coordinator) -> dict[str, list[dict[str, Any]]]:
    return {name: await _entities(new_coordinator, spec) for name, spec in sorted(SCENARIOS.items())}


@pytest.mark.asyncio
async def test_no_read_fails_on_any_snapshot_fixture(new_coordinator, monkeypatch, caplog):
    monkeypatch.setattr(sensor_mod, "_utcnow", lambda: NOW)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        rows = await _read_all_scenarios(new_coordinator)
    assert all(rows.values())
    assert [r.getMessage() for r in _failures(caplog)] == []


@pytest.mark.asyncio
async def test_snapshot_fixture_check_sees_a_failing_read(new_coordinator, monkeypatch, caplog):
    def broken(_: Any) -> Any:
        raise ValueError("forced")

    monkeypatch.setattr(sensor_mod, "_utcnow", lambda: NOW)
    monkeypatch.setattr(sensor_mod, "_remote_label", broken)
    monkeypatch.setattr(binary_sensor_mod, "_container_empty", lambda ctx, index: broken(ctx))
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        rows = await _read_all_scenarios(new_coordinator)
    expected = sum(
        1
        for scenario in rows.values()
        for row in scenario
        if row["translation_key"] in ("remote_control", "twindos_1_empty", "twindos_2_empty")
    )
    assert all(any(r["translation_key"] == "remote_control" for r in s) for s in rows.values())
    messages = [r.getMessage() for r in _failures(caplog)]
    assert len(messages) == expected
    assert all("ValueError: forced" in m for m in messages)
