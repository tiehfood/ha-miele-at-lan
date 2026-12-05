"""Dryer drying step and DryCare 40: read from DOP2 2/1574, written through 2/1577.

Fixtures are a TWH780WP's reads (XKM EK057S, FW 09.14) with Cottons chosen
in the app. hand_iron: drying step hand iron 1 (4), DryCare 40 off. drycare:
extra dry (64) chosen with DryCare 40 (slot 10) on, which the dryer narrowed
to normal (16). Writing extra dry over hand iron and switching DryCare 40
on and off through 2/1577 were each answered 204 and taken over by the dryer.
"""
import asyncio
import logging
import struct
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import HomeAssistantError

import custom_components.miele_lan.coordinator as coordinator_mod
from custom_components.miele_lan.api import (
    MieleLanClient,
    build_dryer_option_payload,
    build_program_select_payload,
)
from custom_components.miele_lan.const import DRYCARE_40_SLOT, MieleAppliance
from custom_components.miele_lan.coordinator import DRYER_OPTIONS_MAX_MISSES
from custom_components.miele_lan.dop2 import DryerOptions, _walk_fields, parse_dryer_options
from custom_components.miele_lan.select import MieleLanDryingStepSelect
from custom_components.miele_lan.switch import MieleLanDryCareSwitch
from custom_components.miele_lan.transport import NetworkTimeoutError
from tests.support import ScriptedTransport, fixture_bytes

FAB = "000000000000"
OPTIONS_URL = f"/Devices/{FAB}/DOP2/2/1574?idx1=0&idx2=0"
SELECT_URL = f"/Devices/{FAB}/DOP2/2/1577?idx1=0&idx2=0"

OPTIONS_HAND_IRON = fixture_bytes("twh780wp_dop2_1574_cottons_hand_iron.hex")
OPTIONS_DRYCARE = fixture_bytes("twh780wp_dop2_1574_cottons_drycare.hex")
SELECT_HAND_IRON = fixture_bytes("twh780wp_dop2_1577_cottons_hand_iron.hex")
SELECT_DRYCARE = fixture_bytes("twh780wp_dop2_1577_cottons_extra_dry_drycare.hex")


def _fields(payload: bytes) -> dict[int, Any]:
    root, _ = _walk_fields(payload, 12, struct.unpack_from(">H", payload, 10)[0])
    return root


def _changed(a: bytes, b: bytes) -> list[int]:
    assert len(a) == len(b)
    return [i for i, (x, y) in enumerate(zip(a, b)) if x != y]


# --- 2/1574 parser ------------------------------------------------------------

def test_cottons_hand_iron_options() -> None:
    assert parse_dryer_options(OPTIONS_HAND_IRON) == DryerOptions(
        drying_steps=596, drying_step=4, extras={10: False}
    )
    assert 596 == 4 | 16 | 64 | 512


def test_drycare_narrows_the_steps_and_the_step_in_use() -> None:
    assert parse_dryer_options(OPTIONS_DRYCARE) == DryerOptions(
        drying_steps=20, drying_step=16, extras={10: True}
    )


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"\x00" * 11,
        SELECT_HAND_IRON,
        fixture_bytes("twh780wp_dop2_1584.hex"),
        fixture_bytes("g7655_dop2_1585.hex"),
        OPTIONS_HAND_IRON[:200],
        OPTIONS_HAND_IRON[:-1],
    ],
)
def test_other_or_truncated_payloads_give_none(payload: bytes) -> None:
    assert parse_dryer_options(payload) is None


# --- 2/1577 write -------------------------------------------------------------

def test_drying_step_write_changes_only_the_step() -> None:
    payload = build_dryer_option_payload(SELECT_HAND_IRON, drying_step=64)
    assert _fields(payload)[5][1][3] == (0x05, 64)
    assert _fields(payload)[3] == (0x04, 2)
    assert len(_changed(SELECT_HAND_IRON, payload)) == 1


def test_writes_reproduce_the_dryer_capture() -> None:
    """Extra dry and DryCare 40 over hand iron give the read the app left."""
    step = build_dryer_option_payload(SELECT_HAND_IRON, drying_step=64)
    both = build_dryer_option_payload(step, extra=(DRYCARE_40_SLOT, True))
    assert both == SELECT_DRYCARE


