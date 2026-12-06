"""Config and options flow for smartCharge."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_BATTERY_CHARGE_ENERGY,
    CONF_BATTERY_DISCHARGE_ENERGY,
    CONF_CAPACITY,
    CONF_CHARGE_POWER,
    CONF_CHARGE_POWER_ENTITY,
    CONF_CONFLICT_SCRIPTS,
    CONF_CONSUMPTION_ENTITY,
    CONF_DISCHARGE_POWER_ENTITY,
    CONF_EFFICIENCY,
    CONF_FEED_IN_PRICE,
    CONF_GRID_EXPORT_ENERGY,
    CONF_GRID_EXPORT_POWER,
    CONF_GRID_IMPORT_ENERGY,
    CONF_GRID_IMPORT_POWER,
    CONF_HISTORY_DAYS,
    CONF_MAX_POWER,
    CONF_MIN_SOC,
    CONF_MODBUS_HUB,
    CONF_MODBUS_SLAVE,
    CONF_PV_ENERGY,
    CONF_PV_ENTITIES,
    CONF_PV_ESTIMATE,
    CONF_RESERVE_ENTITY,
    CONF_SETPOINT_ENTITY,
    CONF_SOC_ENTITY,
    CONF_TIBBER_HOME,
    CONF_WEAR_COST,
    DEFAULTS,
    DOMAIN,
    PV_ESTIMATES,
)

SENSOR = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor"))
OPTIONAL_SENSORS = [
    CONF_CONSUMPTION_ENTITY,
    CONF_GRID_IMPORT_ENERGY,
    CONF_GRID_EXPORT_ENERGY,
    CONF_PV_ENERGY,
    CONF_BATTERY_CHARGE_ENERGY,
    CONF_BATTERY_DISCHARGE_ENERGY,
    CONF_GRID_IMPORT_POWER,
    CONF_GRID_EXPORT_POWER,
    CONF_CHARGE_POWER_ENTITY,
    CONF_DISCHARGE_POWER_ENTITY,
    CONF_SETPOINT_ENTITY,
]
COMPONENT_COUNTERS = [
    CONF_GRID_IMPORT_ENERGY,
    CONF_GRID_EXPORT_ENERGY,
    CONF_PV_ENERGY,
    CONF_BATTERY_CHARGE_ENERGY,
    CONF_BATTERY_DISCHARGE_ENERGY,
]


def _number(min_v: float, max_v: float, step: float, unit: str | None = None):
    config = selector.NumberSelectorConfig(
        min=min_v, max=max_v, step=step, mode=selector.NumberSelectorMode.BOX
    )
    if unit:
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(config)


def _schema(values: dict[str, Any]) -> vol.Schema:
    def req(key: str) -> vol.Required:
        value = values.get(key)
        return vol.Required(key, default=value) if value not in (None, "") else vol.Required(key)

    def opt(key: str) -> vol.Optional:
        # suggested_value instead of default, so the field can be cleared
        value = values.get(key)
        return vol.Optional(key, description={"suggested_value": value}) if value else vol.Optional(key)

    schema: dict = {
        req(CONF_SOC_ENTITY): SENSOR,
        opt(CONF_RESERVE_ENTITY): SENSOR,
        req(CONF_PV_ENTITIES): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor", multiple=True)
        ),
        req(CONF_PV_ESTIMATE): selector.SelectSelector(
            selector.SelectSelectorConfig(options=PV_ESTIMATES, translation_key="pv_estimate")
        ),
        opt(CONF_TIBBER_HOME): selector.TextSelector(),
    }
    for key in OPTIONAL_SENSORS:
        schema[opt(key)] = SENSOR
    schema.update(
        {
            opt(CONF_CONFLICT_SCRIPTS): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="script", multiple=True)
            ),
            req(CONF_HISTORY_DAYS): _number(7, 90, 1, "d"),
            req(CONF_CAPACITY): _number(1, 100, 0.1, "kWh"),
            req(CONF_MIN_SOC): _number(0, 80, 1, "%"),
            req(CONF_MAX_POWER): _number(0.5, 20, 0.1, "kW"),
            req(CONF_CHARGE_POWER): _number(0.1, 20, 0.1, "kW"),
            req(CONF_EFFICIENCY): _number(0.5, 1, 0.01),
            req(CONF_FEED_IN_PRICE): _number(0, 1, 0.001, "EUR/kWh"),
            req(CONF_WEAR_COST): _number(0, 1, 0.005, "EUR/kWh"),
            req(CONF_MODBUS_HUB): selector.TextSelector(),
            req(CONF_MODBUS_SLAVE): _number(1, 247, 1),
        }
    )
    return vol.Schema(schema)


def _validate(user_input: dict[str, Any]) -> dict[str, str]:
    if not user_input.get(CONF_CONSUMPTION_ENTITY) and not all(
        user_input.get(k) for k in COMPONENT_COUNTERS
    ):
        return {"base": "consumption_source"}
    return {}


class SmartChargeConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.async_set_unique_id(DOMAIN)  # one instance (one battery)
        self._abort_if_unique_id_configured()
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _validate(user_input)
            if not errors:
                return self.async_create_entry(title="smartCharge", data=user_input)
        values = user_input if user_input is not None else dict(DEFAULTS)
        return self.async_show_form(step_id="user", data_schema=_schema(values), errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return SmartChargeOptionsFlow()


class SmartChargeOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _validate(user_input)
            if not errors:
                # Replace, not merge: cleared optional fields must disappear.
                self.hass.config_entries.async_update_entry(self.config_entry, data=user_input)
                return self.async_create_entry(data={})
        current = user_input or {**self.config_entry.data, **self.config_entry.options}
        return self.async_show_form(step_id="init", data_schema=_schema(current), errors=errors)
