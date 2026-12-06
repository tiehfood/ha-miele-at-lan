"""Oven stop: which user request is sent, and the /State fallback.

A started programme gets the first of the app's gentle stop requests that
the oven offers in DeviceContext field 9 (#61), otherwise STOP, and then one
/State read at least (tests/test_oven_stop_query.py). An H6800BMX (XKM3100W, protocol 2) answers HTTP 404 to every DOP2 write. A
PUT /State {"ProcessAction": 2} on it was acknowledged with
[{"Success":{"ProcessAction":2}}] and the running programme ended (Status 5
to 2). A Wake (DeviceAction 2) on the same oven and on a G6992 dishwasher
answered HTTP 200 with [{"Failure":{"DeviceAction":null}}] and did nothing.
"""
import asyncio
import logging
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.miele_lan.api import (
    ActionRejectedError,
    DopWritesBlockedError,
    MieleLanClient,
    build_user_request_payload,
    oven_program_started,
)
from custom_components.miele_lan.button import BUTTONS
from custom_components.miele_lan.const import OPCODE_STOP, PROCESS_ACTION_STOP
from custom_components.miele_lan.dop2 import parse_supported_user_requests
from custom_components.miele_lan.transport import (
    NetworkConnectionError,
    NetworkTimeoutError,
    ResponseError,
)
from tests.support import ScriptedTransport, fixture_bytes

FAB = "000000000000"
DOP2_RESOURCE = f"/Devices/{FAB}/DOP2/2/1583?idx1=0&idx2=0"
CONTEXT_RESOURCE = f"/Devices/{FAB}/DOP2/1/1585?idx1=0&idx2=0"
STATE_RESOURCE = f"/Devices/{FAB}/State"
SUCCESS = b'[{"Success":{"ProcessAction":2}}]'
ENDED = (200, b'{"Status": 2}')
FAILURE = b'[{"Failure":{"DeviceAction":null}}]'


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("custom_components.miele_lan.api.asyncio.sleep", AsyncMock())


def _device_context(requests: list[int], unit: int = 1, slots: int = 20) -> bytes:
    """A 1585 read holding only field 9, zero padded as appliances send it."""
    values = requests + [0] * (slots - len(requests))
    body = struct.pack(">HHHHH", unit, 1585, 0, 0, 1)
    body += struct.pack(">HBH", 9, 0x17, len(values))
    body += struct.pack(f">{len(values)}H", *values)
    return struct.pack(">H", len(body)) + body


H7264B_OFFERED = [19, 13, 2, 55, 112, 1]
RUNNING = {"Status": 5}


@pytest.mark.parametrize("state", [None, {"Status": 3}])
def test_dop2_success_does_not_touch_state(state) -> None:
    stub = ScriptedTransport([(200, b"")])
    _run(MieleLanClient(stub, route=FAB).stop_program(state))
    assert [c[1] for c in stub.calls] == [DOP2_RESOURCE]


def test_404_falls_back_to_process_action_stop() -> None:
    stub = ScriptedTransport([ResponseError(404, "no dop2"), (200, SUCCESS)])
    _run(MieleLanClient(stub, route=FAB).stop_program())
    assert [c[1] for c in stub.calls] == [DOP2_RESOURCE, STATE_RESOURCE]
    assert stub.calls[1][0] == "PUT"
    assert stub.calls[1][2] == {"ProcessAction": PROCESS_ACTION_STOP}


@pytest.mark.parametrize("status,needle", [(403, "Remote control was refused"), (500, "500")])
def test_other_refusals_do_not_fall_back(status, needle) -> None:
    stub = ScriptedTransport([ResponseError(status, "refused")])
    with pytest.raises(HomeAssistantError) as exc_info:
        _run(MieleLanClient(stub, route=FAB).stop_program())
    assert needle in str(exc_info.value)
    assert [c[1] for c in stub.calls] == [DOP2_RESOURCE]


def test_fallback_refusal_is_reported() -> None:
    stub = ScriptedTransport([ResponseError(404, "no dop2"), ResponseError(400, "bad")])
    with pytest.raises(HomeAssistantError) as exc_info:
        _run(MieleLanClient(stub, route=FAB).stop_program())
    assert "400" in str(exc_info.value)


def test_fallback_failure_entry_is_reported() -> None:
    stub = ScriptedTransport([ResponseError(404, "no dop2"), (200, FAILURE)])
    with pytest.raises(ActionRejectedError) as exc_info:
        _run(MieleLanClient(stub, route=FAB).stop_program())
    assert "does not support this action" in str(exc_info.value)


# --- which user request a stop sends ------------------------------------------

