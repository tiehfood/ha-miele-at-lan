"""Oven stop: answering the Continue / Cancel question, as the app's Stop does.

An H7264B (EK037, FW 04.05) with a 10 min duration set took user request 55,
went to Status 6 and asked Continue or Cancel on its display; unanswered, it
went back to Status 5 with the full duration after 15-20 s (#61). The app's
Stop quick action (StopProgramHelper, forceStop) answers queries 2, 8 and 10
from 1/131 with option 12 on 2/138 until the oven reports 2 or 7.
"""
import asyncio
import logging
import struct
from types import SimpleNamespace

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.miele_lan import api as api_mod
from custom_components.miele_lan.api import (
    DopWritesBlockedError,
    MieleLanClient,
    build_notification_acknowledge_payload,
    build_user_request_payload,
)
from custom_components.miele_lan.const import (
    GENTLE_STOP_REQUESTS,
    OPCODE_STOP,
    OVEN_STOP_WATCH_DEADLINE,
    OVEN_STOP_WATCH_FIRST_DELAY,
    OVEN_STOP_WATCH_INTERVAL,
    PROCESS_ACTION_STOP,
)
from custom_components.miele_lan.dop2 import Notifications, parse_notifications
from custom_components.miele_lan.transport import (
    NetworkConnectionError,
    NetworkTimeoutError,
    ResponseError,
)
from tests.support import ScriptedTransport

FAB = "000000000000"
CONTEXT = f"/Devices/{FAB}/DOP2/1/1585?idx1=0&idx2=0"
USER_REQUEST = f"/Devices/{FAB}/DOP2/2/1583?idx1=0&idx2=0"
STATE = f"/Devices/{FAB}/State"
QUERIES = f"/Devices/{FAB}/DOP2/1/131?idx1=0&idx2=0"
ACK = f"/Devices/{FAB}/DOP2/2/138?idx1=0&idx2=0"
RUNNING = {"Status": 5}
H7264B_OFFERED = [19, 13, 2, 55, 112, 1]
ACK_2 = bytes.fromhex(
    "00240002008a00000000000500010700000002070000000308000000000004070002000504" "0c"
)


