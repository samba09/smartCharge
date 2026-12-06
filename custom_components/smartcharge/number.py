"""Settings that apply without a reload: safety margin, limits, override length."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.number import NumberMode, RestoreNumber
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfEnergy, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import SmartChargeConfigEntry
from .const import (
    SET_MAX_CHARGE_SOC,
    SET_MAX_GRID_CHARGE,
    SET_MAX_HOLD_HOURS,
    SET_MIN_BENEFIT,
    SET_OVERRIDE_MINUTES,
    SETTING_DEFAULTS,
)
from .entity import SmartChargeEntity


@dataclass(frozen=True)
class Spec:
    key: str
    min: float
    max: float
    step: float
    unit: str | None
    icon: str
    replan: bool = True


SPECS = [
    Spec(SET_MIN_BENEFIT, 0, 0.5, 0.005, "EUR/kWh", "mdi:shield-check"),
    Spec(SET_MAX_GRID_CHARGE, 0, 30, 0.5, UnitOfEnergy.KILO_WATT_HOUR, "mdi:transmission-tower-import"),
    Spec(SET_MAX_HOLD_HOURS, 0, 24, 0.25, UnitOfTime.HOURS, "mdi:battery-lock"),
    Spec(SET_MAX_CHARGE_SOC, 40, 100, 1, PERCENTAGE, "mdi:battery-arrow-up"),
    Spec(SET_OVERRIDE_MINUTES, 15, 1440, 15, UnitOfTime.MINUTES, "mdi:timer-outline", replan=False),
]


async def async_setup_entry(
    hass: HomeAssistant, entry: SmartChargeConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([SettingNumber(entry, spec) for spec in SPECS])


class SettingNumber(SmartChargeEntity, RestoreNumber):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX

    def __init__(self, entry: SmartChargeConfigEntry, spec: Spec) -> None:
        super().__init__(entry, spec.key)
        self.spec = spec
        self._attr_native_min_value = spec.min
        self._attr_native_max_value = spec.max
        self._attr_native_step = spec.step
        self._attr_native_unit_of_measurement = spec.unit
        self._attr_icon = spec.icon

    @property
    def available(self) -> bool:
        return True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value is not None:
            self.runtime.settings[self.spec.key] = last.native_value

    @property
    def native_value(self) -> float:
        return self.runtime.settings.get(self.spec.key, SETTING_DEFAULTS[self.spec.key])

    async def async_set_native_value(self, value: float) -> None:
        self.runtime.settings[self.spec.key] = value
        self.async_write_ha_state()
        if self.spec.replan:
            await self.coordinator.async_request_refresh()
