"""Dishwasher notifications from DOP2 2/131, GLOBAL_NTFCTN_Show (#15).

A G7310 (EK037, FW 04.05) listed 990 "close the door" while a programme
was paused with the door open, and 170 "add rinse aid" from the end of a
programme until it switched itself off, in step with the cloud's
notification flag. A G7655 (EK057S, FW 09.14) serves the leaf too.
"""
import json
import logging
import struct
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.miele_lan import MieleLanRuntimeData
from custom_components.miele_lan import coordinator as coordinator_mod
from custom_components.miele_lan import event as event_mod
from custom_components.miele_lan import sensor as sensor_mod
from custom_components.miele_lan.const import (
    CM7_NOTIFICATION_KEYS,
    DISHWASHER_NOTIFICATION_LABELS,
    NOTIFICATION_KEYS,
    MieleAppliance,
    notification_key,
)
from custom_components.miele_lan.dop2 import Notifications, parse_notifications
from tests.support import ScriptedTransport, fake_entry, run_unloads

FAB = "000000000001"
COMPONENT = Path(__file__).parent.parent / "custom_components" / "miele_lan"

# Read on the G7655 during an Eco run with nothing on the panel: five empty
# info slots and one empty error slot.
G7655_EMPTY = bytes.fromhex(
    "00cd0002008300000000000200012100050004000107000000021b000100000000000000"
    "00000314000200000004200001000004000107000000021b000100000000000000000003"
    "14000200000004200001000004000107000000021b000100000000000000000003140002"
    "00000004200001000004000107000000021b000100000000000000000003140002000000"
    "04200001000004000107000000021b000100000000000000000003140002000000042000"
    "010000032100010003000108000000000002140001000003050000"
)


def _g7310(info_ids: list[int], error_id: int = 0) -> bytes:
    """The G7310's 197-byte answer: five info slots of 32 bytes, then one
    error slot of two fields. The slot bytes are the ones posted for 170."""
    slots = info_ids + [0] * (5 - len(info_ids))
    body = bytes.fromhex("0001210005") + b"".join(
        bytes.fromhex("0004")
        + bytes.fromhex("000107") + struct.pack(">H", info_id)
        + bytes.fromhex("00021b00010000000000000000")
        + bytes.fromhex("0003140001") + (b"\x01" if info_id else b"\x00")
        + bytes.fromhex("000420000100")
        for info_id in slots
    )
    body += bytes.fromhex("0003210001" "0002" "000108") + struct.pack(">I", error_id)
    body += bytes.fromhex("000214000100")
    payload = bytes.fromhex("0002008300000000" "0002") + body
    return struct.pack(">H", len(payload)) + payload


# --- parser ------------------------------------------------------------------

def test_g7655_read_with_nothing_showing() -> None:
    assert len(G7655_EMPTY) == 207
    assert parse_notifications(G7655_EMPTY) == Notifications()


def test_g7310_lists_the_rinse_aid_notification() -> None:
    payload = _g7310([170])
    assert len(payload) == 197
    assert payload[22:24] == bytes.fromhex("00aa")
    assert parse_notifications(payload) == Notifications(info_ids=(170,))


# Two reads a G7310 owner logged around changing the PowerDisk (#15).
G7310_POWERDISK_EMPTY = bytes.fromhex(
    "00c300020083000000000002"
    "0001210005"
    "0004000107178700021b00010000000000000000000314000101000420000100"
    "0004000107000000021b00010000000000000000000314000100000420000100"
    "0004000107000000021b00010000000000000000000314000100000420000100"
    "0004000107000000021b00010000000000000000000314000100000420000100"
    "0004000107000000021b00010000000000000000000314000100000420000100"
    "0003210001000200010800000000000214000100"
)
G7310_LID_OPEN_AND_DISK_CHANGE = bytes.fromhex(
    "00c300020083000000000002"
    "0001210005"
    "000400010717a400021b00010000000000000000000314000100000420000100"
    "000400010703e300021b00010000000000000000000314000101000420000100"
    "0004000107000000021b00010000000000000000000314000100000420000100"
    "0004000107000000021b00010000000000000000000314000100000420000100"
    "0004000107000000021b00010000000000000000000314000100000420000100"
    "0003210001000200010800000000000214000100"
)


