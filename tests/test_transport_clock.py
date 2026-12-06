"""A signed request refused with 403 because the appliance's clock runs ahead
(#105): an EK039W refuses a Date more than some 5 to 10 minutes behind its
own clock, so the request is signed again with the appliance's time."""
import asyncio
import datetime as dt
import logging
from email.utils import format_datetime
from types import SimpleNamespace

import aiohttp
import pytest

from custom_components.miele_lan import transport
from custom_components.miele_lan.api import MieleLanClient
from custom_components.miele_lan.transport import (
    CONTENT_TYPE,
    NetworkConnectionError,
    NetworkTimeoutError,
    ResponseError,
    sign_request,
)
from tests.support import FakeSession, attach_wire, decrypt_request

GROUP_ID_HEX = "00" * 8
GROUP_KEY_HEX = "11" * 64
HOST = "203.0.113.10"
FAB = "000000000001"
STATE = f"/Devices/{FAB}/State"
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
    monkeypatch.setattr(
        transport, "dt", SimpleNamespace(datetime=_Frozen, UTC=dt.UTC, timedelta=dt.timedelta)
    )


class Appliance:
    """Answers the clock reading with `clock` and every signed request from
    `answers` in order (the last one repeats)."""

    def __init__(self, answers, clock=_date(3600)):
        self.answers = list(answers)
        self.clock = clock

    def __call__(self, request):
        if request.path == "/":
            if isinstance(self.clock, BaseException):
                raise self.clock
            return 200, b"<html/>", {} if self.clock is None else {"Date": self.clock}
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def _client(appliance) -> tuple[MieleLanClient, FakeSession]:
    session = FakeSession(appliance)
    client = attach_wire(MieleLanClient.from_hex(HOST, GROUP_ID_HEX, GROUP_KEY_HEX, FAB), session)
    return client, session


def _paths(session: FakeSession) -> list[str]:
    return [request.path for request in session.requests]


def _authorization(method: str, resource: str, date: str, body: bytes = b"") -> str:
    return sign_request(
        method, HOST, resource, date, bytes.fromhex(GROUP_ID_HEX), bytes.fromhex(GROUP_KEY_HEX),
        content_type=CONTENT_TYPE if body else "", body=body,
    )[0]


@pytest.mark.parametrize(
    ("date", "ahead"),
    [
        (_date(3600), 3600),
        (_date(-7200), -7200),
        ("Thu, 01 Jan 2026 13:00:00 -0000", 3600),
        (None, None),
        ("not a date", None),
    ],
)
def test_seconds_ahead_of_a_date_header(date, ahead) -> None:
    assert transport.seconds_ahead(date) == ahead


def test_a_clock_ahead_is_read_once_and_the_request_signed_with_it(caplog) -> None:
    client, session = _client(Appliance([(403, b""), (200, b'{"Status":1}')]))

    with caplog.at_level(logging.DEBUG, logger=transport.__name__):
        assert asyncio.run(client.request("GET", STATE)) == (200, b'{"Status":1}')

    assert _paths(session) == [STATE, "/", STATE]
    first, reading, retry = session.requests
    assert first.headers["Date"] == DATE
    assert reading.method == "GET"
    assert reading.url == f"http://{HOST}/"
    assert "Authorization" not in reading.headers
    assert retry.headers["Date"] == _date(3600) == "Thu, 01 Jan 2026 13:00:00 GMT"
    assert retry.headers["Authorization"] == _authorization("GET", STATE, _date(3600))
    assert client.clock_offset == 3600
    [record] = caplog.records
    assert record.levelno == logging.DEBUG
    assert HOST in record.getMessage() and "3600 s ahead" in record.getMessage()


def test_later_requests_carry_the_offset_without_asking_again() -> None:
    client, session = _client(Appliance([(403, b""), (200, b"")]))

    asyncio.run(client.request("GET", STATE))
    asyncio.run(client.wake())
    asyncio.run(client.request("GET", f"/Devices/{FAB}/Ident"))

    assert _paths(session) == [STATE, "/", STATE, STATE, f"/Devices/{FAB}/Ident"]
    put = session.requests[3]
    assert put.method == "PUT"
    assert put.headers["Date"] == _date(3600)
    padded = decrypt_request(put, GROUP_KEY_HEX)
    assert put.headers["Authorization"] == _authorization("PUT", STATE, _date(3600), padded)
    assert padded.startswith(b'{"DeviceAction": 2')
    assert session.requests[4].headers["Date"] == _date(3600)


def test_a_put_is_signed_and_encrypted_again() -> None:
    client, session = _client(Appliance([(403, b""), (204, b"")]))

    asyncio.run(client.wake())

    first, _, retry = session.requests
    assert (first.method, retry.method) == ("PUT", "PUT")
    assert retry.headers["Date"] != first.headers["Date"]
    assert retry.headers["Authorization"] != first.headers["Authorization"]
    assert retry.data != first.data
    plain = decrypt_request(first, GROUP_KEY_HEX)
    assert decrypt_request(retry, GROUP_KEY_HEX) == plain
    assert retry.headers["Authorization"] == _authorization("PUT", STATE, _date(3600), plain)


