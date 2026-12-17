"""CM7 coffee machine messages from DOP2 2/131, GLOBAL_NTFCTN_Show (#121).

A CM7750 (protocol 4) waiting on its owner at the panel served /State
ProgramID 24060, ProgramPhase 10001, Status 5 for both a coffee pot and a
tea pot prompt; 2/131 told them apart: 25025, which the panel shows as
"check level in water container, bean container and waste container", and
25007 "fill and replace the water container".
"""
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.miele_lan import coordinator as coordinator_mod
from custom_components.miele_lan import event as event_mod
from custom_components.miele_lan import sensor as sensor_mod
from custom_components.miele_lan import transport
from custom_components.miele_lan.api import MieleLanClient
from custom_components.miele_lan.const import (
    CM7_NOTIFICATION_KEYS,
    CM7_NOTIFICATION_LABELS,
    NOTIFICATION_KEYS,
    MieleAppliance,
    notification_key,
)
from custom_components.miele_lan.dop2 import Notifications, parse_notifications
from tests.support import (
    FakeSession,
    ScriptedTransport,
    attach_wire,
    fake_entry,
    fixture_bytes,
    run_unloads,
)
from tests.test_dishwasher_notifications import _g7310
from tests.test_request_trace import (
    DATE,
    GROUP_ID,
    GROUP_KEY,
    HOST,
    SCENARIOS,
    _Clock,
    _responder,
)

FAB = "000000000001"
LEAF = f"/Devices/{FAB}/DOP2/2/131?idx1=0&idx2=0"
COFFEE_POT = fixture_bytes("cm7750_dop2_131_coffee_pot.hex")
TEA_POT = fixture_bytes("cm7750_dop2_131_tea_pot.hex")
PROMPT = {"Status": 5, "ProgramType": 0, "ProgramID": 24060, "ProgramPhase": 10001}


def _with_query(query_id: int) -> bytes:
    """The coffee pot read with `query_id` in its empty field 4 slot."""
    slot = bytes.fromhex("00042100010003000107")
    at = COFFEE_POT.rindex(slot) + len(slot)
    assert COFFEE_POT[at:at + 2] == b"\x00\x00"
    return COFFEE_POT[:at] + struct.pack(">H", query_id) + COFFEE_POT[at + 2:]


# --- parser ------------------------------------------------------------------

def test_coffee_pot_prompt() -> None:
    assert len(COFFEE_POT) == 143
    assert parse_notifications(COFFEE_POT) == Notifications(info_ids=(25025,))


def test_tea_pot_prompt() -> None:
    assert len(TEA_POT) == 143
    assert parse_notifications(TEA_POT) == Notifications(info_ids=(25007,))


def test_a_query_is_listed() -> None:
    parsed = parse_notifications(_with_query(25802))
    assert parsed == Notifications(info_ids=(25025,), query_ids=(25802,))


# --- id table ----------------------------------------------------------------

OWNER_IDS = (
    25000, 25001, 25002, 25007, 25009, 25010, 25011, 25012, 25021, 25025,
    25027, 25028, 25029, 25030, 25032, 25202, 25203, 25204, 25245, 25400,
    25412, 25802, 25804, 25805, 25806, 25808, 25809,
)


@pytest.mark.parametrize("message_id", OWNER_IDS)
def test_owner_messages_have_a_label(message_id: int) -> None:
    assert notification_key(message_id, CM7_NOTIFICATION_LABELS) != "other"


# Ids the app's CM7 table gives the same text key.
@pytest.mark.parametrize(
    "ids",
    [(25021, 25400), (25027, 25029), (25030, 25412), (25204, 25806)],
)
def test_ids_with_one_app_text_share_a_label(ids: tuple[int, int]) -> None:
    assert len({CM7_NOTIFICATION_LABELS[i] for i in ids}) == 1


def test_the_table_holds_only_the_owner_messages() -> None:
    assert set(CM7_NOTIFICATION_LABELS) == set(OWNER_IDS)
    assert notification_key(25411, CM7_NOTIFICATION_LABELS) == "other"


def test_coffee_pot_prompt_is_the_check_levels_message() -> None:
    """The panel shows the 25245 text for 25025, tank in or out (#121)."""
    assert (
        notification_key(25025, CM7_NOTIFICATION_LABELS)
        == notification_key(25245, CM7_NOTIFICATION_LABELS)
        == "check_container_levels"
    )


def test_close_door_is_the_dishwasher_key() -> None:
    assert CM7_NOTIFICATION_LABELS[25000] == notification_key(990) == "close_door"


