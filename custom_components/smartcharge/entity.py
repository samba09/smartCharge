"""Base entity for smartCharge."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import SmartChargeConfigEntry
from .const import DOMAIN
from .coordinator import SmartChargeCoordinator


class SmartChargeEntity(CoordinatorEntity[SmartChargeCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, entry: SmartChargeConfigEntry, key: str) -> None:
        super().__init__(entry.runtime_data.coordinator)
        self.runtime = entry.runtime_data
        self.controller = entry.runtime_data.controller
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="smartCharge",
            entry_type=DeviceEntryType.SERVICE,
        )

    _follow_controller = True  # False: only coordinator updates (large attributes)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if not self._follow_controller:
            return
        self.async_on_remove(self.controller.add_listener(self.async_write_ha_state))
        self.async_on_remove(self.runtime.health.add_listener(self.async_write_ha_state))
