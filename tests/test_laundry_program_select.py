"""Programme select on washing machines, washer-dryers and tumble dryers.

The list comes from DOP2 2/1584 as on a dishwasher (#61), read once in a
poll where 2/1585 answered. Tumble dryers with an EK037 module, or whose
module /Ident does not name, are left out: on FW 04.05 a TCR870WP dropped
off Wi-Fi on a plain 2/1577 read (#61). A WTR870 washer-dryer with an EK037
took Cottons -> Steam care from the select.
"""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import HomeAssistantError

import custom_components.miele_lan.coordinator as coordinator_mod
from custom_components.miele_lan import select as select_mod, sensor, switch as switch_mod
from custom_components.miele_lan.api import MieleLanClient
from custom_components.miele_lan.const import (
    DISHWASHER_FAMILY,
    DRYING_STEP_BITS,
    MieleAppliance,
)
from custom_components.miele_lan.coordinator import LEAF_MAX_MISSES, LeafState
from custom_components.miele_lan.dop2 import parse_program_list
from custom_components.miele_lan.program_names import program_id_table
from custom_components.miele_lan.select import (
    MieleLanDryingStepSelect,
    MieleLanProgramSelect,
)
from custom_components.miele_lan.switch import MieleLanDryCareSwitch
from custom_components.miele_lan.transport import NetworkTimeoutError, ResponseError
from tests.support import ScriptedTransport, fake_entry, fixture_bytes, run_unloads

FAB = "000000000001"
DEVICE = f"/Devices/{FAB}"
LIST_URL = f"{DEVICE}/DOP2/2/1584?idx1=0&idx2=0"
CONTEXT_URL = f"{DEVICE}/DOP2/2/1585?idx1=0&idx2=0"
OPTIONS_URL = f"{DEVICE}/DOP2/2/1574?idx1=0&idx2=0"
TWH780WP_LIST = fixture_bytes("twh780wp_dop2_1584.hex")
TWH780WP_IDS = [2, 3, 4, 5, 6, 8, 12, 14, 31, 66]
LAUNDRY = (
    MieleAppliance.WASHING_MACHINE,
    MieleAppliance.TUMBLE_DRYER,
    MieleAppliance.WASHER_DRYER,
)
ROOT = Path(__file__).parents[1] / "custom_components/miele_lan"


def _coordinator(answers: list[Any], device_type, module: str = "EK057S", fresh: bool = True):
    coord = coordinator_mod.MieleLanCoordinator.__new__(coordinator_mod.MieleLanCoordinator)
    transport = ScriptedTransport(answers)
    coord.client = SimpleNamespace(request=transport.request, transport=transport)
    coord.fab = FAB
    coord._data = coordinator_mod.MieleLanData()
    coord._data.ident = {
        "device_type": int(device_type),
        "protocol_version": 4,
        "xkm_tech_type": module,
    }
    coord._device_context_fresh = fresh
    coord._program_list_leaf = LeafState()
    return coord


# --- coordinator: the gate -----------------------------------------------------

@pytest.mark.parametrize("device_type", LAUNDRY)
def test_laundry_reads_the_list_once_when_2_1585_answered(device_type) -> None:
    coord = _coordinator([(200, TWH780WP_LIST)], device_type)
    assert coord.program_select_supported
    asyncio.run(coord._maybe_fetch_program_list())
    asyncio.run(coord._maybe_fetch_program_list())
    assert coord.client.transport.resources == [LIST_URL]
    assert coord._data.program_list == TWH780WP_IDS


@pytest.mark.parametrize("device_type", LAUNDRY)
def test_laundry_without_a_fresh_2_1585_is_never_probed(device_type) -> None:
    coord = _coordinator([], device_type, fresh=False)
    asyncio.run(coord._maybe_fetch_program_list())
    assert coord.client.transport.calls == []


@pytest.mark.parametrize("device_type", LAUNDRY)
@pytest.mark.parametrize("http", [403, 404])
def test_laundry_unsupported_list_stops_the_reads(device_type, http: int) -> None:
    coord = _coordinator([(http, b"")], device_type)
    for _ in range(3):
        asyncio.run(coord._maybe_fetch_program_list())
    assert coord.client.transport.resources == [LIST_URL]
    assert coord._data.program_list is None