# --- coordinator -------------------------------------------------------------

@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(coordinator_mod.time, "monotonic", lambda: now["t"])
    return now


@pytest.fixture
def make_coordinator(new_coordinator, clock):
    def make(answers: list, state=None, model="CM7750", protocol_version=4):
        transport_ = ScriptedTransport(answers)
        client = SimpleNamespace(
            request=transport_.request, transport=transport_,
            wake=AsyncMock(return_value={}), route=FAB,
        )
        coord = new_coordinator(
            client, FAB,
            entry=fake_entry("e"),
            ident={
                "device_type": int(MieleAppliance.COFFEE_SYSTEM),
                "protocol_version": protocol_version,
                "tech_type": model,
            },
            state=dict(PROMPT if state is None else state),
            publish=True,
        )
        coord._start_cm7_notifications()  # as the first refresh does
        return coord

    return make


@pytest.mark.parametrize(
    "state",
    [
        {"Status": 5, "ProgramID": 24030, "ProgramPhase": 24002},
        {"Status": 2, "ProgramID": 24000, "ProgramPhase": 10000},
        {"Status": 5, "ProgramID": 24060},
        {"Status": 1, "ProgramID": 24060, "ProgramPhase": 10001},
        {"Status": 0, "ProgramID": 24060, "ProgramPhase": 10001},
        {"ProgramID": 24060, "ProgramPhase": 10001},
        {"Status": "5", "ProgramID": 24060, "ProgramPhase": 10001},
    ],
)
@pytest.mark.asyncio
async def test_no_read_outside_a_message(make_coordinator, clock, state) -> None:
    coord = make_coordinator([], state=state)
    for _ in range(3):
        await coord._maybe_refresh_notifications()
        clock["t"] += 600
    assert coord.client.transport.resources == []
    assert coord._data.notifications == Notifications()


@pytest.mark.parametrize("phase", [10001, 10003])
@pytest.mark.parametrize("program_id", [24060, 24030, 0])
@pytest.mark.asyncio
async def test_every_poll_in_a_message_reads_once(make_coordinator, clock, phase, program_id) -> None:
    coord = make_coordinator(
        [(200, COFFEE_POT), (200, TEA_POT)],
        state={"Status": 5, "ProgramID": program_id, "ProgramPhase": phase},
    )
    await coord._maybe_refresh_notifications()
    assert coord._data.notifications.info_ids == (25025,)
    clock["t"] += 10
    await coord._maybe_refresh_notifications()
    assert coord._data.notifications.info_ids == (25007,)
    assert coord.client.transport.resources == [LEAF] * 2


@pytest.mark.asyncio
async def test_leaving_the_message_empties_the_list_without_a_read(make_coordinator, clock) -> None:
    coord = make_coordinator([(200, COFFEE_POT), (200, COFFEE_POT)])
    await coord._maybe_refresh_notifications()
    assert coord._data.notifications.info_ids == (25025,)

    coord._data.state = {"Status": 5, "ProgramID": 24030, "ProgramPhase": 24002}
    await coord._maybe_refresh_notifications()
    assert coord._data.notifications == Notifications()
    assert coord.client.transport.resources == [LEAF]

    coord._data.state = dict(PROMPT)
    await coord._maybe_refresh_notifications()
    assert coord._data.notifications.info_ids == (25025,)
    assert coord.client.transport.resources == [LEAF] * 2


@pytest.mark.parametrize("status", [403, 404])
@pytest.mark.asyncio
async def test_a_leaf_the_firmware_does_not_have_is_not_read_again(
    make_coordinator, clock, status
) -> None:
    coord = make_coordinator([(status, b"")])
    await coord._maybe_refresh_notifications()
    assert coord._data.notifications == Notifications()
    for state in ({"Status": 2, "ProgramPhase": 10000}, PROMPT, PROMPT):
        coord._data.state = dict(state)
        clock["t"] += 600
        await coord._maybe_refresh_notifications()
    assert coord.client.transport.resources == [LEAF]
    assert coord._data.notifications == Notifications()


@pytest.mark.asyncio
async def test_a_failed_read_keeps_the_last_list(make_coordinator, clock) -> None:
    coord = make_coordinator(
        [(200, COFFEE_POT), TimeoutError(), (500, b""), (500, b'{"Error": 20660}'), (200, TEA_POT)]
    )
    await coord._maybe_refresh_notifications()
    for _ in range(3):
        clock["t"] += 10
        await coord._maybe_refresh_notifications()
        assert coord._data.notifications.info_ids == (25025,)
    clock["t"] += 10
    await coord._maybe_refresh_notifications()
    assert coord._data.notifications.info_ids == (25007,)
    assert coord.client.transport.resources == [LEAF] * 5
    assert not coord._notifications_leaf.stopped


