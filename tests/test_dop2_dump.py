"""Tests for the dump_dop2_leaf service's pure helpers and input schema.

No live HA core object needed: dop2_dump.py has zero HA imports, and
voluptuous schema validation runs standalone.
"""

import json
from pathlib import Path

import pytest
import voluptuous as vol

from custom_components.miele_lan.dop2_dump import (
    ANY_HTTP_STATUS,
    REST_RESOURCE_SUGGESTIONS,
    build_dop2_resource,
    build_rest_resource,
    bytes_to_hex,
    rest_resource_name,
)
from custom_components.miele_lan.services import (
    ATTR_ATTRIBUTE,
    ATTR_DEVICE_ID,
    ATTR_IDX1,
    ATTR_IDX2,
    ATTR_RESOURCE,
    ATTR_UNIT,
    DUMP_DOP2_LEAF_SCHEMA,
    DUMP_REST_RESOURCE_SCHEMA,
)

ROOT = Path(__file__).resolve().parent.parent


# ------------------------------------------------------------- resource path
def test_build_dop2_resource_matches_existing_call_sites() -> None:
    resource = build_dop2_resource("000000000000", 2, 1585)
    assert resource == "/Devices/000000000000/DOP2/2/1585?idx1=0&idx2=0"


def test_build_dop2_resource_with_explicit_indices() -> None:
    resource = build_dop2_resource("000000000000", 2, 105, idx1=3, idx2=7)
    assert resource == "/Devices/000000000000/DOP2/2/105?idx1=3&idx2=7"


# --------------------------------------------------------------------- hex
def test_bytes_to_hex_is_lowercase() -> None:
    assert bytes_to_hex(b"\xAB\xCD\x01") == "abcd01"


def test_bytes_to_hex_empty_body() -> None:
    assert bytes_to_hex(b"") == ""


# ------------------------------------------------------------ status range
def test_any_http_status_covers_the_interesting_failure_codes() -> None:
    for status in (200, 400, 403, 404, 500, 503):
        assert status in ANY_HTTP_STATUS


# ------------------------------------------------------------------ schema
def test_schema_requires_device_id_unit_attribute() -> None:
    with pytest.raises(vol.Invalid):
        DUMP_DOP2_LEAF_SCHEMA({ATTR_UNIT: 2, ATTR_ATTRIBUTE: 1585})


def test_schema_defaults_indices_to_zero() -> None:
    result = DUMP_DOP2_LEAF_SCHEMA(
        {ATTR_DEVICE_ID: "abc123", ATTR_UNIT: 2, ATTR_ATTRIBUTE: 1585}
    )
    assert result[ATTR_IDX1] == 0
    assert result[ATTR_IDX2] == 0


def test_schema_coerces_string_numbers() -> None:
    result = DUMP_DOP2_LEAF_SCHEMA(
        {ATTR_DEVICE_ID: "abc123", ATTR_UNIT: "2", ATTR_ATTRIBUTE: "1585"}
    )
    assert result[ATTR_UNIT] == 2
    assert result[ATTR_ATTRIBUTE] == 1585


def test_schema_rejects_out_of_range_unit() -> None:
    with pytest.raises(vol.Invalid):
        DUMP_DOP2_LEAF_SCHEMA(
            {ATTR_DEVICE_ID: "abc123", ATTR_UNIT: 999999, ATTR_ATTRIBUTE: 1585}
        )


# ------------------------------------------------------- dump_rest_resource
def test_build_rest_resource_state() -> None:
    assert (
        build_rest_resource("000000000000", "State")
        == "/Devices/000000000000/State"
    )


def test_build_rest_resource_ident() -> None:
    assert (
        build_rest_resource("000000000000", "Ident")
        == "/Devices/000000000000/Ident"
    )


def test_build_rest_resource_extended_state() -> None:
    assert (
        build_rest_resource("000000000000", "State.ExtendedState")
        == "/Devices/000000000000/State.ExtendedState"
    )


def test_build_rest_resource_index_is_the_device_root() -> None:
    assert build_rest_resource("000000000000", "Index") == "/Devices/000000000000"
    assert DUMP_REST_RESOURCE_SCHEMA(
        {ATTR_DEVICE_ID: "abc123", ATTR_RESOURCE: "Index"}
    )[ATTR_RESOURCE] == "Index"


