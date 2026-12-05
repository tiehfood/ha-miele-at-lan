"""Tests for Start/Stop/Pause/Resume via PUT /State (issue #10, #16, #43).

No HA runtime, no network — same stub pattern as
tests/test_write_user_request_errors.py. Covers both the wire payload
(correct ProcessAction value, correct resource) and the per-family
precondition logic, which must be usable without a device or a coordinator.
"""

import asyncio

import pytest

from homeassistant.exceptions import HomeAssistantError

from custom_components.miele_lan.api import (
    MieleLanClient,
    check_process_action_precondition,
)
from custom_components.miele_lan.const import (
    PROCESS_ACTION_PAUSE,
    PROCESS_ACTION_START,
    PROCESS_ACTION_STOP,
    MieleAppliance,
)
from custom_components.miele_lan.transport import (
    NetworkConnectionError,
    NetworkTimeoutError,
    ResponseError,
)
from tests.support import ScriptedTransport


def _run(coro):
    return asyncio.run(coro)


# --- wire payload ------------------------------------------------------------

@pytest.mark.parametrize(
    "method_name,expected_action",
    [
        ("start_process", PROCESS_ACTION_START),
        ("stop_process", PROCESS_ACTION_STOP),
        ("pause_process", PROCESS_ACTION_PAUSE),
        ("resume_process", PROCESS_ACTION_START),
    ],
)
def test_process_action_sends_correct_put_state(method_name: str, expected_action: int) -> None:
    stub = ScriptedTransport()
    client = MieleLanClient(stub, route="000000000000")
    _run(getattr(client, method_name)())
    assert len(stub.calls) == 1
    method, resource, body = stub.calls[0]
    assert method == "PUT"
    assert resource == "/Devices/000000000000/State"
    assert body == {"ProcessAction": expected_action}


def test_resume_sends_start_not_supercooling() -> None:
    """v1.13.0 shipped ProcessAction 6 for Resume — that's

    GLOBAL_USER_REQ_START_SUPERCOOLING (a fridge feature), not Resume. The
    app resumes a paused programme by resending Start (1).
    """
    stub = ScriptedTransport()
    client = MieleLanClient(stub, route="000000000000")
    _run(client.resume_process())
    _, _, body = stub.calls[0]
    assert body == {"ProcessAction": PROCESS_ACTION_START}


def test_refusal_is_not_swallowed_as_success() -> None:
    """A 400 must surface as a refusal here, unlike `_put_state`'s no-op

    convention for idempotent fields (Light, DeviceAction) — treating a
    refused Start/Stop as silent success is the exact misleading-error
    pattern issue #16 already cost a reporter an afternoon on.
    """
    stub = ScriptedTransport(ResponseError(400, "stub failure"))
    client = MieleLanClient(stub, route="000000000000")
    with pytest.raises(HomeAssistantError) as exc_info:
        _run(client.start_process())
    assert "400" in str(exc_info.value)


def test_500_does_not_assert_a_specific_cause() -> None:
    stub = ScriptedTransport(ResponseError(500, "stub failure"))
    client = MieleLanClient(stub, route="000000000000")
    with pytest.raises(HomeAssistantError) as exc_info:
        _run(client.stop_process())
    message = str(exc_info.value)
    assert "500" in message
    assert "Remote control" not in message
    assert "panel" not in message.lower()


def test_timeout_reports_readable_error() -> None:
    stub = ScriptedTransport(NetworkTimeoutError("timed out"))
    client = MieleLanClient(stub, route="000000000000")
    with pytest.raises(HomeAssistantError) as exc_info:
        _run(client.start_process())
    assert str(exc_info.value) == "The appliance did not respond to the command (timeout)."


def test_connection_error_reports_readable_error() -> None:
    stub = ScriptedTransport(NetworkConnectionError("refused"))
    client = MieleLanClient(stub, route="000000000000")
    with pytest.raises(HomeAssistantError) as exc_info:
        _run(client.stop_process())
    assert str(exc_info.value) == "Could not connect to the appliance."


# --- precondition: laundry ---------------------------------------------------

def test_laundry_precondition_none_when_state_unknown() -> None:
    assert (
        check_process_action_precondition({}, PROCESS_ACTION_START, MieleAppliance.WASHING_MACHINE)
        is None
    )
    assert (
        check_process_action_precondition({}, PROCESS_ACTION_STOP, MieleAppliance.WASHING_MACHINE)
        is None
    )


def test_laundry_start_allowed_when_waiting_to_start() -> None:
    state = {"RemoteEnable": [15, 0, 0], "Status": 4}
    assert (
        check_process_action_precondition(state, PROCESS_ACTION_START, MieleAppliance.WASHING_MACHINE)
        is None
    )


