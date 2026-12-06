"""Tests for power via DOP2 leaf 2/1586 (issue #16).

No HA runtime, no network — same stub pattern as
tests/test_write_user_request_errors.py / tests/test_process_action_controls.py.
Covers the wire payload, the wake-and-retry-then-fallback flow (switch-on
retries until a deadline, switch-off for two rounds), and the power
switch's wiring to the new client method.
"""

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from homeassistant.exceptions import HomeAssistantError

from custom_components.miele_lan import api
from custom_components.miele_lan.api import (
    MieleLanClient,
    build_appliance_state_payload,
    build_user_request_payload,
)
from custom_components.miele_lan.const import OPCODE_SWITCH_OFF, OPCODE_SWITCH_ON
from custom_components.miele_lan.switch import SWITCH_TYPES
from custom_components.miele_lan.transport import (
    NetworkConnectionError,
    NetworkTimeoutError,
    ResponseError,
)

DOP2_1586_RESOURCE = "/Devices/000000000000/DOP2/2/1586?idx1=0&idx2=0"
DOP2_1583_RESOURCE = "/Devices/000000000000/DOP2/2/1583?idx1=0&idx2=0"
STATE_RESOURCE = "/Devices/000000000000/State"


# --- builder -------------------------------------------------------------


def test_appliance_state_on_matches_hardware_capture() -> None:
    payload = build_appliance_state_payload(True)
    assert (
        payload.hex()
        == "000e000206320000000000010001040420202020202020202020202020202020"
    )
    assert len(payload) == 32


def test_appliance_state_off_matches_hardware_capture() -> None:
    payload = build_appliance_state_payload(False)
    assert (
        payload.hex()
        == "000e000206320000000000010001040120202020202020202020202020202020"
    )


# --- client flow -----------------------------------------------------------


class _QueuedRawClient:
    """Stub replacing the MieleTransport underneath MieleLanClient.

    Each queued entry is either a status code to succeed with, or an
    exception instance to raise, consumed in call order regardless of
    resource.
    """

    def __init__(self, responses: list[Any]) -> None:
        self.calls: list[tuple[str, str, object]] = []
        self._responses = list(responses)

    async def request(self, method, resource, *, body=None, allowed_status=(200,)):
        self.calls.append((method, resource, body))
        outcome = self._responses.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome, b""


def _run(coro):
    return asyncio.run(coro)


class _FakeClock:
    """Stands in for asyncio.sleep and api.time.monotonic.

    Each sleep is recorded and moves the clock on by `step` seconds; `jumps`
    adds extra seconds at the given sleep (1-based), so a test can reach the
    switch-on deadline without scripting dozens of rounds.
    """

    def __init__(self, step: float = 3.0, jumps: dict[int, float] | None = None) -> None:
        self.now = 0.0
        self.step = step
        self.jumps = jumps or {}
        self.sleeps: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += self.step + self.jumps.get(len(self.sleeps), 0.0)

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _FakeClock:
    fake = _FakeClock()
    monkeypatch.setattr("custom_components.miele_lan.api.asyncio.sleep", fake.sleep)
    monkeypatch.setattr(api, "time", SimpleNamespace(monotonic=fake.monotonic))
    return fake


def _500_rounds(count: int) -> list[Any]:
    """`count` wake-and-retry rounds whose retry answers 500 again."""
    return [entry for _ in range(count) for entry in (200, ResponseError(500, "still asleep"))]


def _set_power_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == api.__name__]


