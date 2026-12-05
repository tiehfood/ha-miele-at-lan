"""Config flow.

Two setup paths:

1. Cloud-pair (recommended): user authorises with Miele cloud once, we extract
   the household GroupKey and enrol HA as a SuperVision peer for every cloud-
   paired device. No factory reset, Miele app keeps working.

2. Manual key entry (legacy): user pastes a GroupID + GroupKey they obtained by
   locally provisioning a device. One config entry per device. Kept for users
   who reverse-engineered their own setup before we shipped the cloud path.
"""

from __future__ import annotations

import logging
import secrets
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components import zeroconf
from homeassistant.const import CONF_HOST
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import MieleLanClient
from .cloud import (
    CONSUMER_CLIENT_IDS,
    PKCEChallenge,
    async_build_authorize_url,
    exchange_code,
    fetch_groupkey,
    parse_redirect_url,
)
from .enrollment import mdns_discover_household, mdns_household_ids
from .options_validation import (
    merge_known_device_fields,
    parse_static_ip_lines,
    validate_advertise_address,
)
from .push_listener import DEFAULT_DEVICE_TYPE, detect_lan_ip
from .const import (
    CONF_ADVERTISE_ADDRESS,
    CONF_PUSH_UPDATES,
    CONF_COUNTRY,
    CONF_DEVICES,
    CONF_GROUP_ID,
    CONF_GROUP_KEY,
    CONF_HA_FAB,
    CONF_HA_PORT,
    CONF_REFRESH_TOKEN,
    CONF_REGION,
    CONF_ROUTE,
    CONF_STATIC_IPS,
    DEFAULT_HA_PUSH_PORT,
    DEFAULT_NAME,
    DOMAIN,
    STATIC_IPS_TEXT_FIELD,
)

_LOGGER = logging.getLogger(__name__)


def _validate_keys(group_id: str, group_key: str) -> tuple[str, str] | None:
    g_id = group_id.strip().lower()
    g_key = group_key.strip().lower()
    try:
        if len(bytes.fromhex(g_id)) != 8:
            return None
        if len(bytes.fromhex(g_key)) != 64:
            return None
    except ValueError:
        return None
    return g_id, g_key


def _new_ha_fab() -> str:
    """Synthesise a stable 12-digit fab number for HA's peer identity.

    Format: leading `000999` so it's clearly synthetic (real Miele fabs start
    with the registration year etc.), plus 6 random digits.
    """
    return "000999" + f"{secrets.randbelow(1_000_000):06d}"


class MieleLanConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """User-driven setup with two entry-paths."""

    VERSION = 2

    def __init__(self) -> None:
        # Manual / zeroconf path
        self._discovered_host: str | None = None
        self._discovered_route: str | None = None
        self._discovered_name: str | None = None
        # Cloud path
        self._challenge: PKCEChallenge | None = None
        self._authorize_url: str | None = None

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> MieleLanOptionsFlow:
        """Static IPs for households whose mDNS/multicast doesn't reach HA."""
        return MieleLanOptionsFlow()

    # --------------------------------------------------------------- entrypoint
    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Top-level: ask which kind of setup."""
        return self.async_show_menu(
            step_id="user",
            menu_options=["cloud_country", "cloud_tokens", "direct_keys"],
        )

    # =================================================================== Cloud
    async def async_step_cloud_country(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Pick the country whose Miele cloud tenant we'll auth against."""
        if user_input is not None:
            cc = user_input[CONF_COUNTRY]
            self._authorize_url, self._challenge = await async_build_authorize_url(
                async_get_clientsession(self.hass), cc
            )
            return await self.async_step_cloud_authorize()
        return self.async_show_form(
            step_id="cloud_country",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_COUNTRY, default="de"): vol.In(
                        sorted(CONSUMER_CLIENT_IDS)
                    ),
                }
            ),
        )

    async def async_step_cloud_authorize(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Show the authorize URL; user logs in, captures `miele://oauth2-code/`,
        pastes the URL back here."""
        errors: dict[str, str] = {}
        if user_input is not None:
            redirect = user_input["redirect_url"].strip()
            assert self._challenge is not None
            try:
                code = parse_redirect_url(redirect, expected_state=self._challenge.state)
            except ValueError as err:
                errors["redirect_url"] = "invalid_redirect"
                _LOGGER.warning("redirect URL invalid: %s", err)
            if not errors:
                return await self._finalise_cloud(code)
        return self.async_show_form(
            step_id="cloud_authorize",
            data_schema=vol.Schema({vol.Required("redirect_url"): str}),
            description_placeholders={"authorize_url": self._authorize_url or "?"},
            errors=errors,
        )


    async def _lan_group_ids(self) -> set[str]:
        """Households mDNS can see here, used to disambiguate a multi-household
        account. Best-effort: a failure just means we fall back to guessing."""
        try:
            from homeassistant.components import zeroconf as ha_zc
            shared_zc = await ha_zc.async_get_async_instance(self.hass)
            return await mdns_household_ids(timeout=4.0, zeroconf=shared_zc)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("LAN household browse failed (ignored): %s", err)
            return set()

    async def _finalise_cloud(self, code: str) -> FlowResult:
        """Exchange the code, fetch the household, create the config entry."""
        assert self._challenge is not None
        session = async_get_clientsession(self.hass)
        try:
            tokens = await exchange_code(session, self._challenge, code)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("token exchange failed: %s", err)
            return self.async_abort(reason="oauth_failed")
        access = tokens.get("access_token")
        refresh = tokens.get("refresh_token")
        if not access or not refresh:
            return self.async_abort(reason="oauth_failed")
        try:
            # No region argument: let fetch_groupkey find the backend that
            # actually holds this household, and record what it settled on.
            # The LAN groups pick the right household if the account owns
            # more than one.
            groupkey = await fetch_groupkey(
                session, access, cc=self._challenge.cc,
                prefer_group_ids=await self._lan_group_ids(),
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("GroupKey fetch failed: %s", err)
            return self.async_abort(reason="groupkey_failed")
        # One config entry per household. unique_id = household group_id.
        await self.async_set_unique_id(groupkey.group_id)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=f"{DEFAULT_NAME} (household {groupkey.group_id[:6]}…)",
            data={
                "flow_kind": "cloud",
                CONF_COUNTRY: self._challenge.cc,
                CONF_REGION: groupkey.region,
                CONF_REFRESH_TOKEN: refresh,
                CONF_GROUP_ID: groupkey.group_id,
                CONF_GROUP_KEY: groupkey.group_key,
                CONF_DEVICES: groupkey.devices,
                CONF_HA_FAB: _new_ha_fab(),
                CONF_HA_PORT: DEFAULT_HA_PUSH_PORT,
            },
        )

    # ============================================================== Cloud-tokens
    async def async_step_cloud_tokens(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Power-user path: paste access_token + refresh_token already obtained
        from a Miele OAuth flow against `prod.map.miele-iot.com`. We skip code-exchange
        entirely and go straight to fetch_groupkey()."""
        errors: dict[str, str] = {}
        if user_input is not None:
            cc = user_input[CONF_COUNTRY]
            access = (user_input.get("access_token") or "").strip()
            refresh = (user_input.get(CONF_REFRESH_TOKEN) or "").strip()
            if not access or not refresh:
                errors["base"] = "invalid_token"
            else:
                try:
                    groupkey = await fetch_groupkey(
                        async_get_clientsession(self.hass), access, cc=cc,
                        prefer_group_ids=await self._lan_group_ids(),
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("GroupKey fetch failed: %s", err)
                    return self.async_abort(reason="groupkey_failed")
                await self.async_set_unique_id(groupkey.group_id)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"{DEFAULT_NAME} (household {groupkey.group_id[:6]}…)",
                    data={
                        "flow_kind": "cloud",
                        CONF_COUNTRY: cc,
                        CONF_REGION: groupkey.region,
                        CONF_REFRESH_TOKEN: refresh,
                        CONF_GROUP_ID: groupkey.group_id,
                        CONF_GROUP_KEY: groupkey.group_key,
                        CONF_DEVICES: groupkey.devices,
                        CONF_HA_FAB: _new_ha_fab(),
                        CONF_HA_PORT: DEFAULT_HA_PUSH_PORT,
                    },
                )
        return self.async_show_form(
            step_id="cloud_tokens",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_COUNTRY, default="de"): vol.In(
                        sorted(CONSUMER_CLIENT_IDS)
                    ),
                    vol.Required(CONF_REFRESH_TOKEN): str,
                    vol.Required("access_token"): str,
                }
            ),
            errors=errors,
        )

    # ============================================================ Direct keys
    async def async_step_direct_keys(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Setup without OAuth: user pastes group_id + group_key (e.g. they
        already extracted them or did local provisioning). HA mDNS-browses for
        devices in the same group and treats them like cloud-discovered ones —
        no host field needed."""
        errors: dict[str, str] = {}
        if user_input is not None:
            keys = _validate_keys(user_input[CONF_GROUP_ID], user_input[CONF_GROUP_KEY])
            if not keys:
                errors["base"] = "invalid_credentials"
            else:
                g_id, g_key = keys
                try:
                    from homeassistant.components import zeroconf as ha_zc
                    shared_zc = await ha_zc.async_get_async_instance(self.hass)
                    ha_lan_ip = detect_lan_ip("1.1.1.1")
                    devices = await mdns_discover_household(
                        g_id, g_key, timeout=4.0, zeroconf=shared_zc,
                        exclude_ip=ha_lan_ip,
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("mDNS discovery raised: %s", err)
                    devices = []
                if not devices:
                    errors["base"] = "no_devices"
                else:
                    await self.async_set_unique_id(g_id.upper())
                    self._abort_if_unique_id_configured()
                    # Normalise to the same shape the cloud path uses.
                    cloud_devices = [
                        {
                            "fabNr": d.get("fabNr") or "",
                            "deviceType": d.get("deviceType", 0),
                            "deviceName": d.get("deviceName") or "",
                        }
                        for d in devices
                    ]
                    static_ips = {
                        d["fabNr"]: d["host"]
                        for d in devices
                        if d.get("fabNr") and d.get("host")
                    }
                    return self.async_create_entry(
                        title=f"{DEFAULT_NAME} (household {g_id[:6].upper()}…)",
                        data={
                            "flow_kind": "cloud",   # runtime identical
                            CONF_COUNTRY: "",       # no cloud auth
                            CONF_REGION: "",
                            CONF_REFRESH_TOKEN: "",
                            CONF_GROUP_ID: g_id.upper(),
                            CONF_GROUP_KEY: g_key.upper(),
                            CONF_DEVICES: cloud_devices,
                            CONF_HA_FAB: _new_ha_fab(),
                            CONF_HA_PORT: DEFAULT_HA_PUSH_PORT,
                            "static_ips": static_ips,
                        },
                    )
        return self.async_show_form(
            step_id="direct_keys",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_GROUP_ID): str,
                    vol.Required(CONF_GROUP_KEY): str,
                }
            ),
            errors=errors,
        )

    # ================================================================ Zeroconf
    async def async_step_zeroconf(
        self, discovery_info: zeroconf.ZeroconfServiceInfo
    ) -> FlowResult:
        """Zeroconf is gated on "integration already configured".

        Before any Miele@LAN entry exists, mDNS discoveries are dropped
        silently. The user installs and configures the integration via the
        menu first (no auto-prompts, no race on first install).

        After at least one entry exists, mDNS discoveries are processed:

          * Same household, known device → silent (runtime mDNS handles it).
          * Same household, NEW device   → discovery card so the user can
            reload the entry and pick the new appliance up.
          * Different household          → silent for now (rare case; user
            adds another household manually if needed).
        """
        entries = self._async_current_entries(include_ignore=False)
        if not entries:
            return self.async_abort(reason="no_integration")

        props = discovery_info.properties or {}
        # A Home Assistant push listener (ours, or another install in the same
        # household) announces itself like an appliance, with a sentinel
        # device type no real appliance uses. Recognising it by that, rather
        # than by parsing a fab out of the instance name, also holds when
        # zeroconf has renamed the instance (`HomeAssistant <fab>-2`), which
        # turned our own listener into a "new" appliance with a bogus fab.
        if str(props.get("devicetype") or "") == str(DEFAULT_DEVICE_TYPE):
            return self.async_abort(reason="not_miele")
        group = (props.get("group") or props.get("Group") or "").upper()
        if not group:
            return self.async_abort(reason="not_miele")

        matching_entry = next(
            (e for e in entries if (e.data.get(CONF_GROUP_ID) or "").upper() == group),
            None,
        )
        if matching_entry is None:
            return self.async_abort(reason="different_household")

        # Try to extract fab from service-instance name. Our own listener uses
        # "HomeAssistant <fab>" so it works there. Real Miele appliances use
        # "Miele <model>.<service type>" with NO fab in the name —
        # we'd need a signed GET /Devices to learn it.
        fab = ""
        bare = discovery_info.name.removesuffix(f".{discovery_info.type}")
        for tok in reversed(bare.split()):
            digits = "".join(c for c in tok if c.isdigit())
            if len(digits) >= 10:
                fab = digits[-12:]
                break

        # Suppress self-discovery — our own listener has a known synthetic fab.
        ha_fabs = {(e.data.get(CONF_HA_FAB) or "") for e in entries}
        if fab and fab in ha_fabs:
            return self.async_abort(reason="already_configured")

        known_fabs = {
            (d.get("fabNr") or "")
            for d in (matching_entry.data.get(CONF_DEVICES) or [])
        }
        if fab and fab in known_fabs:
            return self.async_abort(reason="already_configured")

        # If we can't parse a fab from the service name, suppress the card.
        # The `group=` already matched a configured household, so by definition
        # the device is one of the appliances we set up — there's no new
        # device to add. (Real Miele service names don't embed the fab, so
        # this is the common case for any real appliance re-advertising.)
        if not fab:
            return self.async_abort(reason="already_configured")

        # New device in an already-configured household. Per-device unique_id
        # so multiple newcomers don't block each other.
        await self.async_set_unique_id(f"{group}:{fab or 'unknown'}")
        self._abort_if_unique_id_configured()
        self._discovered_group_id = group
        self._discovered_fab = fab
        self._discovered_entry_id = matching_entry.entry_id
        self.context["title_placeholders"] = {
            "name": f"Miele device {fab or '(unknown fab)'}",
            "host": str(discovery_info.host or ""),
        }
        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm card for a new device in an existing household. On confirm,
        reload the matching config entry so its mDNS browser picks the device
        up and runs enrollment for it."""
        if user_input is not None:
            entry_id = getattr(self, "_discovered_entry_id", None)
            if entry_id:
                self.hass.async_create_task(
                    self.hass.config_entries.async_reload(entry_id)
                )
            return self.async_abort(reason="reloaded")
        return self.async_show_form(
            step_id="zeroconf_confirm",
            description_placeholders={
                "group_id": getattr(self, "_discovered_group_id", "") or "?",
                "fab": getattr(self, "_discovered_fab", "") or "(unknown)",
            },
        )


class MieleLanOptionsFlow(config_entries.OptionsFlow):
    """Static fabNr -> IP overrides for households whose mDNS/multicast
    doesn't reach HA. See issue #14."""

    def _current_static_ips(self) -> dict[str, str]:
        return {
            **(self.config_entry.data.get(CONF_STATIC_IPS) or {}),
            **(self.config_entry.options.get(CONF_STATIC_IPS) or {}),
        }

    def _current_advertise_address(self) -> str:
        return self.config_entry.options.get(CONF_ADVERTISE_ADDRESS) or ""

    def _current_push_updates(self) -> bool:
        return self.config_entry.options.get(CONF_PUSH_UPDATES, True)

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        devices: list[dict[str, Any]] = list(
            self.config_entry.data.get(CONF_DEVICES) or []
        )
        if devices:
            return await self.async_step_known_devices()
        return await self.async_step_freeform()

    async def async_step_known_devices(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """One optional field per known appliance, keyed by its fab number,
        `fabNr=IP` lines for appliances not listed, plus the mDNS
        advertise-address override."""
        devices: list[dict[str, Any]] = list(
            self.config_entry.data.get(CONF_DEVICES) or []
        )
        current = self._current_static_ips()
        current_addr = self._current_advertise_address()
        names = {
            d["fabNr"]: d.get("deviceName") or ""
            for d in devices
            if d.get("fabNr")
        }
        fabs = sorted(names)
        errors: dict[str, str] = {}
        if user_input is not None:
            raw_addr = user_input.pop(CONF_ADVERTISE_ADDRESS, "")
            push_updates = user_input.pop(CONF_PUSH_UPDATES, True)
            addr, addr_valid = validate_advertise_address(raw_addr)
            extras, bad_lines = parse_static_ip_lines(
                user_input.pop(STATIC_IPS_TEXT_FIELD, "")
            )
            submitted = {fab: user_input.get(fab, "") for fab in fabs}
            new_static, invalid = merge_known_device_fields(current, submitted)
            new_static = {
                **{fab: ip for fab, ip in new_static.items() if fab in names},
                **extras,
            }
            if invalid or bad_lines or any(fab in names for fab in extras):
                errors["base"] = "invalid_static_ip"
            elif not addr_valid:
                errors["base"] = "invalid_advertise_address"
            else:
                data: dict[str, Any] = {CONF_STATIC_IPS: new_static}
                if not push_updates:
                    data[CONF_PUSH_UPDATES] = False
                if addr:
                    data[CONF_ADVERTISE_ADDRESS] = addr
                return self.async_create_entry(title="", data=data)
        return self.async_show_form(
            step_id="known_devices",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_ADVERTISE_ADDRESS,
                        description={"suggested_value": current_addr},
                    ): str,
                    vol.Optional(
                        CONF_PUSH_UPDATES, default=self._current_push_updates()
                    ): bool,
                    **{
                        vol.Optional(
                            fab, description={"suggested_value": current.get(fab, "")}
                        ): str
                        for fab in fabs
                    },
                    vol.Optional(
                        STATIC_IPS_TEXT_FIELD,
                        description={
                            "suggested_value": "\n".join(
                                f"{fab}={ip}"
                                for fab, ip in sorted(current.items())
                                if fab not in names
                            )
                        },
                    ): str,
                }
            ),
            errors=errors,
            description_placeholders={
                "devices": ", ".join(
                    f"`{fab}`" + (f" ({names[fab]})" if names[fab] else "")
                    for fab in fabs
                )
            },
        )

    async def async_step_freeform(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """No known devices yet — the household's cloud/mDNS discovery never
        ran. Accept `fabNr=IP` pairs, one per line, plus the mDNS
        advertise-address override."""
        current = self._current_static_ips()
        current_addr = self._current_advertise_address()
        errors: dict[str, str] = {}
        if user_input is not None:
            addr, addr_valid = validate_advertise_address(
                user_input.get(CONF_ADVERTISE_ADDRESS, "")
            )
            mapping, bad_lines = parse_static_ip_lines(
                user_input.get(STATIC_IPS_TEXT_FIELD, "")
            )
            if bad_lines:
                errors["base"] = "invalid_static_ip"
            elif not addr_valid:
                errors["base"] = "invalid_advertise_address"
            else:
                data: dict[str, Any] = {CONF_STATIC_IPS: mapping}
                if not user_input.get(CONF_PUSH_UPDATES, True):
                    data[CONF_PUSH_UPDATES] = False
                if addr:
                    data[CONF_ADVERTISE_ADDRESS] = addr
                return self.async_create_entry(title="", data=data)
        default_text = "\n".join(f"{fab}={ip}" for fab, ip in sorted(current.items()))
        return self.async_show_form(
            step_id="freeform",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        STATIC_IPS_TEXT_FIELD,
                        description={"suggested_value": default_text},
                    ): str,
                    vol.Optional(
                        CONF_ADVERTISE_ADDRESS,
                        description={"suggested_value": current_addr},
                    ): str,
                    vol.Optional(
                        CONF_PUSH_UPDATES, default=self._current_push_updates()
                    ): bool,
                }
            ),
            errors=errors,
        )
