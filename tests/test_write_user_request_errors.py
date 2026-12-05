"""Pure-Python tests for write_user_request's HTTP-status -> error-message mapping.

No HA, no network — the underlying client is a stub that raises ResponseError.
"""

import asyncio

import pytest

from homeassistant.exceptions import HomeAssistantError

from custom_components.miele_lan.api import MieleLanClient
from custom_components.miele_lan.const import OPCODE_SWITCH_OFF
from custom_components.miele_lan.transport import (
    NetworkConnectionError,
    NetworkTimeoutError,
    ResponseError,
)
from tests.support import ScriptedTransport


def _write_user_request(status_code: int) -> str:
    client = MieleLanClient(ScriptedTransport(ResponseError(status_code, "stub failure")), route="000000000000")
    with pytest.raises(HomeAssistantError) as exc_info:
        asyncio.run(client.write_user_request(OPCODE_SWITCH_OFF))
    return str(exc_info.value)


def test_404_reports_firmware_block() -> None:
    message = _write_user_request(404)
    assert "does not accept remote commands" in message


def test_403_reports_remote_control_refused() -> None:
    message = _write_user_request(403)
    assert "Remote control was refused" in message


def test_500_does_not_blame_a_setting() -> None:
    message = _write_user_request(500)
    assert "Remote control was refused" not in message
    assert "Mobile controllable" not in message
    assert "500" in message


def test_other_status_reports_generic_failure() -> None:
    message = _write_user_request(409)
    assert "409" in message


def test_network_timeout_reports_readable_error() -> None:
    client = MieleLanClient(
        ScriptedTransport(NetworkTimeoutError("timed out")), route="000000000000"
    )
    with pytest.raises(HomeAssistantError) as exc_info:
        asyncio.run(client.write_user_request(OPCODE_SWITCH_OFF))
    assert str(exc_info.value) == "The appliance did not respond to the command (timeout)."


def test_network_connection_error_reports_readable_error() -> None:
    client = MieleLanClient(
        ScriptedTransport(NetworkConnectionError("refused")), route="000000000000"
    )
    with pytest.raises(HomeAssistantError) as exc_info:
        asyncio.run(client.write_user_request(OPCODE_SWITCH_OFF))
    assert str(exc_info.value) == "Could not connect to the appliance."
