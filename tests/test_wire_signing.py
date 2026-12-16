"""What goes on the wire for signed requests, byte for byte.

Characterisation tests ahead of consolidating the transport: the request
MieleLanClient builds (transport.py's MieleTransport.request),
enrollment's /Subscriptions POST and the push listener's signed answer, all
with a frozen Date and dummy credentials. A change to any pinned value
changes what an appliance receives and has to be deliberate.

The padding differs between api.py (`_pad_request_body`: JSON to at least 64
bytes, everything to a 16-byte boundary) and enrollment.py/push_listener.py
(`_miele_pad`: every body to at least 64 bytes). Both are pinned as they are.
"""
import datetime as dt
from types import SimpleNamespace

import pytest

from custom_components.miele_lan import enrollment, push_listener, transport
from custom_components.miele_lan.api import MieleLanClient
from custom_components.miele_lan.transport import _pad_request_body
from tests.support import FakeSession, attach_wire, decrypt_request

GROUP_ID = "00" * 8
GROUP_KEY = "11" * 64
HOST = "203.0.113.10"
FAB = "000000000001"
HA_FAB = "000999000001"
DATE = "Thu, 01 Jan 2026 12:00:00 GMT"
FROZEN_NOW = dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.timezone.utc)

API_HEADERS = {
    "Accept": "application/vnd.miele.v1+json",
    "User-Agent": "Miele@mobile 2.3.3 iOS",
    "Host": HOST,
    "Date": DATE,
}
API_CONTENT_TYPE = "application / vnd.miele.v1 + json; charset = utf - 8"
PEER_CONTENT_TYPE = "application/vnd.miele.v1+json; charset=utf-8"


