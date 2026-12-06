"""Characterisation snapshot of the optional reads when they fail.

tests/test_request_trace.py pins the requests while every leaf answers. This
module pins what the coordinator does when the periodic optional reads do
not: /WLAN/, DOP2 2/119, 2/1585 with the dishwasher's quick read, 2/1584,
2/1574, 2/131 and the hood's Dop1 filter grades. Each scenario scripts the
appliance's answers (403, 404, 500 with and without a body, timeouts,
refused connections, a refused wake) and records for every poll:
  * every request on the wire as method and path, the wake PUT /State and the
    Dop1 POSTs included, a Dop1 read with the setting id from its decrypted
    body;
  * every asyncio.sleep the poll awaited, in seconds;
  * the interval the poll chose for the next one;
  * which data targets are present afterwards: device_context, door_state,
    program_list, dryer_options, notifications ("notifications (empty)" when
    none is active), the dop2 keys hours_of_operation, grease_filter_grade and
    charcoal_filter_grade, and wlan.

A real MieleLanCoordinator drives a real MieleLanClient whose aiohttp session
is a FakeSession, on the controllable clock of test_request_trace.py. A
timeout is asyncio.TimeoutError and a refused connection aiohttp.ClientError,
raised by the transport as aiohttp raises them; asyncio.sleep only records.
Nothing is pushed, so a running programme is polled every 10 s; the first
refresh runs at t=0 and skips the DOP2 and filter reads.

The snapshot pins today's behaviour as it is. A failed /WLAN/ read waits the
normal five minutes and a failed hood filter read the full hour, like a
successful one, so a struggling module is not asked on every poll. A later
change to any of these rules has to show up as a deliberate diff of
tests/snapshots/optional_read_failures.json. Consecutive identical polls are
folded into one row. Regenerate on purpose and review the diff:

    MIELE_UPDATE_SNAPSHOTS=1 virtenv/bin/python -m pytest tests/test_optional_read_failures.py
"""
from __future__ import annotations

import asyncio
import json
import os
from collections import Counter
from pathlib import Path
from typing import Any, Callable

import aiohttp
import pytest

from custom_components.miele_lan import coordinator as coordinator_mod
from custom_components.miele_lan.api import MieleLanClient, build_dop1_setting_pf_read_request
from custom_components.miele_lan.const import (
    PF_DA_FETTFILTER_GRENZE_AKTUELL,
    PF_DA_KOHLEFILTER_GRENZE_AKTUELL,
    MieleAppliance,
)
from custom_components.miele_lan.coordinator import MieleLanData
from custom_components.miele_lan import transport
from tests.support import FakeSession, WireRequest, attach_wire, decrypt_request, fixture_bytes
from tests.test_dishwasher_notifications import G7310_LID_OPEN_AND_DISK_CHANGE, G7655_EMPTY
from tests.test_hours_of_operation_laundry import WCR890_BEFORE

SNAPSHOT = Path(__file__).parent / "snapshots" / "optional_read_failures.json"
UPDATE = os.environ.get("MIELE_UPDATE_SNAPSHOTS") == "1"

GROUP_ID = "00" * 8
GROUP_KEY = "11" * 64
HOST = "203.0.113.10"
FAB = "000000000001"
DEVICE = f"/Devices/{FAB}"
DATE = "Thu, 01 Jan 2026 12:00:00 GMT"
RUNNING = {"Status": 5, "ProgramID": 1, "RemainingTime": [0, 42]}
SWITCHED_ON = {"Status": 2}
SWITCHED_OFF = {"Status": 1}

STATE = f"GET {DEVICE}/State"
IDENT = f"GET {DEVICE}/Ident"
WLAN = "GET /WLAN/"
WAKE = f"PUT {DEVICE}/State"
HOURS = f"GET {DEVICE}/DOP2/2/119"
CONTEXT = f"GET {DEVICE}/DOP2/2/1585?idx1=0&idx2=0"
PROGRAMS = f"GET {DEVICE}/DOP2/2/1584?idx1=0&idx2=0"
DRYER_OPTIONS = f"GET {DEVICE}/DOP2/2/1574?idx1=0&idx2=0"
NOTIFICATIONS = f"GET {DEVICE}/DOP2/2/131?idx1=0&idx2=0"
GREASE = f"POST {DEVICE}/DOP/ setting {PF_DA_FETTFILTER_GRENZE_AKTUELL}"
CHARCOAL = f"POST {DEVICE}/DOP/ setting {PF_DA_KOHLEFILTER_GRENZE_AKTUELL}"