@pytest.mark.asyncio
async def test_a_failed_first_read_still_shows_an_empty_list(make_coordinator) -> None:
    coord = make_coordinator([TimeoutError()])
    await coord._maybe_refresh_notifications()
    assert coord._data.notifications == Notifications()


@pytest.mark.parametrize(
    ("model", "protocol_version"), [("CVA7440", 4), ("CM7750", 2), ("CM6350", 4)]
)
@pytest.mark.asyncio
async def test_other_coffee_machines_are_not_read(
    make_coordinator, model, protocol_version
) -> None:
    coord = make_coordinator([], model=model, protocol_version=protocol_version)
    await coord._maybe_refresh_notifications()
    assert coord.client.transport.resources == []
    assert coord._data.notifications is None


@pytest.mark.asyncio
async def test_entities_exist_from_setup_before_any_read(new_coordinator, monkeypatch) -> None:
    """Driven through the real first refresh and platform setup."""
    monkeypatch.setattr(coordinator_mod, "time", _Clock())
    monkeypatch.setattr(transport, "http_date", lambda: DATE)
    session = FakeSession(_responder(SCENARIOS["coffee_cm7_prompt"]))
    client = attach_wire(MieleLanClient.from_hex(HOST, GROUP_ID, GROUP_KEY, FAB), session)
    unloads: list = []
    entry = fake_entry("e", unloads)
    coord = new_coordinator(client, FAB, entry=entry, register=FAB)

    coord.data = await coord._async_update_data()
    assert coord.data.notifications == Notifications()
    assert not any("/DOP2/" in r.path for r in session.requests)

    added: list = []
    await sensor_mod.async_setup_entry(coord.hass, entry, added.extend)
    await event_mod.async_setup_entry(coord.hass, entry, added.extend)
    sensors = [e for e in added if isinstance(e, sensor_mod.MieleLanNotificationSensor)]
    events = [e for e in added if isinstance(e, event_mod.MieleLanNotificationEvent)]
    assert len(sensors) == len(events) == 1
    assert sensors[0].native_value == "none"

    coord.data = await coord._async_update_data()
    assert [r.path for r in session.requests].count(LEAF) == 1
    assert sensors[0].native_value == "check_container_levels"

    run_unloads(unloads)
    await coord.hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_other_coffee_machines_get_no_entities(new_coordinator) -> None:
    unloads: list = []
    entry = fake_entry("e", unloads)
    coord = new_coordinator(
        SimpleNamespace(route=FAB), FAB, entry=entry, register=FAB, publish=True,
        ident={"device_type": int(MieleAppliance.COFFEE_SYSTEM), "protocol_version": 4,
               "tech_type": "CVA7440"},
        state=dict(PROMPT),
    )
    coord._start_cm7_notifications()
    added: list = []
    await sensor_mod.async_setup_entry(coord.hass, entry, added.extend)
    await event_mod.async_setup_entry(coord.hass, entry, added.extend)
    coord.async_update_listeners()
    assert not [
        e for e in added
        if isinstance(e, (sensor_mod.MieleLanNotificationSensor, event_mod.MieleLanNotificationEvent))
    ]
    run_unloads(unloads)
    await coord.hass.async_stop(force=True)


# --- sensor and event --------------------------------------------------------

def _coord(notifications: Notifications, cm7: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        client=SimpleNamespace(route=FAB),
        data=SimpleNamespace(notifications=notifications, state={}, ident={}),
        last_update_success=True,
        is_cm7=cm7,
    )


def test_sensor_shows_the_message() -> None:
    sensor = sensor_mod.MieleLanNotificationSensor(_coord(Notifications(info_ids=(25025,))))
    assert sensor.native_value == "check_container_levels"
    assert sensor.extra_state_attributes == {
        "active": ["check_container_levels"],
        "ids": [25025],
        "error_ids": [],
        "query_ids": [],
    }


def test_sensor_lists_a_query_after_the_infos() -> None:
    sensor = sensor_mod.MieleLanNotificationSensor(
        _coord(Notifications(info_ids=(25411,), query_ids=(25809,)))
    )
    assert sensor.native_value == "other"
    assert sensor.extra_state_attributes == {
        "active": ["other", "empty_waste_container"],
        "ids": [25411, 25809],
        "error_ids": [],
        "query_ids": [25809],
    }


