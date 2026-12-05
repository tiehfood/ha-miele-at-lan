"""Power for warming drawers and coffee machines on the older protocol (#105).

The app switches them with the Dop1 DeviceAction object; their DOP2 power
write answers 404.
"""
import asyncio
from types import SimpleNamespace

import pytest

from custom_components.miele_lan.api import build_dop1_device_action_request
from custom_components.miele_lan.const import MieleAppliance
from custom_components.miele_lan.coordinator import MieleLanCoordinator
from custom_components.miele_lan.switch import SWITCH_TYPES, MieleLanSwitch


def test_request_is_object_1101_with_version_and_action() -> None:
    assert build_dop1_device_action_request(True) == "11010200" + "0102"
    assert build_dop1_device_action_request(False) == "11010200" + "0103"


@pytest.mark.parametrize(
    ("device_type", "protocol", "expected"),
    [
        (MieleAppliance.DISH_WARMER, 2, True),
        (MieleAppliance.COFFEE_SYSTEM, 2, True),
        (MieleAppliance.DISH_WARMER, 4, False),
        (MieleAppliance.DISH_WARMER, None, False),
        (MieleAppliance.OVEN, 2, False),
    ],
)
def test_gate(device_type, protocol, expected) -> None:
    coordinator = SimpleNamespace(device_type=device_type, protocol_version=protocol)
    assert MieleLanCoordinator.power_dop1_supported.fget(coordinator) is expected


class _Client:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bool]] = []

    async def set_power_dop1(self, on: bool) -> None:
        self.calls.append(("dop1", on))

    async def set_power(self, on: bool) -> None:
        self.calls.append(("dop2", on))


def _switch(dop1: bool) -> tuple[MieleLanSwitch, _Client]:
    client = _Client()

    async def _refresh() -> None:
        return None

    switch = object.__new__(MieleLanSwitch)
    switch.entity_description = SWITCH_TYPES[0].description
    switch.coordinator = SimpleNamespace(
        client=client, power_dop1_supported=dop1, async_request_refresh=_refresh
    )
    return switch, client


def test_power_switch_uses_dop1_where_supported() -> None:
    switch, client = _switch(dop1=True)
    asyncio.run(switch.async_turn_on())
    asyncio.run(switch.async_turn_off())
    assert client.calls == [("dop1", True), ("dop1", False)]


def test_power_switch_keeps_the_usual_write_elsewhere() -> None:
    switch, client = _switch(dop1=False)
    asyncio.run(switch.async_turn_on())
    asyncio.run(switch.async_turn_off())
    assert client.calls == [("dop2", True), ("dop2", False)]


def _client_answering(raw: bytes):
    from custom_components.miele_lan.api import MieleLanClient

    client = object.__new__(MieleLanClient)
    sent: list[str] = []

    async def _post(request: str, *, what: str) -> bytes:
        sent.append(request)
        return raw

    client._dop1_post = _post
    return client, sent


@pytest.mark.parametrize(
    "raw",
    [
        b'{"Response":"11011201"}',
        b'{"Response":"11011201"}    ',
        b"",
        b'{"Response":"1101"}',
        b"Success",
        b"<html>",
        b'{"Response":"11011201"}\x00\x00',
        b'{"Response":12345678}',
        b'{"Response":null}',
        b'["11011202"]',
        b'{"Response":"110112-1"}',
    ],
)
def test_power_write_accepts_success_and_empty_answers(raw) -> None:
    client, sent = _client_answering(raw)
    asyncio.run(client.set_power_dop1(True))
    assert sent == ["11010200" + "0102"]


@pytest.mark.parametrize(
    ("ack", "reason"), [("02", "not successful"), ("05", "busy"), ("09", "code 9")]
)
def test_power_write_refused_by_the_appliance_is_an_error(ack, reason) -> None:
    from homeassistant.exceptions import HomeAssistantError

    client, _ = _client_answering(b'{"Response":"110112' + ack.encode() + b'"}')
    with pytest.raises(HomeAssistantError, match=reason):
        asyncio.run(client.set_power_dop1(False))