SETTING_READS = {
    build_dop1_setting_pf_read_request(pf): pf
    for pf in (PF_DA_FETTFILTER_GRENZE_AKTUELL, PF_DA_KOHLEFILTER_GRENZE_AKTUELL)
}

Answer = tuple[int, bytes] | type[BaseException]
Script = Answer | Callable[[int, int], Answer]

TIMEOUT = asyncio.TimeoutError
REFUSED = aiohttp.ClientError
EMPTY_500 = (500, b"")
NOT_FOUND = (404, b"")
NO_VALUE = (204, b"")
WAKE_REJECTED = (200, b'[{"Failure":{"DeviceAction":null}}]')
G7655_CONTEXT = (200, fixture_bytes("g7655_dop2_1585.hex"))
G7655_PROGRAMS = (200, fixture_bytes("g7655_dop2_1584.hex"))
WCI660_CONTEXT = (200, fixture_bytes("wci660_dop2_1585_running.hex"))
TEL785WP_CONTEXT = (200, fixture_bytes("tel785wp_dop2_1585.hex"))
TWH780WP_PROGRAMS = (200, fixture_bytes("twh780wp_dop2_1584.hex"))
TWH780WP_OPTIONS = (200, fixture_bytes("twh780wp_dop2_1574_cottons_hand_iron.hex"))
NOT_OPTIONS = (200, b"\x00\x04\x00\x02")
ERROR_500 = (500, b'{"Error": 20660}')
HOURS_OK = (200, WCR890_BEFORE)


def _in_turn(*answers: Answer) -> Script:
    """One answer per request to that resource, the last one repeating."""
    return lambda poll, nth: answers[min(nth, len(answers) - 1)]


def _per_poll(pick: Callable[[int], Answer]) -> Script:
    """The answer chosen by the poll's index (0 = first refresh)."""
    return lambda poll, nth: pick(poll)


def _off_after_answer(off: dict[str, Any]) -> dict[str, Any]:
    """Running until 2/1585 answered, then off (empty 500 on every DOP2 leaf)
    from t=40 for over 21 minutes, then running again from t=1420."""
    def is_on(poll: int) -> bool:
        return poll <= 3 or poll >= 27

    def leaf(ok: Answer) -> Script:
        return _per_poll(lambda poll: ok if is_on(poll) else EMPTY_500)

    return {
        "appliance": "dishwasher",
        "answers": {
            CONTEXT: leaf(G7655_CONTEXT),
            PROGRAMS: leaf(G7655_PROGRAMS),
            NOTIFICATIONS: leaf((200, G7655_EMPTY)),
        },
        "state": lambda poll: RUNNING if is_on(poll) else off,
        "span": 1450,
    }


def _grade(pf: int, grade: int) -> Answer:
    return 200, json.dumps(
        {"Response": f"1201010000{pf:04X}{grade:08X}{0:08X}{4:08X}"}
    ).encode()


APPLIANCES: dict[str, tuple[MieleAppliance, int, str]] = {
    "dishwasher": (MieleAppliance.DISHWASHER, 4, "G7655"),
    "washer": (MieleAppliance.WASHING_MACHINE, 4, "WCI660"),
    "oven": (MieleAppliance.OVEN, 4, ""),
    "hood": (MieleAppliance.HOOD, 2, ""),
    "dish_warmer": (MieleAppliance.DISH_WARMER, 2, ""),
    "tumble_dryer": (MieleAppliance.TUMBLE_DRYER, 4, "TWH780WP"),
}

# Network module named in /Ident, only for the appliances that need one.
XKM: dict[str, str] = {"tumble_dryer": "EK057S"}

