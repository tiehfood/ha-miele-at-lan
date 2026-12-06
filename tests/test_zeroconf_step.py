"""The zeroconf step never offers anything: each kind of announcement ends in
its own abort reason."""
import asyncio
from ipaddress import ip_address

try:
    from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
except ImportError:  # Home Assistant before 2025.1
    from homeassistant.components.zeroconf import ZeroconfServiceInfo

from custom_components.miele_lan.config_flow import MieleLanConfigFlow
from custom_components.miele_lan.const import CONF_DEVICES, CONF_GROUP_ID, CONF_HA_FAB
from custom_components.miele_lan.push_listener import DEFAULT_DEVICE_TYPE

GROUP = "0123456789ABCDEF"
OTHER_GROUP = "FEDCBA9876543210"
TYPE = "_mieleathome._tcp.local."


class _Entry:
    entry_id = "entry1"
    data = {CONF_GROUP_ID: GROUP, CONF_HA_FAB: "000999000001", CONF_DEVICES: []}


def _discover(properties: dict, *, name: str = f"Miele WWV980.{TYPE}", entries=None) -> dict:
    flow = MieleLanConfigFlow()
    flow._async_current_entries = lambda include_ignore=True: (  # type: ignore[method-assign]
        [_Entry()] if entries is None else entries
    )
    info = ZeroconfServiceInfo(
        ip_address=ip_address("192.0.2.5"),
        ip_addresses=[ip_address("192.0.2.5")],
        port=80,
        hostname="Miele-001D63FFFE000001.local.",
        type=TYPE,
        name=name,
        properties=properties,
    )
    result = asyncio.run(flow.async_step_zeroconf(info))
    assert result["type"] == "abort"
    return result["reason"]


def test_without_an_entry_no_integration() -> None:
    assert _discover({"group": GROUP, "devicetype": "1"}, entries=[]) == "no_integration"


def test_listener_or_missing_group_is_not_miele() -> None:
    assert _discover({"group": GROUP, "devicetype": str(DEFAULT_DEVICE_TYPE)}) == "not_miele"
    assert _discover({"devicetype": "1"}) == "not_miele"
    assert _discover({"group": "", "devicetype": "1"}) == "not_miele"


def test_another_household_is_different_household() -> None:
    assert _discover({"group": OTHER_GROUP, "devicetype": "1"}) == "different_household"


def test_any_announcement_in_the_household_is_already_configured() -> None:
    """A name with a fab-like number used to open a "new device" card."""
    reason = _discover(
        {"group": GROUP.lower(), "devicetype": "1"}, name=f"Foo 123456789012.{TYPE}"
    )

    assert reason == "already_configured"