@pytest.mark.parametrize(
    "state",
    [
        None,
        {},
        {"Status": 1},
        {"Status": 2},
        {"Status": 3},
        {"Status": 0},
        {"Status": 6, "ElapsedTime": [0, 0]},
        {"Status": 6},
    ],
)
def test_not_started_sends_stop_without_a_read(state) -> None:
    stub = ScriptedTransport([(200, b"")])
    _run(MieleLanClient(stub, route=FAB).stop_program(state))
    assert stub.calls == [("PUT", DOP2_RESOURCE, build_user_request_payload(OPCODE_STOP))]


def test_started_sends_the_offered_gentle_request() -> None:
    stub = ScriptedTransport([(200, _device_context(H7264B_OFFERED)), (204, b""), ENDED])
    _run(MieleLanClient(stub, route=FAB).stop_program(RUNNING))
    assert [(c.method, c.resource) for c in stub.calls] == [
        ("GET", CONTEXT_RESOURCE),
        ("PUT", DOP2_RESOURCE),
        ("GET", STATE_RESOURCE),
    ]
    assert stub.calls[1].body == build_user_request_payload(55)


def test_gentle_request_order_follows_the_app_not_the_oven() -> None:
    stub = ScriptedTransport([(200, _device_context([57, 56, 55])), (204, b""), ENDED])
    _run(MieleLanClient(stub, route=FAB).stop_program(RUNNING))
    assert stub.calls[1].body == build_user_request_payload(55)


def test_second_gentle_request_when_the_first_is_not_offered() -> None:
    stub = ScriptedTransport([(200, _device_context([57, 56])), (204, b""), ENDED])
    _run(MieleLanClient(stub, route=FAB).stop_program(RUNNING))
    assert stub.calls[1].body == build_user_request_payload(56)


def test_started_without_a_gentle_request_sends_stop() -> None:
    body = fixture_bytes("g7650_dop2_1585_running_door_closed.hex")
    stub = ScriptedTransport([(200, body), (204, b""), ENDED])
    _run(MieleLanClient(stub, route=FAB).stop_program(RUNNING))
    assert [c.resource for c in stub.calls] == [CONTEXT_RESOURCE, DOP2_RESOURCE, STATE_RESOURCE]
    assert stub.calls[1].body == build_user_request_payload(OPCODE_STOP)


@pytest.mark.parametrize(
    "state",
    [
        {"Status": 4},
        {"Status": 5},
        {"Status": 7},
        {"Status": 6, "ElapsedTime": [0, 5]},
    ],
)
def test_started_statuses_read_the_device_context(state) -> None:
    stub = ScriptedTransport([(200, _device_context(H7264B_OFFERED)), (204, b""), ENDED])
    _run(MieleLanClient(stub, route=FAB).stop_program(state))
    assert stub.calls[0].resource == CONTEXT_RESOURCE
    assert stub.calls[1].body == build_user_request_payload(55)


@pytest.mark.parametrize(
    "read",
    [
        ResponseError(404, "no leaf"),
        ResponseError(500, "busy"),
        NetworkTimeoutError("timeout"),
        NetworkConnectionError("refused"),
        (200, b"not dop2"),
        (200, b""),
        (200, fixture_bytes("g7650_dop2_1585_running_door_closed.hex")[:40]),
        (200, _device_context([], slots=0)[:12]),
    ],
)
def test_failed_read_falls_back_to_stop(read) -> None:
    stub = ScriptedTransport([read, (204, b""), ENDED])
    _run(MieleLanClient(stub, route=FAB).stop_program(RUNNING))
    assert [c.resource for c in stub.calls] == [CONTEXT_RESOURCE, DOP2_RESOURCE, STATE_RESOURCE]
    assert stub.calls[1].body == build_user_request_payload(OPCODE_STOP)


def test_failed_read_then_blocked_write_uses_process_action() -> None:
    stub = ScriptedTransport(
        [NetworkTimeoutError("timeout"), ResponseError(404, "no dop2"), (200, SUCCESS)]
    )
    _run(MieleLanClient(stub, route=FAB).stop_program(RUNNING))
    assert [c.resource for c in stub.calls] == [CONTEXT_RESOURCE, DOP2_RESOURCE, STATE_RESOURCE]
    assert stub.calls[2].body == {"ProcessAction": PROCESS_ACTION_STOP}


@pytest.mark.parametrize("status,needle", [(403, "Remote control was refused"), (500, "HTTP 500")])
def test_refused_gentle_request_is_reported_without_a_retry(status, needle) -> None:
    stub = ScriptedTransport(
        [(200, _device_context(H7264B_OFFERED)), ResponseError(status, "refused")]
    )
    with pytest.raises(HomeAssistantError) as exc_info:
        _run(MieleLanClient(stub, route=FAB).stop_program(RUNNING))
    assert needle in str(exc_info.value)
    assert [c.resource for c in stub.calls] == [CONTEXT_RESOURCE, DOP2_RESOURCE]


