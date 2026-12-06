"""smartCharge: plans battery charging from prices, PV and consumption forecasts."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN, SETTING_DEFAULTS
from .controller import Controller
from .coordinator import SmartChargeCoordinator
from .health import Health
from .ledger import Ledger
from .services import async_setup_services

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


@dataclass
class RuntimeData:
    coordinator: SmartChargeCoordinator
    controller: Controller
    health: Health
    ledger: Ledger
    settings: dict[str, float]


type SmartChargeConfigEntry = ConfigEntry[RuntimeData]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: SmartChargeConfigEntry) -> bool:
    health = Health(hass)
    settings = dict(SETTING_DEFAULTS)  # number entities restore their values
    ledger = Ledger(hass, entry.entry_id)
    await ledger.async_load()
    coordinator = SmartChargeCoordinator(hass, entry, health, settings)
    controller = Controller(hass, coordinator, ledger, health, settings)
    entry.runtime_data = RuntimeData(coordinator, controller, health, ledger, settings)

    # Platforms first: the number, switch and select entities restore their
    # values before the first plan. Then plan; without a plan the controller
    # falls back to NORMAL.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await coordinator.async_refresh()
    coordinator.async_start()
    controller.async_start(entry)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SmartChargeConfigEntry) -> bool:
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    data = entry.runtime_data
    data.coordinator.async_stop()
    await data.controller.async_stop()
    data.health.clear_all()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: SmartChargeConfigEntry) -> None:
    """Delete the stored ledger with the entry."""
    await Ledger(hass, entry.entry_id).async_remove()


async def _async_reload(hass: HomeAssistant, entry: SmartChargeConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