DISHWASHER_OK: dict[str, Script] = {
    CONTEXT: G7655_CONTEXT,
    PROGRAMS: G7655_PROGRAMS,
    NOTIFICATIONS: (200, G7655_EMPTY),
}


def _dryer(options: Script) -> dict[str, Any]:
    """A dryer switched on (Status 2) and then with a programme chosen
    (Status 3) whose drying step changes on every poll, so 2/1574 has a
    trigger on each one. 2/1585 answers from the first DOP2 poll on."""
    return {
        "appliance": "tumble_dryer",
        "answers": {
            CONTEXT: TEL785WP_CONTEXT,
            PROGRAMS: TWH780WP_PROGRAMS,
            DRYER_OPTIONS: options,
        },
        "state": lambda poll: {
            "Status": 2 if poll < 2 else 3, "ProgramID": 1, "DryingStep": poll,
        },
        "span": 250,
    }


SCENARIOS: dict[str, dict[str, Any]] = {
    "oven_hours_403": {"appliance": "oven", "answers": {HOURS: (403, b"")}},
    "oven_hours_404": {"appliance": "oven", "answers": {HOURS: NOT_FOUND}},
    "oven_hours_timeout": {"appliance": "oven", "answers": {HOURS: TIMEOUT}, "span": 1900},
    "washer_hours_500": {
        "appliance": "washer",
        "answers": {HOURS: EMPTY_500, CONTEXT: WCI660_CONTEXT},
        "span": 1900,
    },
    "dishwasher_context_asleep": {
        "appliance": "dishwasher",
        "answers": {**DISHWASHER_OK, CONTEXT: EMPTY_500},
        "span": 1900,
    },
    "dishwasher_context_answers_after_wake": {
        "appliance": "dishwasher",
        "answers": {**DISHWASHER_OK, CONTEXT: _in_turn(EMPTY_500, G7655_CONTEXT)},
    },
    "dishwasher_context_answers_then_500": {
        "appliance": "dishwasher",
        "answers": {**DISHWASHER_OK, CONTEXT: _in_turn(G7655_CONTEXT, EMPTY_500)},
        "span": 1900,
    },
    "dishwasher_context_404": {
        "appliance": "dishwasher",
        "answers": {**DISHWASHER_OK, CONTEXT: NOT_FOUND},
    },
    "dishwasher_context_timeout": {
        "appliance": "dishwasher",
        "answers": {**DISHWASHER_OK, CONTEXT: TIMEOUT},
        "span": 1900,
    },
    "dishwasher_context_wake_refused": {
        "appliance": "dishwasher",
        "answers": {**DISHWASHER_OK, CONTEXT: EMPTY_500, WAKE: REFUSED},
        "span": 1900,
    },
    "dishwasher_context_wake_rejected": {
        "appliance": "dishwasher",
        "answers": {**DISHWASHER_OK, CONTEXT: EMPTY_500, WAKE: WAKE_REJECTED},
        "span": 1900,
    },
    "washer_context_asleep": {
        "appliance": "washer",
        "answers": {HOURS: HOURS_OK, CONTEXT: EMPTY_500},
        "span": 1900,
    },
    "washer_context_timeouts_reset_by_500": {
        "appliance": "washer",
        "answers": {
            HOURS: HOURS_OK,
            CONTEXT: _in_turn(TIMEOUT, TIMEOUT, EMPTY_500, TIMEOUT, TIMEOUT, TIMEOUT),
        },
        "span": 3700,
    },
    "dishwasher_asleep_and_off_from_start": {
        "appliance": "dishwasher",
        "answers": {CONTEXT: EMPTY_500, PROGRAMS: EMPTY_500, NOTIFICATIONS: EMPTY_500},
        "state": lambda poll: SWITCHED_OFF,
        "span": 1300,
    },
    "dishwasher_off_after_context_answered": _off_after_answer(SWITCHED_OFF),
    "dishwasher_no_status_after_context_answered": _off_after_answer({}),
    "dishwasher_program_list_404": {
        "appliance": "dishwasher",
        "answers": {**DISHWASHER_OK, PROGRAMS: NOT_FOUND},
        "span": 100,
    },
    "dishwasher_program_list_misses_only_when_fresh": {
        "appliance": "dishwasher",
        "answers": {
            **DISHWASHER_OK,
            CONTEXT: _per_poll(lambda poll: EMPTY_500 if 2 <= poll <= 5 else G7655_CONTEXT),
            PROGRAMS: _in_turn(TIMEOUT, EMPTY_500, (200, b"")),
        },
        "span": 150,
    },
    "dishwasher_notifications_off_then_on": {
        "appliance": "dishwasher",
        "answers": {CONTEXT: NOT_FOUND, NOTIFICATIONS: (200, G7310_LID_OPEN_AND_DISK_CHANGE)},
        "state": lambda poll: RUNNING if 4 <= poll <= 8 else SWITCHED_OFF,
        "span": 480,
    },
    "dishwasher_notifications_asleep_until_answer": {
        "appliance": "dishwasher",
        "answers": {
            CONTEXT: NOT_FOUND,
            NOTIFICATIONS: _in_turn(EMPTY_500, EMPTY_500, EMPTY_500, (200, G7655_EMPTY)),
        },
        "span": 1900,
    },
    "dishwasher_notifications_404": {
        "appliance": "dishwasher",
        "answers": {CONTEXT: NOT_FOUND, NOTIFICATIONS: NOT_FOUND},
    },
    "dishwasher_notifications_misses": {
        "appliance": "dishwasher",
        "answers": {
            CONTEXT: NOT_FOUND,
            NOTIFICATIONS: _in_turn(TIMEOUT, (500, b'{"Error": 20660}'), (200, b"")),
        },
        "span": 1900,
    },
    "dishwasher_notifications_answered_then_404": {
        "appliance": "dishwasher",
        "answers": {CONTEXT: NOT_FOUND, NOTIFICATIONS: _in_turn((200, G7655_EMPTY), NOT_FOUND)},
        "span": 100,
    },
    "dryer_options_404": _dryer(NOT_FOUND),
    "dryer_options_misses_before_answer": _dryer(
        _in_turn(TIMEOUT, EMPTY_500, ERROR_500, NOT_OPTIONS, TWH780WP_OPTIONS)
    ),
    "dryer_options_misses_after_answer": _dryer(
        _in_turn(TWH780WP_OPTIONS, TIMEOUT, EMPTY_500, ERROR_500, NOT_OPTIONS)
    ),
    "dryer_options_answered_then_404": _dryer(_in_turn(TWH780WP_OPTIONS, NOT_FOUND)),
    "hood_grease_404": {"appliance": "hood", "answers": {GREASE: NOT_FOUND}, "span": 3700},
    "hood_no_grades": {
        "appliance": "hood",
        "answers": {GREASE: NO_VALUE, CHARCOAL: NO_VALUE},
        "span": 100,
    },
    "hood_grease_grade_only": {
        "appliance": "hood",
        "answers": {GREASE: _grade(PF_DA_FETTFILTER_GRENZE_AKTUELL, 2), CHARCOAL: NO_VALUE},
        "span": 3700,
    },
    "dish_warmer_wlan_fails_then_answers": {
        "appliance": "dish_warmer",
        "answers": {WLAN: _in_turn(TIMEOUT, REFUSED, EMPTY_500, (200, b'{"RSSI": -60}'))},
        "span": 1300,
    },
    "dish_warmer_goes_idle": {
        "appliance": "dish_warmer",
        "answers": {},
        "state": lambda poll: RUNNING if poll <= 2 else SWITCHED_ON,
        "span": 300,
    },
}