@pytest.mark.parametrize("on", [True, False])
def test_extra_write_switches_only_its_slot(on: bool) -> None:
    current = SELECT_HAND_IRON if on else SELECT_DRYCARE
    payload = build_dryer_option_payload(current, extra=(DRYCARE_40_SLOT, on))
    assert _fields(payload)[5][1][6][1][10] == (0x01, on)
    assert len(_changed(current, payload)) == 1


def test_option_write_sets_selection_type_parameter() -> None:
    """After a programme select (SelectionType 0) the app leaves 2 there."""
    fresh = build_program_select_payload(SELECT_HAND_IRON, 2)
    assert _fields(fresh)[3] == (0x04, 0)
    payload = build_dryer_option_payload(fresh, drying_step=16)
    assert _fields(payload)[3] == (0x04, 2)
    assert len(_changed(fresh, payload)) == 2


@pytest.mark.parametrize(
    "kwargs",
    [{"drying_step": 0}, {"drying_step": 20}, {"drying_step": 1 << 16}, {"extra": (13, True)}],
)
def test_impossible_writes_are_refused(kwargs) -> None:
    with pytest.raises(ValueError):
        build_dryer_option_payload(SELECT_HAND_IRON, **kwargs)


def test_dishwasher_selection_has_no_drying_step() -> None:
    with pytest.raises(ValueError):
        build_dryer_option_payload(fixture_bytes("g7655_dop2_1577_intensive.hex"), drying_step=64)


class _Recorder(ScriptedTransport):
    async def request(self, method, resource, **kwargs):
        self.sent = getattr(self, "sent", []) + [(method, resource, kwargs.get("body"))]
        return await super().request(method, resource, **kwargs)


def test_client_reads_then_writes_the_selection() -> None:
    transport = _Recorder([(200, SELECT_HAND_IRON), (204, b"")])
    asyncio.run(MieleLanClient(transport, route=FAB).set_dryer_option(drying_step=64))
    assert [(m, r) for m, r, _ in transport.sent] == [("GET", SELECT_URL), ("PUT", SELECT_URL)]
    assert transport.sent[1][2] == build_dryer_option_payload(SELECT_HAND_IRON, drying_step=64)


def test_select_program_and_options_share_the_read() -> None:
    assert "_read_program_selection" in MieleLanClient.select_program.__code__.co_names
    assert "_read_program_selection" in MieleLanClient.set_dryer_option.__code__.co_names


def test_no_selected_programme_writes_nothing() -> None:
    none_selected = build_program_select_payload(SELECT_HAND_IRON, 0)
    transport = ScriptedTransport([(200, none_selected)])
    client = MieleLanClient(transport, route=FAB)
    with pytest.raises(HomeAssistantError, match="no selected programme"):
        asyncio.run(client.set_dryer_option(extra=(DRYCARE_40_SLOT, True)))
    assert transport.calls == [("GET", SELECT_URL, None)]


def test_unexpected_selection_writes_nothing() -> None:
    transport = ScriptedTransport([(200, OPTIONS_HAND_IRON)])
    client = MieleLanClient(transport, route=FAB)
    with pytest.raises(HomeAssistantError, match="Unexpected programme selection data"):
        asyncio.run(client.set_dryer_option(drying_step=64))
    assert transport.resources == [SELECT_URL]


# --- coordinator: when 2/1574 is read -----------------------------------------

def _coordinator(
    answers: list[Any],
    *,
    status: Any = 2,
    device_type: MieleAppliance = MieleAppliance.TUMBLE_DRYER,
    protocol: int | None = 4,
    module: str = "EK057S",
    answered: bool = True,
    fresh: bool = False,
):
    coord = coordinator_mod.MieleLanCoordinator.__new__(coordinator_mod.MieleLanCoordinator)
    transport = ScriptedTransport(answers)

    async def _wake() -> None:
        raise AssertionError("2/1574 must never wake the dryer")

    coord.client = SimpleNamespace(request=transport.request, transport=transport, wake=_wake)
    coord.fab = FAB
    coord._data = coordinator_mod.MieleLanData()
    coord._data.ident = {
        "device_type": int(device_type),
        "protocol_version": protocol,
        "xkm_tech_type": module,
    }
    coord._data.state = {"Status": status, "ProgramID": 2, "DryingStep": 4}
    coord._device_context_answered = answered
    coord._device_context_fresh = fresh
    coord._dryer_options_misses = 0
    coord._dryer_options_answered = False
    coord._dryer_options_tried_for = None
    coord._dryer_options_forced = False
    return coord


