"""The in-tree signer and client against vectors captured from asyncmiele.

The vectors were generated with asyncmiele 0.2.6 (build_auth_header,
encrypt_payload, decrypt_response) before the integration stopped using it.
They must not change: they are what appliances have always been sent.
"""
import asyncio
import datetime as dt
import json
from types import SimpleNamespace

import pytest

from custom_components.miele_lan import push_listener, transport
from custom_components.miele_lan.api import MieleLanClient
from custom_components.miele_lan.transport import (
    ACCEPT,
    CONTENT_TYPE,
    USER_AGENT,
    NetworkConnectionError,
    NetworkTimeoutError,
    ParseError,
    ResponseError,
    decrypt_response,
    encrypt,
    sign_request,
)
from tests.support import FakeSession, attach_wire

GROUP_ID = bytes.fromhex("00" * 8)
GROUP_KEY_HEX = "11" * 64
GROUP_KEY = bytes.fromhex(GROUP_KEY_HEX)
HOST = "203.0.113.10"
FAB = "000000000001"
DATE = "Thu, 01 Jan 2026 12:00:00 GMT"

GET_AUTHORIZATION = (
    "MieleH256 0000000000000000:"
    "4D7F90CD8F8C10C0B9D9B9DD254882B8BF6C7A4077E9A37BC0E69A5C3250908D"
)
GET_IV = "4d7f90cd8f8c10c0b9d9b9dd254882b8"

POST_BODY = b'{"Request": "8E01020000FF0200"' + b" " * 33 + b"}"
POST_AUTHORIZATION = (
    "MieleH256 0000000000000000:"
    "1DA91C5CC04303A08D0F196BF962304105833195928E4D0825D91554C3B926B8"
)
POST_IV = "1da91c5cc04303a08d0f196bf9623041"
POST_CIPHERTEXT = (
    "592685431b65cc1331347da2ceeb76df8b86fb2465d5667552887d42564d8686"
    "5b3fb2f94380e464e3e46bdc8b58001b4e61dac31377d8ff0ab66421d817a3c5"
)

# '{"Status":5}' + four 0x20 under the signature "22" * 32.
PADDED_SIGNATURE = bytes.fromhex("22" * 32)
PADDED_CIPHERTEXT = "4ad2d1b0b4ee79a7951fdefceddf8889"


def test_header_constants() -> None:
    assert ACCEPT == "application/vnd.miele.v1+json"
    assert USER_AGENT == "Miele@mobile 2.3.3 iOS"
    assert CONTENT_TYPE == "application / vnd.miele.v1 + json; charset = utf - 8"


def test_get_signature_matches_asyncmiele() -> None:
    auth, iv = sign_request("GET", HOST, "/Devices/", DATE, GROUP_ID, GROUP_KEY)
    assert auth == GET_AUTHORIZATION
    assert iv.hex() == GET_IV


def test_post_signature_and_ciphertext_match_asyncmiele() -> None:
    auth, iv = sign_request(
        "POST", HOST, f"/Devices/{FAB}/DOP/", DATE, GROUP_ID, GROUP_KEY,
        content_type=CONTENT_TYPE, body=POST_BODY,
    )
    assert auth == POST_AUTHORIZATION
    assert iv.hex() == POST_IV
    assert encrypt(POST_BODY, GROUP_KEY[:32], iv).hex() == POST_CIPHERTEXT


def test_decrypt_response_strips_the_0x20_padding_like_asyncmiele() -> None:
    plain = decrypt_response(bytes.fromhex(PADDED_CIPHERTEXT), PADDED_SIGNATURE, GROUP_KEY)
    assert plain == b'{"Status":5}'


def test_decrypt_response_takes_the_iv_from_half_the_signature() -> None:
    """A 31-byte signature gives a 15-byte IV, which AES-CBC refuses; a fixed
    first-16-bytes IV would decrypt it."""
    with pytest.raises(ValueError):
        decrypt_response(bytes.fromhex(PADDED_CIPHERTEXT), PADDED_SIGNATURE[:31], GROUP_KEY)


def test_push_with_a_62_digit_signature_gives_none() -> None:
    assert push_listener._decrypt_push(
        GROUP_KEY_HEX, PADDED_SIGNATURE[:31].hex(), bytes.fromhex(PADDED_CIPHERTEXT)
    ) is None