def test_laundry_start_allowed_with_remote_enable_7() -> None:
    """RemoteEnable[0]==7 ("enabled but not local") still has bit 0 set —

    the app allows Start there just as it does at 15.
    """
    state = {"RemoteEnable": [7, 0, 0], "Status": 4}
    assert (
        check_process_action_precondition(state, PROCESS_ACTION_START, MieleAppliance.WASHING_MACHINE)
        is None
    )


def test_laundry_start_allowed_when_programmed_with_mobile_start_and_no_delay() -> None:
    state = {"RemoteEnable": [15, 0, 1], "Status": 3, "StartTime": 0}
    assert (
        check_process_action_precondition(state, PROCESS_ACTION_START, MieleAppliance.WASHING_MACHINE)
        is None
    )


LAUNDRY_TYPES = (
    MieleAppliance.WASHING_MACHINE,
    MieleAppliance.TUMBLE_DRYER,
    MieleAppliance.WASHER_DRYER,
)


@pytest.mark.parametrize("device_type", LAUNDRY_TYPES)
def test_laundry_start_allowed_when_programmed_with_delayed_start(
    device_type: MieleAppliance,
) -> None:
    """The app sends Start as DelayStart here: a delay set at the panel is armed."""
    state = {"RemoteEnable": [15, 0, 1], "Status": 3, "StartTime": [0, 30]}
    assert check_process_action_precondition(state, PROCESS_ACTION_START, device_type) is None


@pytest.mark.parametrize("device_type", LAUNDRY_TYPES)
def test_laundry_delayed_start_skips_the_remote_control_check(
    device_type: MieleAppliance,
) -> None:
    state = {"RemoteEnable": [0, 0, 1], "Status": 3, "StartTime": [1, 0]}
    assert check_process_action_precondition(state, PROCESS_ACTION_START, device_type) is None


def test_laundry_delayed_start_refused_when_mobile_start_off() -> None:
    state = {"RemoteEnable": [15, 0, 0], "Status": 3, "StartTime": [0, 30]}
    message = check_process_action_precondition(
        state, PROCESS_ACTION_START, MieleAppliance.WASHING_MACHINE
    )
    assert message == (
        "Start is not available right now (Status=3, RemoteEnable=[15, 0, 0]). "
        "Start works when a programme is waiting to start (Status 4), or is programmed "
        "(Status 3) with Mobile start on."
    )


def test_laundry_delayed_start_with_remote_and_mobile_start_off_reports_remote() -> None:
    state = {"RemoteEnable": [0, 0, 0], "Status": 3, "StartTime": [0, 30]}
    message = check_process_action_precondition(
        state, PROCESS_ACTION_START, MieleAppliance.WASHING_MACHINE
    )
    assert message == "Remote control is off on this appliance (RemoteEnable=[0, 0, 0])."


def test_laundry_delayed_start_with_one_slot_remote_enable() -> None:
    """Mobile Start unknown: the remote check still applies, the delay no longer refuses."""
    remote_off = {"RemoteEnable": [0], "Status": 3, "StartTime": [0, 30]}
    remote_on = {"RemoteEnable": [15], "Status": 3, "StartTime": [0, 30]}
    assert check_process_action_precondition(
        remote_off, PROCESS_ACTION_START, MieleAppliance.WASHING_MACHINE
    ) == "Remote control is off on this appliance (RemoteEnable=[0])."
    assert (
        check_process_action_precondition(remote_on, PROCESS_ACTION_START, MieleAppliance.WASHING_MACHINE)
        is None
    )


def test_laundry_programmed_without_delay_keeps_the_remote_control_check() -> None:
    state = {"RemoteEnable": [0, 0, 1], "Status": 3, "StartTime": 0}
    message = check_process_action_precondition(
        state, PROCESS_ACTION_START, MieleAppliance.WASHING_MACHINE
    )
    assert message == "Remote control is off on this appliance (RemoteEnable=[0, 0, 1])."


def test_laundry_start_refused_when_running() -> None:
    state = {"RemoteEnable": [15, 0, 0], "Status": 5}
    message = check_process_action_precondition(
        state, PROCESS_ACTION_START, MieleAppliance.WASHING_MACHINE
    )
    assert message == (
        "Start is not available right now (Status=5, RemoteEnable=[15, 0, 0]). "
        "Start works when a programme is waiting to start (Status 4), or is programmed "
        "(Status 3) with Mobile start on."
    )


def test_laundry_start_refused_when_remote_control_off() -> None:
    state = {"RemoteEnable": [0, 0, 0], "Status": 4}
    message = check_process_action_precondition(
        state, PROCESS_ACTION_START, MieleAppliance.WASHING_MACHINE
    )
    assert message == "Remote control is off on this appliance (RemoteEnable=[0, 0, 0])."


def test_laundry_stop_allowed_when_waiting_or_running() -> None:
    for status in (4, 5):
        state = {"RemoteEnable": [0, 0, 0], "Status": status}
        assert (
            check_process_action_precondition(state, PROCESS_ACTION_STOP, MieleAppliance.WASHING_MACHINE)
            is None
        )


