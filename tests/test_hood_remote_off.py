"""Hood writes that fail while /State reports remote control as off (#131).

Pure Python: the coordinator is a SimpleNamespace, the client either
AsyncMocks or a real MieleLanClient over a ScriptedTransport.
"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.miele_lan.api import MieleLanClient
from custom_components.miele_lan.const import remote_control_off
from custom_components.miele_lan.extended_state import DOP1_HOOD_MAX_DIM_VALUE
from custom_components.miele_lan.fan import MieleLanFan
from custom_components.miele_lan.light import MieleLanLight
from custom_components.miele_lan.select import MieleLanFanRunOnSelect
from custom_components.miele_lan.transport import NetworkTimeoutError, ResponseError
from tests.support import ScriptedTransport

REMOTE_OFF_TEXT = (
    "The hood reports remote control as off (RemoteEnable=[0, 0, 0]) and did "
    "not take the command. Switch the hood on at its panel first."
)
TIMEOUT_TEXT = "The appliance did not respond to the command (timeout)."
CONNECT_TEXT = "Could not connect to the appliance."
MISSING = object()


@pytest.mark.parametrize(
    "remote_enable",
    [[0, 0, 0], [0], [0, 1, 0]],
)
def test_remote_control_off_for_an_int_zero(remote_enable) -> None:
    assert remote_control_off({"RemoteEnable": remote_enable}) is True


@pytest.mark.parametrize(
    "remote_enable",
    [
        [9, 0, 0],
        [15, 0, 0],
        [7, 0, 0],
        [],
        MISSING,
        None,
        0,
        "0",
        {"0": 0},
        [False, 0, 0],
        ["0", 0, 0],
        [None, 0, 0],
    ],
)
def test_remote_control_not_off_for_anything_else(remote_enable) -> None:
    state = {} if remote_enable is MISSING else {"RemoteEnable": remote_enable}
    assert remote_control_off(state) is False


def _state(remote_enable) -> dict:
    state = {"Light": 2, "VentilationStep": 0}
    if remote_enable is not MISSING:
        state["RemoteEnable"] = remote_enable
    return state


def _coordinator(remote_enable, *, hood_dop1=True, client=None):
    return SimpleNamespace(
        data=SimpleNamespace(state=_state(remote_enable)),
        hood_dop1_supported=hood_dop1,
        client=client
        or SimpleNamespace(
            route="000000000001",
            set_fan_level=AsyncMock(),
            set_fan_run_on_time=AsyncMock(),
            set_main_light_dop1=AsyncMock(),
            light_on=AsyncMock(),
            light_off=AsyncMock(),
        ),
        async_request_refresh=AsyncMock(),
    )


def _select(coord) -> MieleLanFanRunOnSelect:
    entity = MieleLanFanRunOnSelect(coord)
    entity.async_write_ha_state = Mock()
    return entity


# (client method, failure text for HTTP 404, entity call)
FAN_AND_SELECT_WRITES = [
    ("set_fan_level", "Fan level write", lambda c: MieleLanFan(c).async_set_preset_mode("2")),
    ("set_fan_level", "Fan level write", lambda c: MieleLanFan(c).async_turn_on(preset_mode="2")),
    ("set_fan_level", "Fan level write", lambda c: MieleLanFan(c).async_turn_on()),
    ("set_fan_level", "Fan level write", lambda c: MieleLanFan(c).async_turn_off()),
    (
        "set_fan_run_on_time",
        "Fan run-on time write",
        lambda c: _select(c).async_select_option("5_min"),
    ),
]
LIGHT_WRITES = [
    ("set_main_light_dop1", "Main-light write", lambda c: MieleLanLight(c).async_turn_on()),
    ("set_main_light_dop1", "Main-light write", lambda c: MieleLanLight(c).async_turn_off()),
]
FAILURES = [
    lambda what: f"{what} failed (HTTP 404).",
    lambda what: TIMEOUT_TEXT,
    lambda what: CONNECT_TEXT,
]


@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize(("method", "what", "call"), FAN_AND_SELECT_WRITES + LIGHT_WRITES)
def test_failure_with_remote_control_off_says_so(method, what, call, failure) -> None:
    coord = _coordinator([0, 0, 0])
    original = HomeAssistantError(failure(what))
    getattr(coord.client, method).side_effect = original
    with pytest.raises(HomeAssistantError) as exc_info:
        asyncio.run(call(coord))
    assert type(exc_info.value) is HomeAssistantError
    assert str(exc_info.value) == REMOTE_OFF_TEXT
    assert exc_info.value.__cause__ is original
    getattr(coord.client, method).assert_awaited_once()
    coord.async_request_refresh.assert_not_awaited()


@pytest.mark.parametrize(("method", "what", "call"), FAN_AND_SELECT_WRITES + LIGHT_WRITES)
def test_the_state_is_read_when_the_write_fails(method, what, call) -> None:
    coord = _coordinator([9, 0, 0])

    async def turns_off_then_fails(*args):
        coord.data.state = _state([0, 0, 0])
        raise HomeAssistantError(TIMEOUT_TEXT)

    getattr(coord.client, method).side_effect = turns_off_then_fails
    with pytest.raises(HomeAssistantError, match="^The hood reports remote control as off"):
        asyncio.run(call(coord))


@pytest.mark.parametrize(
    "remote_enable",
    [[9, 0, 0], [15, 0, 0], [], MISSING, "0", 0, {"0": 0}, [False, 0, 0]],
)
@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize(("method", "what", "call"), FAN_AND_SELECT_WRITES)
def test_other_states_keep_the_original_error(method, what, call, failure, remote_enable) -> None:
    coord = _coordinator(remote_enable)
    original = HomeAssistantError(failure(what))
    getattr(coord.client, method).side_effect = original
    with pytest.raises(HomeAssistantError) as exc_info:
        asyncio.run(call(coord))
    assert exc_info.value is original
    assert str(exc_info.value) == failure(what)


@pytest.mark.parametrize(("method", "what", "call"), FAN_AND_SELECT_WRITES)
def test_other_exceptions_are_not_reworded(method, what, call) -> None:
    coord = _coordinator([0, 0, 0])
    original = RuntimeError("boom")
    getattr(coord.client, method).side_effect = original
    with pytest.raises(RuntimeError) as exc_info:
        asyncio.run(call(coord))
    assert exc_info.value is original


@pytest.mark.parametrize("on", [True, False])
def test_light_with_remote_control_off_skips_the_state_fallback(on, caplog) -> None:
    coord = _coordinator([0, 0, 0])
    coord.client.set_main_light_dop1.side_effect = HomeAssistantError(
        "Main-light write failed (HTTP 404)."
    )
    light = MieleLanLight(coord)
    with caplog.at_level(logging.WARNING), pytest.raises(HomeAssistantError, match="^The hood"):
        asyncio.run(light.async_turn_on() if on else light.async_turn_off())
    coord.client.light_on.assert_not_awaited()
    coord.client.light_off.assert_not_awaited()
    coord.async_request_refresh.assert_not_awaited()
    assert "falling back to /State" not in caplog.text


@pytest.mark.parametrize(
    "remote_enable",
    [[9, 0, 0], [15, 0, 0], [7, 0, 0], [], MISSING, "0", [False, 0, 0], [None, 0, 0]],
)
@pytest.mark.parametrize("on", [True, False])
def test_light_in_other_states_falls_back_to_state(on, remote_enable, caplog) -> None:
    coord = _coordinator(remote_enable)
    coord.client.set_main_light_dop1.side_effect = HomeAssistantError(
        "Main-light write failed (HTTP 404)."
    )
    light = MieleLanLight(coord)
    with caplog.at_level(logging.WARNING):
        asyncio.run(light.async_turn_on() if on else light.async_turn_off())
    (coord.client.light_on if on else coord.client.light_off).assert_awaited_once_with()
    coord.async_request_refresh.assert_awaited_once()
    assert "falling back to /State" in caplog.text


@pytest.mark.parametrize("on", [True, False])
def test_light_falls_back_on_other_exceptions_with_remote_control_off(on, caplog) -> None:
    coord = _coordinator([0, 0, 0])
    coord.client.set_main_light_dop1.side_effect = RuntimeError("boom")
    light = MieleLanLight(coord)
    with caplog.at_level(logging.WARNING):
        asyncio.run(light.async_turn_on() if on else light.async_turn_off())
    (coord.client.light_on if on else coord.client.light_off).assert_awaited_once_with()
    assert "falling back to /State" in caplog.text


def test_non_dop1_light_has_no_new_check() -> None:
    coord = _coordinator([0, 0, 0], hood_dop1=False)
    original = HomeAssistantError("Light write failed.")
    coord.client.light_on.side_effect = original
    with pytest.raises(HomeAssistantError) as exc_info:
        asyncio.run(MieleLanLight(coord).async_turn_on())
    assert exc_info.value is original
    coord.client.set_main_light_dop1.assert_not_awaited()

    coord = _coordinator([0, 0, 0], hood_dop1=False)
    asyncio.run(MieleLanLight(coord).async_turn_off())
    coord.client.light_off.assert_awaited_once_with()
    coord.async_request_refresh.assert_awaited_once()


def test_writes_with_remote_control_off_are_still_sent() -> None:
    coord = _coordinator([0, 0, 0])
    asyncio.run(MieleLanFan(coord).async_set_preset_mode("boost"))
    coord.client.set_fan_level.assert_awaited_once_with(4)
    coord.async_request_refresh.assert_awaited_once()

    coord = _coordinator([0, 0, 0])
    asyncio.run(MieleLanFan(coord).async_turn_off())
    coord.client.set_fan_level.assert_awaited_once_with(0)
    coord.async_request_refresh.assert_awaited_once()

    coord = _coordinator([0, 0, 0])
    select = _select(coord)
    asyncio.run(select.async_select_option("5_min"))
    coord.client.set_fan_run_on_time.assert_awaited_once_with(5)
    assert select.current_option == "5_min"
    select.async_write_ha_state.assert_called_once_with()

    coord = _coordinator([0, 0, 0])
    asyncio.run(MieleLanLight(coord).async_turn_on())
    coord.client.set_main_light_dop1.assert_awaited_once_with(True, DOP1_HOOD_MAX_DIM_VALUE)
    coord.client.light_on.assert_not_awaited()
    coord.async_request_refresh.assert_awaited_once()


def _real_client(script) -> tuple[ScriptedTransport, MieleLanClient]:
    transport = ScriptedTransport(script)
    return transport, MieleLanClient(transport, route="000000000000")


@pytest.mark.parametrize("remote_enable", [[0, 0, 0], [9, 0, 0]])
@pytest.mark.parametrize(
    "call",
    [
        lambda c: MieleLanFan(c).async_set_preset_mode("2"),
        lambda c: MieleLanFan(c).async_turn_off(),
        lambda c: _select(c).async_select_option("5_min"),
        lambda c: MieleLanLight(c).async_turn_on(),
    ],
)
def test_a_dop1_400_still_counts_as_success(call, remote_enable) -> None:
    transport, client = _real_client(ResponseError(400, "stub failure"))
    coord = _coordinator(remote_enable, client=client)
    asyncio.run(call(coord))
    assert len(transport.calls) == 1


@pytest.mark.parametrize(
    ("answer", "text"),
    [
        (ResponseError(404, "stub failure"), "Main-light write failed (HTTP 404)."),
        (NetworkTimeoutError("timed out"), TIMEOUT_TEXT),
    ],
)
def test_light_sends_no_state_write_with_remote_control_off(answer, text) -> None:
    transport, client = _real_client([answer])
    coord = _coordinator([0, 0, 0], client=client)
    with pytest.raises(HomeAssistantError) as exc_info:
        asyncio.run(MieleLanLight(coord).async_turn_on())
    assert str(exc_info.value) == REMOTE_OFF_TEXT
    assert str(exc_info.value.__cause__) == text
    assert len(transport.calls) == 1


def test_light_still_falls_back_with_remote_control_on() -> None:
    transport, client = _real_client(
        [ResponseError(404, "stub failure"), ResponseError(400, "stub failure")]
    )
    coord = _coordinator([9, 0, 0], client=client)
    asyncio.run(MieleLanLight(coord).async_turn_on())
    assert [call.method for call in transport.calls] == ["POST", "PUT"]
    coord.async_request_refresh.assert_awaited_once()
