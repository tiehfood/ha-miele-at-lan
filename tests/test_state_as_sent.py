"""A polled /State is kept as the appliance sent it, the shape a push carries.

asyncmiele's DeviceState model turned the [h, m] time fields of a polled
/State into minutes, so the poll debug line showed what the appliance never
sent, every poll listed the time fields as changed by the next push, and a
time list of another length failed the whole poll. An /Ident push carries
the appliance's raw keys, which the normalised ident does not know, and
changes nothing an entity shows, so it is neither merged nor push activity.
"""
import asyncio
import logging
from datetime import timedelta
from unittest.mock import AsyncMock

import aiohttp
import pytest
from asyncmiele.exceptions.api import ParseError
from asyncmiele.exceptions.network import (
    NetworkConnectionError,
    NetworkTimeoutError,
    ResponseError,
)
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.miele_lan.api import MieleLanClient
from custom_components.miele_lan.const import MieleAppliance
from custom_components.miele_lan.enrollment import EnrolledDevice
from custom_components.miele_lan.polling import POLL_ACTIVE_INTERVAL, POLL_FALLBACK_INTERVAL
from custom_components.miele_lan.push_listener import PushEvent
from custom_components.miele_lan.sensor import SENSOR_TYPES
from tests.support import FakeSession, attach_wire

FAB = "000000000001"
STATE_PATH = f"/Devices/{FAB}/State"
BODY = b'{"RemainingTime":[1,30],"StartTime":[0,0],"ElapsedTime":[0,5],"Status":5}'
COORDINATOR_LOGGER = "custom_components.miele_lan.coordinator"


def _client(*state_answers) -> MieleLanClient:
    """/State answers each of `state_answers` in turn; anything else 404s."""
    answers = list(state_answers)

    def respond(request):
        if request.path != STATE_PATH:
            return (404, b"")
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    client = MieleLanClient.from_hex("127.0.0.1", "00" * 8, "11" * 64, FAB)
    return attach_wire(client, FakeSession(respond))


def _remaining(state: dict) -> int | None:
    [definition] = [d for d in SENSOR_TYPES if d.description.key == "remaining_minutes"]
    return definition.description.value_fn(state)


def _push(resource: str, content: dict) -> PushEvent:
    return PushEvent(
        peer_fab=FAB, resource=f"/Devices/{FAB}{resource}", content=content,
        host_name=None, raw_plain="",
    )


@pytest.fixture
def make_coordinator(new_coordinator):
    def make(client=None):
        coord = new_coordinator(
            client or AsyncMock(),
            FAB,
            ident={"device_type": int(MieleAppliance.DISHWASHER), "device_name": "Dishwasher"},
            state={"Status": 1},
            publish=True,
        )
        coord._ident_loaded = True
        coord.update_interval = timedelta(seconds=POLL_FALLBACK_INTERVAL)
        return coord

    return make


# --- MieleLanClient.get_state ---------------------------------------------------

def test_get_state_returns_the_body_as_sent() -> None:
    state = asyncio.run(_client((200, BODY)).get_state())

    assert state == {"RemainingTime": [1, 30], "StartTime": [0, 0], "ElapsedTime": [0, 5], "Status": 5}
    assert type(state) is dict


@pytest.mark.parametrize("body", [b"", b"  \r\n "])
def test_an_empty_body_is_an_empty_state(body: bytes) -> None:
    assert asyncio.run(_client((200, body)).get_state()) == {}


@pytest.mark.parametrize("body", [b"not json", b"\xff\xfe{}", b"[1, 2]", b'"Status"', b"5"])
def test_a_body_that_is_not_a_json_object_raises(body: bytes) -> None:
    with pytest.raises((ValueError, ParseError)):
        asyncio.run(_client((200, body)).get_state())


def test_a_refused_read_raises_response_error() -> None:
    with pytest.raises(ResponseError):
        asyncio.run(_client((404, b"")).get_state())


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (aiohttp.ServerDisconnectedError(), NetworkConnectionError),
        (asyncio.TimeoutError(), NetworkTimeoutError),
    ],
)
def test_network_failures_keep_their_types(exc, expected) -> None:
    with pytest.raises(expected):
        asyncio.run(_client(exc).get_state())


