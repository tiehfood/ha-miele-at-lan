"""A signed request refused with 403 while the appliance's clock is off (#105)."""
import asyncio
import datetime as dt
from email.utils import format_datetime

import pytest

from custom_components.miele_lan import enrollment
from custom_components.miele_lan.enrollment_report import FailedDevice
from custom_components.miele_lan.transport import ResponseError


class _Response:
    def __init__(self, date):
        self.headers = {} if date is None else {"Date": date}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


class _Session:
    def __init__(self, date):
        self.date = date
        self.urls = []

    def get(self, url, **_):
        self.urls.append(url)
        return _Response(self.date)


def _date(seconds_ahead: float) -> str:
    return format_datetime(
        dt.datetime.now(dt.UTC) + dt.timedelta(seconds=seconds_ahead), usegmt=True
    )


def _refusing_client(status: int):
    class _Client:
        @classmethod
        def from_hex(cls, *_, **__):
            return cls()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def get_devices(self):
            raise ResponseError(status, "API error for /Devices/")

    return _Client


def _enroll(session):
    return asyncio.run(enrollment.enroll_device(
        fab="000000000000", host_ip="192.0.2.10", group_id_hex="00" * 8,
        group_key_hex="00" * 64, ha_fab="000999000000", ha_hostname="ha",
        ha_port=18082, session=session,
    ))


def test_offset_is_read_from_the_date_header() -> None:
    session = _Session(_date(3 * 3600))
    offset = asyncio.run(enrollment.appliance_clock_offset(session, "192.0.2.10"))
    assert offset == pytest.approx(3 * 3600, abs=5)
    assert session.urls == ["http://192.0.2.10/"]


@pytest.mark.parametrize("date", [None, "not a date"])
def test_no_offset_without_a_usable_date(date) -> None:
    assert asyncio.run(enrollment.appliance_clock_offset(_Session(date), "192.0.2.10")) is None


def test_reason_names_direction_and_size() -> None:
    assert enrollment.clock_deviation_reason(-5 * 3600).startswith(
        "its clock is 5 hours behind Home Assistant's"
    )
    assert enrollment.clock_deviation_reason(600).startswith(
        "its clock is 10 minutes ahead of Home Assistant's"
    )
    assert enrollment.clock_deviation_reason(4 * 86400).startswith("its clock is 4 days ahead")


def test_403_with_a_wrong_clock_names_the_clock(monkeypatch) -> None:
    monkeypatch.setattr(enrollment, "MieleLanClient", _refusing_client(403))
    failed = _enroll(_Session(_date(-7200)))
    assert isinstance(failed, FailedDevice)
    assert failed.reason.startswith("its clock is 2 hours behind")
    assert not failed.transient


def test_403_with_a_right_clock_keeps_the_general_reason(monkeypatch) -> None:
    monkeypatch.setattr(enrollment, "MieleLanClient", _refusing_client(403))
    assert _enroll(_Session(_date(3))).reason.startswith("signed verify failed")


def test_other_refusals_do_not_ask_for_the_clock(monkeypatch) -> None:
    monkeypatch.setattr(enrollment, "MieleLanClient", _refusing_client(404))
    session = _Session(_date(-7200))
    assert _enroll(session).reason.startswith("signed verify failed")
    assert session.urls == []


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
            return {"000000000000": {}}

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
    enrolled = asyncio.run(enrollment.enroll_device(
        fab="000000000000", host_ip="192.0.2.10", group_id_hex="00" * 8,
        group_key_hex="00" * 64, ha_fab="000999000000", ha_hostname="",
        ha_port=18082, session=_Session(None), push=False,
    ))
    assert calls == ["devices"]
    assert (enrolled.supervision_ok, enrolled.subscriptions_ok) == (False, [])