def test_laundry_stop_never_checks_remote_enable() -> None:
    """Stop needs no RemoteEnable check at all — RemoteEnable[0]==0 must not

    block it as long as Status is 4 or 5.
    """
    state = {"RemoteEnable": [0, 0, 0], "Status": 5}
    assert (
        check_process_action_precondition(state, PROCESS_ACTION_STOP, MieleAppliance.WASHING_MACHINE)
        is None
    )


def test_laundry_stop_refused_when_not_waiting_or_running() -> None:
    state = {"RemoteEnable": [15, 0, 0], "Status": 3}
    message = check_process_action_precondition(
        state, PROCESS_ACTION_STOP, MieleAppliance.WASHING_MACHINE
    )
    assert message == (
        "Stop is not available right now (Status=3). Stop works while a "
        "programme is waiting to start or running (Status 4 or 5)."
    )


# --- precondition: dishwasher -------------------------------------------------

def test_dishwasher_start_refused_when_remote_control_off() -> None:
    state = {"RemoteEnable": [0, 0, 0]}
    message = check_process_action_precondition(
        state, PROCESS_ACTION_START, MieleAppliance.DISHWASHER
    )
    assert message == "Remote control is off on this appliance (RemoteEnable=[0, 0, 0])."


def test_dishwasher_pause_refused_when_remote_control_off() -> None:
    state = {"RemoteEnable": [0, 0, 0]}
    message = check_process_action_precondition(
        state, PROCESS_ACTION_PAUSE, MieleAppliance.DISHWASHER
    )
    assert message == "Remote control is off on this appliance (RemoteEnable=[0, 0, 0])."


def test_dishwasher_stop_never_refused() -> None:
    state = {"RemoteEnable": [0, 0, 0]}
    assert (
        check_process_action_precondition(state, PROCESS_ACTION_STOP, MieleAppliance.DISHWASHER)
        is None
    )


def test_dishwasher_start_allowed_when_remote_control_not_known_off() -> None:
    for state in ({"RemoteEnable": [15, 0, 0]}, {"RemoteEnable": [7, 0, 0]}, {}):
        assert (
            check_process_action_precondition(state, PROCESS_ACTION_START, MieleAppliance.DISHWASHER)
            is None
        )


# --- missing / malformed fields never block ----------------------------------

def test_missing_or_malformed_fields_never_block() -> None:
    malformed_states = [
        {},
        {"RemoteEnable": "not-a-list"},
        {"RemoteEnable": []},
        {"RemoteEnable": [None, 0, 0]},
        {"Status": "not-an-int"},
    ]
    for state in malformed_states:
        for device_type in (MieleAppliance.WASHING_MACHINE, MieleAppliance.DISHWASHER):
            for action in (PROCESS_ACTION_START, PROCESS_ACTION_STOP, PROCESS_ACTION_PAUSE):
                assert check_process_action_precondition(state, action, device_type) is None


def test_oven_gets_no_process_action_precondition() -> None:
    state = {"RemoteEnable": [0, 0, 0], "Status": 5}
    for action in (PROCESS_ACTION_START, PROCESS_ACTION_STOP, PROCESS_ACTION_PAUSE):
        assert check_process_action_precondition(state, action, MieleAppliance.OVEN) is None


# --- client wiring of the precondition ---------------------------------------

def test_client_blocks_locally_without_a_network_call() -> None:
    stub = ScriptedTransport()
    client = MieleLanClient(stub, route="000000000000")
    state = {"RemoteEnable": [0, 0, 0], "Status": 4}
    with pytest.raises(HomeAssistantError):
        _run(client.start_process(device_type=MieleAppliance.WASHING_MACHINE, precondition_state=state))
    assert stub.calls == []


def test_client_sends_start_for_a_panel_delay() -> None:
    stub = ScriptedTransport()
    client = MieleLanClient(stub, route="000000000000")
    state = {"RemoteEnable": [15, 0, 1], "Status": 3, "StartTime": [0, 30]}
    _run(client.start_process(device_type=MieleAppliance.WASHING_MACHINE, precondition_state=state))
    assert stub.calls == [("PUT", "/Devices/000000000000/State", {"ProcessAction": 1})]


def test_client_proceeds_when_precondition_state_is_missing() -> None:
    stub = ScriptedTransport()
    client = MieleLanClient(stub, route="000000000000")
    _run(client.start_process(device_type=MieleAppliance.WASHING_MACHINE, precondition_state=None))
    assert len(stub.calls) == 1


def test_client_proceeds_when_device_type_is_missing() -> None:
    stub = ScriptedTransport()
    client = MieleLanClient(stub, route="000000000000")
    state = {"RemoteEnable": [0, 0, 0], "Status": 4}
    _run(client.start_process(device_type=None, precondition_state=state))
    assert len(stub.calls) == 1
