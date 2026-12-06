"""Services: override with a duration, clear it, replan."""

from __future__ import annotations

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .const import AUTO_MODES, DOMAIN
from .planner import Mode

SET_OVERRIDE_SCHEMA = vol.Schema(
    {
        vol.Required("mode"): vol.In(list(AUTO_MODES) + [m.value for m in Mode]),
        vol.Exclusive("minutes", "end"): vol.All(vol.Coerce(float), vol.Range(min=1, max=24 * 60)),
        vol.Exclusive("until", "end"): cv.datetime,
    }
)


def _runtime(hass: HomeAssistant):
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            return entry.runtime_data
    raise ServiceValidationError("smartCharge is not loaded")


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    async def set_override(call: ServiceCall) -> None:
        until = call.data.get("until")
        if until is not None:
            until = dt_util.as_local(until) if until.tzinfo else until.replace(
                tzinfo=dt_util.get_default_time_zone()
            )
            if until <= dt_util.now():
                raise ServiceValidationError("'until' is in the past")
        await _runtime(hass).controller.async_set_override(
            call.data["mode"], call.data.get("minutes"), until
        )

    async def clear_override(call: ServiceCall) -> None:
        controller = _runtime(hass).controller
        await controller.async_set_override(controller.base)  # back to auto or auto_hold

    async def replan(call: ServiceCall) -> None:
        coordinator = _runtime(hass).coordinator
        await coordinator.async_refresh()
        if not coordinator.last_update_success:
            raise HomeAssistantError(f"Planning failed: {coordinator.last_exception}")

    hass.services.async_register(DOMAIN, "set_override", set_override, SET_OVERRIDE_SCHEMA)
    hass.services.async_register(DOMAIN, "clear_override", clear_override)
    hass.services.async_register(DOMAIN, "replan", replan)