def test_success_on_first_try_no_wake_no_fallback(
    clock: _FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    stub = _QueuedRawClient([204])
    client = MieleLanClient(stub, route="000000000000")
    with caplog.at_level("DEBUG"):
        _run(client.set_power(True))
    assert [c[1] for c in stub.calls] == [DOP2_1586_RESOURCE]
    assert clock.sleeps == []
    assert "appliance-state write (2/1586, on=True) accepted with HTTP 204" in caplog.text


def test_500_then_wake_then_retry_204_no_fallback(
    clock: _FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    stub = _QueuedRawClient([ResponseError(500, "asleep"), 200, 204])
    client = MieleLanClient(stub, route="000000000000")
    with caplog.at_level("DEBUG"):
        _run(client.set_power(True))

    assert [c[1] for c in stub.calls] == [
        DOP2_1586_RESOURCE,
        STATE_RESOURCE,
        DOP2_1586_RESOURCE,
    ]
    assert clock.sleeps == [3]
    assert (
        "appliance-state write (2/1586, on=True) returned HTTP 500, waking "
        "appliance and retrying (round 1)" in caplog.text
    )
    assert (
        "appliance-state write (2/1586, on=True) accepted with HTTP 204 after "
        "wake and retry (round 1)" in caplog.text
    )


def test_500_then_wake_then_500_then_wake_then_204_no_fallback(
    clock: _FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    stub = _QueuedRawClient(
        [
            ResponseError(500, "asleep"),
            200,
            ResponseError(500, "still asleep"),
            200,
            204,
        ]
    )
    client = MieleLanClient(stub, route="000000000000")
    with caplog.at_level("DEBUG"):
        _run(client.set_power(True))

    assert [c[1] for c in stub.calls] == [
        DOP2_1586_RESOURCE,
        STATE_RESOURCE,
        DOP2_1586_RESOURCE,
        STATE_RESOURCE,
        DOP2_1586_RESOURCE,
    ]
    assert clock.sleeps == [3, 3]
    assert (
        "appliance-state write (2/1586, on=True) returned HTTP 500, waking "
        "appliance and retrying (round 2)" in caplog.text
    )
    assert (
        "appliance-state write (2/1586, on=True) accepted with HTTP 204 after "
        "wake and retry (round 2)" in caplog.text
    )


def test_on_keeps_retrying_past_round_2_within_the_deadline(
    clock: _FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    stub = _QueuedRawClient([ResponseError(500, "asleep"), *_500_rounds(3), 200, 204])
    client = MieleLanClient(stub, route="000000000000")
    with caplog.at_level("DEBUG"):
        _run(client.set_power(True))

    assert [c[1] for c in stub.calls] == [DOP2_1586_RESOURCE] + [
        STATE_RESOURCE,
        DOP2_1586_RESOURCE,
    ] * 4
    assert DOP2_1583_RESOURCE not in [c[1] for c in stub.calls]
    assert clock.sleeps == [3, 3, 3, 3]
    assert (
        "appliance-state write (2/1586, on=True) accepted with HTTP 204 after "
        "wake and retry (round 4)" in caplog.text
    )


def test_on_deadline_ends_the_retries_and_falls_back(
    clock: _FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    rounds = int(api.POWER_ON_DEADLINE_SECONDS // 3)
    stub = _QueuedRawClient([ResponseError(500, "asleep"), *_500_rounds(rounds), 204])
    client = MieleLanClient(stub, route="000000000000")
    with caplog.at_level("DEBUG"):
        _run(client.set_power(True))

    resources = [c[1] for c in stub.calls]
    assert resources == [DOP2_1586_RESOURCE] + [
        STATE_RESOURCE,
        DOP2_1586_RESOURCE,
    ] * rounds + [DOP2_1583_RESOURCE]
    assert stub.calls[-1][2] == build_user_request_payload(OPCODE_SWITCH_ON)
    assert clock.sleeps == [3] * rounds
    deadline_lines = [line for line in _set_power_lines(caplog) if "deadline" in line]
    assert deadline_lines == [
        "appliance-state write (2/1586, on=True) still answered HTTP 500 when "
        f"the 45s switch-on deadline ran out (45.0s elapsed, {rounds} rounds), "
        "falling back to GLOBAL_USER_REQ"
    ]


def test_on_round_started_before_the_deadline_finishes(clock: _FakeClock) -> None:
    clock.jumps = {2: api.POWER_ON_DEADLINE_SECONDS}
    stub = _QueuedRawClient([ResponseError(500, "asleep"), *_500_rounds(1), 200, 204])
    client = MieleLanClient(stub, route="000000000000")
    _run(client.set_power(True))

    assert [c[1] for c in stub.calls] == [DOP2_1586_RESOURCE] + [
        STATE_RESOURCE,
        DOP2_1586_RESOURCE,
    ] * 2
    assert clock.sleeps == [3, 3]


@pytest.mark.parametrize(
    "late_failure",
    [
        ResponseError(404, "not found"),
        ResponseError(403, "refused"),
        NetworkTimeoutError("timed out"),
        NetworkConnectionError("connection refused"),
    ],
    ids=["404", "403", "timeout", "connection"],
)
def test_on_late_retry_non_500_or_network_error_falls_back_at_once(
    clock: _FakeClock, caplog: pytest.LogCaptureFixture, late_failure: Exception
) -> None:
    stub = _QueuedRawClient(
        [ResponseError(500, "asleep"), *_500_rounds(3), 200, late_failure, 204]
    )
    client = MieleLanClient(stub, route="000000000000")
    with caplog.at_level("DEBUG"):
        _run(client.set_power(True))

    assert [c[1] for c in stub.calls] == [DOP2_1586_RESOURCE] + [
        STATE_RESOURCE,
        DOP2_1586_RESOURCE,
    ] * 4 + [DOP2_1583_RESOURCE]
    assert clock.sleeps == [3, 3, 3, 3]
    assert (
        "appliance-state write (2/1586, on=True) failed again after wake "
        f"(round 4, {late_failure}), falling back to GLOBAL_USER_REQ" in caplog.text
    )
    assert not any("deadline" in line for line in _set_power_lines(caplog))


def test_500_then_wake_then_500_then_wake_then_500_falls_back(
    clock: _FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    clock.jumps = {2: api.POWER_ON_DEADLINE_SECONDS}
    stub = _QueuedRawClient(
        [
            ResponseError(500, "asleep"),
            200,
            ResponseError(500, "still asleep"),
            200,
            ResponseError(500, "still asleep again"),
            204,
        ]
    )
    client = MieleLanClient(stub, route="000000000000")
    with caplog.at_level("DEBUG"):
        _run(client.set_power(True))

    assert [c[1] for c in stub.calls] == [
        DOP2_1586_RESOURCE,
        STATE_RESOURCE,
        DOP2_1586_RESOURCE,
        STATE_RESOURCE,
        DOP2_1586_RESOURCE,
        DOP2_1583_RESOURCE,
    ]
    assert clock.sleeps == [3, 3]
    assert (
        "appliance-state write (2/1586, on=True) still answered HTTP 500 when "
        "the 45s switch-on deadline ran out (51.0s elapsed, 2 rounds), falling "
        "back to GLOBAL_USER_REQ" in caplog.text
    )


def test_off_falls_back_after_round_2(
    clock: _FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    stub = _QueuedRawClient(
        [
            ResponseError(500, "asleep"),
            200,
            ResponseError(500, "still asleep"),
            200,
            ResponseError(500, "still asleep again"),
            204,
        ]
    )
    client = MieleLanClient(stub, route="000000000000")
    with caplog.at_level("DEBUG"):
        _run(client.set_power(False))

    assert [c[1] for c in stub.calls] == [
        DOP2_1586_RESOURCE,
        STATE_RESOURCE,
        DOP2_1586_RESOURCE,
        STATE_RESOURCE,
        DOP2_1586_RESOURCE,
        DOP2_1583_RESOURCE,
    ]
    assert stub.calls[-1][2] == build_user_request_payload(OPCODE_SWITCH_OFF)
    assert clock.sleeps == [3, 3]
    assert (
        "appliance-state write (2/1586, on=False) returned HTTP 500, waking "
        "appliance and retrying (round 1/2)" in caplog.text
    )
    assert (
        "appliance-state write (2/1586, on=False) returned HTTP 500, waking "
        "appliance and retrying (round 2/2)" in caplog.text
    )
    assert (
        "appliance-state write (2/1586, on=False) failed again after wake "
        "(round 2/2, HTTP error 500: still asleep again), falling back to "
        "GLOBAL_USER_REQ" in caplog.text
    )


def test_off_makes_no_third_round_while_time_stands_still(
    clock: _FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    clock.step = 0.0
    stub = _QueuedRawClient(
        [ResponseError(500, "asleep"), *_500_rounds(5), 204]
    )
    client = MieleLanClient(stub, route="000000000000")
    with caplog.at_level("DEBUG"):
        _run(client.set_power(False))

    assert [c[1] for c in stub.calls] == [
        DOP2_1586_RESOURCE,
        STATE_RESOURCE,
        DOP2_1586_RESOURCE,
        STATE_RESOURCE,
        DOP2_1586_RESOURCE,
        DOP2_1583_RESOURCE,
    ]
    assert clock.sleeps == [3, 3]
    assert "round 3" not in caplog.text
    assert not any("deadline" in line for line in _set_power_lines(caplog))


def test_off_success_in_round_2_logs_round_of_2(
    clock: _FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    stub = _QueuedRawClient([ResponseError(500, "asleep"), *_500_rounds(1), 200, 204])
    client = MieleLanClient(stub, route="000000000000")
    with caplog.at_level("DEBUG"):
        _run(client.set_power(False))

    assert clock.sleeps == [3, 3]
    assert (
        "appliance-state write (2/1586, on=False) accepted with HTTP 204 after "
        "wake and retry (round 2/2)" in caplog.text
    )


@pytest.mark.parametrize("on", [True, False])
def test_404_on_first_try_no_wake_falls_back(
    clock: _FakeClock, caplog: pytest.LogCaptureFixture, on: bool
) -> None:
    stub = _QueuedRawClient([ResponseError(404, "not found"), 204])
    client = MieleLanClient(stub, route="000000000000")
    with caplog.at_level("DEBUG"):
        _run(client.set_power(on))

    assert [c[1] for c in stub.calls] == [DOP2_1586_RESOURCE, DOP2_1583_RESOURCE]
    assert clock.sleeps == []
    assert (
        f"appliance-state write (2/1586, on={on}) returned HTTP 404, falling "
        "back to GLOBAL_USER_REQ" in caplog.text
    )


@pytest.mark.parametrize("on", [True, False])
def test_network_timeout_on_first_try_falls_back(
    clock: _FakeClock, caplog: pytest.LogCaptureFixture, on: bool
) -> None:
    stub = _QueuedRawClient([NetworkTimeoutError("timed out"), 204])
    client = MieleLanClient(stub, route="000000000000")
    with caplog.at_level("DEBUG"):
        _run(client.set_power(on))

    assert [c[1] for c in stub.calls] == [DOP2_1586_RESOURCE, DOP2_1583_RESOURCE]
    assert clock.sleeps == []
    assert (
        f"appliance-state write (2/1586, on={on}) failed (timed out), falling "
        "back to GLOBAL_USER_REQ" in caplog.text
    )


def test_both_paths_fail_raises_mapped_error(clock: _FakeClock) -> None:
    clock.jumps = {2: api.POWER_ON_DEADLINE_SECONDS}
    stub = _QueuedRawClient(
        [
            ResponseError(500, "asleep"),
            200,
            ResponseError(500, "still asleep"),
            200,
            ResponseError(500, "still asleep again"),
            ResponseError(500, "fallback also fails"),
        ]
    )
    client = MieleLanClient(stub, route="000000000000")
    with pytest.raises(HomeAssistantError) as exc_info:
        _run(client.set_power(True))
    assert "500" in str(exc_info.value)
    assert stub.calls[-1][1] == DOP2_1583_RESOURCE


def test_network_failure_on_fallback_surfaces_readable_error(clock: _FakeClock) -> None:
    stub = _QueuedRawClient(
        [NetworkTimeoutError("timed out"), NetworkTimeoutError("timed out again")]
    )
    client = MieleLanClient(stub, route="000000000000")
    with pytest.raises(HomeAssistantError) as exc_info:
        _run(client.set_power(True))
    assert str(exc_info.value) == "The appliance did not respond to the command (timeout)."
    assert [c[1] for c in stub.calls] == [DOP2_1586_RESOURCE, DOP2_1583_RESOURCE]


def test_network_failure_on_fallback_after_the_deadline_surfaces_readable_error(
    clock: _FakeClock,
) -> None:
    clock.jumps = {1: api.POWER_ON_DEADLINE_SECONDS}
    stub = _QueuedRawClient(
        [
            ResponseError(500, "asleep"),
            200,
            ResponseError(500, "still asleep"),
            NetworkTimeoutError("timed out"),
        ]
    )
    client = MieleLanClient(stub, route="000000000000")
    with pytest.raises(HomeAssistantError) as exc_info:
        _run(client.set_power(True))
    assert str(exc_info.value) == "The appliance did not respond to the command (timeout)."
    assert stub.calls[-1][1] == DOP2_1583_RESOURCE


def test_wake_network_timeout_still_retries_then_succeeds(clock: _FakeClock) -> None:
    """wake() routes through the real _put_state, which now converts a
    NetworkTimeoutError into a HomeAssistantError — set_power's wake catch
    must still swallow that and continue the retry flow across both rounds.
    """
    stub = _QueuedRawClient(
        [
            ResponseError(500, "asleep"),
            NetworkTimeoutError("wake timed out"),
            ResponseError(500, "still asleep"),
            NetworkTimeoutError("wake timed out again"),
            204,
        ]
    )
    client = MieleLanClient(stub, route="000000000000")
    _run(client.set_power(True))

    assert [c[1] for c in stub.calls] == [
        DOP2_1586_RESOURCE,
        STATE_RESOURCE,
        DOP2_1586_RESOURCE,
        STATE_RESOURCE,
        DOP2_1586_RESOURCE,
    ]
    assert clock.sleeps == [3, 3]


def test_wake_raising_in_both_rounds_still_falls_back(clock: _FakeClock) -> None:
    clock.jumps = {2: api.POWER_ON_DEADLINE_SECONDS}
    stub = _QueuedRawClient(
        [
            ResponseError(500, "asleep"),
            ResponseError(500, "wake 1 also fails"),
            ResponseError(500, "retry 1 still fails"),
            ResponseError(500, "wake 2 also fails"),
            ResponseError(500, "retry 2 still fails"),
            204,
        ]
    )
    client = MieleLanClient(stub, route="000000000000")
    _run(client.set_power(True))

    assert [c[1] for c in stub.calls] == [
        DOP2_1586_RESOURCE,
        STATE_RESOURCE,
        DOP2_1586_RESOURCE,
        STATE_RESOURCE,
        DOP2_1586_RESOURCE,
        DOP2_1583_RESOURCE,
    ]
    assert clock.sleeps == [3, 3]


@pytest.mark.parametrize(
    "wake_failure",
    [
        ResponseError(403, "wake refused"),
        ResponseError(500, "wake failed"),
        NetworkTimeoutError("wake timed out"),
    ],
    ids=["403", "500", "timeout"],
)
def test_wake_failure_in_a_late_round_still_sleeps_and_retries(
    clock: _FakeClock, wake_failure: Exception
) -> None:
    stub = _QueuedRawClient(
        [ResponseError(500, "asleep"), *_500_rounds(3), wake_failure, 204]
    )
    client = MieleLanClient(stub, route="000000000000")
    _run(client.set_power(True))

    assert [c[1] for c in stub.calls] == [DOP2_1586_RESOURCE] + [
        STATE_RESOURCE,
        DOP2_1586_RESOURCE,
    ] * 4
    assert clock.sleeps == [3, 3, 3, 3]


@pytest.mark.parametrize("on", [True, False])
def test_every_set_power_line_carries_the_prefix(
    clock: _FakeClock, caplog: pytest.LogCaptureFixture, on: bool
) -> None:
    clock.jumps = {3: api.POWER_ON_DEADLINE_SECONDS}
    stub = _QueuedRawClient([ResponseError(500, "asleep"), *_500_rounds(5), 204])
    client = MieleLanClient(stub, route="000000000000")
    with caplog.at_level("DEBUG"):
        _run(client.set_power(on))

    lines = _set_power_lines(caplog)
    assert lines
    assert all(
        line.startswith(f"appliance-state write (2/1586, on={on})") for line in lines
    )


# --- switch wiring -----------------------------------------------------------


def test_power_switch_turn_on_calls_set_power_true() -> None:
    calls: list[bool] = []

    class _FakeClient:
        async def set_power(self, on: bool) -> None:
            calls.append(on)

    description = SWITCH_TYPES[0].description
    assert description.key == "power"
    _run(description.turn_on_fn(_FakeClient()))
    assert calls == [True]


def test_power_switch_turn_off_calls_set_power_false() -> None:
    calls: list[bool] = []

    class _FakeClient:
        async def set_power(self, on: bool) -> None:
            calls.append(on)

    description = SWITCH_TYPES[0].description
    _run(description.turn_off_fn(_FakeClient()))
    assert calls == [False]
