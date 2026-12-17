"""Base entity for Miele@LAN — shared device_info + availability."""

from __future__ import annotations

from enum import Enum
import logging
from typing import Any, Awaitable, Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DEFAULT_NAME,
    DOMAIN,
    PROGRAM_SELECTABLE_STATUSES,
    MieleAppliance,
    remote_control_off,
)
from .coordinator import MieleLanCoordinator
from .state_debug_log import render_state_for_log

_LOGGER = logging.getLogger(__name__)


class ReadLog(Enum):
    """What a failed value read puts in its debug record.

    ERROR: exception and traceback, for /State reads; the `polled /State:`
    line already carries the input. ERROR_AND_INPUT: also the input, for DOP2
    and device-context dicts, which nothing else logs. TYPE_ONLY: the
    exception type alone, for /Ident and /WLAN, whose values (SSID, IP) must
    not reach a log that gets pasted into public issues.
    """

    ERROR = "error"
    ERROR_AND_INPUT = "error_and_input"
    TYPE_ONLY = "type_only"


# Human-readable model labels per device type. Used as DeviceInfo.model so
# the user sees "Oven" rather than the raw "DGC7860HCXL" tech-type.
_MODEL_LABELS: dict[MieleAppliance, str] = {
    MieleAppliance.WASHING_MACHINE: "Washing Machine",
    MieleAppliance.WASHING_MACHINE_SEMI_PROFESSIONAL: "Washing Machine",
    MieleAppliance.WASHING_MACHINE_PROFESSIONAL: "Washing Machine",
    MieleAppliance.TUMBLE_DRYER: "Tumble Dryer",
    MieleAppliance.TUMBLE_DRYER_SEMI_PROFESSIONAL: "Tumble Dryer",
    MieleAppliance.DRYER_PROFESSIONAL: "Tumble Dryer",
    MieleAppliance.WASHER_DRYER: "Washer-Dryer",
    MieleAppliance.DISHWASHER: "Dishwasher",
    MieleAppliance.DISHWASHER_SEMI_PROFESSIONAL: "Dishwasher",
    MieleAppliance.DISHWASHER_PROFESSIONAL: "Dishwasher",
    MieleAppliance.OVEN: "Oven",
    MieleAppliance.OVEN_MICROWAVE: "Oven-Microwave",
    MieleAppliance.STEAM_OVEN: "Steam Oven",
    MieleAppliance.STEAM_OVEN_COMBI: "Combi Steam Oven",
    MieleAppliance.STEAM_OVEN_MICRO: "Steam-Microwave",
    MieleAppliance.STEAM_OVEN_MK2: "Steam Oven",
    MieleAppliance.DIALOG_OVEN: "Dialog Oven",
    MieleAppliance.MICROWAVE: "Microwave",
    MieleAppliance.HOB_HIGHLIGHT: "Hob",
    MieleAppliance.HOB_INDUCTION: "Hob",
    MieleAppliance.HOB_INDUCT_EXTR: "Hob with Extractor",
    MieleAppliance.HOOD: "Hood",
    MieleAppliance.FRIDGE: "Fridge",
    MieleAppliance.FREEZER: "Freezer",
    MieleAppliance.FRIDGE_FREEZER: "Fridge-Freezer",
    MieleAppliance.WINE_CABINET: "Wine Cabinet",
    MieleAppliance.WINE_CONDITIONING_UNIT: "Wine Cabinet",
    MieleAppliance.WINE_STORAGE_CONDITIONING_UNIT: "Wine Cabinet",
    MieleAppliance.WINE_CABINET_FREEZER: "Wine Cabinet/Freezer",
    MieleAppliance.COFFEE_SYSTEM: "Coffee System",
    MieleAppliance.DISH_WARMER: "Dish Warmer",
    MieleAppliance.ROBOT_VACUUM_CLEANER: "Robot Vacuum",
}


def model_label(device_type: int | None) -> str | None:
    """Human-readable label for a Miele device type ("Dishwasher"), or None."""
    if device_type is None:
        return None
    return _MODEL_LABELS.get(device_type)  # type: ignore[call-overload]


def entity_unique_id(coordinator: MieleLanCoordinator, key: str) -> str:
    """Unique id of the appliance's entity with this key."""
    return f"{coordinator.client.route}_{key}"


def registered(
    hass: HomeAssistant, coordinator: MieleLanCoordinator, domain: str, key: str
) -> bool:
    """Whether the entity registry holds this entity from an earlier run."""
    return (
        er.async_get(hass).async_get_entity_id(
            domain, DOMAIN, entity_unique_id(coordinator, key)
        )
        is not None
    )


def appliance_added_signal(entry_id: str) -> str:
    """Dispatcher signal that carries the coordinator of an appliance the
    entry sets up after its platforms were forwarded."""
    return f"{DOMAIN}_{entry_id}_appliance_added"


def async_setup_appliance_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
    entities_for: Callable[[MieleLanCoordinator], list[Entity]],
) -> None:
    """Add a platform's entities for every appliance set up with the entry,
    and for each appliance added to it later, until the entry unloads."""
    async_add_entities(
        [e for coord in entry.runtime_data.coordinators.values() for e in entities_for(coord)]
    )

    @callback
    def _appliance_added(coord: MieleLanCoordinator) -> None:
        async_add_entities(entities_for(coord))

    entry.async_on_unload(
        async_dispatcher_connect(hass, appliance_added_signal(entry.entry_id), _appliance_added)
    )


