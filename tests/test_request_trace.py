"""Characterisation snapshot of the requests each coordinator sends.

For a DOP2 dishwasher, a DOP2 washer, a DOP2 tumble dryer, an oven, a CM7
coffee machine, and a dishwasher, a hood and a dish warmer on
ProtocolVersion 2, a real
MieleLanCoordinator drives a real MieleLanClient whose aiohttp session is a
FakeSession, so the trace is what goes on the wire. The coordinator's clock
(`time.monotonic` for the read throttles, `time.time` for push staleness) is
a controllable one: the first refresh runs
at t=0 and every following poll runs when the interval the previous one chose
has passed, long enough for every throttle to expire at least twice: 21
minutes (WLAN 5 min, DOP2 10 min), an hour and a minute for the hood (filter
grades 1 h).

Each appliance runs a programme the whole time, except the tumble dryer,
which is switched on with Cottons chosen, the state in which it reads its
drying steps and extras (2/1574), and the coffee machine, which waits on the
owner to confirm a coffee pot, the state in which it reads its message
(2/131). Each is traced twice:
  * push active: enrolled with SuperVision and subscriptions, and a /State
    push arrives halfway through every poll interval;
  * polling only: enrolled with push switched off, nothing arrives.

Consecutive polls that send the same requests and choose the same interval
are folded into one row. A difference to tests/snapshots/request_trace.json
fails the test. After a change meant to alter the traffic, regenerate the
snapshot on purpose and review its diff:

    MIELE_UPDATE_SNAPSHOTS=1 virtenv/bin/python -m pytest tests/test_request_trace.py
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from custom_components.miele_lan import coordinator as coordinator_mod
from custom_components.miele_lan.api import (
    MieleLanClient,
    build_dop1_dishwasher_selection_read_request,
    build_dop1_setting_pf_read_request,
)
from custom_components.miele_lan.const import (
    PF_DA_FETTFILTER_GRENZE_AKTUELL,
    PF_DA_KOHLEFILTER_GRENZE_AKTUELL,
    MieleAppliance,
)
from custom_components.miele_lan.enrollment import PUSH_RESOURCES, EnrolledDevice
from custom_components.miele_lan.push_listener import PushEvent
from custom_components.miele_lan import transport
from tests.support import FakeSession, WireRequest, attach_wire, decrypt_request, fixture_bytes
from tests.test_dishwasher_notifications import G7655_EMPTY
from tests.test_hours_of_operation_laundry import WCR890_BEFORE

SNAPSHOT = Path(__file__).parent / "snapshots" / "request_trace.json"
UPDATE = os.environ.get("MIELE_UPDATE_SNAPSHOTS") == "1"

GROUP_ID = "00" * 8
GROUP_KEY = "11" * 64
HOST = "203.0.113.10"
FAB = "000000000001"
DEVICE = f"/Devices/{FAB}"
DATE = "Thu, 01 Jan 2026 12:00:00 GMT"
RUNNING = {"Status": 5, "ProgramID": 1, "RemainingTime": [0, 42]}

SCENARIOS: dict[str, dict[str, Any]] = {
    "dishwasher_dop2": {
        "device_type": MieleAppliance.DISHWASHER,
        "protocol_version": 4,
        "tech_type": "G7655",
        "leaves": {
            f"{DEVICE}/DOP2/2/1585?idx1=0&idx2=0": fixture_bytes("g7655_dop2_1585.hex"),
            f"{DEVICE}/DOP2/2/1584?idx1=0&idx2=0": fixture_bytes("g7655_dop2_1584.hex"),
            f"{DEVICE}/DOP2/2/131?idx1=0&idx2=0": G7655_EMPTY,
        },
    },
    "washer_dop2": {
        "device_type": MieleAppliance.WASHING_MACHINE,
        "protocol_version": 4,
        "tech_type": "WCI660",
        "leaves": {
            f"{DEVICE}/DOP2/2/119": WCR890_BEFORE,
            f"{DEVICE}/DOP2/2/1585?idx1=0&idx2=0": fixture_bytes(
                "wci660_dop2_1585_running.hex"
            ),
        },
    },
    "tumble_dryer_dop2": {
        "device_type": MieleAppliance.TUMBLE_DRYER,
        "protocol_version": 4,
        "tech_type": "TWH780WP",
        "xkm_tech_type": "EK057S",
        "state": {"Status": 2, "ProgramID": 2, "DryingStep": 4},
        "leaves": {
            f"{DEVICE}/DOP2/2/119": WCR890_BEFORE,
            f"{DEVICE}/DOP2/2/1585?idx1=0&idx2=0": fixture_bytes("tel785wp_dop2_1585.hex"),
            f"{DEVICE}/DOP2/2/1584?idx1=0&idx2=0": fixture_bytes("twh780wp_dop2_1584.hex"),
            f"{DEVICE}/DOP2/2/1574?idx1=0&idx2=0": fixture_bytes(
                "twh780wp_dop2_1574_cottons_hand_iron.hex"
            ),
        },
    },
    "oven_dop2": {
        "device_type": MieleAppliance.OVEN,
        "protocol_version": 4,
        "tech_type": "",
        "leaves": {f"{DEVICE}/DOP2/2/119": WCR890_BEFORE},
    },
    "hood_protocol_2": {
        "device_type": MieleAppliance.HOOD,
        "protocol_version": 2,
        "tech_type": "",
        "leaves": {},
        "span": 3660,
    },
    "dishwasher_protocol_2": {
        "device_type": MieleAppliance.DISHWASHER,
        "protocol_version": 2,
        "tech_type": "G6840",
        "leaves": {},
    },
    "dish_warmer_protocol_2": {
        "device_type": MieleAppliance.DISH_WARMER,
        "protocol_version": 2,
        "tech_type": "",
        "leaves": {},
    },
    # Waiting on the owner to confirm a coffee pot (#121).
    "coffee_cm7_prompt": {
        "device_type": MieleAppliance.COFFEE_SYSTEM,
        "protocol_version": 4,
        "tech_type": "CM7750",
        "state": {"Status": 5, "ProgramID": 24060, "ProgramPhase": 10001},
        "leaves": {
            f"{DEVICE}/DOP2/2/131?idx1=0&idx2=0": fixture_bytes(
                "cm7750_dop2_131_coffee_pot.hex"
            ),
            f"{DEVICE}/DOP2/2/1585?idx1=0&idx2=0": fixture_bytes("cm7750_dop2_1585.hex"),
        },
    },
}

FILTER_GRADE_READS = {
    build_dop1_setting_pf_read_request(pf): pf
    for pf in (PF_DA_FETTFILTER_GRENZE_AKTUELL, PF_DA_KOHLEFILTER_GRENZE_AKTUELL)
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


def _responder(scenario: dict[str, Any]):
    ident = {
        "DeviceType": int(scenario["device_type"]),
        "ProtocolVersion": scenario["protocol_version"],
        "DeviceIdentLabel": {"TechType": scenario["tech_type"], "FabNumber": FAB},
    }
    if "xkm_tech_type" in scenario:
        ident["XKMIdentLabel"] = {"TechType": scenario["xkm_tech_type"]}
    answers = {
        f"{DEVICE}/State": json.dumps(scenario.get("state", RUNNING)).encode(),
        f"{DEVICE}/Ident": json.dumps(ident).encode(),
        "/WLAN/": json.dumps({"RSSI": -60}).encode(),
        **scenario["leaves"],
    }

    def respond(request: WireRequest) -> tuple[int, bytes]:
        if request.method == "POST" and request.path == f"{DEVICE}/DOP/":
            sent = json.loads(decrypt_request(request, GROUP_KEY))["Request"]
            if sent == build_dop1_dishwasher_selection_read_request():
                return 200, json.dumps(
                    {"Response": "890711010126010001000306001010012D"}
                ).encode()
            pf = FILTER_GRADE_READS[sent]
            return 200, json.dumps(
                {"Response": f"1201010000{pf:04X}{2:08X}{0:08X}{4:08X}"}
            ).encode()
        if request.method == "GET" and request.path in answers:
            return 200, answers[request.path]
        return 404, b""

    return respond


def _push(state: dict[str, Any]) -> PushEvent:
    return PushEvent(
        peer_fab=FAB, resource=f"{DEVICE}/State/", content=state,
        host_name=None, raw_plain="",
    )


def _fold(polls: list[tuple[int, list[str], int]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for at, requests, next_in in polls:
        last = rows[-1] if rows else None
        if last and last["requests"] == requests and last["next_poll_in"] == next_in:
            last["polls"] += 1
            last["last_at"] = at
            continue
        rows.append(
            {
                "first_at": at, "last_at": at, "polls": 1,
                "requests": requests, "next_poll_in": next_in,
            }
        )
    return rows


async def _trace(new_coordinator, monkeypatch, name: str, push: bool) -> list[dict[str, Any]]:
    scenario = SCENARIOS[name]
    clock = _Clock()
    monkeypatch.setattr(coordinator_mod, "time", clock)
    monkeypatch.setattr(transport, "http_date", lambda: DATE)
    session = FakeSession(_responder(scenario))
    client = attach_wire(MieleLanClient.from_hex(HOST, GROUP_ID, GROUP_KEY, FAB), session)
    coord = new_coordinator(client, FAB)
    coord.enrollment = EnrolledDevice(
        fab=FAB,
        host_ip=HOST,
        route=FAB,
        supervision_ok=push,
        subscriptions_ok=list(PUSH_RESOURCES) if push else [],
        enrolled_at=clock.time(),
    )

    polls: list[tuple[int, list[str], int]] = []
    elapsed = 0
    first = True
    while elapsed <= scenario.get("span", 1260):
        sent_before = len(session.requests)
        await coord._async_update_data()
        if first:
            await coord.async_ensure_ident_ready()
            first = False
        next_in = int(coord.update_interval.total_seconds())
        polls.append((
            elapsed,
            [f"{r.method} {r.path}" for r in session.requests[sent_before:]],
            next_in,
        ))
        if push:
            clock.advance(next_in / 2)
            coord.apply_push(_push(scenario.get("state", RUNNING)))
            clock.advance(next_in / 2)
        else:
            clock.advance(next_in)
        elapsed += next_in
    return _fold(polls)


async def _all_traces(new_coordinator, monkeypatch) -> dict[str, dict[str, Any]]:
    return {
        name: {
            "push_active": await _trace(new_coordinator, monkeypatch, name, push=True),
            "polling_only": await _trace(new_coordinator, monkeypatch, name, push=False),
        }
        for name in SCENARIOS
    }


def _write(snapshot: dict[str, dict[str, Any]]) -> None:
    """One folded row per line, so a diff of the snapshot reads per poll."""
    lines = ["{"]
    names = sorted(snapshot)
    for i, name in enumerate(names):
        lines.append(f"  {json.dumps(name)}: {{")
        modes = list(snapshot[name])
        for j, mode in enumerate(modes):
            lines.append(f"    {json.dumps(mode)}: [")
            rows = snapshot[name][mode]
            for k, row in enumerate(rows):
                comma = "," if k < len(rows) - 1 else ""
                lines.append(f"      {json.dumps(row)}{comma}")
            lines.append("    ]" + ("," if j < len(modes) - 1 else ""))
        lines.append("  }" + ("," if i < len(names) - 1 else ""))
    lines.append("}")
    SNAPSHOT.parent.mkdir(exist_ok=True)
    SNAPSHOT.write_text("\n".join(lines) + "\n")


@pytest.mark.asyncio
async def test_requests_match_snapshot(new_coordinator, monkeypatch) -> None:
    result = await _all_traces(new_coordinator, monkeypatch)
    if UPDATE:
        _write(result)
        return
    assert SNAPSHOT.exists(), "no snapshot yet: run with MIELE_UPDATE_SNAPSHOTS=1"
    expected = json.loads(SNAPSHOT.read_text())
    for name in sorted(expected.keys() | result.keys()):
        assert result.get(name) == expected.get(name), (
            f"{name}: requests differ from tests/snapshots/request_trace.json; "
            "if intended, regenerate with MIELE_UPDATE_SNAPSHOTS=1"
        )


@pytest.mark.asyncio
async def test_first_refresh_sends_only_what_setup_needs(new_coordinator, monkeypatch) -> None:
    traces = await _all_traces(new_coordinator, monkeypatch)
    for name, modes in traces.items():
        for mode, rows in modes.items():
            first = rows[0]
            assert (first["first_at"], first["polls"]) == (0, 1), (name, mode)
            assert first["requests"] == [
                f"GET {DEVICE}/State", f"GET {DEVICE}/Ident", "GET /WLAN/",
            ], (name, mode)