def test_http_date_format(monkeypatch) -> None:
    frozen = dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.UTC)

    class _Frozen(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is dt.UTC
            return frozen

    monkeypatch.setattr(transport, "dt", SimpleNamespace(datetime=_Frozen, UTC=dt.UTC))
    assert transport.http_date() == "Thu, 01 Jan 2026 12:00:00 GMT"


def test_http_date_ignores_the_process_locale() -> None:
    import locale

    previous = locale.setlocale(locale.LC_TIME)
    for name in ("de_DE.UTF-8", "de_DE.utf8", "de_DE"):
        try:
            locale.setlocale(locale.LC_TIME, name)
            break
        except locale.Error:
            continue
    else:
        pytest.skip("no German locale on this system")
    try:
        assert dt.datetime(2026, 3, 5).strftime("%a %b") != "Thu Mar"
        date = transport.http_date()
    finally:
        locale.setlocale(locale.LC_TIME, previous)
    weekday, rest = date.split(", ", 1)
    assert weekday in {"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"}
    assert rest.split()[1] in {"Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"}
    assert date.endswith(" GMT")


def test_response_error_text_and_attributes() -> None:
    err = ResponseError(404, "API error for /State")
    assert str(err) == "HTTP error 404: API error for /State"
    assert (err.status_code, err.message, err.error_code) == (404, "API error for /State", None)

    bare = ResponseError(404)
    assert str(bare) == "HTTP error 404"
    assert (bare.status_code, bare.message) == (404, None)


def test_exception_class_names() -> None:
    assert [cls.__name__ for cls in (
        ResponseError, NetworkTimeoutError, NetworkConnectionError, ParseError,
    )] == ["ResponseError", "NetworkTimeoutError", "NetworkConnectionError", "ParseError"]
    assert str(NetworkTimeoutError("")) == ""
    assert str(NetworkConnectionError("refused")) == "refused"


def test_refusal_carries_the_status_and_error_code() -> None:
    session = FakeSession(lambda request: (500, b'{"Error": 7}'))
    client = attach_wire(MieleLanClient.from_hex(HOST, "00" * 8, GROUP_KEY_HEX, FAB), session)

    with pytest.raises(ResponseError) as excinfo:
        asyncio.run(client.request("GET", f"/Devices/{FAB}/State"))

    assert excinfo.value.status_code == 500
    assert excinfo.value.error_code == 7
    assert str(excinfo.value) == f"HTTP error 500: API error for /Devices/{FAB}/State"


@pytest.mark.parametrize("signature", ["MieleH256 00", "no-colon"])
def test_a_signed_body_that_cannot_be_decrypted_is_a_parse_error(signature) -> None:
    session = FakeSession(lambda request: (200, b"short", {"X-Signature": signature}))
    client = attach_wire(MieleLanClient.from_hex(HOST, "00" * 8, GROUP_KEY_HEX, FAB), session)

    with pytest.raises(ParseError):
        asyncio.run(client.request("GET", f"/Devices/{FAB}/State"))


def test_timeout_becomes_network_timeout_error() -> None:
    class _Slow:
        closed = False

        def request(self, *args, **kwargs):
            raise asyncio.TimeoutError()

    client = attach_wire(MieleLanClient.from_hex(HOST, "00" * 8, GROUP_KEY_HEX, FAB), _Slow())
    with pytest.raises(NetworkTimeoutError):
        asyncio.run(client.request("GET", f"/Devices/{FAB}/State"))


# --- get_devices ----------------------------------------------------------------


def _get_devices(body: bytes, monkeypatch) -> tuple[dict, FakeSession]:
    monkeypatch.setattr(transport, "http_date", lambda: DATE)
    session = FakeSession(lambda request: (200, body))
    client = attach_wire(MieleLanClient.from_hex(HOST, "00" * 8, GROUP_KEY_HEX, FAB), session)
    return asyncio.run(client.get_devices()), session


def test_get_devices_is_a_signed_get_of_the_listing(monkeypatch) -> None:
    devices, session = _get_devices(b'{"000000000001": {}}', monkeypatch)

    assert devices == {"000000000001": {}}
    [request] = session.requests
    assert (request.method, request.url) == ("GET", f"http://{HOST}/Devices/")
    assert request.headers["Authorization"] == GET_AUTHORIZATION


def test_get_devices_of_an_empty_body_is_empty(monkeypatch) -> None:
    assert _get_devices(b"", monkeypatch)[0] == {}


@pytest.mark.parametrize("body", [b"not json", b"\xff\xfe", b"[1, 2]", b'"text"'])
def test_get_devices_refuses_what_is_not_a_json_object(body: bytes, monkeypatch) -> None:
    with pytest.raises(ParseError):
        _get_devices(body, monkeypatch)


def test_get_devices_keeps_a_listing_asyncmiele_rejected(monkeypatch) -> None:
    """asyncmiele's models turned the listing into objects and failed it on
    values they did not expect, such as ProgramID as an object. The listing
    is now returned as sent."""
    listing = {
        FAB: {
            "Ident": {"DeviceIdentLabel": {"TechType": ["not", "a", "string"]}},
            "State": {"ProgramID": {"value_raw": 1}, "RemainingTime": [0, 1, 2]},
        },
        "000000000002": {"Ident": None},
    }
    devices, _ = _get_devices(json.dumps(listing).encode(), monkeypatch)

    assert list(devices) == [FAB, "000000000002"]
    assert devices == listing


def test_get_ident_returns_the_ident_document(monkeypatch) -> None:
    monkeypatch.setattr(transport, "http_date", lambda: DATE)
    ident = {"DeviceIdentLabel": {"TechType": "H7264B", "FabNumber": FAB}}
    session = FakeSession(lambda request: (200, json.dumps(ident).encode()))
    client = attach_wire(MieleLanClient.from_hex(HOST, "00" * 8, GROUP_KEY_HEX, FAB), session)

    assert asyncio.run(client.get_ident()) == ident
    assert session.requests[0].url == f"http://{HOST}/Devices/{FAB}/Ident"


def test_session_is_bare_and_closed_on_exit() -> None:
    async def run() -> tuple:
        async with MieleLanClient.from_hex(HOST, "00" * 8, GROUP_KEY_HEX, FAB, timeout=8.0) as c:
            inner = c._client
            session = inner._session
            open_inside = not session.closed
        return inner, session, open_inside

    inner, session, open_inside = asyncio.run(run())
    assert open_inside
    assert session.closed
    assert inner._session is None
    assert inner.timeout == 8.0