def late_entity_adder(
    async_add_entities: AddEntitiesCallback,
    ready: Callable[[], bool],
    make: Callable[[], list[Entity]],
) -> Callable[[], None]:
    """A coordinator listener that adds `make()` once, the first time
    `ready()` holds: for entities whose data arrives after setup."""
    added = False

    @callback
    def _add() -> None:
        nonlocal added
        if not added and ready():
            added = True
            async_add_entities(make())

    return _add


def dryer_options_adder(
    coord: MieleLanCoordinator,
    async_add_entities: AddEntitiesCallback,
    entity_class: Callable[[MieleLanCoordinator], Entity],
) -> Callable[[], None]:
    """Add a dryer option entity once 2/1574 has been read after setup."""
    return late_entity_adder(
        async_add_entities,
        lambda: coord.data.dryer_options is not None,
        lambda: [entity_class(coord)],
    )


def check_laundry_selection_status(coordinator: MieleLanCoordinator) -> None:
    """Refuse a programme or option write unless the washer or dryer is on
    and not running."""
    status = coordinator.data.state.get("Status")
    if status not in PROGRAM_SELECTABLE_STATUSES:
        raise HomeAssistantError(
            "A programme or option can only be chosen while the appliance is on "
            f"and not running (Status={status})."
        )


class MieleLanEntity(CoordinatorEntity[MieleLanCoordinator]):
    """Base for all Miele@LAN entities."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: MieleLanCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = entity_unique_id(coordinator, key)
        self._miele_read_key = key
        self._miele_read_failure_logged = False

    def _miele_read[T](self, fn: Callable[[Any], T], data: Any, log: ReadLog) -> T | None:
        """`fn(data)`, or None when it raises.

        A raising value function would otherwise look like an appliance that
        does not report the value. The failure is logged at debug level, as
        owners are asked to enable that when reporting an issue, and only
        once per entity so a poll every few seconds does not flood the log.
        """
        try:
            return fn(data)
        except Exception as err:  # noqa: BLE001
            if not self._miele_read_failure_logged and _LOGGER.isEnabledFor(logging.DEBUG):
                self._miele_read_failure_logged = True
                self._miele_log_read_failure(err, data, log)
            return None

    def _miele_log_read_failure(self, err: Exception, data: Any, log: ReadLog) -> None:
        fab = self.coordinator.fab
        key = self._miele_read_key
        prefix = "[%s] %s: value read failed, shown as unknown"
        if log is ReadLog.TYPE_ONLY:
            _LOGGER.debug(prefix + ": %s", fab, key, type(err).__name__)
        elif log is ReadLog.ERROR_AND_INPUT:
            _LOGGER.debug(
                prefix + ": %s: %s; input: %s",
                fab, key, type(err).__name__, err, render_state_for_log(data),
                exc_info=err,
            )
        else:
            _LOGGER.debug(
                prefix + ": %s: %s", fab, key, type(err).__name__, err, exc_info=err
            )

    def _hood_remote_off_error(self) -> HomeAssistantError | None:
        """The error for a failed hood write when the latest /State reports
        remote control as off, else None.

        In that state the hood's own error says nothing about why, so the
        owner gets told what to do instead.
        """
        state = self.coordinator.data.state
        if not remote_control_off(state):
            return None
        return HomeAssistantError(
            "The hood reports remote control as off "
            f"(RemoteEnable={state.get('RemoteEnable')}) and did not take the "
            "command. Switch the hood on at its panel first."
        )

    async def _async_hood_write(self, write: Awaitable[Any]) -> None:
        """Await a hood write, reporting a failure while remote control is
        off through `_hood_remote_off_error`."""
        try:
            await write
        except HomeAssistantError as err:
            if (remote_off := self._hood_remote_off_error()) is not None:
                raise remote_off from err
            raise

    @property
    def device_info(self) -> DeviceInfo:
        coord = self.coordinator
        ident = coord.data.ident if coord.data else {}
        device_type = coord.device_type
        model_label = _MODEL_LABELS.get(device_type)

        # DeviceInfo has no IP field, so the address goes on the "Hardware"
        # line. Every setup builds the client for the address it found and
        # re-adds the entities, which writes this into the device registry,
        # so the card follows an address change after the reload that picks
        # it up. No configuration_url: http://<ip>/ is the appliance's signed
        # JSON API, not a page a browser can use.
        xkm_tech = ident.get("xkm_tech_type") or ""
        mat = ident.get("mat_number") or ""
        parts: list[str] = []
        if xkm_tech:
            parts.append(xkm_tech)
        if mat:
            parts.append(f"(Mat. {mat})")
        parts.append(f"@ {coord.client.host}")

        return DeviceInfo(
            identifiers={(DOMAIN, coord.client.route)},
            manufacturer="Miele",
            model=model_label or ident.get("tech_type") or "Unknown",
            model_id=ident.get("tech_type") or None,
            name=ident.get("device_name") or model_label or DEFAULT_NAME,
            serial_number=ident.get("fab_number") or coord.client.route,
            hw_version=" ".join(parts),
            sw_version=ident.get("xkm_release_version") or None,
        )
