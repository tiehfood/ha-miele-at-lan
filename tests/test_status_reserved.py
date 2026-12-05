"""Status 0 is reserved in the app's enum and has not been observed.

It is read like a missing Status: the gated programme sensors and the target
temperature hide the cached cycle, the raw diagnostic twins keep it.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.miele_lan import sensor
from custom_components.miele_lan.const import MieleAppliance
from custom_components.miele_lan.number import MieleLanTargetTemperatureNumber

ROUTE = "test-wd"
CACHED_CYCLE = {
    "ProgramID": 1,
    "ProgramPhase": 260,
    "ProgramType": 1,
    "DryingStep": 2,
    "RemainingTime": [0, 55],
    "ElapsedTime": [0, 19],
    "StartTime": [0, 0],
}
GATED = ("program_id", "program_phase", "program_type", "drying_step",
         "remaining_minutes", "elapsed_minutes", "start_in_minutes", "finish_time")
RAW = ("program_id_raw", "program_phase_raw", "program_type_raw", "drying_step_raw")


@pytest.fixture
def sensors(new_coordinator):
    async def build(status):
        entry = SimpleNamespace(entry_id="test", async_on_unload=lambda unsub: None)
        coord = new_coordinator(
            SimpleNamespace(route=ROUTE, host="192.0.2.1"), ROUTE,
            entry=entry,
            ident={"device_type": MieleAppliance.WASHER_DRYER, "protocol_version": 4},
            state={"Status": status, **CACHED_CYCLE},
            publish=True,
            register="wd",
        )
        out = []
        await sensor.async_setup_entry(coord.hass, entry, out.extend)
        return {e.unique_id.removeprefix(f"{ROUTE}_"): e.native_value for e in out}

    return build


@pytest.mark.asyncio
async def test_reserved_status_hides_the_cached_cycle(sensors) -> None:
    running = await sensors(5)
    reserved = await sensors(0)

    assert reserved["status"] == "reserved"
    for key in GATED:
        assert running[key] is not None, key
        assert reserved[key] is None, key
    for key in RAW:
        assert reserved[key] is not None, key
        assert reserved[key] == running[key], key


def test_target_temperature_has_no_programme_at_reserved_status() -> None:
    state = {"Status": 0, "ProgramID": 13, "TargetTemperature": [18000, -32768, -32768]}
    coord = SimpleNamespace(
        client=SimpleNamespace(route=ROUTE),
        data=SimpleNamespace(state=state, ident={}),
        last_update_success=True,
        async_request_refresh=AsyncMock(),
    )
    entity = MieleLanTargetTemperatureNumber(coord)
    assert entity._program_id() is None
    assert entity.available is False
