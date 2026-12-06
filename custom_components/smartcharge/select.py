"""Manual override of the planned mode, for a limited time."""

from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from . import SmartChargeConfigEntry
from .const import AUTO_MODES
from .entity import SmartChargeEntity
from .planner import Mode

OPTIONS = list(AUTO_MODES) + [m.value for m in Mode]


async def async_setup_entry(
    hass: HomeAssistant, entry: SmartChargeConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([OverrideSelect(entry)])


class OverrideSelect(SmartChargeEntity, SelectEntity, RestoreEntity):
    """auto / auto_hold choose the strategy; a mode is forced for the override duration."""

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
        if last is None or last.state not in OPTIONS:
            return
        base = last.attributes.get("strategy")
        self.controller.restore_base(last.state if last.state in AUTO_MODES else base)
        if last.state in AUTO_MODES:
            return
        until = dt_util.parse_datetime(str(last.attributes.get("until") or ""))
        # Restore an override only while it has not expired.
        if until is not None and until > dt_util.now():
            self.controller.override, self.controller.override_until = last.state, until

    @property
    def current_option(self) -> str:
        return self.controller.override

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        until = self.controller.override_until
        return {"until": until.isoformat() if until else None, "strategy": self.controller.base}

    async def async_select_option(self, option: str) -> None:
        await self.controller.async_set_override(option)
