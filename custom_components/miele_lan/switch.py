"""Miele@LAN switches — per-device-type filtered.

* **Power** (oven-family / dishwasher / coffee-system / etc.) maps
  `Status != 1 (Off)` ↔ `MieleLanClient.set_power`, which writes DOP2 leaf
  2/1586 (appliance state) the way the official app does, falling back to
  the GLOBAL_USER_REQ SWITCH_ON / SWITCH_OFF opcodes. Dop1-capable hoods
  are excluded — see `const.wants_power_switch`.

* **Dryer extras** (DryCare 40): one switch per extra slot the selected
  programme offers in DOP2 2/1574, set through 2/1577.

Cooling-family SuperCool/SuperFreeze are NOT switches — see binary_sensor.py.
Confirmed 2026-05-22: the K7000 / EK057* fridge firmware blocks LAN writes
unconditionally (RE'd against KF 7772 B; cross-checked against Miele's own
docs which state MobileStart for cooling appliances is permanently on and
non-toggleable, and against the astrandb/miele maintainer who confirms even
the cloud 3rd-party API treats SuperCool/SuperFreeze as read-only).

Light is **not** a switch here — it's a proper HA `light` entity (see
`light.py`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from homeassistant.components.switch import (
    SwitchDeviceClass,
    SwitchEntity,
    SwitchEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import MieleLanClient, check_selection_precondition
from .const import (
    DOMAIN,
    DRYER_EXTRA_SLOTS,
    DRYER_OPTIONS_FAMILY,
    POWERABLE_FAMILY,
    MieleAppliance,
    wants_power_switch,
)
from .coordinator import MieleLanCoordinator
from .entity import MieleLanEntity, late_entity_adder


# Off as in the app's SwitchOnAction.IsApplianceOnObservable: Status 1 (off),
# 8 (failure) and 255 (not connected). Status 0 only shows up in the all-zero
# /State some appliances serve on the way to standby, so it says nothing.
_POWER_OFF_STATUSES = frozenset({1, 8, 255})


def _power_is_on(state: dict[str, Any]) -> bool | None:
    status = state.get("Status")
    if not isinstance(status, int) or status == 0:
        return None
    return status not in _POWER_OFF_STATUSES


@dataclass(frozen=True, kw_only=True)
class MieleLanSwitchDescription(SwitchEntityDescription):
    is_on_fn: Callable[[dict[str, Any]], bool | None]
    turn_on_fn: Callable[[MieleLanClient], Awaitable[Any]]
    turn_off_fn: Callable[[MieleLanClient], Awaitable[Any]]


@dataclass(frozen=True, kw_only=True)
class MieleLanSwitchDef:
    types: tuple[MieleAppliance, ...]
    description: MieleLanSwitchDescription


SWITCH_TYPES: tuple[MieleLanSwitchDef, ...] = (
    # Power (panel on/off) — oven family + dishwasher + coffee + hood + dish-warmer
    MieleLanSwitchDef(
        types=POWERABLE_FAMILY,
        description=MieleLanSwitchDescription(
            key="power",
            translation_key="power_switch",
            device_class=SwitchDeviceClass.SWITCH,
            is_on_fn=_power_is_on,
            turn_on_fn=lambda c: c.set_power(True),
            turn_off_fn=lambda c: c.set_power(False),
        ),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    bundle = hass.data[DOMAIN][entry.entry_id]
    coordinators: dict[str, MieleLanCoordinator] = bundle["coordinators"]
    entities = []
    for coord in coordinators.values():
        dt = coord.device_type
        for d in SWITCH_TYPES:
            if dt in d.types and wants_power_switch(
                dt, hood_dop1_supported=coord.hood_dop1_supported
            ):
                entities.append(MieleLanSwitch(coord, d.description))
        if coord.device_type in DRYER_OPTIONS_FAMILY:
            entry.async_on_unload(
                coord.async_add_listener(
                    late_entity_adder(
                        coord,
                        async_add_entities,
                        lambda c=coord: c.data.dryer_options is not None,
                        lambda c=coord: [
                            MieleLanDryerExtraSwitch(c, key, slot)
                            for key, slot in DRYER_EXTRA_SLOTS.items()
                        ],
                    )
                )
            )
    async_add_entities(entities)


class MieleLanSwitch(MieleLanEntity, SwitchEntity):
    entity_description: MieleLanSwitchDescription

    def __init__(
        self,
        coordinator: MieleLanCoordinator,
        description: MieleLanSwitchDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        if not self.coordinator.data:
            return None
        try:
            return self.entity_description.is_on_fn(self.coordinator.data.state)
        except Exception:  # noqa: BLE001
            return None

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.entity_description.turn_on_fn(self.coordinator.client)
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.entity_description.turn_off_fn(self.coordinator.client)
        await self.coordinator.async_request_refresh()


class MieleLanDryerExtraSwitch(MieleLanEntity, SwitchEntity):
    """One extra of a dryer's selected programme, such as DryCare 40.

    Available only while DOP2 2/1574 lists the extra's slot as offered for
    the selected programme; switching writes the slot's Bool in 2/1577.
    """

    def __init__(self, coordinator: MieleLanCoordinator, key: str, slot: int) -> None:
        super().__init__(coordinator, key)
        self._attr_translation_key = key
        self._slot = slot

    def _extras(self) -> dict[int, bool]:
        options = self.coordinator.data.dryer_options
        return options.extras if options else {}

    @property
    def available(self) -> bool:
        return super().available and self._slot in self._extras()

    @property
    def is_on(self) -> bool | None:
        return self._extras().get(self._slot)

    async def _set(self, on: bool) -> None:
        reason = check_selection_precondition(
            self.coordinator.data.state, self.coordinator.device_type
        )
        if reason:
            raise HomeAssistantError(reason)
        await self.coordinator.client.set_dryer_option(extra=(self._slot, on))
        await self.coordinator.async_request_refresh()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)
