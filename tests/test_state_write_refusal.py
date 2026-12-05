"""/State Light and DeviceAction writes the appliance refuses with an HTTP status.

A 400 is the appliance's answer to a no-op and counts as done. Any other
status reaches the caller as the same readable error a refused ProcessAction
gives, instead of the transport's own exception.
"""
import asyncio
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import HomeAssistantError

import custom_components.miele_lan.coordinator as coordinator_mod
from custom_components.miele_lan.api import (
    ActionRejectedError,
    DopWritesBlockedError,
    MieleLanClient,
)
from custom_components.miele_lan.const import MieleAppliance
from custom_components.miele_lan.transport import ResponseError
from tests.support import ScriptedTransport

FAB = "000000000000"
STATE_RESOURCE = f"/Devices/{FAB}/State"
DOP2_1586_RESOURCE = f"/Devices/{FAB}/DOP2/2/1586?idx1=0&idx2=0"
DOP2_1585_RESOURCE = f"/Devices/{FAB}/DOP2/2/1585?idx1=0&idx2=0"

STATE_WRITES = [
    ("wake", {"DeviceAction": 2}),
    ("light_on", {"Light": 1}),
    ("light_off", {"Light": 2}),
]


def _run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize("status", [403, 500, 503])
@pytest.mark.parametrize(("method", "body"), STATE_WRITES)
def test_refusal_is_a_readable_error(method: str, body: dict, status: int) -> None:
    stub = ScriptedTransport([ResponseError(status, "refused")])
    client = MieleLanClient(stub, route=FAB)
    with pytest.raises(HomeAssistantError) as exc_info:
        _run(getattr(client, method)())
    err = exc_info.value
    assert str(err) == f"The appliance refused this command (HTTP {status})."
    assert not isinstance(err, (ResponseError, ActionRejectedError, DopWritesBlockedError))
    assert isinstance(err.__cause__, ResponseError)
    assert err.__cause__.status_code == status
    assert stub.calls == [("PUT", STATE_RESOURCE, body)]


@pytest.mark.parametrize(("method", "body"), STATE_WRITES)
def test_400_is_a_no_op(
    method: str, body: dict, caplog: pytest.LogCaptureFixture
) -> None:
    stub = ScriptedTransport([ResponseError(400, "unchanged")])
    client = MieleLanClient(stub, route=FAB)
    with caplog.at_level("DEBUG"):
        result = _run(getattr(client, method)())
    if method == "wake":
        assert result == {}
    assert f"/State write {body!r} returned 400 (likely no-op)" in caplog.text


def test_set_power_carries_on_after_a_refused_wake(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("custom_components.miele_lan.api.asyncio.sleep", _fake_sleep)

    stub = ScriptedTransport(
        [
            ResponseError(500, "asleep"),
            ResponseError(403, "wake refused"),
            ResponseError(500, "still asleep"),
            (200, b""),
            (204, b""),
        ]
    )
    _run(MieleLanClient(stub, route=FAB).set_power(True))

    assert stub.resources == [
        DOP2_1586_RESOURCE,
        STATE_RESOURCE,
        DOP2_1586_RESOURCE,
        STATE_RESOURCE,
        DOP2_1586_RESOURCE,
    ]
    assert sleeps == [3, 3]


@pytest.mark.asyncio
async def test_refused_wake_counts_as_a_device_context_miss(
    new_coordinator, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr(coordinator_mod.asyncio, "sleep", sleep)
    stub = ScriptedTransport(
        {
            ("GET", DOP2_1585_RESOURCE): (500, b""),
            ("PUT", STATE_RESOURCE): ResponseError(403, "wake refused"),
        }
    )
    coord = new_coordinator(
        MieleLanClient(stub, route=FAB),
        FAB,
        ident={"device_type": int(MieleAppliance.DISHWASHER)},
    )

    with caplog.at_level("DEBUG"):
        await coord._maybe_refresh_device_context()

    assert stub.resources == [DOP2_1585_RESOURCE, STATE_RESOURCE]
    assert "wake failed: The appliance refused this command (HTTP 403)." in caplog.text
    sleep.assert_not_awaited()
    assert coord._device_context_miss_cycles == 1
    assert coord._device_context_unsupported is False
