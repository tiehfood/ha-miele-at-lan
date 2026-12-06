"""Setup of an appliance whose clock runs ahead (#105): the verify is signed
with the appliance's time, and the clock is named only when that did not
help."""
import asyncio
import datetime as dt
from email.utils import format_datetime
from types import SimpleNamespace

import pytest

from custom_components.miele_lan import enrollment, transport
from custom_components.miele_lan.api import MieleLanClient
from custom_components.miele_lan.enrollment_report import FailedDevice
from custom_components.miele_lan.transport import sign_request
from tests.support import FakeSession, attach_wire, decrypt_request

FAB = "000000000000"
HOST = "192.0.2.10"
NOW = dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.UTC)
DATE = format_datetime(NOW, usegmt=True)


def _date(seconds_ahead: float) -> str:
    return format_datetime(NOW + dt.timedelta(seconds=seconds_ahead), usegmt=True)


class _Frozen(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    frozen_dt = SimpleNamespace(
        datetime=_Frozen, UTC=dt.UTC, timezone=dt.timezone, timedelta=dt.timedelta
    )
    monkeypatch.setattr(transport, "dt", frozen_dt)
    monkeypatch.setattr(enrollment, "dt", frozen_dt)


def _appliance(monkeypatch, verify, clock) -> FakeSession:
    """The appliance behind the verify client: `verify` answers each signed
    GET /Devices/ in turn, `clock` is the Date of its unsigned GET /."""
    answers = list(verify)

    def respond(request):
        if request.path == "/":
            return 200, b"", {} if clock is None else {"Date": clock}
        if request.path == "/Devices/":
            return answers.pop(0) if len(answers) > 1 else answers[0]
        return 200, b""

    wire = FakeSession(respond)

    class _Client(MieleLanClient):
        @classmethod
        def from_hex(cls, *args, **kwargs):
            return attach_wire(MieleLanClient.from_hex(*args, **kwargs), wire)

    monkeypatch.setattr(enrollment, "MieleLanClient", _Client)
    return wire


def _enroll(session=None, push=True):
    return asyncio.run(enrollment.enroll_device(
        fab=FAB, host_ip=HOST, group_id_hex="00" * 8,
        group_key_hex="00" * 64, ha_fab="000999000000", ha_hostname="ha",
        ha_port=18082, session=session or FakeSession(), push=push,
    ))


def test_reason_names_the_size_of_a_clock_ahead() -> None:
    assert enrollment.clock_deviation_reason(600) == (
        "its clock is 10 minutes ahead of Home Assistant's, which is the likely "
        "reason it refused the signed request (HTTP 403). Switch the appliance "
        "off at the mains for a minute and give it a few minutes to set its clock"
    )
    assert enrollment.clock_deviation_reason(5 * 3600).startswith(
        "its clock is 5 hours ahead of Home Assistant's"
    )
    assert enrollment.clock_deviation_reason(4 * 86400).startswith("its clock is 4 days ahead")


def test_a_clock_ahead_is_named_when_its_time_did_not_help(monkeypatch) -> None:
    wire = _appliance(monkeypatch, [(403, b"")], _date(7200))

    failed = _enroll()

    assert isinstance(failed, FailedDevice)
    assert failed.reason.startswith("its clock is 2 hours ahead of Home Assistant's")
    assert "Switch the appliance off at the mains" in failed.reason
    assert "behind" not in failed.reason
    assert not failed.transient
    assert [r.path for r in wire.requests] == ["/Devices/", "/", "/Devices/"]


@pytest.mark.parametrize("clock", [_date(-7200), _date(3), None, "not a date"])
def test_other_403s_keep_the_general_reason(monkeypatch, clock) -> None:
    wire = _appliance(monkeypatch, [(403, b"")], clock)

    failed = _enroll()

    assert failed.reason.startswith("signed verify failed")
    assert not failed.transient
    assert [r.path for r in wire.requests] == ["/Devices/", "/"]


def test_other_refusals_do_not_ask_for_the_clock(monkeypatch) -> None:
    wire = _appliance(monkeypatch, [(404, b"")], _date(7200))

    failed = _enroll()

    assert failed.reason.startswith("signed verify failed")
    assert not failed.transient
    assert [r.path for r in wire.requests] == ["/Devices/"]


def test_a_clock_ahead_signs_every_setup_request_with_its_time(monkeypatch) -> None:
    wire = _appliance(monkeypatch, [(403, b""), (200, b'{"000000000000": {}}')], _date(3600))
    peer = FakeSession(lambda request: (201, b"", {"Location": "/Subscriptions/1"}))

    enrolled = _enroll(peer)

    assert enrolled.supervision_ok
    assert enrolled.subscriptions_ok == list(enrollment.PUSH_RESOURCES)
    assert [r.path for r in wire.requests] == [
        "/Devices/", "/", "/Devices/", f"/Devices/{FAB}/SuperVision/000999000000",
    ]
    assert [r.headers["Date"] for r in wire.requests[2:]] == [_date(3600)] * 2
    assert len(peer.requests) == len(enrollment.PUSH_RESOURCES)
    assert {r.headers["Date"] for r in peer.requests} == {_date(3600)}


def test_a_clock_in_time_keeps_the_date(monkeypatch) -> None:
    wire = _appliance(monkeypatch, [(200, b'{"000000000000": {}}')], _date(3600))
    peer = FakeSession(lambda request: (201, b""))

    _enroll(peer)

    assert "/" not in [r.path for r in wire.requests]
    assert {r.headers["Date"] for r in wire.requests + peer.requests} == {DATE}


def _answering_client(calls):
    class _Client:
        @classmethod
        def from_hex(cls, *_, **__):
            return cls()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def get_devices(self):
            calls.append("devices")
            return {FAB: {}}

        async def request(self, *_, **__):
            raise AssertionError("nothing may be registered with push off")

    return _Client


def test_push_off_only_verifies_the_key(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(enrollment, "MieleLanClient", _answering_client(calls))
    monkeypatch.setattr(
        enrollment, "_signed_subscription_post",
        lambda *_, **__: (_ for _ in ()).throw(AssertionError("no subscription")),
    )
    enrolled = _enroll(push=False)
    assert calls == ["devices"]
    assert (enrolled.supervision_ok, enrolled.subscriptions_ok) == (False, [])



def test_subscription_post_is_signed_with_the_offset() -> None:
    peer = FakeSession(lambda request: (201, b""))

    asyncio.run(enrollment._signed_subscription_post(
        peer, host_ip=HOST, full_resource=f"/Devices/{FAB}/State/",
        callback_url="http://ha:18082/x", group_id_hex="00" * 8,
        group_key_hex="00" * 64, clock_offset=3600,
    ))

    [request] = peer.requests
    assert request.headers["Date"] == _date(3600)
    padded = decrypt_request(request, "00" * 64)
    assert request.headers["Authorization"] == sign_request(
        "POST", HOST, "/Subscriptions", _date(3600), bytes(8), bytes(64),
        content_type="application/vnd.miele.v1+json; charset=utf-8", body=padded,
    )[0]
