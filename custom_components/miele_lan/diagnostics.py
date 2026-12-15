"""Download diagnostics: what each appliance reports, with every secret removed.

Shows what decides which entities an appliance gets (protocol version, Wi-Fi
module, firmware, the raw /State including ExtendedState), how it is fed
(push or polling, and whether its push signatures verify), how each optional
read went, and the values of 2/1585, so a bug report needs no round of
"which module, which firmware, which protocol?".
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
    # The name the user gave the appliance in the Miele app.
    "device_name",
    # A guard only: `ident` holds the normalised fields of
    # MieleLanCoordinator._fetch_full_ident, never a raw /Ident with its
    # DeviceIdentLabel / XKMIdentLabel, but it must stay out if one ever lands.
    "FabNumber",
}


def _json_safe(value: Any) -> Any:
    """2/1585 values in a form JSON can hold: the parser gives nested dicts
    keyed by field number, lists and tuples of them, and scalars."""
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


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
    # Never keyed by serial number.
    for coordinator in coordinators.values():
        data = coordinator.data
        appliances.append(
            {
                "device_type": coordinator.device_type.name,
                "protocol_version": coordinator.protocol_version,
                "push_mode": coordinator.push_mode,
                "ident": async_redact_data(data.ident, TO_REDACT),
                "state": data.state,
                "extended_state_length": _extended_state_length(data.state),
                "optional_reads": coordinator.leaf_status(),
                "device_context": _json_safe(data.device_context),
            }
        )
    # A stable order that names no appliance: by type, then model.
    appliances.sort(key=lambda a: (a["device_type"], a["ident"]["tech_type"]))
    listener = runtime.listener if runtime is not None else None
    signatures = None
    if listener is not None:
        # Per appliance by its type, never by its serial number.
        signatures = sorted(
            (
                {
                    "appliance": coordinators[fab].device_type.name
                    if fab in coordinators
                    else "NOT_SET_UP",
                    **counts,
                }
                for fab, counts in listener.signature_checks.items()
            ),
            key=lambda c: c["appliance"],
        )
    return {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": async_redact_data(dict(entry.options), TO_REDACT),
        },
        "appliances": appliances,
        # Checked and counted only; a push is acted on either way.
        "push_signatures": signatures,
    }
