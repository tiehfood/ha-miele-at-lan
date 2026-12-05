"""The device card: the appliance's address on the Hardware line, no link.

The address used to be read with getattr(client, "host", None) from a client
that had no `host`, so it never showed. http://<ip>/ is the appliance's
signed JSON API, so the card gets no "Visit device" link.
"""
import pytest

from custom_components.miele_lan.api import MieleLanClient
from custom_components.miele_lan.const import DOMAIN, MieleAppliance
from custom_components.miele_lan.entity import MieleLanEntity

GROUP_ID = "00" * 8
GROUP_KEY = "11" * 64
FAB = "000000000001"


def _client(host: str) -> MieleLanClient:
    return MieleLanClient.from_hex(host, GROUP_ID, GROUP_KEY, FAB)


def _device_info(new_coordinator, client: MieleLanClient, **ident):
    coord = new_coordinator(client, FAB, ident=ident, publish=True)
    return MieleLanEntity(coord, "test").device_info


def test_client_exposes_the_address_it_talks_to():
    assert _client("203.0.113.7").host == "203.0.113.7"


@pytest.mark.asyncio
async def test_hardware_line_names_module_material_number_and_address(new_coordinator):
    info = _device_info(
        new_coordinator,
        _client("203.0.113.7"),
        device_type=MieleAppliance.OVEN,
        xkm_tech_type="EK057",
        mat_number="11111111",
    )
    assert info["identifiers"] == {(DOMAIN, FAB)}
    assert info["hw_version"] == "EK057 (Mat. 11111111) @ 203.0.113.7"


@pytest.mark.asyncio
async def test_hardware_line_shows_the_address_without_ident_details(new_coordinator):
    info = _device_info(new_coordinator, _client("203.0.113.7"))
    assert info["hw_version"] == "@ 203.0.113.7"


@pytest.mark.asyncio
async def test_no_visit_device_link(new_coordinator):
    info = _device_info(new_coordinator, _client("203.0.113.7"), xkm_tech_type="EK057")
    assert "configuration_url" not in info


@pytest.mark.asyncio
async def test_a_setup_at_a_new_address_shows_the_new_address(new_coordinator):
    """Each setup builds the client for the address it found; the device
    registry takes what the re-added entities report."""
    before = _device_info(new_coordinator, _client("203.0.113.7"), xkm_tech_type="EK057")
    after = _device_info(new_coordinator, _client("203.0.113.8"), xkm_tech_type="EK057")
    assert before["hw_version"] == "EK057 @ 203.0.113.7"
    assert after["hw_version"] == "EK057 @ 203.0.113.8"
