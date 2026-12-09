"""Fridges, freezers and wine cabinets report Status 5 ("in use") all the
time and run no programme, so a quiet push channel must not put them on the
fast mid-programme poll for good. Hoods report it while the fan runs and have
no programme either (#104)."""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from custom_components.miele_lan.const import MieleAppliance
from custom_components.miele_lan.polling import POLL_ACTIVE_INTERVAL, POLL_FALLBACK_INTERVAL

FAB = "000000000001"


@pytest.mark.parametrize(
    ("device_type", "expected"),
    [
        (MieleAppliance.FRIDGE_FREEZER, POLL_FALLBACK_INTERVAL),
        (MieleAppliance.FRIDGE, POLL_FALLBACK_INTERVAL),
        (MieleAppliance.FREEZER, POLL_FALLBACK_INTERVAL),
        (MieleAppliance.WINE_CABINET, POLL_FALLBACK_INTERVAL),
        (MieleAppliance.HOOD, POLL_FALLBACK_INTERVAL),
        (MieleAppliance.HOB_INDUCTION, POLL_ACTIVE_INTERVAL),
        (MieleAppliance.OVEN, POLL_ACTIVE_INTERVAL),
        (MieleAppliance.DISHWASHER, POLL_ACTIVE_INTERVAL),
    ],
)
@pytest.mark.asyncio
async def test_running_status_without_push(new_coordinator, device_type, expected) -> None:
    coord = new_coordinator(
        SimpleNamespace(), FAB,
        ident={"device_type": int(device_type)},
        state={"Status": 5},
    )
    coord.update_interval = timedelta(seconds=POLL_FALLBACK_INTERVAL)

    coord._apply_adaptive_poll_interval()

    assert coord.update_interval.total_seconds() == expected
