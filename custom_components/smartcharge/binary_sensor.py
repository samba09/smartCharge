"""Problem sensor: on when an input or the inverter needs attention."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import SmartChargeConfigEntry
from .entity import SmartChargeEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: SmartChargeConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([ProblemSensor(entry)])


class ProblemSensor(SmartChargeEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, entry: SmartChargeConfigEntry) -> None:
        super().__init__(entry, "problem")

    @property
    def available(self) -> bool:
        return True

    @property
    def is_on(self) -> bool:
        return bool(self.runtime.health.active)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "problems": sorted(self.runtime.health.active),
            "details": dict(self.runtime.health.active),
        }