@pytest.mark.parametrize("device_type", LAUNDRY)
def test_laundry_gives_up_after_misses(device_type) -> None:
    answers = [(500, b""), NetworkTimeoutError("timeout"), (200, b"\x00" * 12)]
    assert len(answers) == LEAF_MAX_MISSES
    coord = _coordinator(answers + [(200, TWH780WP_LIST)], device_type)
    for _ in range(LEAF_MAX_MISSES + 1):
        asyncio.run(coord._maybe_fetch_program_list())
    assert len(coord.client.transport.resources) == LEAF_MAX_MISSES
    assert coord._data.program_list is None


@pytest.mark.parametrize(
    "device_type", [MieleAppliance.WASHING_MACHINE, MieleAppliance.WASHER_DRYER]
)
def test_washers_with_an_ek037_still_read_the_list(device_type) -> None:
    """Matches the WTR870 (EK037, FW 04.05) field test."""
    coord = _coordinator([(200, TWH780WP_LIST)], device_type, module="EK037")
    asyncio.run(coord._maybe_fetch_program_list())
    assert coord._data.program_list == TWH780WP_IDS


@pytest.mark.parametrize("module", ["EK037", "ek037", "EK037LHSCH", "", "  "])
def test_dryers_with_an_ek037_or_unknown_module_are_left_out(module: str) -> None:
    coord = _coordinator([], MieleAppliance.TUMBLE_DRYER, module=module)
    assert not coord.program_select_supported
    assert not coord.dryer_options_supported
    asyncio.run(coord._maybe_fetch_program_list())
    assert coord.client.transport.calls == []


NOT_LISTED = [
    t for t in MieleAppliance
    if t not in (*LAUNDRY, *DISHWASHER_FAMILY)
]


@pytest.mark.parametrize("device_type", NOT_LISTED, ids=lambda t: t.name)
def test_other_types_never_read_the_list(device_type) -> None:
    coord = _coordinator([], device_type)
    assert not coord.program_select_supported
    asyncio.run(coord._maybe_fetch_program_list())
    assert coord.client.transport.calls == []


def test_semi_professional_and_professional_laundry_is_not_listed() -> None:
    assert {
        MieleAppliance.WASHING_MACHINE_SEMI_PROFESSIONAL,
        MieleAppliance.TUMBLE_DRYER_SEMI_PROFESSIONAL,
        MieleAppliance.WASHING_MACHINE_PROFESSIONAL,
        MieleAppliance.DRYER_PROFESSIONAL,
    } <= set(NOT_LISTED)


@pytest.mark.parametrize("device_type", DISHWASHER_FAMILY)
def test_dishwashers_keep_their_gate(device_type) -> None:
    assert _coordinator([], device_type, module="").program_select_supported


# --- a simulated 21 minutes on the wire ----------------------------------------

class _Clock:
    def __init__(self) -> None:
        self._monotonic = 5000.0

    def monotonic(self) -> float:
        return self._monotonic

    def time(self) -> float:
        return 1_767_268_800.0 + self._monotonic

    def advance(self, seconds: float) -> None:
        self._monotonic += seconds


class _Appliance:
    """A dryer that is on with Cottons chosen and answers 2/1585, as a client."""

    route = FAB
    host = "203.0.113.10"

    def __init__(self, device_type: MieleAppliance, module: str, state: dict[str, Any]) -> None:
        self.state = state
        self.requests: list[str] = []
        self.ident = {
            "DeviceType": int(device_type),
            "ProtocolVersion": 4,
            "DeviceIdentLabel": {"TechType": "", "FabNumber": FAB},
            "XKMIdentLabel": {"TechType": module, "ReleaseVersion": "04.05"},
        }
        self.leaves = {
            CONTEXT_URL: fixture_bytes("tel785wp_dop2_1585.hex"),
            LIST_URL: TWH780WP_LIST,
            OPTIONS_URL: fixture_bytes("twh780wp_dop2_1574_cottons_hand_iron.hex"),
        }

    async def get_state(self) -> dict[str, Any]:
        self.requests.append(f"GET {DEVICE}/State")
        return dict(self.state)

    async def wake(self) -> None:
        raise AssertionError("a washer or dryer is never woken")

    async def request(self, method, resource, *, body=None, allowed_status=(200,)):
        self.requests.append(f"{method} {resource}")
        if resource == f"{DEVICE}/Ident":
            return 200, json.dumps(self.ident).encode()
        if resource == "/WLAN/":
            return 200, b'{"RSSI": -60}'
        if resource in self.leaves:
            return 200, self.leaves[resource]
        if 404 in allowed_status:
            return 404, b""
        raise ResponseError(404, "not found")