class _Clock:
    """Stands in for asyncio.sleep and api.time.monotonic: a sleep moves the
    clock on by exactly what was asked."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def monotonic(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr("custom_components.miele_lan.api.asyncio.sleep", fake.sleep)
    monkeypatch.setattr(api_mod, "time", SimpleNamespace(monotonic=fake.monotonic))
    return fake


def _run(coro):
    return asyncio.run(coro)


def _device_context(requests: list[int], slots: int = 20) -> bytes:
    values = requests + [0] * (slots - len(requests))
    body = struct.pack(">HHHHH", 1, 1585, 0, 0, 1)
    body += struct.pack(">HBH", 9, 0x17, len(values))
    body += struct.pack(f">{len(values)}H", *values)
    return struct.pack(">H", len(body)) + body


def _state(status: int) -> tuple[int, bytes]:
    return 200, b'{"Status": %d}' % status


def _show(query_ids: list[int], unit: int = 1, options: tuple[int, ...] = (3, 12)) -> bytes:
    """GLOBAL_NTFCTN_Show: one empty info slot, one empty error slot and one
    query slot per id (1 Id E16, 2 ParameterArray AU64, 3 AckOptions AE8)."""
    info = (
        bytes.fromhex("0004")
        + bytes.fromhex("0001070000")
        + bytes.fromhex("00021b00010000000000000000")
        + bytes.fromhex("000314000100")
        + bytes.fromhex("000420000100")
    )
    error = bytes.fromhex("0002" "00010800000000" "000214000100")
    queries = b"".join(
        bytes.fromhex("0003")
        + bytes.fromhex("000107") + struct.pack(">H", query_id)
        + bytes.fromhex("00021b0001") + struct.pack(">Q", 0)
        + bytes.fromhex("000314") + struct.pack(">H", len(options)) + bytes(options)
        for query_id in query_ids
    )
    body = (
        bytes.fromhex("0001210001") + info
        + bytes.fromhex("0003210001") + error
        + bytes.fromhex("000421") + struct.pack(">H", len(query_ids)) + queries
    )
    payload = struct.pack(">HHHHH", unit, 131, 0, 0, 3) + body
    return struct.pack(">H", len(payload)) + payload


def _stop(stub: ScriptedTransport, state=RUNNING) -> None:
    _run(MieleLanClient(stub, route=FAB).stop_program(state))


def _requests(stub: ScriptedTransport) -> list[tuple[str, str]]:
    return [(c.method, c.resource) for c in stub.calls]


class _Oven:
    """Answers by resource: /State and 1/131 from per-round lists (the last
    entry repeats), everything else accepted."""

    def __init__(self, states: list, queries: list, ack=(204, b"")) -> None:
        self.states = states
        self.queries = queries
        self.ack = ack

    def __call__(self, method: str, resource: str, body, **kwargs):
        if resource == CONTEXT:
            return 200, _device_context(H7264B_OFFERED)
        if resource == STATE:
            return self.states.pop(0) if len(self.states) > 1 else self.states[0]
        if resource == QUERIES:
            return self.queries.pop(0) if len(self.queries) > 1 else self.queries[0]
        if resource == ACK:
            return self.ack
        return 204, b""


def _acks(stub: ScriptedTransport) -> list[bytes]:
    return [c.body for c in stub.calls if c.resource == ACK]


# --- 2/138 payload ------------------------------------------------------------

def test_acknowledge_payload_is_pinned() -> None:
    payload = build_notification_acknowledge_payload(2, 12)
    assert payload == ACK_2
    assert len(payload) == 38
    assert struct.unpack_from(">HHH", payload) == (36, 2, 138)


# --- 1/131 queries --------------------------------------------------------------

def test_query_ids_keep_order_and_skip_empty_slots() -> None:
    parsed = parse_notifications(_show([0, 8, 0, 2]))
    assert parsed == Notifications(query_ids=(8, 2))


@pytest.mark.parametrize("unit", [1, 2])
def test_both_units_parse(unit: int) -> None:
    assert parse_notifications(_show([10], unit=unit)).query_ids == (10,)


@pytest.mark.parametrize(
    "payload",
    [
        _show([2], unit=3),
        _show([2])[:4] + struct.pack(">H", 132) + _show([2])[6:],
    ],
)
def test_other_units_and_leaves_are_not_notifications(payload: bytes) -> None:
    assert parse_notifications(payload) is None


def test_query_ids_default_to_empty() -> None:
    assert Notifications().query_ids == ()


# --- the watch after the stop request -------------------------------------------

def test_query_is_answered_and_watch_stops_once_ended() -> None:
    stub = ScriptedTransport(
        [
            (200, _device_context(H7264B_OFFERED)),
            (204, b""),
            _state(6),
            (200, _show([2])),
            (204, b""),
            _state(2),
        ]
    )
    _stop(stub)
    assert _requests(stub) == [
        ("GET", CONTEXT),
        ("PUT", USER_REQUEST),
        ("GET", STATE),
        ("GET", QUERIES),
        ("PUT", ACK),
        ("GET", STATE),
    ]
    assert stub.calls[1].body == build_user_request_payload(55)
    assert stub.calls[4].body == ACK_2


@pytest.mark.parametrize("status", [2, 7])
def test_programme_ending_at_once_costs_one_state_read(status: int, clock: _Clock) -> None:
    stub = ScriptedTransport(
        [(200, _device_context(H7264B_OFFERED)), (204, b""), _state(status)]
    )
    _stop(stub)
    assert _requests(stub) == [("GET", CONTEXT), ("PUT", USER_REQUEST), ("GET", STATE)]
    assert clock.sleeps == [OVEN_STOP_WATCH_FIRST_DELAY]


@pytest.mark.parametrize(
    "answer",
    [
        _state(1),
        _state(3),
        _state(0),
        (200, b"{}"),
        (200, b'{"Status": null}'),
        (200, b'{"Status": "5"}'),
        (200, b""),
        (200, b"not json"),
        (200, b"[5]"),
        ResponseError(500, "busy"),
        NetworkTimeoutError("timeout"),
        NetworkConnectionError("refused"),
    ],
)
def test_anything_but_a_running_status_ends_the_watch(answer) -> None:
    stub = ScriptedTransport([(200, _device_context(H7264B_OFFERED)), (204, b""), answer])
    _stop(stub)
    assert _requests(stub) == [("GET", CONTEXT), ("PUT", USER_REQUEST), ("GET", STATE)]


@pytest.mark.parametrize("status", [4, 5, 6])
def test_running_statuses_keep_watching(status: int) -> None:
    stub = ScriptedTransport(
        [
            (200, _device_context(H7264B_OFFERED)),
            (204, b""),
            _state(status),
            (200, _show([])),
            _state(2),
        ]
    )
    _stop(stub)
    assert [c.resource for c in stub.calls][2:] == [STATE, QUERIES, STATE]


@pytest.mark.parametrize("queries", [[], [5], [1, 3, 9]])
def test_no_abort_query_means_no_ack_until_the_deadline(queries, clock: _Clock) -> None:
    stub = ScriptedTransport(_Oven(states=[_state(6)], queries=[(200, _show(queries))]))
    _stop(stub)
    assert _acks(stub) == []
    rounds = 1 + int((OVEN_STOP_WATCH_DEADLINE - OVEN_STOP_WATCH_FIRST_DELAY) // OVEN_STOP_WATCH_INTERVAL)
    assert clock.sleeps == [OVEN_STOP_WATCH_FIRST_DELAY] + [OVEN_STOP_WATCH_INTERVAL] * (rounds - 1)
    assert stub.resources.count(STATE) == stub.resources.count(QUERIES) == rounds
    assert clock.now <= OVEN_STOP_WATCH_DEADLINE


def test_round_count_follows_the_constants(monkeypatch, clock: _Clock) -> None:
    monkeypatch.setattr(api_mod, "OVEN_STOP_WATCH_DEADLINE", 4.0)
    stub = ScriptedTransport(_Oven(states=[_state(5)], queries=[(200, _show([]))]))
    _stop(stub)
    assert clock.sleeps == [1.0, 2.0]
    assert stub.resources.count(STATE) == 2


def test_each_abort_query_is_answered_once() -> None:
    stub = ScriptedTransport(
        _Oven(
            states=[_state(6), _state(6), _state(6), _state(6), _state(2)],
            queries=[(200, _show([2])), (200, _show([2])), (200, _show([8, 2])), (200, _show([]))],
        )
    )
    _stop(stub)
    assert _acks(stub) == [
        build_notification_acknowledge_payload(2, 12),
        build_notification_acknowledge_payload(8, 12),
    ]
    assert stub.resources.count(QUERIES) == 4


def test_only_queries_2_8_and_10_are_answered() -> None:
    stub = ScriptedTransport(
        _Oven(states=[_state(6), _state(2)], queries=[(200, _show([5, 10, 3, 2]))])
    )
    _stop(stub)
    assert _acks(stub) == [
        build_notification_acknowledge_payload(10, 12),
        build_notification_acknowledge_payload(2, 12),
    ]


@pytest.mark.parametrize(
    "failure",
    [
        ResponseError(403, "refused"),
        ResponseError(404, "no leaf"),
        NetworkTimeoutError("timeout"),
        NetworkConnectionError("refused"),
    ],
)
def test_unavailable_queries_are_given_up_for_the_press(failure) -> None:
    stub = ScriptedTransport(_Oven(states=[_state(6)], queries=[failure]))
    _stop(stub)
    assert stub.resources.count(QUERIES) == 1
    assert _acks(stub) == []


@pytest.mark.parametrize("second", [ResponseError(500, "busy"), (200, b"")])
def test_queries_are_read_at_most_twice_after_500s(second) -> None:
    stub = ScriptedTransport(
        _Oven(states=[_state(6)], queries=[ResponseError(500, "busy"), second, (200, _show([2]))])
    )
    _stop(stub)
    assert stub.resources.count(QUERIES) == 2
    assert _acks(stub) == []


def test_one_500_is_retried_and_the_query_then_answered() -> None:
    stub = ScriptedTransport(
        _Oven(
            states=[_state(6), _state(6), _state(2)],
            queries=[ResponseError(500, "busy"), (200, _show([2]))],
        )
    )
    _stop(stub)
    assert _acks(stub) == [ACK_2]


@pytest.mark.parametrize("status", [403, 404, 500])
def test_refused_ack_is_reported_without_a_fallback(status: int) -> None:
    stub = ScriptedTransport(
        _Oven(states=[_state(6)], queries=[(200, _show([2]))], ack=ResponseError(status, "no"))
    )
    with pytest.raises(HomeAssistantError) as exc_info:
        _stop(stub)
    assert not isinstance(exc_info.value, DopWritesBlockedError)
    assert str(exc_info.value) == (
        "The oven took the stop request but not the answer to its cancel question "
        f"(HTTP {status}). Cancel the programme at the oven."
    )
    assert ("PUT", STATE) not in _requests(stub)
    assert _requests(stub)[-1] == ("PUT", ACK)
    assert stub.calls[1].body == build_user_request_payload(55)


# --- paths without a watch --------------------------------------------------------

@pytest.mark.parametrize("state", [None, {"Status": 3}, {"Status": 6}])
def test_not_started_sends_one_write_and_reads_nothing(state) -> None:
    stub = ScriptedTransport([(204, b"")])
    _stop(stub, state)
    assert stub.calls == [("PUT", USER_REQUEST, build_user_request_payload(OPCODE_STOP))]


def test_process_action_fallback_is_not_watched() -> None:
    stub = ScriptedTransport(
        [
            (200, _device_context(H7264B_OFFERED)),
            ResponseError(404, "no dop2"),
            (200, b'[{"Success":{"ProcessAction":2}}]'),
        ]
    )
    _stop(stub)
    assert _requests(stub) == [("GET", CONTEXT), ("PUT", USER_REQUEST), ("PUT", STATE)]
    assert stub.calls[2].body == {"ProcessAction": PROCESS_ACTION_STOP}


# --- user request 112 ------------------------------------------------------------

@pytest.mark.parametrize(
    "offered,expected",
    [([112, 19, 2], OPCODE_STOP), ([112, 57, 55], 55), ([112], OPCODE_STOP)],
)
def test_112_is_never_sent(offered, expected) -> None:
    def oven(method, resource, body, **kwargs):
        if resource == CONTEXT:
            return 200, _device_context(offered)
        if resource == STATE:
            return _state(6)
        if resource == QUERIES:
            return 200, _show([2])
        return 204, b""

    stub = ScriptedTransport(oven)
    _stop(stub)
    sent = [c.body for c in stub.calls if c.resource == USER_REQUEST]
    assert sent == [build_user_request_payload(expected)]
    allowed = {build_user_request_payload(r) for r in (*GENTLE_STOP_REQUESTS, OPCODE_STOP)}
    assert set(sent) <= allowed
    assert build_user_request_payload(112) not in [c.body for c in stub.calls]


# --- log ------------------------------------------------------------------------------

def _watch_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("Oven stop watch")]


def test_log_shows_queries_and_the_ack(caplog) -> None:
    stub = ScriptedTransport(_Oven(states=[_state(6), _state(2)], queries=[(200, _show([2]))]))
    with caplog.at_level(logging.DEBUG, logger="custom_components.miele_lan.api"):
        _stop(stub)
    assert _watch_lines(caplog) == [
        "Oven stop watch round 1: Status 6, queries [2], ack query 2 option 12 accepted",
        "Oven stop watch round 2: Status 2, queries not read, ack none",
        "Oven stop watch: programme ended after round 2, acknowledged [2]",
    ]


def test_log_shows_a_read_failure_and_the_outcome(caplog) -> None:
    stub = ScriptedTransport(
        _Oven(states=[_state(6)], queries=[ResponseError(404, "no leaf")])
    )
    with caplog.at_level(logging.DEBUG, logger="custom_components.miele_lan.api"):
        _stop(stub)
    first, last = _watch_lines(caplog)
    assert first.startswith("Oven stop watch round 1: Status 6, queries 1/131 read failed:")
    assert last == "Oven stop watch: 1/131 unavailable after round 1, acknowledged []"


def test_log_shows_the_window_running_out(caplog) -> None:
    stub = ScriptedTransport(_Oven(states=[_state(5)], queries=[(200, _show([]))]))
    with caplog.at_level(logging.DEBUG, logger="custom_components.miele_lan.api"):
        _stop(stub)
    assert _watch_lines(caplog)[-1].startswith("Oven stop watch: window ran out after round 6")


def test_log_shows_a_refused_ack(caplog) -> None:
    stub = ScriptedTransport(
        _Oven(states=[_state(6)], queries=[(200, _show([2]))], ack=ResponseError(500, "no"))
    )
    with caplog.at_level(logging.DEBUG, logger="custom_components.miele_lan.api"), pytest.raises(
        HomeAssistantError
    ):
        _stop(stub)
    [line] = _watch_lines(caplog)
    assert line.startswith("Oven stop watch round 1: Status 6, queries [2], ack query 2 option 12 not taken (HTTP 500)")