class _FrozenDatetime(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return FROZEN_NOW


@pytest.fixture
def frozen_date(monkeypatch):
    """Every signer reads the same Date: transport.http_date for api.py,
    `dt.datetime.now` for enrollment.py and push_listener.py."""
    monkeypatch.setattr(transport, "http_date", lambda: DATE)
    frozen_dt = SimpleNamespace(datetime=_FrozenDatetime, timezone=dt.timezone, UTC=dt.UTC)
    monkeypatch.setattr(enrollment, "dt", frozen_dt)
    monkeypatch.setattr(push_listener, "dt", frozen_dt)


def _client(session: FakeSession) -> MieleLanClient:
    return attach_wire(MieleLanClient.from_hex(HOST, GROUP_ID, GROUP_KEY, FAB), session)


def _one_request(session: FakeSession):
    assert len(session.requests) == 1
    return session.requests[0]


# --- api.py transport ----------------------------------------------------------

@pytest.mark.asyncio
async def test_get_state_is_signed_without_a_body(frozen_date) -> None:
    session = FakeSession(lambda request: (200, b'{"Status":1}'))

    await _client(session).get_state()

    request = _one_request(session)
    assert request.method == "GET"
    assert request.url == f"http://{HOST}/Devices/{FAB}/State"
    assert request.headers == {
        **API_HEADERS,
        "Authorization": "MieleH256 0000000000000000:"
        "AC4A7BBA3C4B8BD8E47A476D8D39BF4D913AE26A915EF5E52475113F1A734112",
    }
    assert request.data is None


@pytest.mark.asyncio
async def test_dop2_read_signs_the_query_string(frozen_date) -> None:
    session = FakeSession(lambda request: (200, bytes.fromhex("000200")))

    await _client(session).read_dop2(2, 119)

    request = _one_request(session)
    assert request.method == "GET"
    assert request.url == f"http://{HOST}/Devices/{FAB}/DOP2/2/119?idx1=0&idx2=0"
    assert request.headers == {
        **API_HEADERS,
        "Authorization": "MieleH256 0000000000000000:"
        "7D78658D74DBED756DA3EA72CF05B584C96F32B1064F45A4581A8A7F822E7552",
    }
    assert request.data is None


@pytest.mark.asyncio
async def test_put_state_pads_json_to_64_bytes_and_encrypts_it(frozen_date) -> None:
    session = FakeSession()

    await _client(session).wake()

    request = _one_request(session)
    assert request.method == "PUT"
    assert request.url == f"http://{HOST}/Devices/{FAB}/State"
    assert request.headers == {
        **API_HEADERS,
        "Authorization": "MieleH256 0000000000000000:"
        "D0DC816B590D5606C7A5DC00F646D7F17DBACE4A5C5F2B8BA2A4175CA4F40A37",
        "Content-Type": API_CONTENT_TYPE,
    }
    assert request.data.hex() == (
        "81d68ec7feecab489153bcc5eeefb50069d1d95931bef63874773d8862a7c3ac"
        "3e921dba77a17e66a42e8f817e72cd51025a62345a43fd9b51bc8d15a48d80bf"
    )
    assert decrypt_request(request, GROUP_KEY) == b'{"DeviceAction": 2' + b" " * 45 + b"}"


@pytest.mark.asyncio
async def test_dop2_write_sends_a_block_aligned_body_unpadded(frozen_date) -> None:
    session = FakeSession()

    await _client(session).write_user_request(2)

    request = _one_request(session)
    assert request.method == "PUT"
    assert request.url == f"http://{HOST}/Devices/{FAB}/DOP2/2/1583?idx1=0&idx2=0"
    assert request.headers == {
        **API_HEADERS,
        "Authorization": "MieleH256 0000000000000000:"
        "C9E0A2B4774F7EF27DDAC8465EB5D451E9094D14C06F0EC7E3C35369F3063D17",
        "Content-Type": API_CONTENT_TYPE,
    }
    assert request.data.hex() == (
        "05c08df9ef5d4474ada019953e639c2bacd73c5dda7b8049b6d3dc4b8662da54"
    )
    assert decrypt_request(request, GROUP_KEY) == (
        bytes.fromhex("00100001062f00000000000100010700") + b"\x02" + b" " * 15
    )


@pytest.mark.asyncio
async def test_dop1_post_is_signed_like_a_put(frozen_date) -> None:
    session = FakeSession()

    await _client(session).set_fan_level(2)

    request = _one_request(session)
    assert request.method == "POST"
    assert request.url == f"http://{HOST}/Devices/{FAB}/DOP/"
    assert request.headers == {
        **API_HEADERS,
        "Authorization": "MieleH256 0000000000000000:"
        "1DA91C5CC04303A08D0F196BF962304105833195928E4D0825D91554C3B926B8",
        "Content-Type": API_CONTENT_TYPE,
    }
    assert request.data.hex() == (
        "592685431b65cc1331347da2ceeb76df8b86fb2465d5667552887d42564d8686"
        "5b3fb2f94380e464e3e46bdc8b58001b4e61dac31377d8ff0ab66421d817a3c5"
    )
    assert decrypt_request(request, GROUP_KEY) == (
        b'{"Request": "8E01020000FF0200"' + b" " * 33 + b"}"
    )


@pytest.mark.asyncio
async def test_dishwasher_options_read_is_a_signed_dop1_post(frozen_date, new_coordinator) -> None:
    session = FakeSession()
    coord = new_coordinator(
        _client(session), FAB,
        ident={"device_type": 7, "protocol_version": 2},
        state={"Status": 3, "ProgramID": 38, "RemainingTime": [0, 7]},
    )

    await coord._maybe_refresh_dishwasher_options()

    request = _one_request(session)
    assert request.method == "POST"
    assert request.url == f"http://{HOST}/Devices/{FAB}/DOP/"
    assert request.headers == {
        **API_HEADERS,
        "Authorization": "MieleH256 0000000000000000:"
        "E154FCAA649370A1BC721F3764B0CB2C20980821E073D5B8EE19455EA27CC6D2",
        "Content-Type": API_CONTENT_TYPE,
    }
    assert request.data.hex() == (
        "0b83115187be27f04c6d90e65018a634a9caf8ac4741486128f5b6174a7d05ee"
        "b4c1f03791fbd2241a8641fa6cf5efdecf0e0cf468d5984e194f1f39b2e1ef28"
    )
    assert decrypt_request(request, GROUP_KEY) == (
        b'{"Request": "89070100"' + b" " * 41 + b"}"
    )


# --- padding ---------------------------------------------------------------------

JSON_63 = b'{"k": "' + b"x" * 54 + b'"}'
JSON_64 = b'{"k": "' + b"x" * 55 + b'"}'
JSON_65 = b'{"k": "' + b"x" * 56 + b'"}'
JSON_80 = b'{"k": "' + b"x" * 71 + b'"}'


@pytest.mark.parametrize(
    ("body", "api_padded", "peer_padded"),
    [
        (b"", b"", b""),
        (b"{}", b"{" + b" " * 62 + b"}", b"{" + b" " * 62 + b"}"),
        (JSON_63, JSON_63[:-1] + b" }", JSON_63[:-1] + b" }"),
        (JSON_64, JSON_64, JSON_64),
        (JSON_65, JSON_65[:-1] + b" " * 15 + b"}", JSON_65 + b" " * 15),
        (JSON_80, JSON_80, JSON_80),
        (b"\x01" * 10, b"\x01" * 10 + b" " * 6, b"\x01" * 10 + b" " * 54),
        (b"\x01" * 16, b"\x01" * 16, b"\x01" * 16 + b" " * 48),
        (b"\x01" * 64, b"\x01" * 64, b"\x01" * 64),
        (b"\x01" * 70, b"\x01" * 70 + b" " * 10, b"\x01" * 70 + b" " * 10),
    ],
    ids=["empty", "json-2", "json-63", "json-64", "json-65", "json-80",
         "binary-10", "binary-16", "binary-64", "binary-70"],
)
def test_the_two_padding_rules(body: bytes, api_padded: bytes, peer_padded: bytes) -> None:
    assert _pad_request_body(body) == api_padded
    assert enrollment._miele_pad(body) == peer_padded
    assert push_listener._miele_pad(body) == peer_padded


# --- enrollment /Subscriptions -------------------------------------------------------

@pytest.mark.asyncio
async def test_subscription_post(frozen_date) -> None:
    session = FakeSession(lambda request: (201, b"", {"Location": "/Subscriptions/3"}))

    result = await enrollment._signed_subscription_post(
        session,
        host_ip=HOST,
        full_resource=f"/Devices/{FAB}/State/",
        callback_url=f"http://203.0.113.20:8080/Devices/{HA_FAB}/SuperVision/{FAB}/State/",
        group_id_hex=GROUP_ID,
        group_key_hex=GROUP_KEY,
    )

    assert result == (201, "/Subscriptions/3")
    request = _one_request(session)
    assert request.method == "POST"
    assert request.url == f"http://{HOST}/Subscriptions"
    assert request.headers == {
        "Accept": "application/vnd.miele.v1+json",
        "Date": DATE,
        "Authorization": "MieleH256 0000000000000000:"
        "901687C340EC9EFC11C7984CE06F9C0EE99F18BC09937D9D9EC595CB07B14DA0",
        "Host": HOST,
        "Content-Type": PEER_CONTENT_TYPE,
    }
    assert request.data.hex() == (
        "7283317b6263822594a9d2b3fd309caa9441c82190ea2dbb16f2fc9503944237"
        "ba8ef6a19fad861162993ce2d45a40dd20d816dfeb44b2ad79f4c583be1a9efc"
        "3e986bdec1dfae19e761f232834f259a957613828a142ea7ea40039f9e4609cf"
        "25a419f9bbf5c440e50aa3a1e3ec288d24243245e81d2cc137fc9ae0199abe37"
        "4d040aa9d73713d8289b9e10fc325dfc"
    )
    assert decrypt_request(request, GROUP_KEY) == (
        b'{\n\t"Resource": "/Devices/000000000001/State/",\n'
        b'\t"Callback":"http://203.0.113.20:8080/Devices/000999000001'
        b'/SuperVision/000000000001/State/"\n}    '
    )


# --- enrollment /SuperVision -------------------------------------------------------

@pytest.mark.asyncio
async def test_supervision_put_during_enrollment(frozen_date, monkeypatch) -> None:
    wire = FakeSession(
        lambda request: (200, b'{"000000000001": {}}') if request.method == "GET" else (204, b"")
    )
    from_hex = MieleLanClient.from_hex
    monkeypatch.setattr(
        enrollment.MieleLanClient, "from_hex",
        lambda *args, **kwargs: attach_wire(from_hex(*args, **kwargs), wire),
    )

    enrolled = await enrollment.enroll_device(
        fab=FAB, host_ip=HOST, group_id_hex=GROUP_ID, group_key_hex=GROUP_KEY,
        ha_fab=HA_FAB, ha_hostname="203.0.113.20", ha_port=8080,
        session=FakeSession(lambda request: (201, b"")),
    )

    assert enrolled.supervision_ok
    assert [request.method for request in wire.requests] == ["GET", "PUT"]
    request = wire.requests[1]
    assert request.url == f"http://{HOST}/Devices/{FAB}/SuperVision/{HA_FAB}"
    assert request.headers == {
        **API_HEADERS,
        "Authorization": "MieleH256 0000000000000000:"
        "896C14D4C0DC5FBF788DB2A5F7017C97055A095D4B347F414C5113027A7226FF",
        "Content-Type": API_CONTENT_TYPE,
    }
    assert request.data.hex() == (
        "dfa389affd191ca808333f297391b9b8b133de978d81bbf13f409d5af472adb0"
        "2dd6fa40413b9bd5d33bd64a2500a81614d94aadd23d44d12d6d7cbab731a28a"
    )
    assert decrypt_request(request, GROUP_KEY) == (
        b'{"Show": true, "Signal": true' + b" " * 34 + b"}"
    )


# --- push listener -------------------------------------------------------------------

SIGNED_STATUS_5 = (
    bytes.fromhex(
        "d1770494b765306e948970b7f521c06d9a65a17f0c3f0f8f81ae162487daccb3"
        "7658601161a719a566d96a93e63f74e26a5e0b25036381902bfd7e97330a2a8a"
    ),
    "MieleH256 0000000000000000:"
    "14960B1AB1106E69A3578EC8EF252F81D07E1917325142ACC9BF5EF9F96C2526",
)


def test_sign_and_encrypt() -> None:
    assert push_listener._sign_and_encrypt(
        status=200,
        content_type=PEER_CONTENT_TYPE,
        date=DATE,
        body_bytes=b'{"Status":5}',
        group_id=GROUP_ID,
        group_key=GROUP_KEY,
    ) == SIGNED_STATUS_5


def test_sign_and_encrypt_leaves_an_empty_body_empty() -> None:
    ciphertext, signature = push_listener._sign_and_encrypt(
        status=200, content_type=PEER_CONTENT_TYPE, date=DATE,
        body_bytes=b"", group_id=GROUP_ID, group_key=GROUP_KEY,
    )
    assert ciphertext == b""
    assert signature.startswith("MieleH256 0000000000000000:")


def test_signed_response(frozen_date) -> None:
    listener = push_listener.MielePushListener(
        our_fab=HA_FAB, group_id=GROUP_ID, group_key=GROUP_KEY,
        host_ip="203.0.113.20", port=8080, on_push=None,
    )

    response = listener._signed_response('{"Status":5}')

    assert response.body == SIGNED_STATUS_5[0]
    assert {k: response.headers[k] for k in (
        "Content-Type", "Content-Length", "Date", "X-Signature", "Connection",
    )} == {
        "Content-Type": PEER_CONTENT_TYPE,
        "Content-Length": "64",
        "Date": DATE,
        "X-Signature": SIGNED_STATUS_5[1],
        "Connection": "close",
    }


def test_decrypt_push_reverses_sign_and_encrypt() -> None:
    ciphertext, signature = SIGNED_STATUS_5
    sig_hex = signature.split(":", 1)[1]

    plain = push_listener._decrypt_push(GROUP_KEY, sig_hex, ciphertext)

    assert plain == '{"Status":5' + " " * 52 + "}"


def test_decrypt_push_of_a_request_signed_body() -> None:
    """A body encrypted the way a signed request carries it: IV from the
    signature of the canonical request."""
    # The 80-byte body {"Resource":"/Devices/000000000001/State/","Content":
    # {"Status":5}} plus 14 spaces, signed as a POST to
    # /Devices/{HA_FAB}/SuperVision/{FAB}/State/ from 203.0.113.20 at DATE;
    # captured from asyncmiele 0.2.6.
    signature = "C19682C680A144EA00CCB9098AA1F8476F6AE0756A0252B70417116DF1DD4182"
    ciphertext = bytes.fromhex(
        "efd14b9826fd7959215fcb911522e5c458bc4e6d3ea2b23bf35d85b9c27765f7"
        "f9e023209fbe533b910cd336927be92635f4d13b5ae3c13ec9d7d93eafb60844"
        "cf5b17f73cc79e88cd93bb4d506124a0"
    )

    plain = push_listener._decrypt_push(GROUP_KEY, signature, ciphertext)

    # decrypt_response strips the trailing 0x20 padding; padding inside the
    # braces of a short JSON body stays.
    assert plain == '{"Resource":"/Devices/000000000001/State/","Content":{"Status":5}}'


def test_decrypt_push_restores_a_leading_zero_the_signature_lost() -> None:
    signature = "0" + "1" * 63
    # '{"Status":5' + 52 spaces + '}' under the IV signature[:16]; captured
    # from asyncmiele 0.2.6.
    ciphertext = bytes.fromhex(
        "030d2b74abe8610e57593c0e4c37561f764455b0728ba3499165794384c1e122"
        "b692c2e7d930f935a4bdc31cf2ecb2474507761056500b6b89896d354eaeaeda"
    )

    plain = push_listener._decrypt_push(GROUP_KEY, signature[1:], ciphertext)

    assert plain == '{"Status":5' + " " * 52 + "}"


def test_decrypt_push_gives_none_for_a_body_off_the_block_size() -> None:
    ciphertext, signature = SIGNED_STATUS_5
    assert push_listener._decrypt_push(
        GROUP_KEY, signature.split(":", 1)[1], ciphertext[:-1]
    ) is None
