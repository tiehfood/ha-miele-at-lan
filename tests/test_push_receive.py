"""What the push listener does with a request, over a real socket.

Characterisation tests: a real MielePushListener on 127.0.0.1 with dummy
keys, a recording zeroconf in place of Home Assistant's, and requests built
the way an appliance builds them. They pin today's behaviour, including the
parts that are weak (the signature of a push is checked and counted, but
a push is acted on whether or not it verifies).
"""
import contextlib
import datetime as dt
import hashlib
import hmac
import json
import socket
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from custom_components.miele_lan import enrollment, push_listener
from custom_components.miele_lan.const import MIELE_SERVICE_TYPES
from custom_components.miele_lan.push_listener import (
    MielePushListener,
    synthetic_mac_hostname,
)
from custom_components.miele_lan.transport import ACCEPT, encrypt, sign_request
from tests.support import _RecordingZeroconf

GROUP_ID = "00" * 8
GROUP_KEY = "11" * 64
HA_FAB = "000999000001"
FAB = "000000000001"
DATE = "Thu, 01 Jan 2026 12:00:00 GMT"
FROZEN_NOW = dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.timezone.utc)
PEER_CONTENT_TYPE = "application/vnd.miele.v1+json; charset=utf-8"
APPLIANCE_HOST = "Miele-001D63FFFE000001.local."
# The appliance addresses the callback URL enrollment registered with it.
CALLBACK_HOST = f"{synthetic_mac_hostname(HA_FAB)}:18082"


class _LoopbackSite(web.TCPSite):
    def __init__(self, runner, host=None, port=None, **kwargs) -> None:
        super().__init__(runner, "127.0.0.1", port, **kwargs)


def bind_loopback(monkeypatch) -> None:
    """Every TCPSite the listener creates binds 127.0.0.1, whatever it asks for."""
    monkeypatch.setattr(web, "TCPSite", _LoopbackSite)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def appliance_push(
    path: str, document: dict, *, host: str = CALLBACK_HOST, group_id: str = GROUP_ID,
    date: str = DATE,
) -> tuple[dict[str, str], bytes]:
    """Headers and body of a POST to `path`, signed and encrypted the way an
    appliance signs a request: HMAC over the canonical request, AES-CBC under
    the first half of the group key with the signature's first 16 bytes as IV."""
    body = enrollment._miele_pad(json.dumps(document).encode())
    auth, iv = sign_request(
        "POST", host, path, date, bytes.fromhex(group_id), bytes.fromhex(GROUP_KEY),
        content_type=PEER_CONTENT_TYPE, body=body,
    )
    headers = {
        "Authorization": auth,
        "Date": date,
        "Content-Type": PEER_CONTENT_TYPE,
        "Host": host,
    }
    return headers, encrypt(body, bytes.fromhex(GROUP_KEY)[:32], iv)


def push_path(suffix: str = "State/", peer: str = FAB) -> str:
    return f"/Devices/{HA_FAB}/SuperVision/{peer}/{suffix}"


def push_document(resource: str = "/State/", content: dict | None = None) -> dict:
    return {
        "Resource": resource,
        "Host": APPLIANCE_HOST,
        "Content": {"Status": 5} if content is None else content,
    }


@contextlib.asynccontextmanager
async def running_listener(
    on_push, zc: _RecordingZeroconf | None = None, is_known_peer=None,
):
    port = free_port()
    listener = MielePushListener(
        our_fab=HA_FAB, group_id=GROUP_ID, group_key=GROUP_KEY,
        host_ip="127.0.0.1", port=port, on_push=on_push,
        zeroconf=zc if zc is not None else _RecordingZeroconf([]),
        is_known_peer=is_known_peer,
    )
    await listener.start()
    try:
        assert [address[0] for address in listener._runner.addresses] == ["127.0.0.1"]
        yield listener, f"http://127.0.0.1:{port}"
    finally:
        await listener.stop()


async def post(base: str, path: str, headers: dict, body: bytes):
    async with aiohttp.ClientSession() as session:
        async with session.post(base + path, headers=headers, data=body) as resp:
            return resp.status, dict(resp.headers), await resp.read()


@pytest.fixture
def loopback(monkeypatch) -> None:
    bind_loopback(monkeypatch)


