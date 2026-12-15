"""Download diagnostics: shows what decides an appliance's entities and
leaves out every key, the household ID, addresses, appliance names and
serial numbers.

Built on real coordinators (`new_coordinator`), so `data.ident` is the flat
dict `_fetch_full_ident` produces, not an appliance's raw /Ident.
"""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.miele_lan import MieleLanRuntimeData, diagnostics
from custom_components.miele_lan.const import MieleAppliance
from custom_components.miele_lan.coordinator import (
    DEVICE_CONTEXT_MAX_MISS_CYCLES,
    LEAF_MAX_MISSES,
)
from custom_components.miele_lan.dop2 import parse_global_device_context
from tests.support import fixture_bytes

FIXTURES = Path(__file__).parent / "fixtures"
GROUP_ID = "AB" * 8
GROUP_KEY = "5A" * 64
WASHER = "000000000042"
OVEN = "000000000077"
DISHWASHER = "000000000099"
SECRETS = (
    GROUP_KEY,
    GROUP_ID,
    WASHER,  # appliance serial number
    "000123",  # its Wi-Fi module's serial number
    "000999000001",  # Home Assistant's own synthetic serial number
    "192.0.2.20",  # a static address
    "192.0.2.5",  # the advertised push-listener address
    "Upstairs washer",  # the name the user gave the appliance
)


def _ident(fab, xkm_fab, device_type, tech, protocol, name) -> dict:
    """`data.ident` as MieleLanCoordinator._fetch_full_ident fills it."""
    return {
        "tech_type": tech,
        "fab_number": fab,
        "device_type": str(int(device_type)),
        "device_name": name,
        "mat_number": "12345678",
        "fab_index": "64",
        "xkm_tech_type": "EK057",
        "xkm_fab_number": xkm_fab,
        "xkm_release_version": "08.37",
        "protocol_version": protocol,
    }


def _washer(new_coordinator):
    # A WMV960 on protocol 2, with the 67-byte ExtendedState it really sends
    # (tests/fixtures/wmv960_washer.json).
    extended = json.loads((FIXTURES / "wmv960_washer.json").read_text())[0]["ExtendedState"]
    return new_coordinator(
        None, WASHER, publish=True,
        ident=_ident(WASHER, "000123", MieleAppliance.WASHING_MACHINE, "WMV960", 2,
                     "Upstairs washer"),
        state={"Status": 5, "ExtendedState": extended},
    )


def _oven(new_coordinator):
    return new_coordinator(
        None, OVEN, publish=True,
        ident=_ident(OVEN, "000456", MieleAppliance.OVEN, "H6800BMX", 4, "Kitchen oven"),
        state={"Status": 1},
    )


def _entry(coordinators: dict) -> SimpleNamespace:
    return SimpleNamespace(
        data={
            "group_key": GROUP_KEY,
            "group_id": GROUP_ID,
            "ha_fab": "000999000001",
            "refresh_token": "not-kept-but-redacted-anyway",
            "devices": [{"fabNr": WASHER}],
        },
        options={
            "static_ips": {WASHER: "192.0.2.20"},
            "static_ips_text": f"{WASHER}=192.0.2.20",
            "advertise_address": "192.0.2.5",
            "push_updates": True,
        },
        runtime_data=MieleLanRuntimeData(coordinators=coordinators),
    )


async def _diagnostics(entry) -> dict:
    return await diagnostics.async_get_config_entry_diagnostics(None, entry)


@pytest.mark.asyncio
async def test_diagnostics_show_what_decides_the_entities(new_coordinator) -> None:
    result = await _diagnostics(_entry({WASHER: _washer(new_coordinator)}))

    (appliance,) = result["appliances"]
    assert appliance["device_type"] == "WASHING_MACHINE"
    assert appliance["protocol_version"] == 2
    assert appliance["ident"]["tech_type"] == "WMV960"
    assert appliance["ident"]["xkm_tech_type"] == "EK057"
    assert appliance["ident"]["xkm_release_version"] == "08.37"
    assert appliance["state"]["Status"] == 5
    assert appliance["extended_state_length"] == 67
    assert result["entry"]["options"]["push_updates"] is True


