"""Oven target temperature: one programme parameter per DOP2 2/1577 write (#61).

The format is what the app's oven `PsSelectMessage` builds. An H7264B (XKM
EK037, FW 04.05) answered such writes 204 before the start and while a
programme ran, with the ProgId taken from /State.ProgramID, and 500 with
`{"Error": 29270}` to a temperature outside the programme's range.
"""
import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from asyncmiele.exceptions.network import ResponseError
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from homeassistant.exceptions import HomeAssistantError

from custom_components.miele_lan import number as number_mod
from custom_components.miele_lan.api import (
    MieleLanClient,
    build_program_parameter_payload,
)
from custom_components.miele_lan.const import DOMAIN, MieleAppliance
from custom_components.miele_lan.number import MieleLanTargetTemperatureNumber

FAB = "000000000000"
SELECT_URL = f"/Devices/{FAB}/DOP2/2/1577?idx1=0&idx2=0"
GROUP_KEY = "11" * 64
U16, U32 = 0x05, 0x08

# Cook duration 25 min on ProgId 13, as written to the H7264B and answered 204.
DURATION_WRITE = bytes.fromhex(
    "0024 0002 0629 0000 0000"
    "0004"
    "0001 07 000d"
    "0003 04 02"
    "0002 05 000c"
    "0007 10 0001 000c 08 000005dc"
)
TEMPERATURE_WRITE = bytes.fromhex(
    "0022 0002 0629 0000 0000"
    "0004"
    "0001 07 000d"
    "0003 04 02"
    "0002 05 0006"
    "0007 10 0001 0006 05 4650"
)


# --- payload -----------------------------------------------------------------

def test_payload_matches_the_write_the_oven_accepted() -> None:
    assert build_program_parameter_payload(13, 12, U32, 1500) == DURATION_WRITE


def test_temperature_is_a_u16_in_hundredths_of_a_degree() -> None:
    assert build_program_parameter_payload(13, 6, U16, 18000) == TEMPERATURE_WRITE


# --- client ------------------------------------------------------------------

class _Raw:
    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.calls: list[tuple] = []

    async def _request_bytes(self, method: str, resource: str, **kwargs: Any):
        self.calls.append((method, resource, kwargs.get("body")))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _refused(status: int, error_code: int | None = None) -> ResponseError:
    err = ResponseError(status, "refused")
    err.error_code = error_code
    return err


def test_client_writes_the_temperature_parameter() -> None:
    raw = _Raw((204, b""))
    asyncio.run(MieleLanClient(raw, route=FAB).set_target_temperature(13, 180))
    assert raw.calls == [("PUT", SELECT_URL, TEMPERATURE_WRITE)]


def test_out_of_range_temperature_is_named() -> None:
    client = MieleLanClient(_Raw(_refused(500, 29270)), route=FAB)
    with pytest.raises(HomeAssistantError, match="outside the range"):
        asyncio.run(client.set_target_temperature(13, 300))


@pytest.mark.parametrize("error_code", [None, 29265])
def test_other_500s_keep_the_general_message(error_code) -> None:
    client = MieleLanClient(_Raw(_refused(500, error_code)), route=FAB)
    with pytest.raises(HomeAssistantError, match=r"rejected the command \(HTTP 500\)"):
        asyncio.run(client.set_target_temperature(13, 180))


def test_refused_write_names_remote_control() -> None:
    client = MieleLanClient(_Raw(_refused(403)), route=FAB)
    with pytest.raises(HomeAssistantError, match="Remote control was refused"):
        asyncio.run(client.set_target_temperature(13, 180))


# --- transport: the error code of a refused request ----------------------------

class _Response:
    def __init__(self, status: int, body: bytes, headers: dict[str, str]) -> None:
        self.status = status
        self.headers = headers
        self._body = body

    async def read(self) -> bytes:
        return self._body

    async def __aenter__(self) -> "_Response":
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


class _Session:
    closed = False

    def __init__(self, response: _Response) -> None:
        self._response = response

    def request(self, *args: Any, **kwargs: Any) -> _Response:
        return self._response


def _refusal(body: bytes, headers: dict[str, str] | None = None) -> ResponseError:
    client = MieleLanClient.from_hex("127.0.0.1", "0123456789ABCDEF", GROUP_KEY, FAB)
    client.raw._session = _Session(_Response(500, body, headers or {}))
    with pytest.raises(ResponseError) as excinfo:
        asyncio.run(client.raw._request_bytes("PUT", SELECT_URL, body=TEMPERATURE_WRITE))
    return excinfo.value