@pytest.fixture
def frozen_date(monkeypatch) -> None:
    frozen_dt = SimpleNamespace(datetime=_FrozenDatetime, timezone=dt.timezone, UTC=dt.UTC)
    monkeypatch.setattr(push_listener, "dt", frozen_dt)


class _FrozenDatetime(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return FROZEN_NOW


class _Recorder:
    def __init__(self) -> None:
        self.events: list[push_listener.PushEvent] = []

    async def __call__(self, event) -> None:
        self.events.append(event)


# --- pushes ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_listener_advertises_on_the_recording_zeroconf_and_withdraws(loopback) -> None:
    zc = _RecordingZeroconf([])
    async with running_listener(_Recorder(), zc):
        assert len(zc.live) == len(MIELE_SERVICE_TYPES)
    assert zc.live == []


@pytest.mark.parametrize(
    ("suffix", "resource", "content"),
    [
        ("State/", "/State/", {"Status": 5, "ProgramID": 1}),
        ("State/Light/", "/State/Light/", {"Light": 1}),
        ("State/Status/", "/State/Status/", {"Status": 2}),
        ("Ident/", "/Ident/", {"DeviceType": 1}),
    ],
)
@pytest.mark.asyncio
async def test_signed_push_on_each_route_gives_one_event(
    loopback, suffix, resource, content,
) -> None:
    recorder = _Recorder()
    path = push_path(suffix)
    document = push_document(resource, content)
    headers, body = appliance_push(path, document)

    async with running_listener(recorder) as (_listener, base):
        status, _headers, reply = await post(base, path, headers, body)

    assert (status, reply) == (204, b"")
    assert len(recorder.events) == 1
    event = recorder.events[0]
    assert event.peer_fab == FAB
    assert event.resource == document["Resource"]
    assert event.host_name == document["Host"]
    assert event.content == document["Content"]
    assert json.loads(event.raw_plain) == document


def _wrong_group(path, document):
    return appliance_push(path, document, group_id="01" * 8)


def _empty_body(path, document):
    headers, _body = appliance_push(path, document)
    return headers, b""


def _no_authorization(path, document):
    headers, body = appliance_push(path, document)
    del headers["Authorization"]
    return headers, body


def _off_the_block_size(path, document):
    headers, body = appliance_push(path, document)
    return headers, body[:-1]


@pytest.mark.parametrize(
    "build",
    [_wrong_group, _empty_body, _no_authorization, _off_the_block_size],
    ids=["wrong-group", "empty-body", "no-authorization", "off-block-size"],
)
@pytest.mark.asyncio
async def test_undecryptable_push_gives_204_and_no_event(loopback, build) -> None:
    recorder = _Recorder()
    path = push_path()
    headers, body = build(path, push_document())

    async with running_listener(recorder) as (_listener, base):
        status, _headers, _reply = await post(base, path, headers, body)

    assert status == 204
    assert recorder.events == []


@pytest.mark.asyncio
async def test_a_wrong_signature_is_counted_as_mismatched_and_gives_an_empty_event(
    loopback,
) -> None:
    """Verify and log only: a wrong signature is counted as mismatched, and
    since it is also the IV it garbles the first block, so the body no
    longer parses. The event still goes out, empty, with the resource taken
    from the path."""
    recorder = _Recorder()
    path = push_path()
    headers, body = appliance_push(path, push_document())
    headers["Authorization"] = f"MieleH256 {GROUP_ID.upper()}:{'AB' * 32}"

    async with running_listener(recorder) as (listener, base):
        status, _headers, _reply = await post(base, path, headers, body)

    assert status == 204
    assert listener.signature_checks[FAB] == {"verified": 0, "mismatched": 1}
    assert len(recorder.events) == 1
    assert recorder.events[0].content == {}
    assert recorder.events[0].resource == "/State/"
    assert recorder.events[0].peer_fab == FAB


@pytest.mark.asyncio
async def test_a_push_signed_like_our_requests_verifies_and_is_counted(loopback) -> None:
    recorder = _Recorder()
    path = push_path()
    headers, body = appliance_push(path, push_document())
    # Signed over, and sent by real appliances; without it aiohttp sends */*.
    headers["Accept"] = ACCEPT

    async with running_listener(recorder) as (listener, base):
        await post(base, path, headers, body)

    assert len(recorder.events) == 1
    counts = listener.signature_checks[FAB]
    assert counts["verified"] == 1
    assert counts["mismatched"] == 0
    assert sum(counts["forms"].values()) == 1
    assert set(counts["date_offset_s"]) == {"min", "max", "last"}


@pytest.mark.asyncio
async def test_a_push_whose_signature_does_not_verify_is_still_acted_on(
    loopback, caplog,
) -> None:
    """Verify and log only: a changed Date breaks the signature but not the
    decryption, and the push is handled as before. One info line per
    appliance; the rest go to debug."""
    recorder = _Recorder()
    path = push_path()
    document = push_document()
    headers, body = appliance_push(path, document)
    headers["Accept"] = ACCEPT
    headers["Date"] = "Fri, 02 Jan 2026 12:00:00 GMT"

    with caplog.at_level("INFO", logger=push_listener.__name__):
        async with running_listener(recorder) as (listener, base):
            first = await post(base, path, headers, body)
            second = await post(base, path, headers, body)

    assert first[0] == second[0] == 204
    assert [event.content for event in recorder.events] == [document["Content"]] * 2
    assert listener.signature_checks[FAB] == {"verified": 0, "mismatched": 2}
    infos = [r for r in caplog.records if "did not verify" in r.getMessage()]
    assert len(infos) == 1


@pytest.mark.asyncio
async def test_a_verified_push_with_an_unreadable_date_is_acted_on_and_counted(
    loopback,
) -> None:
    """A year out of range made the clock offset raise OverflowError outside
    the check's try: the listener answered 500 and dropped the push."""
    recorder = _Recorder()
    path = push_path()
    document = push_document()
    headers, body = appliance_push(
        path, document, date="Mon, 01 Jan 99999999999999999999 00:00:00 GMT"
    )
    headers["Accept"] = ACCEPT

    async with running_listener(recorder) as (listener, base):
        status, _headers, _reply = await post(base, path, headers, body)

    assert status == 204
    assert [event.content for event in recorder.events] == [document["Content"]]
    counts = listener.signature_checks[FAB]
    assert (counts["verified"], counts["date_unreadable"]) == (1, 1)
    assert "date_offset_s" not in counts


@pytest.mark.asyncio
async def test_a_raising_signature_check_never_costs_the_push(loopback, monkeypatch) -> None:
    def broken(**kwargs):
        raise RuntimeError("checking failed")

    monkeypatch.setattr(push_listener, "push_signature_variant", broken)
    recorder = _Recorder()
    path = push_path()
    document = push_document()
    headers, body = appliance_push(path, document)

    async with running_listener(recorder) as (listener, base):
        status, _headers, _reply = await post(base, path, headers, body)

    assert status == 204
    assert [event.content for event in recorder.events] == [document["Content"]]
    assert listener.signature_checks == {}


@pytest.mark.asyncio
async def test_only_set_up_appliances_are_counted(loopback) -> None:
    """The peer fab comes from the URL and takes any digits: one that is not
    set up lands in no count. Its push is handled as before."""
    recorder = _Recorder()
    known = push_path()
    invented = push_path(peer="000000999999")
    document = push_document()

    async with running_listener(recorder, is_known_peer=lambda fab: fab == FAB) as (
        listener, base,
    ):
        for path in (known, invented):
            headers, body = appliance_push(path, document)
            headers["Accept"] = ACCEPT
            await post(base, path, headers, body)

    assert len(recorder.events) == 2
    assert list(listener.signature_checks) == [FAB]


@pytest.mark.asyncio
async def test_an_appliance_set_up_after_the_listener_is_counted(loopback) -> None:
    """Asked on each push: setup rebinds the coordinator dict after the
    listener is built, as setup and the recovery watcher do."""
    recorder = _Recorder()
    runtime = SimpleNamespace(coordinators={})
    path = push_path()

    async with running_listener(
        recorder, is_known_peer=lambda fab: fab in runtime.coordinators,
    ) as (listener, base):
        headers, body = appliance_push(path, push_document())
        headers["Accept"] = ACCEPT
        await post(base, path, headers, body)
        assert listener.signature_checks == {}
        runtime.coordinators = {FAB: object()}
        headers, body = appliance_push(path, push_document(content={"Status": 6}))
        headers["Accept"] = ACCEPT
        await post(base, path, headers, body)

    assert len(recorder.events) == 2
    assert list(listener.signature_checks) == [FAB]


@pytest.mark.asyncio
async def test_a_raising_push_callback_does_not_break_later_pushes(loopback) -> None:
    seen: list = []

    async def _on_push(event) -> None:
        seen.append(event)
        if len(seen) == 1:
            raise RuntimeError("coordinator blew up")

    path = push_path()
    document = push_document()
    headers, body = appliance_push(path, document)

    async with running_listener(_on_push) as (_listener, base):
        first = await post(base, path, headers, body)
        second = await post(base, path, headers, body)

    assert first[0] == 204
    assert second[0] == 204
    assert len(seen) == 2
    assert seen[1].content == document["Content"]


# --- discovery GETs --------------------------------------------------------------

DEVICES_ROOT = (
    "{\n"
    '\t"000999000001":{"href":"000999000001/",'
    '\t\t"Group":"0000000000000000",\n'
    '\t\t"Pairing":false\n'
    "}\n"
    "}\n"
)
DEVICE = (
    "{\n"
    '\t"DOP2":{"href":"DOP2/"},\n'
    '\t"Ident":{"href":"Ident/"},\n'
    '\t"State":{"href":"State/"},\n'
    '\t"Settings":{"href":"Settings/"},\n'
    '\t"SuperVision":{"href":"SuperVision/"}\n'
    "}\n"
)
IDENT = (
    "{\n"
    '\t"DeviceType":2147483647,\n'
    '\t"SubType":0,\n'
    '\t"DeviceName":"Home Assistant",\n'
    '\t"AppSupport":661,\n'
    '\t"FctSupport":7,\n'
    '\t"XKMSupport":7,\n'
    '\t"ProtocolVersion":4,\n'
    '\t"DeviceIdentLabel":\n'
    "\t{\n"
    '\t\t"Version":"E",\n'
    '\t\t"FabNumber":"000999000001",\n'
    '\t\t"FabIndex":"01",\n'
    '\t\t"TechType":"HALAN",\n'
    '\t\t"MatNumber":"00000001",\n'
    '\t\t"SWIDs":[1]\n'
    "\t},\n"
    '\t"XKMIdentLabel":\n'
    "\t{\n"
    '\t\t"Version":"E",\n'
    '\t\t"FabNumber":"000000000001",\n'
    '\t\t"FabIndex":"00",\n'
    '\t\t"TechType":"EK057S",\n'
    '\t\t"MatNumber":"00000000",\n'
    '\t\t"SWIDs":[1],\n'
    '\t\t"ReleaseVersion":"09.14"\n'
    "\t}\n"
    "}\n"
)
STATE = (
    "{\n"
    '\t"Status":1,\n'
    '\t"InternalState":0,\n'
    '\t"ProgramType":0,\n'
    '\t"ProgramID":0,\n'
    '\t"ProgramPhase":0,\n'
    '\t"RemainingTime":[0,0],\n'
    '\t"StartTime":[0,0],\n'
    '\t"TargetTemperature":[-32768,-32768,-32768],\n'
    '\t"Temperature":[-32768,-32768,-32768],\n'
    '\t"SignalInfo":false,\n'
    '\t"SignalFailure":false,\n'
    '\t"SignalDoor":false,\n'
    '\t"RemoteEnable":[15,1,1],\n'
    '\t"ProcessAction":0,\n'
    '\t"DeviceAction":0,\n'
    '\t"Light":2,\n'
    '\t"StandbyState":1,\n'
    '\t"ElapsedTime":[0,0],\n'
    '\t"SyncState":1\n'
    "}\n"
)
SUPERVISION_SELF = '{\n\t"Enabled":true,\n\t"ErrorOnly":false\n}\n'
SUPERVISION_PEER = '{\n\t"Show":true,\n\t"Signal":true\n}\n'

DEVICE_BASE = f"/Devices/{HA_FAB}"
DISCOVERY_ROUTES = [
    ("/Devices", DEVICES_ROOT),
    ("/Devices/", DEVICES_ROOT),
    (DEVICE_BASE, DEVICE),
    (f"{DEVICE_BASE}/", DEVICE),
    (f"{DEVICE_BASE}/Ident", IDENT),
    (f"{DEVICE_BASE}/Ident/", IDENT),
    (f"{DEVICE_BASE}/State", STATE),
    (f"{DEVICE_BASE}/State/", STATE),
    (f"{DEVICE_BASE}/SuperVision", SUPERVISION_SELF),
    (f"{DEVICE_BASE}/SuperVision/", SUPERVISION_SELF),
    (f"{DEVICE_BASE}/SuperVision/{FAB}", SUPERVISION_PEER),
    (f"{DEVICE_BASE}/SuperVision/{FAB}/", SUPERVISION_PEER),
]


def _decrypt_reply(body: bytes, signature_hex: str) -> bytes:
    key = bytes.fromhex(GROUP_KEY)
    iv = bytes.fromhex(signature_hex)[:16]
    decryptor = Cipher(algorithms.AES(key[: len(key) // 2]), modes.CBC(iv)).decryptor()
    return decryptor.update(body) + decryptor.finalize()


@pytest.mark.parametrize(("path", "plaintext"), DISCOVERY_ROUTES, ids=[p for p, _ in DISCOVERY_ROUTES])
@pytest.mark.asyncio
async def test_discovery_get_is_a_signed_encrypted_reply(
    loopback, frozen_date, path, plaintext,
) -> None:
    async with running_listener(_Recorder()) as (_listener, base):
        async with aiohttp.ClientSession() as session:
            async with session.get(base + path) as resp:
                status, headers, body = resp.status, resp.headers, await resp.read()

    assert status == 200
    assert headers["Date"] == DATE
    assert headers["Content-Type"] == PEER_CONTENT_TYPE
    scheme_and_group, signature_hex = headers["X-Signature"].split(":", 1)
    assert scheme_and_group == f"MieleH256 {GROUP_ID.upper()}"
    padded = _decrypt_reply(body, signature_hex)
    assert len(padded) % 16 == 0 and len(padded) >= 64
    assert padded.rstrip(b" ") == plaintext.encode()
    # What an appliance checks: HMAC over status, content type, date and the
    # padded plaintext.
    canonical = f"200\n{PEER_CONTENT_TYPE}\n{DATE}\n".encode() + padded
    expected = hmac.new(bytes.fromhex(GROUP_KEY), canonical, hashlib.sha256).hexdigest()
    assert signature_hex == expected.upper()


@pytest.mark.asyncio
async def test_unknown_path_gives_204_with_an_empty_body(loopback) -> None:
    async with running_listener(_Recorder()) as (_listener, base):
        async with aiohttp.ClientSession() as session:
            async with session.get(base + "/Unknown/path") as resp:
                assert resp.status == 204
                assert await resp.read() == b""


# --- /Subscriptions --------------------------------------------------------------

@pytest.mark.asyncio
async def test_subscription_create_numbers_slots_per_resource(loopback) -> None:
    async with running_listener(_Recorder()) as (_listener, base):
        host = base.removeprefix("http://")

        async def _subscribe(path: str, resource: str):
            headers, body = appliance_push(
                path,
                {"Resource": resource, "Callback": "http://203.0.113.10:80/Devices/1/"},
                host=host,
            )
            status, reply_headers, reply = await post(base, path, headers, body)
            assert (status, reply) == (201, b"")
            return reply_headers["Location"]

        state = f"/Devices/{HA_FAB}/State/"
        ident = f"/Devices/{HA_FAB}/Ident/"
        locations = [
            await _subscribe("/Subscriptions", state),
            await _subscribe("/Subscriptions/", state),
            await _subscribe("/Subscriptions/", ident),
            await _subscribe("/Subscriptions", ident),
        ]

    assert locations == [
        f"http://{host}/Subscriptions/1/",
        f"http://{host}/Subscriptions/1/",
        f"http://{host}/Subscriptions/2/",
        f"http://{host}/Subscriptions/2/",
    ]