def _poll(coord, *, fresh: bool = False, **state: Any) -> None:
    coord._device_context_fresh = fresh
    coord._data.state.update(state)
    asyncio.run(coord._maybe_refresh_dryer_options())


def _reads(coord) -> int:
    return coord.client.transport.resources.count(OPTIONS_URL)


@pytest.mark.parametrize("status", [2, 3])
def test_first_poll_in_status_2_or_3_reads_once(status: int) -> None:
    coord = _coordinator([(200, OPTIONS_HAND_IRON)], status=status)
    _poll(coord)
    _poll(coord)
    _poll(coord)
    assert coord.client.transport.resources == [OPTIONS_URL]
    assert coord._data.dryer_options == parse_dryer_options(OPTIONS_HAND_IRON)


def test_each_trigger_reads_exactly_once() -> None:
    coord = _coordinator([(200, OPTIONS_HAND_IRON)] * 6)
    _poll(coord)
    assert _reads(coord) == 1
    _poll(coord, fresh=True)
    assert _reads(coord) == 2
    _poll(coord)
    assert _reads(coord) == 2
    _poll(coord, ProgramID=3)
    assert _reads(coord) == 3
    _poll(coord)
    _poll(coord, DryingStep=0)
    assert _reads(coord) == 4
    coord._dryer_options_forced = True
    _poll(coord)
    assert _reads(coord) == 5
    _poll(coord)
    _poll(coord)
    assert _reads(coord) == 5


def test_a_failed_read_is_not_repeated_without_a_new_trigger() -> None:
    coord = _coordinator([(500, b""), (200, OPTIONS_HAND_IRON)])
    _poll(coord)
    _poll(coord)
    _poll(coord)
    assert _reads(coord) == 1
    assert coord._data.dryer_options is None
    _poll(coord, fresh=True)
    assert _reads(coord) == 2
    assert coord._data.dryer_options is not None


def test_the_force_flag_is_cleared_when_nothing_is_read() -> None:
    coord = _coordinator([], status=5)
    coord._dryer_options_forced = True
    _poll(coord)
    assert coord._dryer_options_forced is False
    _poll(coord, Status=2)  # first read since nothing was ever tried
    assert coord._dryer_options_forced is False


def test_the_force_flag_is_cleared_for_an_unsupported_dryer() -> None:
    coord = _coordinator([], module="EK037")
    coord._dryer_options_forced = True
    _poll(coord)
    assert coord._dryer_options_forced is False
    assert coord.client.transport.calls == []


@pytest.mark.parametrize("status", [4, 5, 6])
def test_waiting_running_or_paused_keeps_the_options(status: int) -> None:
    coord = _coordinator([], status=status)
    coord._data.dryer_options = parse_dryer_options(OPTIONS_HAND_IRON)
    _poll(coord, fresh=True)
    assert coord.client.transport.calls == []
    assert coord._data.dryer_options == parse_dryer_options(OPTIONS_HAND_IRON)


@pytest.mark.parametrize("status", [1, 7, 0, None, "2"])
def test_other_statuses_clear_the_options(status) -> None:
    coord = _coordinator([(200, OPTIONS_DRYCARE)], status=status)
    coord._data.dryer_options = parse_dryer_options(OPTIONS_HAND_IRON)
    coord._dryer_options_tried_for = (2, 4)
    _poll(coord, fresh=True)
    assert coord.client.transport.calls == []
    assert coord._data.dryer_options is None
    _poll(coord, Status=2)
    assert coord._data.dryer_options == parse_dryer_options(OPTIONS_DRYCARE)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"device_type": MieleAppliance.WASHING_MACHINE},
        {"device_type": MieleAppliance.WASHER_DRYER},
        {"device_type": MieleAppliance.TUMBLE_DRYER_SEMI_PROFESSIONAL},
        {"device_type": MieleAppliance.DRYER_PROFESSIONAL},
        {"device_type": MieleAppliance.DISHWASHER},
        {"protocol": 2},
        {"module": "EK037"},
        {"module": "EK037LHSCH"},
        {"module": ""},
        {"answered": False},
    ],
)
def test_other_appliances_are_never_read(kwargs) -> None:
    coord = _coordinator([], **kwargs)
    _poll(coord, fresh=True)
    coord._dryer_options_forced = True
    _poll(coord, fresh=True, ProgramID=5)
    assert coord.client.transport.calls == []


