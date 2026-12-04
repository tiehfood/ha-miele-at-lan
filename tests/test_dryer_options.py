"""Dryer drying step and extras: read from DOP2 2/1574, written through 2/1577.

Fixtures are a TWH780WP's reads (XKM EK057S, FW 09.14) with Cottons chosen
in the app. hand_iron: drying step hand iron (4), no extra. drycare: extra
dry (64) chosen with DryCare 40 (slot 10) on, which the dryer narrowed to
normal (16). Writing extra dry over hand iron and switching DryCare 40 on
and off through 2/1577 were each answered 204 and taken over by the dryer.
"""
import asyncio
import json
import re
import struct
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import HomeAssistantError

import custom_components.miele_lan.coordinator as coordinator_mod
from custom_components.miele_lan.api import MieleLanClient, build_dryer_option_payload
from custom_components.miele_lan.const import (
    DRYER_EXTRA_SLOTS,
    DRYING_STEP_BITS,
    MieleAppliance,
)
from custom_components.miele_lan.coordinator import PROGRAM_LIST_MAX_MISSES
from custom_components.miele_lan.dop2 import DryerOptions, _walk_fields, parse_dryer_options
from custom_components.miele_lan.select import MieleLanDryingStepSelect
from custom_components.miele_lan.switch import MieleLanDryerExtraSwitch

FIXTURES = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).parents[1] / "custom_components/miele_lan"
FAB = "000000000000"
OPTIONS_URL = f"/Devices/{FAB}/DOP2/2/1574?idx1=0&idx2=0"
SELECT_URL = f"/Devices/{FAB}/DOP2/2/1577?idx1=0&idx2=0"


def _hex(name: str) -> bytes:
    return bytes.fromhex(re.sub(r"[^0-9a-fA-F]", "", (FIXTURES / name).read_text()))


OPTIONS_HAND_IRON = _hex("twh780wp_dop2_1574_cottons_hand_iron.hex")
OPTIONS_DRYCARE = _hex("twh780wp_dop2_1574_cottons_drycare.hex")
SELECT_HAND_IRON = _hex("twh780wp_dop2_1577_cottons_hand_iron.hex")
SELECT_DRYCARE = _hex("twh780wp_dop2_1577_cottons_extra_dry_drycare.hex")


def _params(payload: bytes) -> dict[int, Any]:
    root, _ = _walk_fields(payload, 12, struct.unpack_from(">H", payload, 10)[0])
    return root


# --- 2/1574 parser ------------------------------------------------------------

def test_cottons_hand_iron_options() -> None:
    assert parse_dryer_options(OPTIONS_HAND_IRON) == DryerOptions(
        drying_steps=4 | 16 | 64 | 512, drying_step=4, extras={10: False}
    )


def test_drycare_narrows_the_steps_and_the_step_in_use() -> None:
    assert parse_dryer_options(OPTIONS_DRYCARE) == DryerOptions(
        drying_steps=4 | 16, drying_step=16, extras={10: True}
    )


@pytest.mark.parametrize("payload", [b"", b"\x00" * 11, SELECT_HAND_IRON, _hex("twh780wp_dop2_1584.hex")])
def test_other_payloads_give_no_options(payload: bytes) -> None:
    assert parse_dryer_options(payload) is None


# --- 2/1577 write -------------------------------------------------------------

def test_drying_step_write_changes_only_the_step() -> None:
    payload = build_dryer_option_payload(SELECT_HAND_IRON, drying_step=64)
    root = _params(payload)
    assert root[3] == (0x04, 2)
    assert root[5][1][3] == (0x05, 64)
    changed = [i for i, (a, b) in enumerate(zip(SELECT_HAND_IRON, payload)) if a != b]
    assert len(payload) == len(SELECT_HAND_IRON) and len(changed) == 1


@pytest.mark.parametrize("on", [True, False])
def test_extra_write_switches_only_its_slot(on: bool) -> None:
    current = SELECT_HAND_IRON if on else SELECT_DRYCARE
    payload = build_dryer_option_payload(current, extra=(10, on))
    extras = _params(payload)[5][1][6][1]
    assert extras[10] == (0x01, on)
    assert [slot for slot, (_, v) in extras.items() if v] == ([10] if on else [])
    assert _params(payload)[5][1][3] == _params(current)[5][1][3]


def test_option_write_marks_a_fresh_selection_as_parameter() -> None:
    """After a programme select (SelectionType 0) the app leaves 2 there."""
    fresh = bytearray(SELECT_HAND_IRON)
    fresh[20] = 0
    assert _params(bytes(fresh))[3] == (0x04, 0)
    assert _params(build_dryer_option_payload(bytes(fresh), drying_step=16))[3] == (0x04, 2)


@pytest.mark.parametrize(
    "kwargs",
    [{"drying_step": 0}, {"drying_step": 20}, {"drying_step": 1 << 16}, {"extra": (13, True)}],
)
def test_impossible_writes_are_refused(kwargs) -> None:
    with pytest.raises(ValueError):
        build_dryer_option_payload(SELECT_HAND_IRON, **kwargs)


