"""Switch that allows smartCharge to write to the inverter."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import SmartChargeConfigEntry
from .entity import SmartChargeEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: SmartChargeConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([ControlSwitch(entry)])


class ControlSwitch(SmartChargeEntity, SwitchEntity, RestoreEntity):
    """Off: plan only (dry run). On: the active mode is written to the inverter."""

    _attr_icon = "mdi:battery-sync"

    def __init__(self, entry: SmartChargeConfigEntry) -> None:
        super().__init__(entry, "control")

    @property
    def available(self) -> bool:
        return True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state == STATE_ON:
            self.controller.restore_enabled()  # no forced write: flash wear

    @property
    def is_on(self) -> bool:
        return self.controller.enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.controller.async_set_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.controller.async_set_enabled(False)
