"""Download diagnostics: shows what decides an appliance's entities and
leaves out every key, the household ID, addresses and serial numbers."""
import asyncio
import json
from types import SimpleNamespace

from custom_components.miele_lan import MieleLanRuntimeData, diagnostics
from custom_components.miele_lan.const import MieleAppliance
from custom_components.miele_lan.coordinator import MieleLanData

GROUP_ID = "AB" * 8
GROUP_KEY = "5A" * 64
SECRETS = (
    GROUP_KEY,
    GROUP_ID,
    "000000000042",  # appliance serial number
    "000000000043",  # its WiFi module's serial number, in /Ident's spelling
    "000123",  # the module's serial number as the integration stores it
    "000999000001",  # Home Assistant's own synthetic serial number
    "192.0.2.20",  # a static address
    "192.0.2.5",  # the advertised push-listener address
)


def _entry() -> SimpleNamespace:
    data = MieleLanData(
        ident={
            "tech_type": "WWI860",
            "fab_number": "000000000042",
            "xkm_tech_type": "EK057",
            "xkm_fab_number": "000123",
            "xkm_release_version": "08.37",
            "protocol_version": 4,
            "DeviceIdentLabel": {"FabNumber": "000000000042", "TechType": "WWI860"},
            "XKMIdentLabel": {"FabNumber": "000000000043", "TechType": "EK057"},
        },
        state={"Status": 1, "ExtendedState": "00" * 67},
    )
    coordinator = SimpleNamespace(
        device_type=MieleAppliance.WASHING_MACHINE,
        protocol_version=4,
        push_mode="push:active",
        data=data,
    )
    return SimpleNamespace(
        data={
            "group_key": GROUP_KEY,
            "group_id": GROUP_ID,
            "ha_fab": "000999000001",
            "refresh_token": "not-kept-but-redacted-anyway",
            "devices": [{"fabNr": "000000000042"}],
        },
        options={
            "static_ips": {"000000000042": "192.0.2.20"},
            "static_ips_text": "000000000042=192.0.2.20",
            "advertise_address": "192.0.2.5",
            "push_updates": True,
        },
        runtime_data=MieleLanRuntimeData(coordinators={"000000000042": coordinator}),
    )


def test_diagnostics_show_what_decides_the_entities() -> None:
    result = asyncio.run(diagnostics.async_get_config_entry_diagnostics(None, _entry()))

    (appliance,) = result["appliances"]
    assert appliance["device_type"] == "WASHING_MACHINE"
    assert appliance["protocol_version"] == 4
    assert appliance["push_mode"] == "push:active"
    assert appliance["ident"]["tech_type"] == "WWI860"
    assert appliance["ident"]["xkm_tech_type"] == "EK057"
    assert appliance["ident"]["xkm_release_version"] == "08.37"
    assert appliance["ident"]["DeviceIdentLabel"]["TechType"] == "WWI860"
    assert appliance["state"]["Status"] == 1
    assert appliance["extended_state_length"] == 67
    assert result["entry"]["options"]["push_updates"] is True


def test_diagnostics_hide_every_secret() -> None:
    text = json.dumps(
        asyncio.run(diagnostics.async_get_config_entry_diagnostics(None, _entry()))
    )
    for secret in SECRETS:
        assert secret not in text, secret


def test_diagnostics_of_an_entry_that_is_not_set_up() -> None:
    entry = _entry()
    del entry.runtime_data

    result = asyncio.run(diagnostics.async_get_config_entry_diagnostics(None, entry))

    assert result["appliances"] == []
    assert GROUP_KEY not in json.dumps(result)