@pytest.mark.asyncio
async def test_diagnostics_hide_every_secret(new_coordinator) -> None:
    text = json.dumps(await _diagnostics(_entry({WASHER: _washer(new_coordinator)})))
    for secret in SECRETS:
        assert secret not in text, secret


@pytest.mark.asyncio
async def test_appliances_are_sorted_by_type_and_model(new_coordinator) -> None:
    entry = _entry({WASHER: _washer(new_coordinator), OVEN: _oven(new_coordinator)})

    result = await _diagnostics(entry)

    assert [a["device_type"] for a in result["appliances"]] == ["OVEN", "WASHING_MACHINE"]


@pytest.mark.asyncio
async def test_each_optional_read_reports_how_it_went(new_coordinator) -> None:
    washer, oven = _washer(new_coordinator), _oven(new_coordinator)
    washer._hours_unsupported = True
    washer._device_context_miss_cycles = 1
    washer._device_context_last_fetch = 0.0
    oven._data.dop2["hours_of_operation"] = {"hours": 12}

    result = await _diagnostics(_entry({WASHER: washer, OVEN: oven}))
    leaves = {a["device_type"]: a["optional_reads"] for a in result["appliances"]}

    assert leaves["WASHING_MACHINE"]["2/119"] == "unsupported"
    assert leaves["WASHING_MACHINE"]["2/1585"] == "failing 1/3"
    assert leaves["WASHING_MACHINE"]["2/131"] == "not_applicable"
    assert leaves["OVEN"]["2/119"] == "answered"
    assert leaves["OVEN"]["2/1585"] == "not_applicable"


@pytest.mark.asyncio
async def test_a_leaf_given_up_after_its_misses_is_unsupported(new_coordinator) -> None:
    dishwasher = new_coordinator(
        None, DISHWASHER, publish=True,
        ident=_ident(DISHWASHER, "000789", MieleAppliance.DISHWASHER, "G7655", 4, ""),
    )
    assert dishwasher.leaf_status()["2/131"] == "not_tried"
    dishwasher._notifications_leaf.miss()
    assert dishwasher.leaf_status()["2/131"] == f"failing 1/{LEAF_MAX_MISSES}"
    for _ in range(LEAF_MAX_MISSES):
        dishwasher._notifications_leaf.miss()
    assert dishwasher.leaf_status()["2/131"] == "unsupported"


def _scripted(*answers):
    """A client answering each request in turn: (status, body), or an
    exception class to raise."""
    pending = list(answers)

    async def request(method, resource, **kwargs):
        answer = pending.pop(0)
        if isinstance(answer, type):
            raise answer()
        return answer

    return SimpleNamespace(request=request, wake=AsyncMock(return_value={}))


def _dishwasher(new_coordinator, *answers):
    return new_coordinator(
        _scripted(*answers), DISHWASHER, publish=True,
        ident=_ident(DISHWASHER, "000789", MieleAppliance.DISHWASHER, "G7655", 4, ""),
        state={"Status": 5},
    )


@pytest.mark.asyncio
async def test_2_1585_given_up_after_an_answer_is_unsupported(new_coordinator) -> None:
    """A miss streak and then the latch win over an earlier answer: the read
    is failing, then has stopped."""
    misses = [TimeoutError] * DEVICE_CONTEXT_MAX_MISS_CYCLES
    dishwasher = _dishwasher(
        new_coordinator, (200, fixture_bytes("g7655_dop2_1585.hex")), *misses
    )
    await dishwasher._maybe_refresh_device_context()
    assert dishwasher.leaf_status()["2/1585"] == "answered"
    for miss in range(1, DEVICE_CONTEXT_MAX_MISS_CYCLES + 1):
        dishwasher._device_context_last_fetch = float("-inf")  # past the throttle
        await dishwasher._maybe_refresh_device_context()
        if miss == 1:
            assert dishwasher.leaf_status()["2/1585"] == (
                f"failing 1/{DEVICE_CONTEXT_MAX_MISS_CYCLES}"
            )

    assert dishwasher._device_context_unsupported is True
    assert dishwasher.leaf_status()["2/1585"] == "unsupported"


