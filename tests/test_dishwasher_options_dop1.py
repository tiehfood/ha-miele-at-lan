"""Programme options of dishwashers on the old protocol, from Dop1 0x8907 (#125).

Captures are a G6840 dishwasher's (EK039W 02.72) answers to the read
'89070100'. The issue body: ECO (programme 28) chosen and not started, one
answer per option selection. The follow-up: QuickPowerWash (38) with Short,
programmed, waiting to start, running and ended; ack 3 while off, ack 2 while
on without a programme (Status 10).
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.helpers import entity_registry as er

from custom_components.miele_lan import binary_sensor
from custom_components.miele_lan.api import (
    build_dop1_dishwasher_selection_read_request,
    parse_dop1_ack,
    parse_dop1_dishwasher_selection,
)
from custom_components.miele_lan.const import DOMAIN, MieleAppliance
from custom_components.miele_lan.coordinator import (
    DISHWASHER_OPTIONS_RETRIES,
    LEAF_MAX_MISSES,
)
from custom_components.miele_lan.transport import NetworkConnectionError, NetworkTimeoutError
from tests.support import fake_entry, run_unloads

FAB = "000000000001"
DOP = f"/Devices/{FAB}/DOP/"

ECO_NONE = "89071101011C00000F000305042121040F"
ECO_SHORT = "89071101011C010001000337013221040F"
ECO_ENERGY_SAVE = "89071101011C02000200030F041021040F"
ECO_EXTRA_DRY = "89071101011C04000C000300043221040F"
ECO_INTENSIVE = "89071101011C08000C000313043221040F"
ECO_INTENSIVE_EXTRA_DRY = "89071101011C0C000C00030E044221040F"
QUICK_PROGRAMMED = "890711010126010001000307001010012D"
QUICK_RUNNING = "890711010126010001000306001010012D"
QUICK_NEAR_END = "890711010126010001000301001010012D"
QUICK_ENDED = "890711010126010001000300001010012D"
OFF = "89071103"
NO_PROGRAMME = "890711020002"

SHORT, ENERGY_SAVE, EXTRA_DRY, INTENSIVE = 1, 2, 4, 8


def _body(response: str) -> bytes:
    return json.dumps({"Response": response}).encode()


def _ok(response: str) -> tuple[int, bytes]:
    return 200, _body(response)


# --- request and parser -------------------------------------------------------

def test_read_request_is_object_8907_read_without_a_section() -> None:
    assert build_dop1_dishwasher_selection_read_request() == "89070100"


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (ECO_NONE, (28, 0, 0x0F)),
        (ECO_SHORT, (28, 1, 1)),
        (ECO_ENERGY_SAVE, (28, 2, 2)),
        (ECO_EXTRA_DRY, (28, 4, 0x0C)),
        (ECO_INTENSIVE, (28, 8, 0x0C)),
        (ECO_INTENSIVE_EXTRA_DRY, (28, 0x0C, 0x0C)),
        (QUICK_PROGRAMMED, (38, 1, 1)),
        (QUICK_ENDED, (38, 1, 1)),
    ],
)
def test_issue_captures(response: str, expected: tuple[int, int, int]) -> None:
    assert tuple(parse_dop1_dishwasher_selection(response)) == expected


@pytest.mark.parametrize(("response", "ack"), [(OFF, 3), (NO_PROGRAMME, 2)])
def test_answers_without_a_programme_give_no_options_but_their_ack(response, ack) -> None:
    assert parse_dop1_dishwasher_selection(response) is None
    assert parse_dop1_ack(_body(response)) == ack


@pytest.mark.parametrize(
    "response",
    [
        "89081101011C00000F000305042121040F",
        "12011101011C00000F000305042121040F",
        "89071102011C00000F000305042121040F",
        "89071105011C00000F000305042121040F",
        "8907110101260100010",
        "890711010126010001",
        "8907110101",
        "",
        "zz",
        "89071101011C00000F00030504212104GG",
    ],
    ids=[
        "object-8908", "object-1201", "ack-2-with-data", "ack-5-with-data",
        "odd-length", "5-data-bytes", "1-data-byte", "empty", "not-hex", "bad-digit",
    ],
)
def test_anything_else_gives_no_options(response: str) -> None:
    assert parse_dop1_dishwasher_selection(response) is None


def test_bit_7_is_not_an_option() -> None:
    assert tuple(parse_dop1_dishwasher_selection("89071101011C8100FF00")) == (28, 1, 0x7F)


# --- coordinator --------------------------------------------------------------

class _Dishwasher:
    """The client of an appliance whose /State is `state` and whose 0x8907
    answers come from `answers` in turn. DOP2 answers 404, as on the old
    protocol."""

    route = FAB
    host = "203.0.113.10"

    def __init__(self, answers: list[Any], state: dict[str, Any]) -> None:
        self.answers = list(answers)
        self.state = state
        self.posts: list[tuple[Any, tuple[int, ...]]] = []

    async def get_state(self) -> dict[str, Any]:
        return dict(self.state)

    async def read_setting_pf(self, pf_id: int) -> int | None:
        return None

    async def request(self, method, resource, *, body=None, allowed_status=(200,)):
        if method == "GET":
            return (200, b"{}") if resource == "/WLAN/" else (404, b"")
        assert (method, resource) == ("POST", DOP)
        self.posts.append((body, allowed_status))
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    @property
    def reads(self) -> int:
        return sum(1 for body, _ in self.posts if body == {"Request": "89070100"})


@pytest.fixture
def dishwasher(new_coordinator):
    built = []

    async def build(
        answers: list[Any],
        *,
        device_type: MieleAppliance = MieleAppliance.DISHWASHER,
        protocol: int = 2,
        **state: Any,
    ):
        client = _Dishwasher(answers, {"Status": 3, "ProgramID": 38, "RemainingTime": [0, 7]} | state)
        unloads: list = []
        entry = fake_entry("e", unloads)
        coord = new_coordinator(
            client, FAB, entry=entry,
            ident={"device_type": int(device_type), "protocol_version": protocol},
            publish=True, register="dish",
        )
        coord._ident_loaded = True
        await coord._async_update_data()
        assert client.posts == []
        built.append(unloads)
        return coord, client

    yield build
    for unloads in built:
        run_unloads(unloads)


async def _poll(coord, **state: Any) -> None:
    coord.client.state.update(state)
    data = await coord._async_update_data()
    assert data is coord._data
    assert coord._consecutive_poll_failures == 0


@pytest.mark.asyncio
async def test_read_is_a_signed_dop1_post_through_request(dishwasher) -> None:
    coord, client = await dishwasher([_ok(QUICK_PROGRAMMED)])
    await _poll(coord)
    [(body, allowed)] = client.posts
    assert body == {"Request": "89070100"}
    assert {200, 400, 403, 404, 500} <= set(allowed)


@pytest.mark.asyncio
async def test_a_programme_from_choice_to_switch_off(dishwasher) -> None:
    coord, client = await dishwasher(
        [_ok(QUICK_PROGRAMMED), _ok(QUICK_PROGRAMMED), _ok(QUICK_RUNNING)]
    )
    data = coord._data
    assert data.dishwasher_options is None
    await _poll(coord)
    assert (client.reads, data.dishwasher_options, data.dishwasher_options_seen) == (1, SHORT, SHORT)
    await _poll(coord)
    assert client.reads == 1

    await _poll(coord, Status=4, StartTime=[0, 2])
    assert client.reads == 2
    await _poll(coord, StartTime=[0, 1])
    await _poll(coord, StartTime=[0, 0])
    assert client.reads == 2

    await _poll(coord, Status=5, RemainingTime=[0, 6])
    assert client.reads == 3
    for status, minutes in ((5, 1), (6, 1), (5, 1), (7, 0)):
        await _poll(coord, Status=status, RemainingTime=[0, minutes], ProgramID=0 if status == 7 else 38)
    assert (client.reads, data.dishwasher_options) == (3, SHORT)

    await _poll(coord, Status=1, RemainingTime=[0, 0])
    assert (client.reads, data.dishwasher_options) == (3, 0)
    assert data.dishwasher_options_seen == SHORT


@pytest.mark.asyncio
async def test_start_within_a_poll_of_a_toggle_latches_what_started(dishwasher) -> None:
    coord, client = await dishwasher(
        [_ok(ECO_SHORT), _ok(ECO_ENERGY_SAVE)], ProgramID=28, RemainingTime=[1, 55]
    )
    await _poll(coord)
    assert coord._data.dishwasher_options == SHORT
    await _poll(coord, Status=5, RemainingTime=[4, 0])
    assert (client.reads, coord._data.dishwasher_options) == (2, ENERGY_SAVE)
    assert coord._data.dishwasher_options_seen == SHORT | ENERGY_SAVE


@pytest.mark.asyncio
async def test_first_poll_in_a_run_after_setup_latches(dishwasher) -> None:
    coord, client = await dishwasher([_ok(QUICK_RUNNING)], Status=5, RemainingTime=[0, 6])
    await _poll(coord)
    await _poll(coord, RemainingTime=[0, 5])
    await _poll(coord, Status=7, RemainingTime=[0, 0])
    assert (client.reads, coord._data.dishwasher_options) == (1, SHORT)


@pytest.mark.asyncio
async def test_every_option_selection_is_read_and_shown(dishwasher) -> None:
    selections = [
        (ECO_NONE, [4, 5], 0),
        (ECO_SHORT, [1, 55], SHORT),
        (ECO_ENERGY_SAVE, [4, 15], ENERGY_SAVE),
        (ECO_EXTRA_DRY, [4, 0], EXTRA_DRY),
        (ECO_INTENSIVE, [4, 19], INTENSIVE),
        (ECO_INTENSIVE_EXTRA_DRY, [4, 14], INTENSIVE | EXTRA_DRY),
    ]
    coord, client = await dishwasher([_ok(r) for r, _, _ in selections], ProgramID=28)
    for _, remaining, selected in selections:
        await _poll(coord, RemainingTime=remaining)
        assert coord._data.dishwasher_options == selected
    assert client.reads == len(selections)
    assert coord._data.dishwasher_options_seen == 0x0F


@pytest.mark.asyncio
async def test_ack_2_is_retried_on_the_next_poll(dishwasher) -> None:
    coord, client = await dishwasher([_ok(NO_PROGRAMME), _ok(QUICK_PROGRAMMED)])
    await _poll(coord)
    assert (client.reads, coord._data.dishwasher_options) == (1, None)
    assert coord._dishwasher_options_leaf.misses == 0
    await _poll(coord)
    assert (client.reads, coord._data.dishwasher_options) == (2, SHORT)
    await _poll(coord)
    assert client.reads == 2


@pytest.mark.asyncio
async def test_ack_2_after_an_answer_keeps_the_options_and_retries_twice(dishwasher) -> None:
    coord, client = await dishwasher(
        [_ok(QUICK_PROGRAMMED)] + [_ok(NO_PROGRAMME)] * 4 + [(200, _body("89071105"))] * 3
    )
    await _poll(coord)
    await _poll(coord, RemainingTime=[0, 8])
    for _ in range(DISHWASHER_OPTIONS_RETRIES + 2):
        await _poll(coord)
    assert client.reads == 1 + 1 + DISHWASHER_OPTIONS_RETRIES == 4
    assert coord._data.dishwasher_options == SHORT
    assert coord._dishwasher_options_leaf.misses == 0

    await _poll(coord, RemainingTime=[0, 9])
    assert client.reads == 5
    await _poll(coord, Status=5)
    assert client.reads == 6
    for _ in range(DISHWASHER_OPTIONS_RETRIES + 1):
        await _poll(coord)
    assert client.reads == 6 + DISHWASHER_OPTIONS_RETRIES == 8
    assert coord._data.dishwasher_options == SHORT


@pytest.mark.asyncio
async def test_a_dishwasher_that_always_answers_ack_2_stops_after_three_selections(dishwasher) -> None:
    coord, client = await dishwasher([_ok(NO_PROGRAMME)] * 20)
    for minutes in range(12):
        await _poll(coord, RemainingTime=[0, minutes // 3])
    await _poll(coord, Status=5)
    assert client.reads == LEAF_MAX_MISSES * (1 + DISHWASHER_OPTIONS_RETRIES) == 9
    assert coord._dishwasher_options_leaf.stopped
    await _poll(coord, Status=1)
    assert coord._data.dishwasher_options is None


@pytest.mark.asyncio
async def test_ack_3_is_never_retried(dishwasher) -> None:
    coord, client = await dishwasher([_ok(QUICK_PROGRAMMED), _ok(OFF), _ok(OFF)])
    await _poll(coord)
    await _poll(coord, RemainingTime=[0, 8])
    await _poll(coord)
    await _poll(coord)
    assert (client.reads, coord._data.dishwasher_options) == (2, SHORT)
    assert coord._dishwasher_options_leaf.misses == 0


@pytest.mark.asyncio
async def test_ack_3_before_an_answer_is_a_miss(dishwasher) -> None:
    coord, client = await dishwasher([_ok(OFF)] * 4)
    for minutes in range(5):
        await _poll(coord, RemainingTime=[0, minutes])
    assert client.reads == LEAF_MAX_MISSES


@pytest.mark.asyncio
@pytest.mark.parametrize("http", [403, 404])
async def test_unsupported_stops_the_reads_at_once(dishwasher, http: int) -> None:
    coord, client = await dishwasher([(http, b"")])
    await _poll(coord)
    await _poll(coord, RemainingTime=[0, 8])
    await _poll(coord, Status=5)
    await _poll(coord, Status=1)
    assert client.reads == 1
    assert coord._data.dishwasher_options is None


@pytest.mark.asyncio
@pytest.mark.parametrize("http", [403, 404])
async def test_unsupported_after_an_answer_forgets_the_options(dishwasher, http: int) -> None:
    coord, client = await dishwasher([_ok(QUICK_PROGRAMMED), (http, b"")])
    await _poll(coord)
    await _poll(coord, Status=5)
    await _poll(coord, Status=3, RemainingTime=[0, 8])
    assert client.reads == 2
    assert coord._data.dishwasher_options is None


FAILURES = [
    (400, b""),
    (500, b""),
    (500, b'{"Error": 20660}'),
    (200, b"not json"),
    (200, _body("89071101")),
    (200, b"{}"),
    NetworkTimeoutError("timeout"),
    NetworkConnectionError("refused"),
    RuntimeError("anything"),
]
FAILURE_IDS = ["400", "500", "500-body", "not-json", "ack-1-no-data", "no-response",
               "timeout", "refused", "exception"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES, ids=FAILURE_IDS)
async def test_failures_before_an_answer_are_misses_and_never_fail_the_poll(
    dishwasher, failure
) -> None:
    coord, client = await dishwasher([failure] * LEAF_MAX_MISSES)
    for minutes in range(LEAF_MAX_MISSES + 2):
        await _poll(coord, RemainingTime=[0, minutes])
    assert client.reads == LEAF_MAX_MISSES
    assert coord._data.dishwasher_options is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES, ids=FAILURE_IDS)
async def test_failures_after_an_answer_keep_the_options(dishwasher, failure) -> None:
    coord, client = await dishwasher(
        [_ok(QUICK_PROGRAMMED)] + [failure] * (LEAF_MAX_MISSES + 1) + [_ok(ECO_EXTRA_DRY)]
    )
    await _poll(coord)
    for minutes in range(LEAF_MAX_MISSES + 1):
        await _poll(coord, RemainingTime=[1, minutes])
        assert coord._data.dishwasher_options == SHORT
    await _poll(coord, RemainingTime=[2, 0])
    assert coord._data.dishwasher_options == EXTRA_DRY
    assert client.reads == LEAF_MAX_MISSES + 3


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [1, 2, 8, 9, 10, 12, 255])
async def test_idle_or_off_is_never_read_and_clears_to_off(dishwasher, status: int) -> None:
    coord, client = await dishwasher([_ok(QUICK_PROGRAMMED)])
    await _poll(coord)
    assert coord._data.dishwasher_options == SHORT
    await _poll(coord, Status=status)
    await _poll(coord, Status=status, RemainingTime=[0, 0])
    assert (client.reads, coord._data.dishwasher_options) == (1, 0)


@pytest.mark.asyncio
async def test_off_from_the_start_is_off_without_a_read(dishwasher) -> None:
    coord, client = await dishwasher([], Status=1)
    await _poll(coord)
    assert (client.posts, coord._data.dishwasher_options) == ([], 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [None, 0, "3"])
async def test_no_usable_status_changes_nothing(dishwasher, status) -> None:
    coord, client = await dishwasher([_ok(QUICK_PROGRAMMED)])
    await _poll(coord, Status=status)
    assert (client.posts, coord._data.dishwasher_options) == ([], None)
    await _poll(coord, Status=3)
    await _poll(coord, Status=status, RemainingTime=[0, 0])
    assert (client.reads, coord._data.dishwasher_options) == (1, SHORT)


@pytest.mark.asyncio
async def test_switched_on_again_reads_again(dishwasher) -> None:
    coord, client = await dishwasher([_ok(QUICK_PROGRAMMED), _ok(QUICK_PROGRAMMED)])
    await _poll(coord)
    await _poll(coord, Status=1)
    await _poll(coord, Status=3)
    assert (client.reads, coord._data.dishwasher_options) == (2, SHORT)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("device_type", "protocol"),
    [
        (MieleAppliance.DISHWASHER, 4),
        (MieleAppliance.DISHWASHER, 3),
        (MieleAppliance.DISHWASHER_PROFESSIONAL, 2),
        (MieleAppliance.WASHING_MACHINE, 2),
        (MieleAppliance.HOOD, 2),
        (MieleAppliance.DISH_WARMER, 2),
        (MieleAppliance.COFFEE_SYSTEM, 2),
        (MieleAppliance.OVEN, 2),
    ],
)
async def test_other_appliances_are_never_read(dishwasher, device_type, protocol) -> None:
    coord, client = await dishwasher([], device_type=device_type, protocol=protocol)
    await _poll(coord)
    await _poll(coord, Status=5)
    assert client.reads == 0
    assert coord._data.dishwasher_options is None
    assert not coord.dishwasher_options_supported


@pytest.mark.asyncio
async def test_semi_professional_dishwasher_is_read(dishwasher) -> None:
    coord, client = await dishwasher(
        [_ok(QUICK_PROGRAMMED)], device_type=MieleAppliance.DISHWASHER_SEMI_PROFESSIONAL
    )
    await _poll(coord)
    assert client.reads == 1


@pytest.mark.asyncio
async def test_programme_0_means_no_option(dishwasher) -> None:
    coord, client = await dishwasher([_ok(QUICK_PROGRAMMED), _ok("890711010100000F0003")])
    await _poll(coord)
    await _poll(coord, ProgramID=0)
    assert coord._data.dishwasher_options == 0
    assert coord._data.dishwasher_options_seen == SHORT


# --- entities -----------------------------------------------------------------

def _keys(batches: list[list]) -> list[str]:
    return [e.entity_description.key for batch in batches for e in batch
            if isinstance(e, binary_sensor.MieleLanDishwasherOptionBinarySensor)]


def _options(batches: list[list]) -> dict[str, Any]:
    return {e.entity_description.key: e for batch in batches for e in batch
            if isinstance(e, binary_sensor.MieleLanDishwasherOptionBinarySensor)}


async def _setup(coord, registered: tuple[str, ...] = ()) -> list[list]:
    registry = er.async_get(coord.hass)
    for key in registered:
        registry.async_get_or_create("binary_sensor", DOMAIN, f"{FAB}_{key}")
    batches: list[list] = []
    await binary_sensor.async_setup_entry(coord.hass, coord.entry, batches.append)
    return batches


@pytest.mark.asyncio
async def test_g6840_gets_exactly_its_four_options(dishwasher) -> None:
    coord, client = await dishwasher(
        [_ok(ECO_SHORT), _ok(ECO_NONE), _ok(ECO_INTENSIVE)], ProgramID=28, RemainingTime=[1, 55]
    )
    batches = await _setup(coord)
    assert _keys(batches) == []

    await _poll(coord)
    coord.async_update_listeners()
    assert _keys(batches) == ["option_short"]

    await _poll(coord, RemainingTime=[4, 5])
    coord.async_update_listeners()
    assert sorted(_keys(batches)) == sorted([
        "option_short", "option_energy_save", "option_extra_dry", "option_intensive_lower_basket",
    ])

    await _poll(coord, RemainingTime=[4, 19])
    coord.async_update_listeners()
    entities = _options(batches)
    assert len(_keys(batches)) == 4
    assert {k: e.is_on for k, e in entities.items()} == {
        "option_short": False,
        "option_energy_save": False,
        "option_extra_dry": False,
        "option_intensive_lower_basket": True,
    }
    assert entities["option_short"].translation_key == "option_short"
    assert entities["option_short"].unique_id == f"{FAB}_option_short"


@pytest.mark.asyncio
async def test_restored_options_are_unknown_until_read_and_off_when_switched_off(dishwasher) -> None:
    coord, client = await dishwasher([_ok(QUICK_PROGRAMMED)], Status=1)
    batches = await _setup(coord, registered=("option_short", "option_soak"))
    entities = _options(batches)
    assert sorted(entities) == ["option_short", "option_soak"]
    assert sorted(_keys(batches[:1])) == ["option_short", "option_soak"]
    assert {k: e.is_on for k, e in entities.items()} == {"option_short": None, "option_soak": None}

    await _poll(coord)
    assert {k: e.is_on for k, e in entities.items()} == {"option_short": False, "option_soak": False}
    await _poll(coord, Status=3)
    coord.async_update_listeners()
    assert {k: e.is_on for k, e in entities.items()} == {"option_short": True, "option_soak": False}
    assert len(_keys(batches)) == 2


@pytest.mark.asyncio
async def test_a_dop2_dishwasher_gets_no_option_sensor(dishwasher) -> None:
    coord, _ = await dishwasher([], protocol=4)
    coord._data.dishwasher_options_seen = 0x7F
    batches = await _setup(coord, registered=("option_short",))
    coord.async_update_listeners()
    assert _keys(batches) == []


@pytest.mark.asyncio
async def test_every_option_bit_has_its_own_sensor(dishwasher) -> None:
    coord, _ = await dishwasher([])
    coord._data.dishwasher_options_seen = 0x7F
    coord._data.dishwasher_options = 0x50
    batches = await _setup(coord)
    assert {k: e.is_on for k, e in _options(batches).items()} == {
        "option_short": False,
        "option_energy_save": False,
        "option_extra_dry": False,
        "option_intensive_lower_basket": False,
        "option_soak": True,
        "option_pre_wash": False,
        "option_additional_drying": True,
    }


@pytest.mark.asyncio
async def test_options_toggled_after_a_restart_do_not_stop_the_reads(dishwasher) -> None:
    """Each new selection lands in the busy window, the retry after it answers."""
    coord, client = await dishwasher(
        [_ok(NO_PROGRAMME)] * 3 + [_ok(QUICK_PROGRAMMED)]
    )
    for minutes in (8, 9, 10):
        await _poll(coord, RemainingTime=[0, minutes])
    assert coord._dishwasher_options_leaf.misses == 0
    await _poll(coord)
    assert (client.reads, coord._data.dishwasher_options) == (4, SHORT)