def _encrypted(plain: bytes) -> tuple[bytes, dict[str, str]]:
    signature = bytes(range(32))
    padded = plain + b"\x20" * (-len(plain) % 16)
    encryptor = Cipher(
        algorithms.AES(bytes.fromhex(GROUP_KEY)[:32]), modes.CBC(signature[:16])
    ).encryptor()
    body = encryptor.update(padded) + encryptor.finalize()
    return body, {"X-Signature": f"MieleH256 0123456789ABCDEF:{signature.hex().upper()}"}


def test_refused_request_carries_the_appliance_error_code() -> None:
    err = _refusal(b'{"Error": 29270}')
    assert err.status_code == 500
    assert err.error_code == 29270


def test_error_code_is_read_from_an_encrypted_body() -> None:
    body, headers = _encrypted(b'{"Error": 29270}')
    assert _refusal(body, headers).error_code == 29270


@pytest.mark.parametrize(
    "body", [b"", b"Internal Server Error", b"[1, 2]", b'{"Error": "x"}', b'{"Error": true}']
)
def test_refusal_without_an_error_code(body: bytes) -> None:
    assert _refusal(body).error_code is None


def test_undecryptable_error_body_is_still_a_refusal() -> None:
    err = _refusal(b"\x01\x02\x03", {"X-Signature": "MieleH256 0123456789ABCDEF:zz"})
    assert err.status_code == 500
    assert err.error_code is None


# --- number entity -----------------------------------------------------------

def _entity(state: dict[str, Any]):
    client = SimpleNamespace(route=FAB, set_target_temperature=AsyncMock())
    coord = SimpleNamespace(
        client=client,
        data=SimpleNamespace(state=state, ident={}),
        last_update_success=True,
        async_request_refresh=AsyncMock(),
    )
    return MieleLanTargetTemperatureNumber(coord), coord


RUNNING = {"Status": 5, "ProgramID": 13, "TargetTemperature": [18000, -32768, -32768]}


def test_value_follows_the_state() -> None:
    entity, _ = _entity(RUNNING)
    assert entity.available is True
    assert entity.native_value == 180


def test_no_value_while_the_oven_reports_none() -> None:
    entity, _ = _entity({**RUNNING, "TargetTemperature": [-32768, -32768, -32768]})
    assert entity.native_value is None


@pytest.mark.parametrize("status", [5, 6])
def test_available_before_the_start_and_while_running(status: int) -> None:
    entity, _ = _entity({**RUNNING, "Status": status})
    assert entity.available is True


@pytest.mark.parametrize(
    "changes",
    [
        {"Status": 1},
        {"Status": 2},
        {"Status": None},
        {"ProgramID": 0},
        {"ProgramID": None},
        {"ProgramID": True},
    ],
)
def test_unavailable_without_a_programme(changes: dict[str, Any]) -> None:
    entity, _ = _entity({**RUNNING, **changes})
    assert entity.available is False


def test_unavailable_while_the_oven_is_unreachable() -> None:
    entity, coord = _entity(RUNNING)
    coord.last_update_success = False
    assert entity.available is False


def test_set_writes_whole_degrees_for_the_programme_in_the_state() -> None:
    entity, coord = _entity(RUNNING)
    # 350 °F arrives as 176.67 °C.
    asyncio.run(entity.async_set_native_value(176.67))
    coord.client.set_target_temperature.assert_awaited_once_with(13, 177)
    coord.async_request_refresh.assert_awaited_once()


# --- platform setup ----------------------------------------------------------

def test_only_ovens_that_heat_to_a_temperature_get_the_number() -> None:
    types = [
        MieleAppliance.OVEN,
        MieleAppliance.STEAM_OVEN_COMBI,
        MieleAppliance.MICROWAVE,
        MieleAppliance.DISHWASHER,
        MieleAppliance.HOB_INDUCTION,
    ]
    coordinators = {
        f"{i:012d}": SimpleNamespace(
            client=SimpleNamespace(route=f"{i:012d}"), device_type=device_type
        )
        for i, device_type in enumerate(types)
    }
    hass = SimpleNamespace(data={DOMAIN: {"entry1": {"coordinators": coordinators}}})
    added: list[Any] = []

    asyncio.run(
        number_mod.async_setup_entry(
            hass, SimpleNamespace(entry_id="entry1"), lambda entities: added.extend(entities)
        )
    )

    assert [e.coordinator.device_type for e in added] == [
        MieleAppliance.OVEN,
        MieleAppliance.STEAM_OVEN_COMBI,
    ]