class _Clock:
    """Stands in for the `time` module coordinator.py imports."""

    def __init__(self) -> None:
        self._monotonic = 5000.0
        self._wall = 1_767_268_800.0

    def monotonic(self) -> float:
        return self._monotonic

    def time(self) -> float:
        return self._wall

    def advance(self, seconds: float) -> None:
        self._monotonic += seconds
        self._wall += seconds


def _label(request: WireRequest) -> str:
    if request.method == "POST" and request.path == f"{DEVICE}/DOP/":
        sent = json.loads(decrypt_request(request, GROUP_KEY))["Request"]
        return f"POST {request.path} setting {SETTING_READS[sent]}"
    return f"{request.method} {request.path}"


def _responder(scenario: dict[str, Any], poll: list[int]):
    device_type, protocol_version, tech_type = APPLIANCES[scenario["appliance"]]
    ident = {
        "DeviceType": int(device_type),
        "ProtocolVersion": protocol_version,
        "DeviceIdentLabel": {"TechType": tech_type, "FabNumber": FAB},
    }
    if scenario["appliance"] in XKM:
        ident["XKMIdentLabel"] = {"TechType": XKM[scenario["appliance"]]}
    state = scenario.get("state", lambda poll: RUNNING)
    answers: dict[str, Script] = {
        STATE: lambda poll, nth: (200, json.dumps(state(poll)).encode()),
        IDENT: (200, json.dumps(ident).encode()),
        WLAN: (200, b'{"RSSI": -60}'),
        WAKE: (204, b""),
        **scenario["answers"],
    }
    asked: Counter[str] = Counter()

    def respond(request: WireRequest) -> tuple[int, bytes]:
        label = _label(request)
        answer = answers.get(label, NOT_FOUND)
        if callable(answer) and not isinstance(answer, type):
            answer = answer(poll[0], asked[label])
        asked[label] += 1
        if isinstance(answer, type):
            raise answer()
        return answer

    return respond