def test_dishwasher_selection_has_no_drying_step() -> None:
    with pytest.raises(ValueError):
        build_dryer_option_payload(_hex("g7655_dop2_1577_intensive.hex"), drying_step=64)


class _Raw:
    def __init__(self, answers: list[Any]) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, str, Any]] = []

    async def _request_bytes(self, method: str, resource: str, **kwargs: Any):
        self.calls.append((method, resource, kwargs.get("body")))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_client_reads_then_writes_the_selection() -> None:
    raw = _Raw([(200, SELECT_HAND_IRON), (204, b"")])
    asyncio.run(MieleLanClient(raw, route=FAB).set_dryer_option(drying_step=64))
    assert [(m, r) for m, r, _ in raw.calls] == [("GET", SELECT_URL), ("PUT", SELECT_URL)]
    assert raw.calls[1][2] == build_dryer_option_payload(SELECT_HAND_IRON, drying_step=64)


# --- coordinator --------------------------------------------------------------

def _coordinator(
    answers: list[Any],
    status: int | None = 3,
    device_type=MieleAppliance.TUMBLE_DRYER,
    protocol: int = 4,
    answered: bool = True,
):
    coord = coordinator_mod.MieleLanCoordinator.__new__(coordinator_mod.MieleLanCoordinator)
    coord.client = SimpleNamespace(raw=_Raw(answers))
    coord.fab = FAB
    coord._data = coordinator_mod.MieleLanData()
    coord._data.ident = {"device_type": int(device_type), "protocol_version": protocol}
    coord._data.state = {"Status": status}
    coord._device_context_answered = answered
    coord._dryer_options_misses = 0
    coord._dryer_options_answered = False
    return coord


@pytest.mark.parametrize("status", [2, 3])
def test_reads_the_options_while_a_programme_can_be_chosen(status: int) -> None:
    coord = _coordinator([(200, OPTIONS_HAND_IRON)], status=status)
    asyncio.run(coord._maybe_refresh_dryer_options())
    assert [r for _, r, _ in coord.client.raw.calls] == [OPTIONS_URL]
    assert coord._data.dryer_options == parse_dryer_options(OPTIONS_HAND_IRON)


def test_reads_again_on_every_poll() -> None:
    coord = _coordinator([(200, OPTIONS_HAND_IRON), (200, OPTIONS_DRYCARE)])
    asyncio.run(coord._maybe_refresh_dryer_options())
    asyncio.run(coord._maybe_refresh_dryer_options())
    assert coord._data.dryer_options.drying_step == 16


@pytest.mark.parametrize("status", [4, 5, 6])
def test_keeps_the_options_while_waiting_running_or_paused(status: int) -> None:
    coord = _coordinator([], status=status)
    coord._data.dryer_options = parse_dryer_options(OPTIONS_HAND_IRON)
    asyncio.run(coord._maybe_refresh_dryer_options())
    assert coord.client.raw.calls == []
    assert coord._data.dryer_options is not None


@pytest.mark.parametrize("status", [1, 7, 0, None])
def test_clears_the_options_otherwise(status) -> None:
    coord = _coordinator([], status=status)
    coord._data.dryer_options = parse_dryer_options(OPTIONS_HAND_IRON)
    asyncio.run(coord._maybe_refresh_dryer_options())
    assert coord.client.raw.calls == []
    assert coord._data.dryer_options is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"device_type": MieleAppliance.WASHING_MACHINE},
        {"device_type": MieleAppliance.DISHWASHER},
        {"protocol": 2},
        {"answered": False},
    ],
)
def test_other_appliances_are_not_read(kwargs) -> None:
    coord = _coordinator([], **kwargs)
    asyncio.run(coord._maybe_refresh_dryer_options())
    assert coord.client.raw.calls == []


@pytest.mark.parametrize("status", [403, 404])
def test_unsupported_leaf_stops_the_reads(status: int) -> None:
    coord = _coordinator([(status, b"")])
    asyncio.run(coord._maybe_refresh_dryer_options())
    asyncio.run(coord._maybe_refresh_dryer_options())
    assert len(coord.client.raw.calls) == 1


def test_gives_up_after_repeated_misses_before_the_first_answer() -> None:
    answers = [(500, b"")] * PROGRAM_LIST_MAX_MISSES
    coord = _coordinator(answers + [(200, OPTIONS_HAND_IRON)])
    for _ in range(PROGRAM_LIST_MAX_MISSES + 1):
        asyncio.run(coord._maybe_refresh_dryer_options())
    assert len(coord.client.raw.calls) == PROGRAM_LIST_MAX_MISSES
    assert coord._data.dryer_options is None


def test_misses_after_an_answer_never_stop_the_reads() -> None:
    answers = [(200, OPTIONS_HAND_IRON)] + [(500, b"")] * PROGRAM_LIST_MAX_MISSES + [(200, OPTIONS_DRYCARE)]
    coord = _coordinator(answers)
    for _ in range(PROGRAM_LIST_MAX_MISSES + 2):
        asyncio.run(coord._maybe_refresh_dryer_options())
    assert coord._data.dryer_options == parse_dryer_options(OPTIONS_DRYCARE)