def test_blocked_gentle_request_falls_back_to_process_action() -> None:
    stub = ScriptedTransport(
        [(200, _device_context(H7264B_OFFERED)), ResponseError(404, "no dop2"), (200, SUCCESS)]
    )
    _run(MieleLanClient(stub, route=FAB).stop_program(RUNNING))
    assert [c.resource for c in stub.calls] == [CONTEXT_RESOURCE, DOP2_RESOURCE, STATE_RESOURCE]
    assert stub.calls[2].body == {"ProcessAction": PROCESS_ACTION_STOP}


def test_stop_logs_its_choice(caplog) -> None:
    stub = ScriptedTransport([(200, _device_context(H7264B_OFFERED)), (204, b""), ENDED])
    with caplog.at_level(logging.DEBUG, logger="custom_components.miele_lan.api"):
        _run(MieleLanClient(stub, route=FAB).stop_program(RUNNING))
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Stop program")]
    assert "Status 5" in line
    assert "started True" in line
    assert str(H7264B_OFFERED) in line
    assert line.endswith("user request 55")


@pytest.mark.parametrize(
    "state,started",
    [
        (None, False),
        ({}, False),
        ({"Status": True}, False),
        ({"Status": 4}, True),
        ({"Status": 5}, True),
        ({"Status": 7}, True),
        ({"Status": 6, "ElapsedTime": [0, 0]}, False),
        ({"Status": 6, "ElapsedTime": [1, 0]}, True),
        ({"Status": 6, "ElapsedTime": None}, False),
        ({"Status": 3, "ElapsedTime": [0, 5]}, False),
    ],
)
def test_oven_program_started(state, started) -> None:
    assert oven_program_started(state) is started


def _stop_press():
    [button] = [b for b in BUTTONS if b.description.key == "stop_program"]
    return button.description.press_fn


@pytest.mark.parametrize("data,expected", [(SimpleNamespace(state=RUNNING), RUNNING), (None, None)])
def test_button_passes_the_cached_state(data, expected) -> None:
    client = SimpleNamespace(stop_program=AsyncMock())
    _run(_stop_press()(SimpleNamespace(data=data, client=client)))
    client.stop_program.assert_awaited_once_with(expected)


# --- DeviceContext field 9 -----------------------------------------------------

@pytest.mark.parametrize(
    "payload,expected",
    [
        (fixture_bytes("g7650_dop2_1585_running_door_closed.hex"), [2, 3]),
        (fixture_bytes("g7655_dop2_1585.hex"), [57]),
        (_device_context(H7264B_OFFERED), H7264B_OFFERED),
        (_device_context(H7264B_OFFERED, unit=2), H7264B_OFFERED),
        (_device_context(H7264B_OFFERED)[:11], []),
        (_device_context(H7264B_OFFERED)[:4] + struct.pack(">H", 1584) + _device_context(H7264B_OFFERED)[6:], []),
        (struct.pack(">HHHHHH", 10, 1, 1585, 0, 0, 0), []),
    ],
)
def test_parse_supported_user_requests(payload, expected) -> None:
    assert parse_supported_user_requests(payload) == expected


def test_404_is_a_distinct_error_type() -> None:
    stub = ScriptedTransport([ResponseError(404, "no dop2")])
    with pytest.raises(DopWritesBlockedError):
        _run(MieleLanClient(stub, route=FAB).write_user_request(0x13))


# --- /State writes that the appliance acknowledges with a Failure entry -----

def test_wake_failure_response_is_an_error_not_a_success() -> None:
    stub = ScriptedTransport([(200, FAILURE)])
    with pytest.raises(HomeAssistantError) as exc_info:
        _run(MieleLanClient(stub, route=FAB).wake())
    message = str(exc_info.value)
    assert "does not support this action" in message
    assert "DeviceAction" in message


def test_wake_success_response_is_returned() -> None:
    stub = ScriptedTransport([(200, b'[{"Success":{"DeviceAction":0}}]')])
    result = _run(MieleLanClient(stub, route=FAB).wake())
    assert result == {"Success": {"DeviceAction": 0}}


def test_light_failure_response_is_an_error() -> None:
    stub = ScriptedTransport([(200, b'[{"Failure":{"Light":null}}]')])
    with pytest.raises(HomeAssistantError):
        _run(MieleLanClient(stub, route=FAB).light_on())


@pytest.mark.parametrize("raw", [b"", b"not json", b"[]", b'[{"Success":{"Light":2}}]'])
def test_responses_without_a_failure_entry_are_accepted(raw) -> None:
    stub = ScriptedTransport([(200, raw)])
    _run(MieleLanClient(stub, route=FAB).wake())
