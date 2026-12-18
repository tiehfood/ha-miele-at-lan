"""The dump_dop1_object service: reads only, and returns no serial number.

The 0x8907 answers are a G6840 dishwasher's (#125).
"""
import json

import pytest
import voluptuous as vol
import yaml

from custom_components.miele_lan.api import build_dop1_read_request
from custom_components.miele_lan.dop2_dump import redact_dop1_serials
from custom_components.miele_lan.services import (
    ATTR_DEVICE_ID,
    ATTR_OBJECT_ID,
    DUMP_DOP1_OBJECT_SCHEMA,
    _async_dump_dop1_object,
)
from tests.test_dop2_dump import IDENTS, PEER_FAB, ROUTE_FAB, XKM_FAB, _service_call

ECO = "89071101011C00000F000305042121040F"
NO_PROGRAMME = "890711020002"
OFF = "89071103"


def _answer(response: str) -> bytes:
    return json.dumps({"Response": response}).encode()


async def _dump(monkeypatch, body: bytes, status: int = 200, **data):
    data = DUMP_DOP1_OBJECT_SCHEMA({ATTR_DEVICE_ID: "abc123", ATTR_OBJECT_ID: "8907", **data})
    call, client = _service_call(monkeypatch, data, body, IDENTS[0], status)
    sent: list[dict] = []
    request = client.request

    async def _request(method, resource, **kwargs):
        sent.append(kwargs["body"])
        return await request(method, resource, **kwargs)

    client.request = _request
    return await _async_dump_dop1_object(call), client.requests, sent


@pytest.mark.parametrize(
    ("given", "object_id"), [("8907", "8907"), ("0x8e01", "8E01"), ("8E01", "8E01")]
)
def test_object_id_is_four_hex_digits(given: str, object_id: str) -> None:
    data = DUMP_DOP1_OBJECT_SCHEMA({ATTR_DEVICE_ID: "a", ATTR_OBJECT_ID: given})
    assert data[ATTR_OBJECT_ID] == object_id


@pytest.mark.parametrize(
    "given",
    [
        "", "890", "89070", "890G", "89070200", "8907\n", " 8907", None,
        yaml.safe_load("8907"), yaml.safe_load("0x8907"), yaml.safe_load("0x1201"),
    ],
)
def test_other_object_ids_are_refused(given: object) -> None:
    with pytest.raises(vol.Invalid):
        DUMP_DOP1_OBJECT_SCHEMA({ATTR_DEVICE_ID: "a", ATTR_OBJECT_ID: given})


@pytest.mark.parametrize("extra", ["section", "data", "request", "request_type"])
def test_no_input_reaches_the_request(extra: str) -> None:
    # With data, a read of 0x8906 selects a programme (#132).
    with pytest.raises(vol.Invalid):
        DUMP_DOP1_OBJECT_SCHEMA(
            {ATTR_DEVICE_ID: "a", ATTR_OBJECT_ID: "8906", extra: "0134"}
        )


@pytest.mark.parametrize(
    ("object_id", "request_hex"),
    [("8907", "89070100"), ("8906", "89060100"), ("1201", "12010100")],
)
def test_request_is_always_a_read_with_an_empty_section(object_id: str, request_hex: str) -> None:
    assert build_dop1_read_request(object_id) == request_hex


@pytest.mark.asyncio
async def test_dump_returns_the_whole_answer(monkeypatch) -> None:
    response, requests, sent = await _dump(monkeypatch, _answer(ECO))
    assert requests == [("POST", f"/Devices/{ROUTE_FAB}/DOP/")]
    assert sent == [{"Request": "89070100"}]
    assert response == {
        "object_id": "8907",
        "request": "89070100",
        "status": 200,
        "ack": 1,
        "ack_name": "success",
        "length": 17,
        "hex": ECO.lower(),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "ack", "name"),
    [(NO_PROGRAMME, 2, "not successful"), (OFF, 3, "invalid object")],
)
async def test_dump_returns_refusals_unchanged(monkeypatch, answer, ack, name) -> None:
    # NO_PROGRAMME is twelve decimal digits, the shape of a serial number.
    response, _, _ = await _dump(monkeypatch, _answer(answer))
    assert (response["ack"], response["ack_name"]) == (ack, name)
    assert response["hex"] == answer.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body"),
    [
        (404, b"<html>404 Not Found</html>"),
        (500, b""),
        (200, b'{"Response":"8907110101F"}'),
        (200, b'{"Response":null}'),
        (200, f'{{"FabNumber":"{PEER_FAB}"}}'.encode()),
    ],
)
async def test_dump_returns_any_other_body_as_text(monkeypatch, status, body) -> None:
    response, _, _ = await _dump(monkeypatch, body, status)
    assert response["status"] == status
    expected = body.replace(PEER_FAB.encode(), b"X" * 12)
    assert bytes.fromhex(response["hex"]) == expected
    assert response["text"] == expected.decode()


@pytest.mark.asyncio
@pytest.mark.parametrize("serial", [ROUTE_FAB, PEER_FAB])
async def test_dump_replaces_serials_in_every_encoding(monkeypatch, serial: str) -> None:
    number = int(serial)
    size = (number.bit_length() + 7) // 8
    for encoded in (
        serial.encode(),
        bytes.fromhex(serial),
        number.to_bytes(size, "big"),
        number.to_bytes(size, "little"),
    ):
        head, tail = bytes.fromhex("8907110101"), b"\x0f"
        response, _, _ = await _dump(monkeypatch, _answer((head + encoded + tail).hex()))
        assert bytes.fromhex(response["hex"]) == head + b"X" * len(encoded) + tail


def test_unknown_ascii_serial_is_replaced_and_small_numbers_are_kept() -> None:
    assert redact_dop1_serials(b"\x01000999000009\x02", set()) == b"\x01" + b"X" * 12 + b"\x02"
    # XKM_FAB is the number 2: as a number it would hit any 0x02 byte.
    assert redact_dop1_serials(b"\x01\x02\x00\x02", {XKM_FAB, "", "2"}) == b"\x01\x02\x00\x02"
