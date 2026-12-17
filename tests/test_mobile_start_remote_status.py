"""W2 appliances report Mobile Start as RemoteStatus.IsActivated (#133).

Their /State has no RemoteEnable; RemoteEnable wins whenever it is present.
"""
from typing import Any

import pytest

from custom_components.miele_lan.binary_sensor import BINARY_SENSOR_TYPES

MOBILE_START = next(d for d in BINARY_SENSOR_TYPES if d.description.key == "mobile_start")

W2_WASHER_STATE: dict[str, Any] = {
    "Status": 5,
    "RemoteStatus": {
        "IsConfigured": True,
        "IsActivated": True,
        "IsActivatedSince": "2026-12-17T13:27:51+00:00",
        "CurrentControlSessionType": "NONE",
    },
    "ProgramType": 3,
    "ProgramID": 31,
    "ProgramPhase": 260,
    "RemainingTime": [1, 47],
    "StartTime": [0, 0],
    "TargetTemperature": [3000, -32768, -32768],
    "Temperature": [-32768, -32768, -32768],
    "SignalInfo": False,
    "SignalDoor": False,
    "Light": 0,
    "ElapsedTime": [0, 0],
    "StandbyState": 1,
    "SpinningSpeed": 1600,
    "DryingStep": 0,
}


def test_w2_washer_state_reports_mobile_start_on() -> None:
    assert MOBILE_START.description.is_on_fn(W2_WASHER_STATE) is True


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ({"RemoteStatus": {"IsActivated": True}}, True),
        ({"RemoteEnable": None, "RemoteStatus": {"IsActivated": True}}, True),
        ({"RemoteEnable": [], "RemoteStatus": {"IsActivated": True}}, True),
        ({"RemoteEnable": {}, "RemoteStatus": {"IsActivated": True}}, True),
        ({"RemoteStatus": {"IsActivated": False}}, False),
        ({"RemoteStatus": {"IsActivated": 1}}, False),
        ({"RemoteStatus": {"IsActivated": "true"}}, False),
        ({"RemoteStatus": {"IsActivated": None}}, False),
        ({"RemoteStatus": {}}, False),
        ({"RemoteStatus": None}, False),
        ({"RemoteStatus": [True]}, False),
        ({"RemoteStatus": "x"}, False),
        ({}, False),
        ({"RemoteEnable": [15, 0, 0], "RemoteStatus": {"IsActivated": True}}, False),
        ({"RemoteEnable": [15, 0, 1], "RemoteStatus": {"IsActivated": False}}, True),
        ({"RemoteEnable": [15], "RemoteStatus": {"IsActivated": True}}, None),
        ({"RemoteEnable": [15, 1], "RemoteStatus": {"IsActivated": True}}, None),
        ({"RemoteEnable": 15, "RemoteStatus": {"IsActivated": True}}, None),
        ({"RemoteEnable": {"a": 1}, "RemoteStatus": {"IsActivated": True}}, None),
        ({"RemoteEnable": "not-a-list", "RemoteStatus": {"IsActivated": True}}, None),
    ],
)
def test_mobile_start_falls_back_to_remote_status(state, expected) -> None:
    assert MOBILE_START.description.is_on_fn(state) is expected