# --- the poll -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_poll_keeps_the_time_lists_and_logs_them(make_coordinator, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger=COORDINATOR_LOGGER)
    coord = make_coordinator(_client((200, BODY)))

    await coord._async_update_data()

    assert coord.data.state["RemainingTime"] == [1, 30]
    assert coord.data.state["StartTime"] == [0, 0]
    assert coord.data.state["ElapsedTime"] == [0, 5]
    [line] = [r.getMessage() for r in caplog.records if "polled /State:" in r.getMessage()]
    assert '"RemainingTime": [1, 30]' in line
    assert _remaining(coord.data.state) == 90


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining", [b"[5]", b"[]"])
async def test_poll_with_an_odd_time_list_still_succeeds(make_coordinator, remaining) -> None:
    body = b'{"RemainingTime":' + remaining + b',"Status":5,"ProgramID":3}'
    coord = make_coordinator(_client((200, body)))

    await coord._async_update_data()

    assert coord.data.state["Status"] == 5
    assert coord.data.state["ProgramID"] == 3
    assert _remaining(coord.data.state) is None
    assert coord._consecutive_poll_failures == 0


@pytest.mark.asyncio
async def test_a_non_object_body_on_the_first_refresh_fails_it(make_coordinator) -> None:
    coord = make_coordinator(_client((200, b"[1, 30]")))

    with pytest.raises(UpdateFailed) as info:
        await coord._async_update_data()

    assert isinstance(info.value.__cause__, ParseError)
    assert coord._consecutive_poll_failures == 1


@pytest.mark.asyncio
async def test_a_non_object_body_later_is_a_tolerated_poll_failure(make_coordinator) -> None:
    coord = make_coordinator(_client((200, BODY), (200, b"[1, 30]")))
    first = await coord._async_update_data()

    assert await coord._async_update_data() is first
    assert coord._consecutive_poll_failures == 1
    assert coord.data.state["RemainingTime"] == [1, 30]


@pytest.mark.asyncio
async def test_a_push_repeating_the_polled_times_changes_nothing(make_coordinator, caplog) -> None:
    caplog.set_level(logging.INFO, logger=COORDINATOR_LOGGER)
    coord = make_coordinator(_client((200, BODY)))
    await coord._async_update_data()

    coord.apply_push(_push("/State/", {"RemainingTime": [1, 30], "StartTime": [0, 0], "ElapsedTime": [0, 5]}))

    assert any(
        "push merged 3 field(s) into /State; changed=[]" in r.getMessage() for r in caplog.records
    )


# --- pushes ---------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("supervision_ok", "mode"), [(True, "push:ready"), (False, "subs:ready")]
)
async def test_an_ident_push_is_ignored(make_coordinator, caplog, supervision_ok, mode) -> None:
    caplog.set_level(logging.DEBUG)
    coord = make_coordinator()
    coord.enrollment = EnrolledDevice(
        fab=FAB, host_ip="", route=FAB, supervision_ok=supervision_ok,
        subscriptions_ok=["/State/", "/Ident/"], enrolled_at=0.0,
    )
    ident_before = dict(coord.data.ident)
    notified = []
    unsub = coord.async_add_listener(lambda: notified.append(True))

    coord.apply_push(_push("/Ident/", {"DeviceName": "PushedName-7f3a", "Type": 7}))

    assert coord.data.ident == ident_before
    assert coord.push_count == 0
    assert coord.last_push_at is None
    assert notified == []
    assert coord.push_mode == mode
    assert "PushedName-7f3a" not in caplog.text
    unsub()
    coord._async_unsub_refresh()


@pytest.mark.asyncio
async def test_a_running_appliance_with_only_ident_pushes_polls_fast(make_coordinator) -> None:
    coord = make_coordinator()
    coord.enrollment = EnrolledDevice(
        fab=FAB, host_ip="", route=FAB, supervision_ok=True,
        subscriptions_ok=["/State/", "/Ident/"], enrolled_at=0.0,
    )
    coord._data.state = {"Status": 5}

    coord.apply_push(_push("/Ident/", {"DeviceName": "Dishwasher"}))
    coord._apply_adaptive_poll_interval()

    assert coord.update_interval.total_seconds() == POLL_ACTIVE_INTERVAL


@pytest.mark.asyncio
@pytest.mark.parametrize("resource", ["/State", "/State/", "/State/Light/", "/State/Status/"])
async def test_state_pushes_merge_and_count(make_coordinator, resource) -> None:
    coord = make_coordinator()
    notified = []
    unsub = coord.async_add_listener(lambda: notified.append(True))

    coord.apply_push(_push(resource, {"Light": 1}))

    assert coord.data.state == {"Status": 1, "Light": 1}
    assert coord.push_count == 1
    assert coord.last_push_at is not None
    assert notified == [True]
    unsub()
    coord._async_unsub_refresh()
