"""Manual override of the planned mode."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import SmartChargeConfigEntry
from .const import OVERRIDE_AUTO
from .entity import SmartChargeEntity
from .planner import Mode

OPTIONS = [OVERRIDE_AUTO] + [m.value for m in Mode]


async def async_setup_entry(
    hass: HomeAssistant, entry: SmartChargeConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([OverrideSelect(entry)])


class OverrideSelect(SmartChargeEntity, SelectEntity, RestoreEntity):
    _attr_icon = "mdi:hand-back-right"
    _attr_options = OPTIONS

    def __init__(self, entry: SmartChargeConfigEntry) -> None:
        super().__init__(entry, "override")

    @property
    def available(self) -> bool:
        return True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state in OPTIONS:
            await self.controller.async_set_override(last.state)

    @property
    def current_option(self) -> str:
        return self.controller.override

    async def async_select_option(self, option: str) -> None:
        await self.controller.async_set_override(option)