def test_sensor_shows_none_without_a_message() -> None:
    sensor = sensor_mod.MieleLanNotificationSensor(_coord(Notifications()))
    assert sensor.native_value == "none"
    assert sensor.extra_state_attributes["query_ids"] == []


def test_options_are_the_cm7_keys_only() -> None:
    sensor = sensor_mod.MieleLanNotificationSensor(_coord(Notifications()))
    assert sensor.options == ["none", *CM7_NOTIFICATION_KEYS]
    assert "add_salt" not in sensor.options
    assert sensor.options[-1] == "other"


def test_a_dishwasher_ignores_queries() -> None:
    sensor = sensor_mod.MieleLanNotificationSensor(
        _coord(Notifications(info_ids=(170,), query_ids=(5,)), cm7=False)
    )
    assert sensor.native_value == "add_rinse_aid"
    assert sensor.extra_state_attributes == {
        "active": ["add_rinse_aid"], "ids": [170], "error_ids": [],
    }
    assert sensor.options == ["none", *NOTIFICATION_KEYS]
    entity, _ = _event(Notifications(info_ids=(170,), query_ids=(5,)), cm7=False)
    entity._handle_coordinator_update()
    assert _fired(entity) == [("add_rinse_aid", {"id": 170})]
    assert entity.event_types == NOTIFICATION_KEYS


def _event(notifications: Notifications, cm7: bool = True):
    coord = _coord(notifications, cm7)
    entity = event_mod.MieleLanNotificationEvent(coord)
    entity._trigger_event = Mock()
    entity.async_write_ha_state = Mock()
    return entity, coord


def _fired(entity) -> list[tuple]:
    fired = [call.args for call in entity._trigger_event.call_args_list]
    entity._trigger_event.reset_mock()
    return fired


def test_event_fires_once_for_a_message() -> None:
    entity, coord = _event(Notifications())
    assert entity.event_types == CM7_NOTIFICATION_KEYS
    entity._handle_coordinator_update()
    assert _fired(entity) == []

    coord.data.notifications = Notifications(info_ids=(25025,))
    entity._handle_coordinator_update()
    entity._handle_coordinator_update()
    assert _fired(entity) == [("check_container_levels", {"id": 25025})]


def test_event_fires_once_for_a_query() -> None:
    entity, coord = _event(Notifications())
    coord.data.notifications = Notifications(query_ids=(25802,))
    entity._handle_coordinator_update()
    entity._handle_coordinator_update()
    assert _fired(entity) == [("water_container_empty_continue", {"id": 25802})]


def test_event_fires_again_on_the_next_prompt() -> None:
    entity, coord = _event(Notifications(info_ids=(25025,)))
    entity._handle_coordinator_update()
    coord.data.notifications = Notifications()  # the poll after the prompt
    entity._handle_coordinator_update()
    coord.data.notifications = Notifications(info_ids=(25025,))
    entity._handle_coordinator_update()
    assert _fired(entity) == [("check_container_levels", {"id": 25025})] * 2


@pytest.mark.asyncio
async def test_a_push_that_leaves_the_message_empties_the_list(make_coordinator) -> None:
    """With push active the next poll is up to a minute away."""
    from custom_components.miele_lan.push_listener import PushEvent

    coord = make_coordinator([(200, COFFEE_POT)])
    await coord._maybe_refresh_notifications()
    assert coord._data.notifications.info_ids == (25025,)

    def push(content):
        coord.apply_push(PushEvent(
            peer_fab=FAB, resource=f"/Devices/{FAB}/State/",
            content=content, host_name=None, raw_plain="",
        ))

    push({"Status": 5})
    assert coord._data.notifications.info_ids == (25025,)
    push({"ProgramID": 24030, "ProgramPhase": 24002})
    assert coord._data.notifications == Notifications()


# --- push into a message -----------------------------------------------------

STATE_RES = f"/Devices/{FAB}/State/"


def _push(coord, content, resource: str = STATE_RES) -> None:
    from custom_components.miele_lan.push_listener import PushEvent

    coord.apply_push(PushEvent(
        peer_fab=FAB, resource=resource, content=content, host_name=None, raw_plain="",
    ))


def _record_tasks(coord) -> list[tuple]:
    """Stub the entry's async_create_background_task and the refresh it runs."""
    tasks: list[tuple] = []
    coord.entry.async_create_background_task = lambda hass, coro, name: tasks.append(
        (hass, coro, name)
    )
    coord.async_request_refresh = AsyncMock()
    coord.async_set_updated_data = Mock()
    return tasks