def test_g7310_reads_around_a_powerdisk_change() -> None:
    assert len(G7310_POWERDISK_EMPTY) == len(G7310_LID_OPEN_AND_DISK_CHANGE) == 197
    assert parse_notifications(G7310_POWERDISK_EMPTY) == Notifications(info_ids=(6023,))
    both = parse_notifications(G7310_LID_OPEN_AND_DISK_CHANGE)
    assert both == Notifications(info_ids=(6052, 995))
    assert [notification_key(i) for i in both.info_ids] == ["autodos_lid_open", "powerdisk_change"]


def test_notifications_keep_the_appliance_order() -> None:
    assert parse_notifications(_g7310([990, 170])).info_ids == (990, 170)


def test_error_ids_are_listed() -> None:
    assert parse_notifications(_g7310([], error_id=70000)).error_ids == (70000,)


@pytest.mark.parametrize("payload", [b"", b"\x00" * 8, G7655_EMPTY[:4] + b"\x06\x31" + G7655_EMPTY[6:]])
def test_other_payloads_are_not_notifications(payload: bytes) -> None:
    assert parse_notifications(payload) is None


# --- id table ----------------------------------------------------------------

def test_the_apps_dishwasher_ids_are_all_mapped() -> None:
    assert len(DISHWASHER_NOTIFICATION_LABELS) == 49
    assert notification_key(170) == "add_rinse_aid"
    assert notification_key(171) == "add_salt"
    assert notification_key(990) == "close_door"
    assert notification_key(6023) == "powerdisk_empty"
    assert notification_key(4242) == "other"


@pytest.mark.parametrize("file", ["strings.json", "translations/en.json", "translations/de.json"])
def test_every_notification_has_a_text(file: str) -> None:
    entity = json.loads((COMPONENT / file).read_text())["entity"]
    keys = {*NOTIFICATION_KEYS, *CM7_NOTIFICATION_KEYS}
    assert set(entity["sensor"]["notification"]["state"]) == {"none", *keys}
    event_types = entity["event"]["notification"]["state_attributes"]["event_type"]["state"]
    assert set(event_types) == keys


# --- coordinator -------------------------------------------------------------

@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(coordinator_mod.time, "monotonic", lambda: now["t"])
    return now


@pytest.fixture
def make_coordinator(new_coordinator, clock):
    def make(answers: list, device_type: MieleAppliance = MieleAppliance.DISHWASHER, status=5):
        transport = ScriptedTransport(answers)
        client = SimpleNamespace(
            request=transport.request, transport=transport,
            wake=AsyncMock(return_value={}), route=FAB,
        )
        return new_coordinator(
            client, FAB,
            entry=fake_entry("e"),
            ident={"device_type": int(device_type)},
            state={"Status": status},
            publish=True,
        )

    return make


@pytest.mark.asyncio
async def test_reads_the_leaf_on_every_poll_once_it_answered(make_coordinator, clock) -> None:
    coord = make_coordinator([(200, G7655_EMPTY), (200, _g7310([990]))])
    await coord._maybe_refresh_notifications()
    assert coord._data.notifications == Notifications()

    clock["t"] += 60
    await coord._maybe_refresh_notifications()
    assert coord._data.notifications.info_ids == (990,)
    assert coord.client.transport.resources == [f"/Devices/{FAB}/DOP2/2/131?idx1=0&idx2=0"] * 2


@pytest.mark.parametrize("status", [1, 0, None])
@pytest.mark.asyncio
async def test_a_dishwasher_that_is_off_is_not_read(make_coordinator, status) -> None:
    coord = make_coordinator([], status=status)
    await coord._maybe_refresh_notifications()
    assert coord.client.transport.resources == []
    assert coord._data.notifications is None


@pytest.mark.parametrize("status", [1, 0, None])
@pytest.mark.asyncio
async def test_switching_off_empties_the_list(make_coordinator, clock, status) -> None:
    coord = make_coordinator([(200, _g7310([170]))], status=7)
    await coord._maybe_refresh_notifications()
    assert coord._data.notifications.info_ids == (170,)

    coord._data.state = {"Status": status}
    await coord._maybe_refresh_notifications()
    assert coord._data.notifications == Notifications()
    assert len(coord.client.transport.resources) == 1


