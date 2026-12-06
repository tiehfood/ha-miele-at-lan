"""The laundry Power switch appears only once DOP2 2/1585 has answered.

Washers and dryers that answer 404 on DOP2 (a TWC660WP dryer, the W2/T2
machines of #90) or have no DOP2 at all would otherwise get a switch that
always fails. A washer or dryer asleep at setup is not woken for 2/1585
(#65), so its switch is added when the leaf first answers.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from homeassistant.helpers import entity_registry as er

from custom_components.miele_lan import switch as switch_mod
from custom_components.miele_lan.const import DOMAIN, MieleAppliance
from custom_components.miele_lan.dop2 import parse_global_device_context
from tests.support import fake_entry, fixture_bytes, run_unloads

FAB = "000000000001"
WTW870 = fixture_bytes("wtw870_dop2_1585.hex")


@pytest.fixture
def setup(new_coordinator):
    async def run(
        device_type: MieleAppliance,
        device_context: dict | None = None,
        registered: bool = False,
    ):
        client = SimpleNamespace(wake=AsyncMock(return_value={}), route=FAB)
        unloads = []
        entry = fake_entry("e", unloads)
        coord = new_coordinator(
            client, FAB,
            entry=entry,
            ident={"device_type": int(device_type)},
            state={"Status": 1},
            device_context=device_context or {},
            publish=True,
            register=FAB,
        )
        if registered:
            er.async_get(coord.hass).async_get_or_create(
                "switch", DOMAIN, f"{FAB}_power"
            )
        added = []
        await switch_mod.async_setup_entry(coord.hass, entry, added.extend)
        return coord, added, unloads

    return run


def _power(entities) -> list:
    return [
        e for e in entities
        if isinstance(e, switch_mod.MieleLanSwitch) and e.entity_description.key == "power"
    ]


@pytest.mark.asyncio
async def test_washer_dryer_gets_power_once_1585_answers(setup) -> None:
    coord, added, unloads = await setup(MieleAppliance.WASHER_DRYER)
    assert _power(added) == []

    coord.async_update_listeners()
    assert _power(added) == []  # still no answer

    coord._data.device_context = parse_global_device_context(WTW870)
    coord.async_update_listeners()
    assert len(_power(added)) == 1

    coord.async_update_listeners()
    assert len(_power(added)) == 1  # added once

    run_unloads(unloads)
    coord._async_unsub_refresh()


@pytest.mark.asyncio
async def test_washer_dryer_answered_before_setup(setup) -> None:
    coord, added, unloads = await setup(
        MieleAppliance.WASHER_DRYER, parse_global_device_context(WTW870)
    )
    assert len(_power(added)) == 1
    coord.async_update_listeners()
    assert len(_power(added)) == 1
    run_unloads(unloads)
    coord._async_unsub_refresh()


@pytest.mark.asyncio
async def test_dishwasher_keeps_power_from_setup(setup) -> None:
    coord, added, unloads = await setup(MieleAppliance.DISHWASHER)
    assert len(_power(added)) == 1
    run_unloads(unloads)
    coord._async_unsub_refresh()


@pytest.mark.asyncio
async def test_washer_dryer_with_registered_switch_keeps_it_from_setup(setup) -> None:
    """After a restart a sleeping washer-dryer has not answered 2/1585 yet,
    but its switch from an earlier run is there at once, so it can be
    switched on from Home Assistant."""
    coord, added, unloads = await setup(MieleAppliance.WASHER_DRYER, registered=True)
    assert len(_power(added)) == 1
    coord._data.device_context = parse_global_device_context(WTW870)
    coord.async_update_listeners()
    assert len(_power(added)) == 1
    run_unloads(unloads)
    coord._async_unsub_refresh()
