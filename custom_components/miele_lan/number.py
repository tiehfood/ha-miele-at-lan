"""Miele@LAN number entities.

- Oven target temperature: the temperature of the selected or running
  programme, written as one programme parameter through DOP2 2/1577 (#61).
"""

from __future__ import annotations

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, TARGET_TEMPERATURE_FAMILY, is_idle_state
from .coordinator import MieleLanCoordinator
from .entity import MieleLanEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    bundle = hass.data[DOMAIN][entry.entry_id]
    coordinators: dict[str, MieleLanCoordinator] = bundle["coordinators"]
    async_add_entities(
        [
            MieleLanTargetTemperatureNumber(coord)
            for coord in coordinators.values()
            if coord.device_type in TARGET_TEMPERATURE_FAMILY
        ]
    )


class MieleLanTargetTemperatureNumber(MieleLanEntity, NumberEntity):
    """Target temperature of an oven's selected or running programme.

    The value follows /State.TargetTemperature. The write names the
    programme by /State.ProgramID, so the entity is only available while the
    oven has one. The range differs per programme and the oven does not
    report it over the LAN; it refuses a value outside it and keeps the old
    one, which is why the limits here are only the widest an oven offers.
    """

    entity_description = NumberEntityDescription(
        key="target_temperature",
        translation_key="target_temperature",
        device_class=NumberDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=30,
        native_max_value=300,
        native_step=1,
        mode=NumberMode.BOX,
    )

    def __init__(self, coordinator: MieleLanCoordinator) -> None:
        super().__init__(coordinator, "target_temperature")

    def _program_id(self) -> int | None:
        state = self.coordinator.data.state
        program_id = state.get("ProgramID")
        if (
            is_idle_state(state)
            or not isinstance(program_id, int)
            or isinstance(program_id, bool)
            or program_id <= 0
        ):
            return None
        return program_id

    @property
    def available(self) -> bool:
        return super().available and self._program_id() is not None

    @property
    def native_value(self) -> float | None:
        temps = self.coordinator.data.state.get("TargetTemperature")
        value = temps[0] if isinstance(temps, list) and temps else None
        if not isinstance(value, int) or value == -32768:
            return None
        return value / 100

    async def async_set_native_value(self, value: float) -> None:
        # Whole degrees: a Fahrenheit setting converts to a fraction.
        await self.coordinator.client.set_target_temperature(
            self._program_id(), round(value)
        )
        await self.coordinator.async_request_refresh()