@pytest.mark.parametrize("http", [403, 404])
def test_unsupported_leaf_stops_the_reads(http: int) -> None:
    coord = _coordinator([(http, b"")])
    _poll(coord)
    _poll(coord, fresh=True, ProgramID=3)
    assert _reads(coord) == 1


@pytest.mark.parametrize("http", [403, 404])
def test_unsupported_leaf_after_an_answer_clears_the_options(http: int) -> None:
    coord = _coordinator([(200, OPTIONS_HAND_IRON), (http, b"")])
    _poll(coord)
    assert coord._data.dryer_options is not None
    _poll(coord, fresh=True)
    assert coord._data.dryer_options is None
    _poll(coord, Status=2, fresh=True)
    _poll(coord, Status=1)
    assert _reads(coord) == 2
    assert coord._data.dryer_options is None
    entities_coord = _coord(None)
    entities_coord.data = coord._data
    assert not MieleLanDryingStepSelect(entities_coord).available
    assert not MieleLanDryCareSwitch(entities_coord).available


def test_gives_up_after_misses_before_the_first_answer() -> None:
    answers = [(500, b""), NetworkTimeoutError("timeout"), (200, b"\x00" * 12)]
    assert len(answers) == DRYER_OPTIONS_MAX_MISSES
    coord = _coordinator(answers + [(200, OPTIONS_HAND_IRON)])
    for _ in range(DRYER_OPTIONS_MAX_MISSES + 1):
        _poll(coord, fresh=True)
    assert _reads(coord) == DRYER_OPTIONS_MAX_MISSES
    assert coord._data.dryer_options is None


def test_misses_after_an_answer_never_stop_the_reads() -> None:
    answers = [(200, OPTIONS_HAND_IRON)] + [(500, b"")] * DRYER_OPTIONS_MAX_MISSES
    coord = _coordinator(answers + [(200, OPTIONS_DRYCARE)])
    for _ in range(DRYER_OPTIONS_MAX_MISSES + 2):
        _poll(coord, fresh=True)
    assert coord._data.dryer_options == parse_dryer_options(OPTIONS_DRYCARE)


def test_one_debug_line_per_attempt_names_trigger_and_outcome(caplog) -> None:
    caplog.set_level(logging.DEBUG, logger=coordinator_mod.__name__)
    coord = _coordinator([(200, OPTIONS_HAND_IRON), (500, b"")])
    _poll(coord, fresh=True)
    coord._dryer_options_forced = True
    _poll(coord)
    _poll(coord)
    lines = [r.getMessage() for r in caplog.records if "2/1574" in r.getMessage()]
    assert len(lines) == 2
    assert "2/1585 answered, first read" in lines[0] and "drying_steps=596" in lines[0]
    assert "after a write" in lines[1] and "HTTP 500" in lines[1]


def test_refresh_after_laundry_write_waits_and_forces_2_1574(monkeypatch) -> None:
    slept: list[float] = []

    async def _sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(coordinator_mod.asyncio, "sleep", _sleep)
    coord = _coordinator([])
    coord.async_request_refresh = AsyncMock()
    asyncio.run(coord.async_refresh_after_laundry_write())
    assert slept == [coordinator_mod.WRITE_SETTLE_SECONDS] == [2]
    assert coord._dryer_options_forced is True
    coord.async_request_refresh.assert_awaited_once()


def test_refresh_after_washer_write_sets_no_force(monkeypatch) -> None:
    monkeypatch.setattr(coordinator_mod.asyncio, "sleep", AsyncMock())
    coord = _coordinator([], device_type=MieleAppliance.WASHING_MACHINE)
    coord.async_request_refresh = AsyncMock()
    asyncio.run(coord.async_refresh_after_laundry_write())
    assert coord._dryer_options_forced is False
    coord.async_request_refresh.assert_awaited_once()


