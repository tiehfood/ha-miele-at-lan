"""Throttled DOP2 reads must still happen on the first poll after a host boot.

time.monotonic() counts from boot on Linux, so on a freshly booted HA host it
is smaller than the refresh interval. A last-fetch timestamp initialised to 0.0
then throttles the very first read, and the entities gated on it at setup are
never created for that run.
"""
from types import SimpleNamespace

import pytest

import custom_components.miele_lan.coordinator as coordinator_mod
from custom_components.miele_lan.const import MieleAppliance
from custom_components.miele_lan.coordinator import MieleLanCoordinator
from tests.support import ScriptedTransport

SHORT_UPTIME = 120.0  # seconds since boot, below every refresh interval


@pytest.fixture
def make_coordinator(new_coordinator, monkeypatch):
    monkeypatch.setattr(coordinator_mod.time, "monotonic", lambda: SHORT_UPTIME)

    def make(device_type: MieleAppliance) -> MieleLanCoordinator:
        transport = ScriptedTransport((404, b""))
        return new_coordinator(
            SimpleNamespace(request=transport.request, transport=transport),
            ident={"device_type": int(device_type)},
        )

    return make


@pytest.mark.asyncio
async def test_device_context_read_on_first_poll_after_boot(make_coordinator):
    coord = make_coordinator(MieleAppliance.WASHING_MACHINE)
    await coord._maybe_refresh_device_context()
    assert any("/DOP2/2/1585" in r for r in coord.client.transport.resources)


@pytest.mark.asyncio
async def test_hours_of_operation_read_on_first_poll_after_boot(make_coordinator):
    coord = make_coordinator(MieleAppliance.OVEN)
    await coord._maybe_refresh_hours_of_operation()
    assert any("/DOP2/2/119" in r for r in coord.client.transport.resources)