# --- entities -----------------------------------------------------------------

def _coord(options: bytes | None, state: dict[str, Any]):
    client = SimpleNamespace(route=FAB, set_dryer_option=AsyncMock())
    return SimpleNamespace(
        client=client,
        device_type=MieleAppliance.TUMBLE_DRYER,
        last_update_success=True,
        data=SimpleNamespace(
            dryer_options=parse_dryer_options(options) if options else None, state=state
        ),
        async_refresh_after_write=AsyncMock(),
        async_fresh_state=AsyncMock(return_value=state),
    )


READY = {"Status": 3, "RemoteEnable": [15, 0, 1]}


def test_drying_step_options_driest_first() -> None:
    entity = MieleLanDryingStepSelect(_coord(OPTIONS_HAND_IRON, READY))
    assert entity.options == ["hygiene_dry", "extra_dry", "normal", "hand_iron_1"]
    assert entity.current_option == "hand_iron_1"
    assert entity.available


def test_drying_step_shows_the_step_in_use() -> None:
    entity = MieleLanDryingStepSelect(_coord(OPTIONS_DRYCARE, READY))
    assert entity.options == ["normal", "hand_iron_1"]
    assert entity.current_option == "normal"


def test_drying_step_is_unavailable_without_options() -> None:
    entity = MieleLanDryingStepSelect(_coord(None, READY))
    assert not entity.available
    assert entity.options == []
    assert entity.current_option is None


def test_drying_step_select_writes_the_bit() -> None:
    coord = _coord(OPTIONS_HAND_IRON, READY)
    asyncio.run(MieleLanDryingStepSelect(coord).async_select_option("extra_dry"))
    coord.client.set_dryer_option.assert_awaited_once_with(drying_step=64)
    coord.async_refresh_after_write.assert_awaited_once()


@pytest.mark.parametrize(
    "state,match",
    [
        ({"Status": 3, "RemoteEnable": [15, 0, 0]}, "Mobile Start is not active"),
        ({"Status": 5, "RemoteEnable": [15, 0, 1]}, "only be chosen"),
    ],
)
def test_drying_step_select_is_refused_when_not_ready(state, match) -> None:
    coord = _coord(OPTIONS_HAND_IRON, state)
    with pytest.raises(HomeAssistantError, match=match):
        asyncio.run(MieleLanDryingStepSelect(coord).async_select_option("extra_dry"))
    coord.client.set_dryer_option.assert_not_awaited()


def test_drycare_switch_follows_the_slot() -> None:
    off = MieleLanDryerExtraSwitch(_coord(OPTIONS_HAND_IRON, READY), "drycare_40", 10)
    on = MieleLanDryerExtraSwitch(_coord(OPTIONS_DRYCARE, READY), "drycare_40", 10)
    assert (off.available, off.is_on) == (True, False)
    assert (on.available, on.is_on) == (True, True)


def test_extra_switch_is_unavailable_when_the_programme_lacks_it() -> None:
    entity = MieleLanDryerExtraSwitch(_coord(OPTIONS_HAND_IRON, READY), "other", 3)
    assert not entity.available
    assert entity.is_on is None


@pytest.mark.parametrize("on", [True, False])
def test_drycare_switch_writes_its_slot(on: bool) -> None:
    coord = _coord(OPTIONS_HAND_IRON, READY)
    entity = MieleLanDryerExtraSwitch(coord, "drycare_40", 10)
    asyncio.run(entity.async_turn_on() if on else entity.async_turn_off())
    coord.client.set_dryer_option.assert_awaited_once_with(extra=(10, on))


def test_drycare_switch_is_refused_while_mobile_start_is_off() -> None:
    coord = _coord(OPTIONS_HAND_IRON, {"Status": 3, "RemoteEnable": [15, 0, 0]})
    with pytest.raises(HomeAssistantError, match="Mobile Start is not active"):
        asyncio.run(MieleLanDryerExtraSwitch(coord, "drycare_40", 10).async_turn_on())
    coord.client.set_dryer_option.assert_not_awaited()


# --- translations -------------------------------------------------------------

def test_every_drying_step_and_extra_is_translated() -> None:
    for path in [ROOT / "strings.json", *sorted((ROOT / "translations").glob("*.json"))]:
        entity = json.loads(path.read_text())["entity"]
        assert set(DRYING_STEP_BITS.values()) <= set(entity["select"]["drying_step"]["state"])
        assert set(DRYER_EXTRA_SLOTS) <= set(entity["switch"])


def test_refresh_after_write_waits_for_the_appliance(monkeypatch) -> None:
    slept: list[float] = []

    async def _sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(coordinator_mod.asyncio, "sleep", _sleep)
    coord = coordinator_mod.MieleLanCoordinator.__new__(coordinator_mod.MieleLanCoordinator)
    coord.async_request_refresh = AsyncMock()
    asyncio.run(coord.async_refresh_after_write())
    assert slept == [coordinator_mod.WRITE_SETTLE_SECONDS]
    coord.async_request_refresh.assert_awaited_once()