# --- entities -----------------------------------------------------------------

def _coord(options: bytes | None, status: Any = 3):
    client = SimpleNamespace(route=FAB, set_dryer_option=AsyncMock())
    return SimpleNamespace(
        client=client,
        device_type=MieleAppliance.TUMBLE_DRYER,
        last_update_success=True,
        data=SimpleNamespace(
            dryer_options=parse_dryer_options(options) if options else None,
            state={"Status": status},
        ),
        async_refresh_after_laundry_write=AsyncMock(),
        async_request_refresh=AsyncMock(),
    )


def test_drying_step_options_driest_first() -> None:
    entity = MieleLanDryingStepSelect(_coord(OPTIONS_HAND_IRON))
    assert entity.options == ["hygiene_dry", "extra_dry", "normal", "hand_iron_1"]
    assert entity.current_option == "hand_iron_1"
    assert entity.available


def test_drying_step_shows_the_step_in_use() -> None:
    entity = MieleLanDryingStepSelect(_coord(OPTIONS_DRYCARE))
    assert entity.options == ["normal", "hand_iron_1"]
    assert entity.current_option == "normal"


def test_drying_step_is_unavailable_without_options() -> None:
    entity = MieleLanDryingStepSelect(_coord(None))
    assert not entity.available
    assert entity.options == []
    assert entity.current_option is None


@pytest.mark.parametrize("status", [2, 3])
def test_drying_step_select_writes_the_bit(status: int) -> None:
    coord = _coord(OPTIONS_HAND_IRON, status)
    asyncio.run(MieleLanDryingStepSelect(coord).async_select_option("extra_dry"))
    coord.client.set_dryer_option.assert_awaited_once_with(drying_step=64)
    coord.async_refresh_after_laundry_write.assert_awaited_once()
    coord.async_request_refresh.assert_not_awaited()


@pytest.mark.parametrize("status", [1, 4, 5, 6, 7, None])
def test_drying_step_select_is_refused_outside_status_2_and_3(status) -> None:
    coord = _coord(OPTIONS_HAND_IRON, status)
    with pytest.raises(HomeAssistantError, match=f"only be chosen.*Status={status}"):
        asyncio.run(MieleLanDryingStepSelect(coord).async_select_option("extra_dry"))
    coord.client.set_dryer_option.assert_not_awaited()


def test_drycare_switch_follows_slot_10() -> None:
    off = MieleLanDryCareSwitch(_coord(OPTIONS_HAND_IRON))
    on = MieleLanDryCareSwitch(_coord(OPTIONS_DRYCARE))
    assert (off.available, off.is_on) == (True, False)
    assert (on.available, on.is_on) == (True, True)
    assert off.translation_key == "drycare_40"


def test_drycare_switch_is_unavailable_when_the_programme_lacks_it() -> None:
    without = parse_dryer_options(OPTIONS_HAND_IRON)
    coord = _coord(None)
    coord.data.dryer_options = DryerOptions(without.drying_steps, without.drying_step, {})
    entity = MieleLanDryCareSwitch(coord)
    assert not entity.available
    assert entity.is_on is None
    assert not MieleLanDryCareSwitch(_coord(None)).available


@pytest.mark.parametrize("on", [True, False])
def test_drycare_switch_writes_slot_10(on: bool) -> None:
    coord = _coord(OPTIONS_HAND_IRON)
    entity = MieleLanDryCareSwitch(coord)
    asyncio.run(entity.async_turn_on() if on else entity.async_turn_off())
    coord.client.set_dryer_option.assert_awaited_once_with(extra=(10, on))
    coord.async_refresh_after_laundry_write.assert_awaited_once()


@pytest.mark.parametrize("status", [1, 4, 5, 6, 7, None])
def test_drycare_switch_is_refused_outside_status_2_and_3(status) -> None:
    coord = _coord(OPTIONS_HAND_IRON, status)
    with pytest.raises(HomeAssistantError, match="only be chosen"):
        asyncio.run(MieleLanDryCareSwitch(coord).async_turn_on())
    coord.client.set_dryer_option.assert_not_awaited()