def _present(data: MieleLanData) -> list[str]:
    present = [
        name
        for name, value in (
            ("device_context", data.device_context),
            ("door_state", data.door_state),
            ("program_list", data.program_list),
            ("dryer_options", data.dryer_options),
        )
        if value not in (None, {})
    ]
    if data.notifications is not None:
        active = data.notifications.info_ids or data.notifications.error_ids
        present.append("notifications" if active else "notifications (empty)")
    present += [
        key
        for key in ("hours_of_operation", "grease_filter_grade", "charcoal_filter_grade")
        if data.dop2.get(key) is not None
    ]
    if data.wlan:
        present.append("wlan")
    return present


def _fold(polls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for poll in polls:
        at = poll.pop("at")
        last = rows[-1] if rows else None
        if last and all(last[key] == value for key, value in poll.items()):
            last["polls"] += 1
            last["last_at"] = at
            continue
        rows.append({"first_at": at, "last_at": at, "polls": 1, **poll})
    return rows


async def _run(new_coordinator, monkeypatch, scenario: dict[str, Any]) -> list[dict[str, Any]]:
    clock = _Clock()
    monkeypatch.setattr(coordinator_mod, "time", clock)
    monkeypatch.setattr(transport, "http_date", lambda: DATE)
    sleeps: list[float] = []

    async def _record_sleep(seconds: float, *args: Any, **kwargs: Any) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(coordinator_mod.asyncio, "sleep", _record_sleep)
    poll = [0]
    session = FakeSession(_responder(scenario, poll))
    client = attach_wire(MieleLanClient.from_hex(HOST, GROUP_ID, GROUP_KEY, FAB), session)
    coord = new_coordinator(client, FAB)

    polls: list[dict[str, Any]] = []
    elapsed = 0
    while elapsed <= scenario.get("span", 1260):
        sent_before = len(session.requests)
        sleeps.clear()
        data = await coord._async_update_data()
        if poll[0] == 0:
            await coord.async_ensure_ident_ready()
        next_in = int(coord.update_interval.total_seconds())
        polls.append({
            "at": elapsed,
            "requests": [_label(r) for r in session.requests[sent_before:]],
            "sleeps": list(sleeps),
            "next_poll_in": next_in,
            "present": _present(data),
        })
        clock.advance(next_in)
        elapsed += next_in
        poll[0] += 1
    return _fold(polls)


def _write(snapshot: dict[str, list[dict[str, Any]]]) -> None:
    """One folded row per line, so a diff of the snapshot reads per poll."""
    lines = ["{"]
    names = sorted(snapshot)
    for i, name in enumerate(names):
        lines.append(f"  {json.dumps(name)}: [")
        rows = snapshot[name]
        for k, row in enumerate(rows):
            lines.append(f"    {json.dumps(row)}" + ("," if k < len(rows) - 1 else ""))
        lines.append("  ]" + ("," if i < len(names) - 1 else ""))
    lines.append("}")
    SNAPSHOT.parent.mkdir(exist_ok=True)
    SNAPSHOT.write_text("\n".join(lines) + "\n")


@pytest.mark.asyncio
async def test_failure_paths_match_snapshot(new_coordinator, monkeypatch) -> None:
    result = {
        name: await _run(new_coordinator, monkeypatch, scenario)
        for name, scenario in SCENARIOS.items()
    }
    if UPDATE:
        _write(result)
        return
    assert SNAPSHOT.exists(), "no snapshot yet: run with MIELE_UPDATE_SNAPSHOTS=1"
    expected = json.loads(SNAPSHOT.read_text())
    for name in sorted(expected.keys() | result.keys()):
        assert result.get(name) == expected.get(name), (
            f"{name}: differs from tests/snapshots/optional_read_failures.json; "
            "if intended, regenerate with MIELE_UPDATE_SNAPSHOTS=1"
        )


def _sent_at(rows: list[dict[str, Any]], label: str) -> list[int]:
    """The poll times at which `label` went out, unfolded from the rows."""
    return [
        row["first_at"] + k * row["next_poll_in"]
        for row in rows
        for k in range(row["polls"])
        for request in row["requests"]
        if request == label
    ]


async def _run_idle(new_coordinator, monkeypatch, answers: dict[str, Script], appliance: str):
    made = []

    def factory(*args: Any, **kwargs: Any):
        made.append(new_coordinator(*args, **kwargs))
        return made[-1]

    scenario = {
        "appliance": appliance,
        "answers": answers,
        "state": lambda poll: SWITCHED_OFF,
        "span": 3700,
    }
    rows = await _run(factory, monkeypatch, scenario)
    return rows, made[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [NOT_FOUND, (403, b""), EMPTY_500, TIMEOUT], ids=["404", "403", "500", "timeout"]
)
async def test_failed_hood_filter_read_waits_the_full_hour(
    new_coordinator, monkeypatch, failure: Answer
) -> None:
    rows, coord = await _run_idle(new_coordinator, monkeypatch, {GREASE: failure}, "hood")

    dop1 = [at for label in (GREASE, CHARCOAL) for at in _sent_at(rows, label)]
    assert sorted(dop1) == [60, 3660]
    assert not coord._hood_filters_unsupported


WLAN_EVERY_300_S = list(range(0, 3700, 300))


@pytest.mark.asyncio
async def test_failing_wlan_read_waits_the_normal_interval(new_coordinator, monkeypatch) -> None:
    rows, coord = await _run_idle(new_coordinator, monkeypatch, {WLAN: EMPTY_500}, "dish_warmer")

    assert _sent_at(rows, WLAN) == WLAN_EVERY_300_S
    assert not coord._data.wlan


@pytest.mark.asyncio
async def test_wlan_keeps_its_first_answer_while_reads_time_out(
    new_coordinator, monkeypatch
) -> None:
    answers = {WLAN: _in_turn((200, b'{"RSSI": -60}'), TIMEOUT)}
    rows, coord = await _run_idle(new_coordinator, monkeypatch, answers, "dish_warmer")

    assert _sent_at(rows, WLAN) == WLAN_EVERY_300_S
    assert all("wlan" in row["present"] for row in rows)
    assert coord._data.wlan == {"RSSI": -60}


@pytest.mark.asyncio
async def test_wlan_fills_one_interval_after_a_failed_first_read(
    new_coordinator, monkeypatch
) -> None:
    answers = {WLAN: _in_turn(EMPTY_500, (200, b'{"RSSI": -60}'))}
    rows, _ = await _run_idle(new_coordinator, monkeypatch, answers, "dish_warmer")

    assert _sent_at(rows, WLAN) == WLAN_EVERY_300_S
    assert [row["first_at"] for row in rows if "wlan" in row["present"]][0] == 300