async def _run(new_coordinator, monkeypatch, appliance: _Appliance, span: int = 1260, change=None):
    clock = _Clock()
    monkeypatch.setattr(coordinator_mod, "time", clock)
    unloads: list = []
    entry = fake_entry("laundry", unloads)
    coord = new_coordinator(appliance, FAB, entry=entry, register=FAB)
    polls: list[tuple[int, list[str]]] = []
    elapsed = 0
    while elapsed <= span:
        if change:
            change(elapsed, appliance.state)
        before = len(appliance.requests)
        await coord._async_update_data()
        coord.data = coord._data
        polls.append((elapsed, appliance.requests[before:]))
        step = int(coord.update_interval.total_seconds())
        clock.advance(step)
        elapsed += step
    return coord, entry, unloads, polls


async def _platform_entities(coord, entry) -> list[Any]:
    added: list[Any] = []
    for module in (select_mod, switch_mod):
        await module.async_setup_entry(coord.hass, entry, added.extend)
    coord.async_update_listeners()
    return added


@pytest.mark.asyncio
@pytest.mark.parametrize("module", ["EK037", ""])
async def test_ek037_or_unknown_dryer_never_reads_selection_leaves(
    new_coordinator, monkeypatch, module: str
) -> None:
    appliance = _Appliance(MieleAppliance.TUMBLE_DRYER, module, {"Status": 2, "ProgramID": 2})
    coord, entry, unloads, polls = await _run(new_coordinator, monkeypatch, appliance)
    sent = [r for _, rs in polls for r in rs]
    assert sent.count(f"GET {CONTEXT_URL}") == 3
    assert not [r for r in sent if "/2/1584" in r or "/2/1574" in r or "/2/1577" in r]
    entities = await _platform_entities(coord, entry)
    assert not [
        e for e in entities
        if isinstance(e, (MieleLanProgramSelect, MieleLanDryingStepSelect, MieleLanDryCareSwitch))
    ]
    run_unloads(unloads)


@pytest.mark.asyncio
async def test_dryer_reads_2_1574_only_on_its_triggers(new_coordinator, monkeypatch) -> None:
    def change(elapsed: int, state: dict[str, Any]) -> None:
        if elapsed == 300:
            state["ProgramID"] = 3

    appliance = _Appliance(
        MieleAppliance.TUMBLE_DRYER, "EK057S", {"Status": 2, "ProgramID": 2, "DryingStep": 4}
    )
    coord, entry, unloads, polls = await _run(new_coordinator, monkeypatch, appliance, change=change)
    with_options = [at for at, rs in polls if f"GET {OPTIONS_URL}" in rs]
    with_context = [at for at, rs in polls if f"GET {CONTEXT_URL}" in rs]
    with_list = [at for at, rs in polls if f"GET {LIST_URL}" in rs]
    assert with_context == [60, 660, 1260]
    assert with_list == [60]
    assert with_options == [60, 300, 660, 1260]
    assert all(r.count(f"GET {OPTIONS_URL}") <= 1 for _, r in polls)
    assert not [r for _, rs in polls for r in rs if "/2/1577" in r or r.startswith("PUT")]

    entities = await _platform_entities(coord, entry)
    kinds = sorted(type(e).__name__ for e in entities)
    # The Power switch too, since this dryer answered 2/1585.
    assert kinds == [
        "MieleLanDryCareSwitch", "MieleLanDryingStepSelect", "MieleLanProgramSelect", "MieleLanSwitch"
    ]
    run_unloads(unloads)


@pytest.mark.asyncio
async def test_washer_dryer_with_ek037_gets_the_select_but_no_dryer_options(
    new_coordinator, monkeypatch
) -> None:
    appliance = _Appliance(MieleAppliance.WASHER_DRYER, "EK037", {"Status": 2, "ProgramID": 1})
    coord, entry, unloads, polls = await _run(new_coordinator, monkeypatch, appliance)
    sent = [r for _, rs in polls for r in rs]
    assert sent.count(f"GET {LIST_URL}") == 1
    assert not [r for r in sent if "/2/1574" in r or "/2/1577" in r]
    entities = await _platform_entities(coord, entry)
    # The Power switch too, since this washer-dryer answered 2/1585.
    assert sorted(type(e).__name__ for e in entities) == ["MieleLanProgramSelect", "MieleLanSwitch"]
    run_unloads(unloads)


# --- option names ---------------------------------------------------------------

