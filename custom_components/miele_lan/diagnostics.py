"""Download diagnostics: what each appliance reports, with every secret removed.

Shows what decides which entities an appliance gets (protocol version, WiFi
module, firmware, the raw /State including ExtendedState) and how it is fed
(push or polling), so a bug report needs no round of "which module, which
firmware, which protocol?".
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import MieleLanConfigEntry
from .const import (
    CONF_ADVERTISE_ADDRESS,
    CONF_DEVICES,
    CONF_GROUP_ID,
    CONF_GROUP_KEY,
    CONF_HA_FAB,
    CONF_REFRESH_TOKEN,
    CONF_STATIC_IPS,
    STATIC_IPS_TEXT_FIELD,
)

# Credentials, the household, addresses, and anything that holds a serial
# number. The cloud device list and the static IPs are keyed by serial
# number, so they go whole.
TO_REDACT = {
    CONF_GROUP_KEY,
    CONF_GROUP_ID,
    CONF_REFRESH_TOKEN,
    CONF_HA_FAB,
    CONF_STATIC_IPS,
    STATIC_IPS_TEXT_FIELD,
    CONF_ADVERTISE_ADDRESS,
    CONF_DEVICES,
    "fab_number",
    "xkm_fab_number",
    # A raw /Ident uses the appliance's own spelling.
    "FabNumber",
}


def _extended_state_length(state: dict[str, Any]) -> int | None:
    """Bytes in ExtendedState: which layout the parser has to expect."""
    raw = state.get("ExtendedState")
    if not isinstance(raw, str):
        return None
    try:
        return len(bytes.fromhex(raw))
    except ValueError:
        return None


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: MieleLanConfigEntry
) -> dict[str, Any]:
    """Return the diagnostics for one household."""
    runtime = getattr(entry, "runtime_data", None)
    coordinators = runtime.coordinators if runtime is not None else {}
    appliances = []
    # Listed by position, never by serial number.
    for coordinator in coordinators.values():
        data = coordinator.data
        device_type = coordinator.device_type
        appliances.append(
            {
                "device_type": device_type.name if device_type is not None else None,
                "protocol_version": coordinator.protocol_version,
                "push_mode": coordinator.push_mode,
                "ident": async_redact_data(data.ident, TO_REDACT),
                "state": data.state,
                "extended_state_length": _extended_state_length(data.state),
                "dop2_leaves": sorted(str(key) for key in data.dop2),
                "device_context_keys": sorted(str(key) for key in data.device_context),
            }
        )
    return {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": async_redact_data(dict(entry.options), TO_REDACT),
        },
        "appliances": appliances,
    }
