"""Status values (GLOBAL_DS_MAINSTATEEXTERN, Dop1.3) that hide stale programme data."""
import pytest

from custom_components.miele_lan.const import is_idle_state
from custom_components.miele_lan.enums import StateStatus
from custom_components.miele_lan.polling import (
    POLL_ACTIVE_INTERVAL,
    POLL_FALLBACK_INTERVAL,
    decide_poll_interval,
)


@pytest.mark.parametrize("status", [1, 2, 8, 10, 12, 144, 145, 255])
def test_idle(status: int) -> None:
    assert is_idle_state({"Status": status}) is True


@pytest.mark.parametrize("status", [3, 4, 5, 6, 7, 9, 11, 13, 14, 15, 146, 147])
def test_not_idle(status: int) -> None:
    assert is_idle_state({"Status": status}) is False


@pytest.mark.parametrize("state", [{}, {"Status": None}, {"Status": 0}])
def test_missing_or_reserved_status_is_idle(state: dict) -> None:
    assert is_idle_state(state) is True


def test_idle_appliance_without_push_keeps_the_slow_poll() -> None:
    interval = decide_poll_interval(is_push_active=False, is_idle=is_idle_state({"Status": 10}))
    assert interval == POLL_FALLBACK_INTERVAL


def test_reserved_status_without_push_keeps_the_slow_poll() -> None:
    interval = decide_poll_interval(is_push_active=False, is_idle=is_idle_state({"Status": 0}))
    assert interval == POLL_FALLBACK_INTERVAL


def test_running_appliance_without_push_polls_fast() -> None:
    interval = decide_poll_interval(is_push_active=False, is_idle=is_idle_state({"Status": 5}))
    assert interval == POLL_ACTIVE_INTERVAL


def test_default_and_locked_are_labelled() -> None:
    assert StateStatus[144] == "default"
    assert StateStatus[145] == "locked"