def test_service_selector_offers_the_suggested_resources() -> None:
    import yaml

    select = yaml.safe_load(
        (ROOT / "custom_components/miele_lan/services.yaml").read_text()
    )["dump_rest_resource"]["fields"]["resource"]["selector"]["select"]
    assert tuple(select["options"]) == REST_RESOURCE_SUGGESTIONS
    # Without it the dropdown refuses the names a new appliance's index links.
    assert select["custom_value"] is True


@pytest.mark.parametrize(
    ("resource", "path"),
    [
        ("Device", "/Devices/000000000000/Device"),
        ("Device/", "/Devices/000000000000/Device/"),
        ("CS-Update/", "/Devices/000000000000/CS-Update/"),
        ("State/Status", "/Devices/000000000000/State/Status"),
        ("DOP2/", "/Devices/000000000000/DOP2/"),
    ],
)
def test_build_rest_resource_takes_a_path_below_the_appliance(
    resource: str, path: str
) -> None:
    assert build_rest_resource("000000000000", resource) == path


@pytest.mark.parametrize(
    "resource",
    [
        "",
        "/",
        "/Security/HAN",
        "..",
        "../Security/HAN",
        "../../WLAN",
        "State/../../../WLAN",
        "State/./Status",
        "State//Status",
        "State?x=1",
        "DOP2/2/1585?idx1=0&idx2=0",
        "State%2F..%2F..",
        "State Status",
        "State\\Status",
        "S" * 201,
        None,
        7,
    ],
)
def test_rest_resource_cannot_leave_the_appliance(resource: object) -> None:
    with pytest.raises(ValueError):
        rest_resource_name(resource)
    with pytest.raises(ValueError):
        build_rest_resource("000000000000", resource)  # type: ignore[arg-type]
    with pytest.raises(vol.Invalid):
        DUMP_REST_RESOURCE_SCHEMA({ATTR_DEVICE_ID: "abc123", ATTR_RESOURCE: resource})


def test_rest_resource_schema_requires_device_id_and_resource() -> None:
    with pytest.raises(vol.Invalid):
        DUMP_REST_RESOURCE_SCHEMA({ATTR_RESOURCE: "State"})


@pytest.mark.parametrize("resource", [*REST_RESOURCE_SUGGESTIONS, "WakeupSource/"])
def test_rest_resource_schema_accepts_resource(resource: str) -> None:
    result = DUMP_REST_RESOURCE_SCHEMA({ATTR_DEVICE_ID: "abc123", ATTR_RESOURCE: resource})
    assert result[ATTR_RESOURCE] == resource


# ------------------------------------------------------ coordinator lookup
def _hass_with_loaded_entries(*coordinators: dict):
    from types import SimpleNamespace

    from custom_components.miele_lan import MieleLanRuntimeData
    from custom_components.miele_lan.const import DOMAIN

    entries = [
        SimpleNamespace(
            runtime_data=MieleLanRuntimeData(coordinators=coords),
            data={"devices": [{"fabNr": UNLOADED_FAB, "deviceType": 7}]},
        )
        for coords in coordinators
    ]

    def async_loaded_entries(domain: str) -> list:
        assert domain == DOMAIN
        return entries

    return SimpleNamespace(
        data={}, config_entries=SimpleNamespace(async_loaded_entries=async_loaded_entries)
    )


def test_resolve_coordinator_finds_fab_across_loaded_entries() -> None:
    from custom_components.miele_lan.services import _resolve_coordinator

    coord = object()
    hass = _hass_with_loaded_entries(
        {"000000000001": object()},
        {"000000000002": coord},
    )
    assert _resolve_coordinator(hass, "000000000002") is coord


@pytest.mark.parametrize("loaded", [(), ({"000000000001": object()},)], ids=["none", "other"])
def test_resolve_coordinator_raises_when_fab_not_loaded(loaded) -> None:
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.miele_lan.services import _resolve_coordinator

    with pytest.raises(HomeAssistantError) as raised:
        _resolve_coordinator(_hass_with_loaded_entries(*loaded), "000000000002")
    assert str(raised.value) == (
        "This device has no active Miele@LAN connection right now — is the "
        "integration entry loaded and the appliance reachable on the LAN?"
    )


