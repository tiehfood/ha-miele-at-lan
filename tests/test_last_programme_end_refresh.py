"""Read last-programme consumption when a laundry programme ends.

The ordinary 2/1585 cadence is ten minutes. Without the transition-triggered
read, a washer can go Off after Status 7 before its newly updated device
attributes are collected, leaving last-programme consumption one wash behind.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import custom_components.miele_lan.coordinator as coordinator_mod
from custom_components.miele_lan.const import MieleAppliance
from custom_components.miele_lan.coordinator import DEVICE_CONTEXT_REFRESH_INTERVAL
from custom_components.miele_lan.dop2 import parse_global_device_context
from custom_components.miele_lan.push_listener import PushEvent
from tests.support import ScriptedTransport, fixture_bytes

RUNNING = fixture_bytes("wci660_dop2_1585_running.hex")
PROGRAM_ENDED = fixture_bytes("wci660_dop2_1585_program_ended.hex")


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(coordinator_mod.time, "monotonic", lambda: now["t"])
    monkeypatch.setattr(coordinator_mod.asyncio, "sleep", AsyncMock())
    return now


def _make_coordinator(
    new_coordinator,
    answers,
    *,
    device_type=MieleAppliance.WASHING_MACHINE,
    publish=False,
):
    transport = ScriptedTransport(answers)
    client = SimpleNamespace(
        request=transport.request,
        transport=transport,
        wake=AsyncMock(return_value={}),
    )
    return new_coordinator(
        client,
        ident={"device_type": int(device_type)},
        state={"Status": 5},
        publish=publish,
    )


def _set_status(coord, status: int) -> None:
    state = {"Status": status}
    coord._arm_programme_end_refresh(state)
    coord._set_state(state)


def _programme_end_push(coord) -> None:
    coord.apply_push(PushEvent(
        peer_fab=coord.fab,
        resource=f"/Devices/{coord.fab}/State/",
        content={"Status": 7},
        host_name=None,
        raw_plain="",
    ))


@pytest.mark.asyncio
async def test_programme_end_bypasses_throttle_once(new_coordinator, clock) -> None:
    coord = _make_coordinator(
        new_coordinator,
        [(200, RUNNING), (200, PROGRAM_ENDED), (200, PROGRAM_ENDED)],
    )
    await coord._maybe_refresh_device_context()
    assert len(coord.client.transport.calls) == 1
    assert coord._data.device_context["last_energy_wh"] == 170

    clock["t"] += 60
    _set_status(coord, 7)
    assert coord._device_context_program_end_refresh is True
    await coord._maybe_refresh_device_context()

    assert len(coord.client.transport.calls) == 2
    assert coord._data.device_context["last_energy_wh"] == 855
    assert coord._data.device_context["last_water_l"] == 36
    assert coord._data.device_context["current_energy_wh"] == 0
    assert coord._data.device_context["current_water_l"] == 0
    assert coord._data.device_context["average_power_w"] is None
    assert coord._average_power_sample.energy_wh == 0
    assert coord._device_context_program_end_refresh is False

    # Remaining in Status 7 does not arm another read or create a fast cadence.
    _set_status(coord, 7)
    clock["t"] += 60
    await coord._maybe_refresh_device_context()
    assert len(coord.client.transport.calls) == 2

    clock["t"] += DEVICE_CONTEXT_REFRESH_INTERVAL - 60
    await coord._maybe_refresh_device_context()
    assert len(coord.client.transport.calls) == 3
    assert coord._data.device_context["last_energy_wh"] == 855
    assert coord._data.device_context["current_energy_wh"] == 0
    assert coord._data.device_context["current_water_l"] == 0


@pytest.mark.asyncio
async def test_matching_totals_do_not_reset_while_programme_is_running(new_coordinator) -> None:
    coord = _make_coordinator(new_coordinator, [])
    context = parse_global_device_context(PROGRAM_ENDED)

    coord._roll_over_programme_consumption(context)

    assert context["current_energy_wh"] == 855
    assert context["current_water_l"] == 36


@pytest.mark.asyncio
async def test_end_status_alone_does_not_invent_a_reset(new_coordinator) -> None:
    coord = _make_coordinator(new_coordinator, [], publish=True)
    coord._data.state = {"Status": 7}
    context = parse_global_device_context(RUNNING)

    coord._roll_over_programme_consumption(context)

    assert context["current_energy_wh"] == 19
    assert context["last_energy_wh"] == 170
    assert context["current_water_l"] == 6
    assert context["last_water_l"] == 29


@pytest.mark.asyncio
async def test_programme_end_push_arms_the_read(new_coordinator, clock) -> None:
    coord = _make_coordinator(
        new_coordinator, [(200, RUNNING), (200, PROGRAM_ENDED)], publish=True,
    )
    await coord._maybe_refresh_device_context()

    clock["t"] += 60
    _programme_end_push(coord)
    assert coord._data.state["Status"] == 7
    assert coord._device_context_program_end_refresh is True

    await coord._maybe_refresh_device_context()
    assert len(coord.client.transport.calls) == 2
    assert coord._data.device_context["last_energy_wh"] == 855


@pytest.mark.asyncio
async def test_polled_programme_end_reads_in_the_same_refresh(new_coordinator, clock) -> None:
    async def get_state():
        return {"Status": 7}

    def answer(method, resource, body, **kwargs):
        if resource == "/WLAN/":
            return 200, b"{}"
        if resource.startswith(f"/Devices/000000000001/DOP2/2/1585"):
            return 200, PROGRAM_ENDED
        raise AssertionError(f"unexpected request: {method} {resource}")

    transport = ScriptedTransport(answer)
    client = SimpleNamespace(
        get_state=get_state,
        request=transport.request,
        transport=transport,
        wake=AsyncMock(return_value={}),
    )
    coord = new_coordinator(
        client,
        ident={"device_type": int(MieleAppliance.WASHING_MACHINE)},
        state={"Status": 5},
    )
    coord._ident_loaded = True
    coord._poll_ever_succeeded = True
    coord._hours_unsupported = True
    coord._device_context_answered = True
    coord._device_context_tried = True
    coord._device_context_last_fetch = clock["t"]
    coord._data.device_context = parse_global_device_context(RUNNING)
    coord._data.program_list = []  # Do not probe the unrelated 2/1584 leaf.

    await coord._async_update_data()

    assert coord._data.state["Status"] == 7
    assert coord._data.device_context["last_energy_wh"] == 855
    assert coord._device_context_program_end_refresh is False
    assert len(transport.calls) == 2  # /WLAN/ and the one forced 2/1585 read


@pytest.mark.asyncio
@pytest.mark.parametrize(("answered", "unsupported"), [(False, False), (True, True)])
async def test_programme_end_does_not_accelerate_an_unusable_leaf(
    new_coordinator, clock, answered, unsupported
) -> None:
    coord = _make_coordinator(new_coordinator, [])
    coord._device_context_answered = answered
    coord._device_context_unsupported = unsupported
    coord._device_context_tried = True
    coord._device_context_last_fetch = clock["t"]

    _set_status(coord, 7)
    await coord._maybe_refresh_device_context()

    assert coord._device_context_program_end_refresh is False
    assert coord.client.transport.calls == []


@pytest.mark.asyncio
async def test_non_laundry_programme_end_is_unchanged(new_coordinator, clock) -> None:
    coord = _make_coordinator(
        new_coordinator, [], device_type=MieleAppliance.OVEN,
    )
    coord._device_context_answered = True
    coord._device_context_tried = True
    coord._device_context_last_fetch = clock["t"]

    _set_status(coord, 7)
    await coord._maybe_refresh_device_context()

    assert coord._device_context_program_end_refresh is False
    assert coord.client.transport.calls == []


@pytest.mark.asyncio
async def test_forced_end_read_never_wakes_laundry(new_coordinator, clock) -> None:
    coord = _make_coordinator(new_coordinator, [(200, RUNNING), (500, b"")])
    await coord._maybe_refresh_device_context()

    clock["t"] += 60
    _set_status(coord, 7)
    await coord._maybe_refresh_device_context()

    assert len(coord.client.transport.calls) == 2
    assert coord._device_context_program_end_refresh is False
    coord.client.wake.assert_not_awaited()
    coordinator_mod.asyncio.sleep.assert_not_awaited()

    # The failed/asleep attempt is consumed; Status 7 alone does not retry it.
    clock["t"] += 60
    _set_status(coord, 7)
    await coord._maybe_refresh_device_context()
    assert len(coord.client.transport.calls) == 2