@pytest.mark.asyncio
async def test_a_failed_read_keeps_the_last_list(make_coordinator, clock) -> None:
    coord = make_coordinator([(200, _g7310([170])), TimeoutError(), (500, b"")], status=7)
    for _ in range(3):
        await coord._maybe_refresh_notifications()
        clock["t"] += 60
    assert coord._data.notifications.info_ids == (170,)
    assert coord._notifications_leaf.misses == 0


@pytest.mark.asyncio
async def test_a_leaf_that_never_answers_is_tried_slowly_and_given_up(make_coordinator, clock) -> None:
    # A DOP2 timeout stalls an EK037's HTTP server, so not on every poll.
    coord = make_coordinator([TimeoutError(), (500, b'{"Error": 20660}'), TimeoutError()])
    await coord._maybe_refresh_notifications()
    clock["t"] += 60
    await coord._maybe_refresh_notifications()
    assert len(coord.client.transport.resources) == 1

    for _ in range(4):
        clock["t"] += 600
        await coord._maybe_refresh_notifications()
    assert len(coord.client.transport.resources) == 3
    assert coord._data.notifications is None


@pytest.mark.parametrize("status", [403, 404])
@pytest.mark.asyncio
async def test_a_leaf_the_firmware_does_not_have_is_not_read_again(make_coordinator, clock, status) -> None:
    coord = make_coordinator([(status, b"")])
    await coord._maybe_refresh_notifications()
    clock["t"] += 600
    await coord._maybe_refresh_notifications()
    assert len(coord.client.transport.resources) == 1


@pytest.mark.parametrize("status", [403, 404])
@pytest.mark.asyncio
async def test_each_miss_is_logged_with_its_count(make_coordinator, clock, caplog, status) -> None:
    caplog.set_level(logging.DEBUG, logger=coordinator_mod.__name__)
    coord = make_coordinator([TimeoutError(), (500, b'{"Error": 20660}'), (status, b"")])
    for _ in range(3):
        await coord._maybe_refresh_notifications()
        clock["t"] += 600
    lines = [r.getMessage() for r in caplog.records if "gave no notifications" in r.getMessage()]
    assert lines == [
        f"[{FAB}] DOP2 2/131 gave no notifications (HTTP 0, 0 bytes), miss 1/3",
        f"[{FAB}] DOP2 2/131 gave no notifications (HTTP 500, 16 bytes), miss 2/3",
        f"[{FAB}] DOP2 2/131 gave no notifications (HTTP {status}, 0 bytes), miss 3/3",
    ]


@pytest.mark.parametrize("status", [403, 404])
@pytest.mark.asyncio
async def test_a_first_403_or_404_is_logged_as_the_last_miss(
    make_coordinator, clock, caplog, status
) -> None:
    caplog.set_level(logging.DEBUG, logger=coordinator_mod.__name__)
    coord = make_coordinator([(status, b"")])
    await coord._maybe_refresh_notifications()
    assert caplog.messages[-1] == (
        f"[{FAB}] DOP2 2/131 gave no notifications (HTTP {status}, 0 bytes), miss 3/3"
    )


@pytest.mark.asyncio
async def test_a_sleeping_network_module_is_not_a_miss(make_coordinator, clock) -> None:
    coord = make_coordinator([(500, b"")] * 5 + [(200, G7655_EMPTY)])
    for _ in range(6):
        await coord._maybe_refresh_notifications()
        clock["t"] += 600
    assert coord._data.notifications == Notifications()


@pytest.mark.asyncio
async def test_other_appliances_are_not_read(make_coordinator) -> None:
    coord = make_coordinator([], device_type=MieleAppliance.WASHING_MACHINE)
    await coord._maybe_refresh_notifications()
    assert coord.client.transport.resources == []


@pytest.mark.asyncio
async def test_a_dishwasher_on_the_old_protocol_is_not_read(make_coordinator) -> None:
    coord = make_coordinator([])
    coord._data.ident["protocol_version"] = 2
    await coord._maybe_refresh_notifications()
    assert coord.client.transport.resources == []