# ---------------------------------------------------------- serial redaction
ROUTE_FAB = "000999000001"
XKM_FAB = "000000000002"
PEER_FAB = "000999000003"
UNLOADED_FAB = "000999000004"
IDENT_BODY = (
    '{"DeviceType":1,"DeviceName":"","ProtocolVersion":4,'
    '"DeviceIdentLabel":{"FabNumber":"000999000001","FabIndex":"21",'
    '"TechType":"H7860BP","MatNumber":"11231710","SWIDs":[1,2]},'
    '"XKMIdentLabel":{"TechType":"EK057","FabNumber":"000000000002",'
    '"ReleaseVersion":"31.17"}}'
).encode()
SUPERVISION_BODY = (
    '{"Enabled":true,"ErrorOnly":false,'
    '"000999000001":{"Show":true,"Signal":true,"href":"SuperVision/000999000001/"},'
    '"000999000003":{"Show":true,"Signal":false,"href":"SuperVision/000999000003/"}}'
).encode()
NO_SERIAL_BODIES = {
    "State": b'{"Status":1,"ProgramID":0,"RemainingTime":[0,0],"Light":2}',
    "State.ExtendedState": b'{"ExtendedState":"000102030405060708090a0b0c0d0e0f"}',
    "Index": b'{"Ident":{"href":"Ident/"},"State":{"href":"State/"}}',
    "Settings/": b"<html><body>404 Not Found</body></html>",
    "WakeupSource/": b"",
}


def _changed_offsets(before: bytes, after: bytes) -> list[int]:
    assert len(after) == len(before)
    return [i for i, (a, b) in enumerate(zip(before, after)) if a != b]


def _offsets_of(body: bytes, *serials: str) -> list[int]:
    offsets: list[int] = []
    for serial in serials:
        start = body.index(serial.encode())
        while start != -1:
            offsets.extend(range(start, start + len(serial)))
            start = body.find(serial.encode(), start + 1)
    return sorted(offsets)


def test_redact_serials_ident_replaces_both_fab_numbers_in_place() -> None:
    from custom_components.miele_lan.dop2_dump import redact_serials

    redacted = redact_serials(IDENT_BODY, {ROUTE_FAB, XKM_FAB})
    assert _changed_offsets(IDENT_BODY, redacted) == _offsets_of(IDENT_BODY, ROUTE_FAB, XKM_FAB)
    assert set(redacted[i] for i in _offsets_of(IDENT_BODY, ROUTE_FAB, XKM_FAB)) == {ord("X")}
    parsed, original = json.loads(redacted), json.loads(IDENT_BODY)
    assert parsed["DeviceIdentLabel"]["FabNumber"] == "X" * 12
    assert parsed["XKMIdentLabel"]["FabNumber"] == "X" * 12
    original["DeviceIdentLabel"]["FabNumber"] = "X" * 12
    original["XKMIdentLabel"]["FabNumber"] = "X" * 12
    assert parsed == original


@pytest.mark.parametrize("serials", [set(), {ROUTE_FAB}, {"", ROUTE_FAB}])
def test_redact_serials_takes_fab_numbers_the_caller_does_not_know_from_the_body(
    serials: set[str],
) -> None:
    from custom_components.miele_lan.dop2_dump import redact_serials

    redacted = redact_serials(IDENT_BODY, serials)
    assert ROUTE_FAB.encode() not in redacted
    assert XKM_FAB.encode() not in redacted


def test_redact_serials_replaces_known_fabs_as_keys_and_in_links() -> None:
    from custom_components.miele_lan.dop2_dump import redact_serials

    redacted = redact_serials(SUPERVISION_BODY, {ROUTE_FAB, PEER_FAB})
    assert _changed_offsets(SUPERVISION_BODY, redacted) == _offsets_of(
        SUPERVISION_BODY, ROUTE_FAB, PEER_FAB
    )
    # Both appliance keys become "XXXXXXXXXXXX": the text stays valid JSON,
    # json.loads keeps only the last of the duplicate keys.
    parsed = json.loads(redacted)
    assert parsed["X" * 12]["href"] == f"SuperVision/{'X' * 12}/"
    assert parsed["Enabled"] is True


@pytest.mark.parametrize(
    "serials", [set(), {""}, {"", ROUTE_FAB, XKM_FAB, PEER_FAB}], ids=["none", "empty", "known"]
)
@pytest.mark.parametrize("body", [*NO_SERIAL_BODIES.values(), b'{"FabNumber":""}'])
def test_redact_serials_leaves_a_body_without_serial_unchanged(
    body: bytes, serials: set[str]
) -> None:
    from custom_components.miele_lan.dop2_dump import redact_serials

    assert redact_serials(body, serials) == body