@pytest.mark.parametrize(
    ("state", "phase"),
    [
        ({"Status": 2, "ProgramID": 24000, "ProgramPhase": 10000}, 10001),
        ({"Status": 5, "ProgramID": 24030, "ProgramPhase": 24002}, 10003),
        ({"Status": 5, "ProgramID": 24060}, 10001),
    ],
)
@pytest.mark.asyncio
async def test_a_push_into_a_message_refreshes_once(make_coordinator, state, phase) -> None:
    """With push active the poll that reads 2/131 is up to a minute away."""
    coord = make_coordinator([], state=state)
    tasks = _record_tasks(coord)
    interval = coord.update_interval

    _push(coord, {"Status": 5, "ProgramID": 24060, "ProgramPhase": phase})
    _push(coord, {"Status": 5})
    _push(coord, {"ProgramPhase": phase})

    assert len(tasks) == 1
    hass, coro, _ = tasks[0]
    assert hass is coord.hass
    coord.async_request_refresh.assert_called_once_with()
    await coro
    coord.async_request_refresh.assert_awaited_once()
    assert coord.client.transport.resources == []
    coord.async_set_updated_data.assert_not_called()
    assert coord.update_interval == interval


@pytest.mark.parametrize(
    ("state", "content"),
    [
        (PROMPT, {"ProgramPhase": 10001}),
        (PROMPT, {"Status": 5}),
        (PROMPT, {"ProgramPhase": 10003}),
        ({**PROMPT, "ProgramPhase": 10003}, {"ProgramPhase": 10001}),
        (PROMPT, {"ProgramID": 24030, "ProgramPhase": 24002}),
        ({"Status": 2, "ProgramID": 24000, "ProgramPhase": 10000}, {"ProgramPhase": 24002}),
    ],
)
@pytest.mark.asyncio
async def test_other_pushes_do_not_refresh(make_coordinator, state, content) -> None:
    coord = make_coordinator([], state=state)
    tasks = _record_tasks(coord)
    _push(coord, content)
    assert tasks == []
    coord.async_request_refresh.assert_not_called()


@pytest.mark.parametrize(
    ("model", "protocol_version"), [("CVA7440", 4), ("CM7750", 2)]
)
@pytest.mark.asyncio
async def test_other_coffee_machines_do_not_refresh_on_a_push(
    make_coordinator, model, protocol_version
) -> None:
    coord = make_coordinator(
        [], state={"Status": 2, "ProgramPhase": 10000},
        model=model, protocol_version=protocol_version,
    )
    tasks = _record_tasks(coord)
    _push(coord, {"Status": 5, "ProgramPhase": 10001})
    assert tasks == []
    coord.async_request_refresh.assert_not_called()


@pytest.mark.asyncio
async def test_a_dishwasher_does_not_refresh_on_a_push(new_coordinator) -> None:
    coord = new_coordinator(
        SimpleNamespace(route=FAB), FAB, entry=fake_entry("e"), publish=True,
        ident={"device_type": int(MieleAppliance.DISHWASHER), "protocol_version": 4},
        state={"Status": 2, "ProgramPhase": 10000},
    )
    tasks = _record_tasks(coord)
    _push(coord, {"Status": 5, "ProgramPhase": 10001})
    assert tasks == []
    coord.async_request_refresh.assert_not_called()


@pytest.mark.asyncio
async def test_a_stopped_leaf_does_not_refresh_on_a_push(make_coordinator) -> None:
    coord = make_coordinator([(404, b"")])
    await coord._maybe_refresh_notifications()
    assert coord._notifications_leaf.stopped
    coord._data.state = {"Status": 2, "ProgramPhase": 10000}
    tasks = _record_tasks(coord)
    _push(coord, {"Status": 5, "ProgramPhase": 10001})
    assert tasks == []
    coord.async_request_refresh.assert_not_called()


@pytest.mark.parametrize(
    ("resource", "content"),
    [
        (f"/Devices/{FAB}/Ident/", {"ProgramPhase": 10001}),
        (f"/Devices/{FAB}/Other/", {"ProgramPhase": 10001}),
        (STATE_RES, {}),
        (STATE_RES, None),
    ],
)
@pytest.mark.asyncio
async def test_a_push_without_state_content_does_not_refresh(
    make_coordinator, resource, content
) -> None:
    coord = make_coordinator([], state={"Status": 2, "ProgramPhase": 10000})
    tasks = _record_tasks(coord)
    _push(coord, content, resource)
    assert tasks == []
    coord.async_request_refresh.assert_not_called()
