"""Miele@LAN fans — hood ventilation control.

Hood controls are only created for hoods that take the Dop1 writes (see
`MieleLanCoordinator.hood_dop1_supported` for the gate and const.py for the
wire format). GLOBAL_USER_REQ, the mechanism every other control entity in
this integration uses, answers HTTP 404 on these appliances, which is why
ventilation needs its own path.

Exposed as named presets rather than a percentage: the physical panel has
discrete labeled steps, and "Boost" isn't the top of a linear scale, so
mapping it onto 100% would misrepresent it. Turning the fan on takes a few
seconds to show up in `/State.VentilationStep` while the motor spins up; the
push channel delivers that update when it lands.

The KMDA7876 hob's integrated extractor cannot be controlled, not even from
the Miele app, so its speed is a sensor (`extractor_speed`), not a fan.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.fan import (
    FanEntity,
    FanEntityDescription,
    FanEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import MieleLanConfigEntry
from .coordinator import MieleLanCoordinator
from .entity import MieleLanEntity, async_setup_appliance_entities
from .extended_state import dop1_hood_has_booster_2

# Luefterstufe -> preset label. Step 4 is labeled "Boost" on the appliance,
# not "level 4". Step 5 is a second booster level; the Miele app offers it
# only on hoods that report one in their ExtendedState, and so does this
# entity (see `dop1_hood_has_booster_2`).
BOOSTER_2_PRESET = "boost_2"
LEVEL_TO_PRESET: dict[int, str] = {1: "1", 2: "2", 3: "3", 4: "boost", 5: BOOSTER_2_PRESET}
PRESET_TO_LEVEL: dict[str, int] = {v: k for k, v in LEVEL_TO_PRESET.items()}
PRESET_MODES: list[str] = [p for p in LEVEL_TO_PRESET.values() if p != BOOSTER_2_PRESET]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MieleLanConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    def _entities(coord: MieleLanCoordinator) -> list[FanEntity]:
        entities: list[FanEntity] = []
        state = coord.data.state if coord.data else {}
        if coord.hood_dop1_supported and "VentilationStep" in state:
            entities.append(MieleLanFan(coord))
        return entities

    async_setup_appliance_entities(hass, entry, async_add_entities, _entities)


class MieleLanFan(MieleLanEntity, FanEntity):
    """Hood ventilation fan."""

    _attr_supported_features = (
        FanEntityFeature.PRESET_MODE
        | FanEntityFeature.TURN_ON
        | FanEntityFeature.TURN_OFF
    )
    entity_description = FanEntityDescription(
        key="ventilation",
        translation_key="ventilation",
    )

    def __init__(self, coordinator: MieleLanCoordinator) -> None:
        super().__init__(coordinator, "ventilation")

    @property
    def _step(self) -> int | None:
        if not self.coordinator.data:
            return None
        step = self.coordinator.data.state.get("VentilationStep")
        return step if isinstance(step, int) else None

    @property
    def is_on(self) -> bool | None:
        step = self._step
        return None if step is None else step > 0

    @property
    def preset_modes(self) -> list[str]:
        if dop1_hood_has_booster_2(self.coordinator.data.state.get("ExtendedState")):
            return [*PRESET_MODES, BOOSTER_2_PRESET]
        return PRESET_MODES

    @property
    def preset_mode(self) -> str | None:
        preset = LEVEL_TO_PRESET.get(self._step or 0)
        return preset if preset in self.preset_modes else None

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        await self._async_hood_write(
            self.coordinator.client.set_fan_level(PRESET_TO_LEVEL[preset_mode])
        )
        await self.coordinator.async_request_refresh()

    async def async_turn_on(
        self,
        percentage: int | None = None,
        preset_mode: str | None = None,
        **kwargs: Any,
    ) -> None:
        await self.async_set_preset_mode(preset_mode or PRESET_MODES[0])

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_hood_write(self.coordinator.client.set_fan_level(0))
        await self.coordinator.async_request_refresh()