def test_short_fab_number_is_replaced_in_place_and_never_globally() -> None:
    from custom_components.miele_lan.dop2_dump import redact_serials

    body = b'{"Status":1,"FabNumber":"1","Light":1,"Ids":[11,1]}'
    redacted = redact_serials(body, {"1", ROUTE_FAB})
    assert _changed_offsets(body, redacted) == [body.index(b'"1"') + 1]
    assert redacted == b'{"Status":1,"FabNumber":"X","Light":1,"Ids":[11,1]}'


def _dop2_14_1566(*strings: bytes) -> bytes:
    import struct

    fields = b"".join(
        struct.pack(">HBH", idx, 0x20, len(value)) + value
        for idx, value in enumerate(strings, start=1)
    )
    header = struct.pack(">HHHHH", 10 + len(fields), 14, 1566, 0, len(strings))
    return header + struct.pack(">H", len(strings)) + fields


class _RecordingClient:
    def __init__(self, status: int, body: bytes) -> None:
        self.status, self.body = status, body
        self.requests: list[tuple[str, str]] = []

    async def request(self, method: str, resource: str, **kwargs):
        self.requests.append((method, resource))
        return self.status, self.body


def _service_call(monkeypatch, data: dict, body: bytes, ident: dict, status: int = 200):
    from types import SimpleNamespace

    from custom_components.miele_lan import services
    from custom_components.miele_lan.const import DOMAIN

    client = _RecordingClient(status, body)
    coordinator = SimpleNamespace(data=SimpleNamespace(ident=ident), client=client)
    hass = _hass_with_loaded_entries(
        {ROUTE_FAB: coordinator}, {PEER_FAB: SimpleNamespace()}
    )
    device = SimpleNamespace(identifiers={(DOMAIN, ROUTE_FAB)})
    registry = SimpleNamespace(async_get=lambda device_id: device)
    monkeypatch.setattr(services, "dr", SimpleNamespace(async_get=lambda _hass: registry))
    return SimpleNamespace(hass=hass, data={ATTR_DEVICE_ID: "abc123", **data}), client


IDENTS = [
    {"fab_number": ROUTE_FAB, "xkm_fab_number": XKM_FAB},
    {"fab_number": ROUTE_FAB, "xkm_fab_number": ""},
    {},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("ident", IDENTS, ids=["full", "no-xkm", "empty"])
async def test_dump_rest_resource_returns_ident_without_serials(monkeypatch, ident) -> None:
    from custom_components.miele_lan.services import _async_dump_rest_resource

    call, client = _service_call(monkeypatch, {ATTR_RESOURCE: "Ident"}, IDENT_BODY, ident)
    response = await _async_dump_rest_resource(call)

    assert client.requests == [("GET", f"/Devices/{ROUTE_FAB}/Ident")]
    dumped = json.dumps(response)
    for serial in (ROUTE_FAB, XKM_FAB):
        assert serial not in dumped
        assert serial.encode().hex() not in dumped
    assert response["length"] == len(IDENT_BODY)
    expected = IDENT_BODY.replace(ROUTE_FAB.encode(), b"X" * 12).replace(
        XKM_FAB.encode(), b"X" * 12
    )
    assert bytes.fromhex(response["hex"]) == expected
    assert json.loads(response["text"]) == json.loads(expected)
    assert response["resource"] == "Ident"
    assert response["status"] == 200


@pytest.mark.asyncio
async def test_dump_rest_resource_redacts_the_resource_echo_not_the_request(
    monkeypatch,
) -> None:
    from custom_components.miele_lan.services import _async_dump_rest_resource

    resource = f"SuperVision/{ROUTE_FAB}/State"
    call, client = _service_call(
        monkeypatch, {ATTR_RESOURCE: resource}, SUPERVISION_BODY, IDENTS[0]
    )
    response = await _async_dump_rest_resource(call)

    assert client.requests == [("GET", f"/Devices/{ROUTE_FAB}/{resource}")]
    assert response["resource"] == f"SuperVision/{'X' * 12}/State"
    dumped = json.dumps(response)
    for serial in (ROUTE_FAB, PEER_FAB):
        assert serial not in dumped
        assert serial.encode().hex() not in dumped
    assert response["length"] == len(SUPERVISION_BODY)


@pytest.mark.asyncio
@pytest.mark.parametrize(("resource", "body"), NO_SERIAL_BODIES.items())
@pytest.mark.parametrize("status", [200, 404])
async def test_dump_rest_resource_without_serial_is_unchanged(
    monkeypatch, resource: str, body: bytes, status: int
) -> None:
    from custom_components.miele_lan.services import _async_dump_rest_resource

    call, _ = _service_call(monkeypatch, {ATTR_RESOURCE: resource}, body, IDENTS[0], status)
    assert await _async_dump_rest_resource(call) == {
        "resource": resource,
        "status": status,
        "length": len(body),
        "hex": body.hex(),
        "text": body.decode("utf-8", errors="replace"),
    }


@pytest.mark.asyncio
async def test_dump_dop2_leaf_redacts_a_known_fab_in_a_string_field(monkeypatch) -> None:
    from custom_components.miele_lan.dop2 import _walk_fields
    from custom_components.miele_lan.services import _async_dump_dop2_leaf

    body = _dop2_14_1566(b"SN-DUMMY", XKM_FAB.encode())
    assert _walk_fields(body, 12, 2)[0][2] == (0x20, XKM_FAB)
    data = DUMP_DOP2_LEAF_SCHEMA({ATTR_DEVICE_ID: "abc123", ATTR_UNIT: 14, ATTR_ATTRIBUTE: 1566})
    call, client = _service_call(monkeypatch, data, body, IDENTS[0])
    response = await _async_dump_dop2_leaf(call)

    assert client.requests == [("GET", f"/Devices/{ROUTE_FAB}/DOP2/14/1566?idx1=0&idx2=0")]
    assert XKM_FAB.encode().hex() not in response["hex"]
    assert response["length"] == len(body)
    assert bytes.fromhex(response["hex"]) == body.replace(XKM_FAB.encode(), b"X" * 12)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 404])
