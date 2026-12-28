"""The known-appliances options form also takes `fabNr=IP` lines for
appliances it does not list, so one the cloud list missed can be given an
address without the free-form form, which only shows while the list is empty.
"""
import asyncio

from custom_components.miele_lan.config_flow import MieleLanOptionsFlow
from custom_components.miele_lan.const import (
    CONF_ADVERTISE_ADDRESS,
    CONF_DEVICES,
    CONF_STATIC_IPS,
    STATIC_IPS_TEXT_FIELD,
)

LISTED = "000000000010"
LISTED_IP = "192.0.2.10"
EXTRA = "000000000020"
EXTRA_IP = "192.0.2.20"
OTHER = "000000000030"
OTHER_IP = "192.0.2.30"


class _FakeConfigEntry:
    def __init__(self, *, data: dict, options: dict) -> None:
        self.data = data
        self.options = options


def _flow(monkeypatch, static_ips: dict[str, str]) -> MieleLanOptionsFlow:
    entry = _FakeConfigEntry(
        data={CONF_DEVICES: [{"fabNr": LISTED, "deviceType": 1, "deviceName": "Oven"}]},
        options={CONF_STATIC_IPS: static_ips},
    )
    monkeypatch.setattr(MieleLanOptionsFlow, "config_entry", property(lambda self: entry))
    return MieleLanOptionsFlow()


def _suggested(result, key: str) -> str:
    marker = next(m for m in result["data_schema"].schema if str(m) == key)
    return marker.description["suggested_value"]


def test_field_is_prefilled_with_the_unlisted_static_entries(monkeypatch) -> None:
    flow = _flow(monkeypatch, {LISTED: LISTED_IP, OTHER: OTHER_IP, EXTRA: EXTRA_IP})

    result = asyncio.run(flow.async_step_known_devices())

    assert _suggested(result, STATIC_IPS_TEXT_FIELD) == f"{EXTRA}={EXTRA_IP}\n{OTHER}={OTHER_IP}"
    assert _suggested(result, LISTED) == LISTED_IP


def test_a_line_adds_an_unlisted_appliance_and_keeps_the_listed_one(monkeypatch) -> None:
    flow = _flow(monkeypatch, {LISTED: LISTED_IP})

    result = asyncio.run(flow.async_step_known_devices(
        {LISTED: LISTED_IP, STATIC_IPS_TEXT_FIELD: f"{EXTRA}=192.0.2.7"}
    ))

    assert result["data"] == {CONF_STATIC_IPS: {LISTED: LISTED_IP, EXTRA: "192.0.2.7"}}


def test_the_lines_replace_the_unlisted_entries(monkeypatch) -> None:
    flow = _flow(monkeypatch, {LISTED: LISTED_IP, EXTRA: EXTRA_IP, OTHER: OTHER_IP})

    result = asyncio.run(flow.async_step_known_devices(
        {LISTED: LISTED_IP, STATIC_IPS_TEXT_FIELD: f"{OTHER}=192.0.2.31"}
    ))

    assert result["data"] == {CONF_STATIC_IPS: {LISTED: LISTED_IP, OTHER: "192.0.2.31"}}


def test_an_empty_field_removes_only_the_unlisted_entries(monkeypatch) -> None:
    flow = _flow(monkeypatch, {LISTED: LISTED_IP, EXTRA: EXTRA_IP})

    for submitted in ({LISTED: LISTED_IP, STATIC_IPS_TEXT_FIELD: ""}, {LISTED: LISTED_IP}):
        result = asyncio.run(flow.async_step_known_devices(dict(submitted)))

        assert result["data"] == {CONF_STATIC_IPS: {LISTED: LISTED_IP}}


def test_a_malformed_line_is_rejected_and_nothing_saved(monkeypatch) -> None:
    flow = _flow(monkeypatch, {LISTED: LISTED_IP})

    result = asyncio.run(flow.async_step_known_devices(
        {LISTED: LISTED_IP, STATIC_IPS_TEXT_FIELD: f"{EXTRA}=not-an-ip"}
    ))

    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_static_ip"}


def test_a_line_for_a_listed_appliance_is_rejected(monkeypatch) -> None:
    flow = _flow(monkeypatch, {LISTED: LISTED_IP})

    result = asyncio.run(flow.async_step_known_devices(
        {LISTED: "", STATIC_IPS_TEXT_FIELD: f"{LISTED}=192.0.2.11"}
    ))

    assert result["type"] == "form"
    assert result["errors"] == {"base": "listed_in_other_appliances"}


def test_a_listed_line_next_to_a_valid_unlisted_one_is_rejected(monkeypatch) -> None:
    flow = _flow(monkeypatch, {LISTED: LISTED_IP})

    result = asyncio.run(flow.async_step_known_devices(
        {LISTED: "", STATIC_IPS_TEXT_FIELD: f"{EXTRA}={EXTRA_IP}\n{LISTED}=192.0.2.11"}
    ))

    assert result["type"] == "form"
    assert result["errors"] == {"base": "listed_in_other_appliances"}


def test_a_malformed_line_wins_over_a_listed_line(monkeypatch) -> None:
    flow = _flow(monkeypatch, {LISTED: LISTED_IP})

    result = asyncio.run(flow.async_step_known_devices(
        {LISTED: "", STATIC_IPS_TEXT_FIELD: f"{EXTRA}=not-an-ip\n{LISTED}=192.0.2.11"}
    ))

    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_static_ip"}


def test_an_invalid_field_wins_over_a_listed_line(monkeypatch) -> None:
    flow = _flow(monkeypatch, {LISTED: LISTED_IP})

    result = asyncio.run(flow.async_step_known_devices(
        {LISTED: "not-an-ip", STATIC_IPS_TEXT_FIELD: f"{LISTED}=192.0.2.11"}
    ))

    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_static_ip"}


def test_a_listed_line_wins_over_a_bad_advertise_address(monkeypatch) -> None:
    flow = _flow(monkeypatch, {LISTED: LISTED_IP})

    result = asyncio.run(flow.async_step_known_devices({
        LISTED: "",
        STATIC_IPS_TEXT_FIELD: f"{LISTED}=192.0.2.11",
        CONF_ADVERTISE_ADDRESS: "not-an-ip",
    }))

    assert result["type"] == "form"
    assert result["errors"] == {"base": "listed_in_other_appliances"}


def test_both_forms_take_the_lines_in_a_multiline_box(monkeypatch) -> None:
    """A single-line input drops the line breaks, so two entries become one bad line (#138)."""
    flow = _flow(monkeypatch, {EXTRA: EXTRA_IP, OTHER: OTHER_IP})
    lines = f"{EXTRA}={EXTRA_IP}\n{OTHER}={OTHER_IP}"

    for step in (flow.async_step_known_devices, flow.async_step_freeform):
        schema = asyncio.run(step())["data_schema"]

        assert schema.schema[STATIC_IPS_TEXT_FIELD].config["multiline"] is True
        assert schema({STATIC_IPS_TEXT_FIELD: lines})[STATIC_IPS_TEXT_FIELD] == lines