# --- sensor ------------------------------------------------------------------

def _coord(notifications: Notifications | None) -> SimpleNamespace:
    return SimpleNamespace(
        client=SimpleNamespace(route=FAB),
        data=SimpleNamespace(notifications=notifications, state={}, ident={}),
        last_update_success=True,
        is_cm7=False,
    )


def test_sensor_shows_the_first_notification_and_lists_all() -> None:
    sensor = sensor_mod.MieleLanNotificationSensor(
        _coord(Notifications(info_ids=(990, 170, 4242), error_ids=(70000,)))
    )
    assert sensor.native_value == "close_door"
    assert sensor.extra_state_attributes == {
        "active": ["close_door", "add_rinse_aid", "other"],
        "ids": [990, 170, 4242],
        "error_ids": [70000],
    }
    assert set(sensor.options) == {"none", *NOTIFICATION_KEYS}


def test_sensor_shows_none_without_a_notification() -> None:
    sensor = sensor_mod.MieleLanNotificationSensor(_coord(Notifications()))
    assert sensor.native_value == "none"
    assert sensor.extra_state_attributes == {"active": [], "ids": [], "error_ids": []}


@pytest.mark.asyncio
async def test_entities_appear_once_the_leaf_has_answered(make_coordinator) -> None:
    coord = make_coordinator([])
    hass = coord.hass
    unloads: list = []
    entry = fake_entry("e", unloads)
    entry.runtime_data = MieleLanRuntimeData(coordinators={FAB: coord})
    added: list = []
    await sensor_mod.async_setup_entry(hass, entry, added.extend)
    await event_mod.async_setup_entry(hass, entry, added.extend)

    def notification_entities() -> list[str]:
        return sorted(
            type(e).__name__ for e in added
            if isinstance(e, (sensor_mod.MieleLanNotificationSensor, event_mod.MieleLanNotificationEvent))
        )

    assert notification_entities() == []

    coord._data.notifications = Notifications()
    coord.async_update_listeners()
    coord.async_update_listeners()
    assert notification_entities() == ["MieleLanNotificationEvent", "MieleLanNotificationSensor"]

    run_unloads(unloads)
    await hass.async_stop(force=True)


# --- event -------------------------------------------------------------------

def _event(notifications: Notifications):
    coord = _coord(notifications)
    entity = event_mod.MieleLanNotificationEvent(coord)
    entity._trigger_event = Mock()
    entity.async_write_ha_state = Mock()
    return entity, coord


def _fired(entity) -> list[tuple]:
    fired = [call.args for call in entity._trigger_event.call_args_list]
    entity._trigger_event.reset_mock()
    return fired


def test_event_fires_once_for_each_new_notification() -> None:
    entity, coord = _event(Notifications())
    entity._handle_coordinator_update()
    assert _fired(entity) == []

    coord.data.notifications = Notifications(info_ids=(990,))
    entity._handle_coordinator_update()
    assert _fired(entity) == [("close_door", {"id": 990})]

    coord.data.notifications = Notifications(info_ids=(990, 170))
    entity._handle_coordinator_update()
    entity._handle_coordinator_update()
    assert _fired(entity) == [("add_rinse_aid", {"id": 170})]


def test_event_fires_again_when_a_notification_comes_back() -> None:
    entity, coord = _event(Notifications(info_ids=(171,)))
    entity._handle_coordinator_update()
    coord.data.notifications = Notifications()  # switched off
    entity._handle_coordinator_update()
    coord.data.notifications = Notifications(info_ids=(171,))
    entity._handle_coordinator_update()
    assert _fired(entity) == [("add_salt", {"id": 171})] * 2


@pytest.mark.asyncio
async def test_event_fires_for_a_notification_in_the_read_that_created_it(monkeypatch) -> None:
    entity, _ = _event(Notifications(info_ids=(171,)))
    monkeypatch.setattr(
        event_mod.MieleLanEntity, "async_added_to_hass", AsyncMock(), raising=False
    )
    await entity.async_added_to_hass()
    assert _fired(entity) == [("add_salt", {"id": 171})]
    assert set(entity.event_types) == set(NOTIFICATION_KEYS)