def _named(device_type, protocol=4, model=""):
    return SimpleNamespace(
        client=SimpleNamespace(route=FAB, select_program=AsyncMock()),
        device_type=device_type,
        protocol_version=protocol,
        data=SimpleNamespace(
            ident={"tech_type": model}, program_list=TWH780WP_IDS, state={}
        ),
        async_request_refresh=AsyncMock(),
        async_refresh_after_laundry_write=AsyncMock(),
    )


G7655_OPTIONS = [
    "eco", "automatic", "comfort_wash", "power_wash", "intensive", "comfort_wash_plus",
    "hygiene", "extra_quiet", "solar_save", "gentle", "maintenance", "rinse_salt",
]


@pytest.mark.parametrize("protocol", [3, 4, None])
@pytest.mark.parametrize("device_type", DISHWASHER_FAMILY)
def test_dishwasher_options_are_unchanged(device_type, protocol) -> None:
    coord = _named(device_type, protocol)
    coord.data.program_list = parse_program_list(fixture_bytes("g7655_dop2_1584.hex"))
    assert MieleLanProgramSelect(coord).options == G7655_OPTIONS


def test_dryer_options_use_the_programme_sensor_names() -> None:
    entity = MieleLanProgramSelect(_named(MieleAppliance.TUMBLE_DRYER))
    assert entity.options == [
        "cottons", "minimum_iron", "woollens_handcare", "delicates", "warm_air",
        "express", "proofing", "shirts", "bed_linen", "eco",
    ]


def test_model_table_comes_first() -> None:
    entity = MieleLanProgramSelect(_named(MieleAppliance.TUMBLE_DRYER, model="TMR840WP"))
    assert sensor._MODEL_PROGRAM_ID["TMR840WP"][31] == "minimum_iron"
    assert "bed_linen" not in entity.options


def test_unnamed_laundry_ids_are_bare_numbers() -> None:
    entity = MieleLanProgramSelect(_named(MieleAppliance.WASHING_MACHINE))
    assert "5" in entity.options and "66" in entity.options


@pytest.mark.parametrize("device_type", LAUNDRY)
@pytest.mark.parametrize("protocol", [3, 4, None])
def test_laundry_options_match_the_programme_sensor(device_type, protocol) -> None:
    coord = _named(device_type, protocol)
    entity = MieleLanProgramSelect(coord)
    expected = {sensor._program_name(coord, {"ProgramID": i}) for i in TWH780WP_IDS}
    assert set(entity.options) == expected


def test_laundry_current_option_follows_state() -> None:
    coord = _named(MieleAppliance.TUMBLE_DRYER)
    entity = MieleLanProgramSelect(coord)
    coord.data.state = {"ProgramID": 3}
    assert entity.current_option == "minimum_iron"
    coord.data.state = {"ProgramID": 999}
    assert entity.current_option is None


# --- writing --------------------------------------------------------------------

@pytest.mark.parametrize("device_type", LAUNDRY)
@pytest.mark.parametrize("status", [2, 3])
def test_laundry_select_writes_then_refreshes_after_settling(device_type, status) -> None:
    coord = _named(device_type)
    coord.data.state = {"Status": status}
    entity = MieleLanProgramSelect(coord)
    asyncio.run(entity.async_select_option(entity.options[1]))
    coord.client.select_program.assert_awaited_once_with(TWH780WP_IDS[1])
    coord.async_refresh_after_laundry_write.assert_awaited_once()
    coord.async_request_refresh.assert_not_awaited()


@pytest.mark.parametrize("status", [1, 4, 5, 6, 7, None])
def test_laundry_select_is_refused_outside_status_2_and_3(status) -> None:
    coord = _named(MieleAppliance.WASHING_MACHINE)
    coord.data.state = {"Status": status}
    entity = MieleLanProgramSelect(coord)
    with pytest.raises(HomeAssistantError, match=f"only be chosen.*Status={status}"):
        asyncio.run(entity.async_select_option(entity.options[0]))
    coord.client.select_program.assert_not_awaited()


def test_dishwasher_select_refreshes_at_once_with_its_own_message() -> None:
    coord = _named(MieleAppliance.DISHWASHER)
    coord.data.program_list = parse_program_list(fixture_bytes("g7655_dop2_1584.hex"))
    coord.data.state = {"Status": 2}
    entity = MieleLanProgramSelect(coord)
    asyncio.run(entity.async_select_option("intensive"))
    coord.async_request_refresh.assert_awaited_once()
    coord.async_refresh_after_laundry_write.assert_not_awaited()
    coord.data.state = {"Status": 5}
    with pytest.raises(HomeAssistantError) as err:
        asyncio.run(entity.async_select_option("intensive"))
    assert str(err.value) == (
        "A programme can only be selected while the dishwasher is on and not running (Status=5)."
    )


