"""smartCharge: plans battery charging from prices, PV and consumption forecasts."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .charge_log import ChargeLog
from .controller import Controller
from .coordinator import SmartChargeCoordinator

PLATFORMS = [Platform.SENSOR, Platform.SELECT, Platform.SWITCH]


@dataclass
class RuntimeData:
    coordinator: SmartChargeCoordinator
    controller: Controller


type SmartChargeConfigEntry = ConfigEntry[RuntimeData]


async def async_setup_entry(hass: HomeAssistant, entry: SmartChargeConfigEntry) -> bool:
    coordinator = SmartChargeCoordinator(hass, entry)
    charge_log = ChargeLog(hass, entry.entry_id)
    await charge_log.async_load()
    controller = Controller(hass, coordinator, charge_log)
    entry.runtime_data = RuntimeData(coordinator, controller)

    # Do not fail the setup when Tibber or the SoC sensor are not ready yet:
    # the controller falls back to NORMAL until a plan exists.
    await coordinator.async_refresh()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.async_start()
    controller.async_start()
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SmartChargeConfigEntry) -> bool:
    data = entry.runtime_data
    data.coordinator.async_stop()
    await data.controller.async_stop()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_reload(hass: HomeAssistant, entry: SmartChargeConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