@pytest.mark.asyncio
async def test_2_131_read_while_asleep_is_tried_without_an_answer(new_coordinator) -> None:
    """An empty 500 is a sleeping module: no miss is counted, but it was read."""
    dishwasher = _dishwasher(new_coordinator, (500, b""))

    await dishwasher._maybe_refresh_notifications()

    assert dishwasher._notifications_leaf.misses == 0
    assert dishwasher.leaf_status()["2/131"] == "no_answer_yet"


@pytest.mark.asyncio
async def test_dishwasher_options_read_reports_how_it_went(new_coordinator) -> None:
    """Dop1 0x8907 is an optional read too, on old-protocol dishwashers only."""
    old = new_coordinator(
        _scripted((500, b"")), DISHWASHER, publish=True,
        ident=_ident(DISHWASHER, "000789", MieleAppliance.DISHWASHER, "G6840", 2, ""),
        state={"Status": 5},
    )
    assert old.leaf_status()["dishwasher_options"] == "not_tried"

    await old._maybe_refresh_dishwasher_options()

    assert old.leaf_status()["dishwasher_options"] == f"failing 1/{LEAF_MAX_MISSES}"
    new = _dishwasher(new_coordinator)
    assert new.leaf_status()["dishwasher_options"] == "not_applicable"


@pytest.mark.asyncio
async def test_device_context_values_are_in_the_file(new_coordinator) -> None:
    washer = _washer(new_coordinator)
    washer._data.device_context = parse_global_device_context(
        bytes.fromhex((FIXTURES / "wci660_dop2_1585_running_27min.hex").read_text().strip())
    )

    result = await _diagnostics(_entry({WASHER: washer}))

    context = result["appliances"][0]["device_context"]
    assert context["current_energy_wh"] == 785
    assert context["last_energy_wh"] == 170
    # The whole file has to survive a JSON round trip.
    assert json.loads(json.dumps(result)) == result


@pytest.mark.asyncio
async def test_diagnostics_of_an_entry_that_is_not_set_up(new_coordinator) -> None:
    entry = _entry({})
    del entry.runtime_data

    result = await _diagnostics(entry)

    assert result["appliances"] == []
    assert GROUP_KEY not in json.dumps(result)


@pytest.mark.asyncio
async def test_push_signature_counts_are_listed_by_appliance_type(new_coordinator) -> None:
    entry = _entry({WASHER: _washer(new_coordinator)})
    entry.runtime_data.listener = SimpleNamespace(
        signature_checks={
            WASHER: {"verified": 3, "mismatched": 1, "forms": {"host,ctype,accept,padded": 3}},
            # A push from an appliance that is not set up.
            "000000000055": {"verified": 0, "mismatched": 2},
        }
    )

    result = await _diagnostics(entry)

    assert result["push_signatures"] == [
        {"appliance": "NOT_SET_UP", "verified": 0, "mismatched": 2},
        {
            "appliance": "WASHING_MACHINE",
            "verified": 3,
            "mismatched": 1,
            "forms": {"host,ctype,accept,padded": 3},
        },
    ]
    text = json.dumps(result)
    assert WASHER not in text and "000000000055" not in text


@pytest.mark.asyncio
async def test_without_push_updates_there_are_no_signature_counts(new_coordinator) -> None:
    result = await _diagnostics(_entry({WASHER: _washer(new_coordinator)}))
    assert result["push_signatures"] is None