def _mobile_start_refusal(code: int | None) -> ResponseError:
    err = ResponseError(500, "refused")
    err.error_code = code
    return err


def test_error_28678_names_mobile_start() -> None:
    read = fixture_bytes("twh780wp_dop2_1577_cottons_hand_iron.hex")
    client = MieleLanClient(ScriptedTransport([(200, read), _mobile_start_refusal(28678)]), FAB)
    with pytest.raises(HomeAssistantError) as err:
        asyncio.run(client.select_program(3))
    message = str(err.value)
    assert "Mobile Start is not active" in message
    assert "Choose Mobile Start and press Start on the machine" in message


def test_no_mobile_start_check_or_state_read_before_the_write() -> None:
    """The appliance's own 28678 is the only Mobile Start check."""
    read = fixture_bytes("twh780wp_dop2_1577_cottons_hand_iron.hex")
    transport = ScriptedTransport([(200, read), (204, b"")])
    asyncio.run(MieleLanClient(transport, FAB).select_program(3))
    assert [c.method for c in transport.calls] == ["GET", "PUT"]
    coord = _named(MieleAppliance.TUMBLE_DRYER)
    coord.data.state = {"Status": 2, "RemoteEnable": [15, 0, 0]}
    asyncio.run(MieleLanProgramSelect(coord).async_select_option("cottons"))
    coord.client.select_program.assert_awaited_once_with(2)


@pytest.mark.parametrize(
    "code,expected",
    [
        (29270, "outside the range the selected programme allows"),
        (20660, r"rejected the command \(HTTP 500\)"),
        (None, r"rejected the command \(HTTP 500\)"),
    ],
)
def test_other_500s_keep_their_messages(code, expected: str) -> None:
    read = fixture_bytes("twh780wp_dop2_1577_cottons_hand_iron.hex")
    client = MieleLanClient(ScriptedTransport([(200, read), _mobile_start_refusal(code)]), FAB)
    with pytest.raises(HomeAssistantError, match=expected):
        asyncio.run(client.select_program(3))


# --- late adding ----------------------------------------------------------------

def test_dryer_option_entities_are_added_once_through_the_shared_helper() -> None:
    from custom_components.miele_lan.entity import dryer_options_adder

    coord = _named(MieleAppliance.TUMBLE_DRYER)
    coord.data.dryer_options = None
    added: list[list] = []
    adder = dryer_options_adder(coord, added.append, MieleLanDryingStepSelect)
    adder()
    assert added == []
    coord.data.dryer_options = object()
    adder()
    adder()
    assert len(added) == 1 and isinstance(added[0][0], MieleLanDryingStepSelect)


def test_both_late_adders_use_one_helper() -> None:
    import inspect

    from custom_components.miele_lan import entity

    assert "late_entity_adder" in inspect.getsource(select_mod._program_select_adder)
    assert "late_entity_adder" in inspect.getsource(entity.dryer_options_adder)
    assert "dryer_options_adder" in inspect.getsource(switch_mod.async_setup_entry)
    assert "dryer_options_adder" in inspect.getsource(select_mod.async_setup_entry)


# --- translations ---------------------------------------------------------------

def _laundry_names() -> set[str]:
    names: set[str] = set()
    for device_type in LAUNDRY:
        for protocol in (None, 3, 4):
            table = program_id_table(device_type, protocol, "") or sensor._PROGRAM_ID_BY_TYPE[device_type]
            names |= set(table.values())
    for model in ("TMR840WP",):
        names |= set(sensor._MODEL_PROGRAM_ID[model].values())
    return names


@pytest.mark.parametrize("language", ["en", "de"])
def test_every_laundry_programme_name_is_a_select_state(language: str) -> None:
    entity = json.loads((ROOT / "translations" / f"{language}.json").read_text())["entity"]
    states = set(entity["select"]["program"]["state"])
    assert _laundry_names() - states == set()
    assert set(DRYING_STEP_BITS.values()) == set(entity["select"]["drying_step"]["state"])
    assert entity["switch"]["drycare_40"]["name"] == "DryCare 40"


def test_drying_step_select_is_a_texts_only_alias() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "sync_translations", ROOT.parents[1] / "tools" / "sync_translations.py"
    )
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    assert (("select", "drying_step"), ("sensor", "drying_step"), tool.TEXTS_ONLY) in tool.ALIASES
