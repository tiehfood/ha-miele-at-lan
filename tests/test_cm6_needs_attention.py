"""The Needs attention sensor of CM6 coffee machines."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.miele_lan import binary_sensor
from tests.support import fake_entry


def _state(status, program_id, phase):
    return {"Status": status, "ProgramID": program_id, "ProgramPhase": phase,
            "RemoteEnable": [15, 0, 0], "SignalInfo": False, "SignalFailure": False}


@pytest.mark.asyncio
@pytest.mark.parametrize(("program_id", "expected"), [(17004, True), (0, False)])
async def test_needs_attention(new_coordinator, program_id, expected) -> None:
    coord = new_coordinator(
        SimpleNamespace(route="000000000001", host="192.0.2.1"), entry=fake_entry(),
        ident={"device_type": 17, "protocol_version": 4, "tech_type": "CM6160"},
        state=_state(2, program_id, 4352), publish=True, register="coffee",
    )
    out = []
    await binary_sensor.async_setup_entry(coord.hass, coord.entry, out.extend)
    entity = next(e for e in out if e.unique_id.endswith("_needs_attention"))
    assert entity.is_on is expected