def test_a_refusal_after_the_retry_is_raised_and_not_retried_again() -> None:
    client, session = _client(Appliance([(403, b'{"Error": 9}')]))

    with pytest.raises(ResponseError) as excinfo:
        asyncio.run(client.request("GET", STATE))

    assert _paths(session) == [STATE, "/", STATE]
    assert (excinfo.value.status_code, excinfo.value.error_code) == (403, 9)
    assert str(excinfo.value) == f"HTTP error 403: API error for {STATE}"

    with pytest.raises(ResponseError):
        asyncio.run(client.request("GET", STATE))
    assert _paths(session) == [STATE, "/", STATE, STATE]


@pytest.mark.parametrize(
    "clock",
    [
        _date(0),
        _date(119),
        _date(-3600),
        _date(-86400),
        None,
        "not a date",
        aiohttp.ClientConnectionError("refused"),
        TimeoutError(),
    ],
    ids=["in-sync", "just-under", "behind", "a-day-behind", "no-date", "garbage", "refused", "timeout"],
)
def test_no_retry_unless_the_clock_runs_ahead(clock) -> None:
    client, session = _client(Appliance([(403, b'{"Error": 4}'), (200, b"")], clock=clock))

    with pytest.raises(ResponseError) as excinfo:
        asyncio.run(client.request("GET", STATE))

    assert (excinfo.value.status_code, excinfo.value.error_code) == (403, 4)
    assert _paths(session) == [STATE, "/"]
    assert client.clock_offset == 0


def test_an_allowed_403_is_returned_without_reading_the_clock() -> None:
    client, session = _client(Appliance([(403, b"refused")]))

    assert asyncio.run(
        client.request("GET", f"/Devices/{FAB}/DOP2/2/119?idx1=0&idx2=0", allowed_status=(200, 403))
    ) == (403, b"refused")

    assert _paths(session) == [f"/Devices/{FAB}/DOP2/2/119?idx1=0&idx2=0"]


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        ((400, b""), ResponseError),
        ((404, b""), ResponseError),
        ((500, b""), ResponseError),
        ((503, b""), ResponseError),
        (asyncio.TimeoutError(), NetworkTimeoutError),
        (aiohttp.ClientConnectionError("reset"), NetworkConnectionError),
    ],
)
def test_other_failures_do_not_read_the_clock(answer, error) -> None:
    def respond(request):
        if isinstance(answer, BaseException):
            raise answer
        return answer

    client, session = _client(respond)

    with pytest.raises(error):
        asyncio.run(client.request("GET", STATE))

    assert _paths(session) == [STATE]


def test_a_reading_is_reused_for_a_minute(monkeypatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(transport, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    client, session = _client(Appliance([(403, b"")], clock=_date(0)))

    for _ in range(3):
        with pytest.raises(ResponseError):
            asyncio.run(client.request("GET", STATE))
        clock[0] += 20
    assert _paths(session) == [STATE, "/", STATE, STATE]

    with pytest.raises(ResponseError):
        asyncio.run(client.request("GET", STATE))
    assert _paths(session) == [STATE, "/", STATE, STATE, STATE, "/"]


def test_a_failed_reading_is_not_repeated_within_the_minute() -> None:
    client, session = _client(
        Appliance([(403, b"")], clock=aiohttp.ClientConnectionError("refused"))
    )

    for _ in range(2):
        with pytest.raises(ResponseError):
            asyncio.run(client.request("GET", STATE))

    assert _paths(session) == [STATE, "/", STATE]
    assert client.clock_reading is None


def test_a_clock_that_moved_on_is_followed(monkeypatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(transport, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    appliance = Appliance([(403, b""), (200, b"")])
    client, session = _client(appliance)
    asyncio.run(client.request("GET", STATE))

    clock[0] += 120
    appliance.clock = _date(7200)
    appliance.answers = [(403, b""), (200, b"")]
    asyncio.run(client.request("GET", STATE))

    assert _paths(session) == [STATE, "/", STATE, STATE, "/", STATE]
    assert session.requests[-1].headers["Date"] == _date(7200)
    assert client.clock_offset == 7200


def test_a_new_transport_starts_without_an_offset() -> None:
    client, _ = _client(Appliance([(403, b""), (200, b"")]))
    asyncio.run(client.request("GET", STATE))
    assert client.clock_offset == 3600

    fresh, session = _client(Appliance([(200, b"")]))
    asyncio.run(fresh.request("GET", STATE))

    assert (fresh.clock_offset, fresh.clock_reading) == (0, None)
    assert session.requests[0].headers["Date"] == DATE


def test_a_refused_retry_does_not_adopt_the_reading() -> None:
    client, session = _client(Appliance([(403, b'{"Error": 9}')]))

    with pytest.raises(ResponseError):
        asyncio.run(client.request("GET", STATE))

    assert client.clock_offset == 0


def test_a_reading_more_than_two_days_ahead_is_not_believed() -> None:
    client, session = _client(
        Appliance([(403, b'{"Error": 4}'), (200, b"")], clock=_date(3 * 24 * 3600))
    )

    with pytest.raises(ResponseError):
        asyncio.run(client.request("GET", STATE))

    assert _paths(session) == [STATE, "/"]
    assert client.clock_offset == 0