async def test_dump_dop2_leaf_without_serial_is_unchanged(monkeypatch, status: int) -> None:
    from custom_components.miele_lan.services import _async_dump_dop2_leaf

    body = bytes.fromhex("000e00020631000000000001000105000c")
    data = DUMP_DOP2_LEAF_SCHEMA({ATTR_DEVICE_ID: "abc123", ATTR_UNIT: 2, ATTR_ATTRIBUTE: 1585})
    call, _ = _service_call(monkeypatch, data, body, IDENTS[0], status)
    assert await _async_dump_dop2_leaf(call) == {
        "unit": 2,
        "attribute": 1585,
        "idx1": 0,
        "idx2": 0,
        "status": status,
        "length": len(body),
        "hex": body.hex(),
    }


def test_redact_serials_replaces_every_fab_in_a_supervision_roster() -> None:
    """Peers Miele@LAN does not know are listed there too."""
    from custom_components.miele_lan.dop2_dump import redact_serials

    body = (
        b'{"Enabled":true,"ErrorOnly":false,'
        b'"000111222333":{"href":"000111222333/"},"000444555666":{"href":"000444555666/"}}'
    )
    redacted = redact_serials(body, set())
    assert b"000111222333" not in redacted and b"000444555666" not in redacted
    assert len(redacted) == len(body)
    assert json.loads(redacted)["Enabled"] is True


def test_redact_serials_leaves_short_digit_strings_alone() -> None:
    from custom_components.miele_lan.dop2_dump import redact_serials

    body = b'{"MatNumber":"11487200","SWIDs":[1,2],"ReleaseVersion":"03.69"}'
    assert redact_serials(body, set()) == body


def test_known_serials_include_appliances_that_did_not_set_up() -> None:
    from types import SimpleNamespace

    from custom_components.miele_lan.services import _known_serials

    coordinator = SimpleNamespace(data=SimpleNamespace(ident={}))
    hass = _hass_with_loaded_entries({ROUTE_FAB: coordinator})
    assert UNLOADED_FAB in _known_serials(hass, ROUTE_FAB, coordinator)


@pytest.mark.asyncio
async def test_a_decrypt_error_does_not_name_the_serial(monkeypatch) -> None:
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.miele_lan import services
    from custom_components.miele_lan.transport import ParseError

    call, client = _service_call(monkeypatch, {ATTR_RESOURCE: "Ident"}, b"", {})

    async def fail(method, resource, **kwargs):
        raise ParseError(f"Could not decrypt the answer for {resource}")

    client.request = fail
    with pytest.raises(HomeAssistantError) as err:
        await services._async_dump_rest_resource(call)
    assert ROUTE_FAB not in str(err.value)
