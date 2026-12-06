"""Config and options flow for smartCharge."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_CAPACITY,
    CONF_CHARGE_POWER,
    CONF_CONSUMPTION_ENTITY,
    CONF_EFFICIENCY,
    CONF_FEED_IN_PRICE,
    CONF_HISTORY_DAYS,
    CONF_MAX_POWER,
    CONF_MIN_BENEFIT,
    CONF_MIN_SOC,
    CONF_MODBUS_HUB,
    CONF_MODBUS_SLAVE,
    CONF_PV_ENTITIES,
    CONF_PV_ESTIMATE,
    CONF_RESERVE_ENTITY,
    CONF_CHARGE_POWER_ENTITY,
    CONF_SOC_ENTITY,
    CONF_TIBBER_HOME,
    CONF_WEAR_COST,
    DEFAULTS,
    DOMAIN,
    PV_ESTIMATES,
)


def _number(min_v: float, max_v: float, step: float, unit: str | None = None):
    config = selector.NumberSelectorConfig(
        min=min_v, max=max_v, step=step, mode=selector.NumberSelectorMode.BOX
    )
    if unit:
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(config)


def _schema(values: dict[str, Any]) -> vol.Schema:
    v = {**DEFAULTS, **values}

    def opt(key: str) -> dict[str, Any]:
        return {"default": v[key]} if v.get(key) not in (None, "") else {}

    return vol.Schema(
        {
            vol.Required(CONF_SOC_ENTITY, **opt(CONF_SOC_ENTITY)): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor")
            ),
            vol.Optional(CONF_RESERVE_ENTITY, **opt(CONF_RESERVE_ENTITY)): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor")
            ),
            vol.Optional(
                CONF_CHARGE_POWER_ENTITY, **opt(CONF_CHARGE_POWER_ENTITY)
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor")),
            vol.Required(
                CONF_CONSUMPTION_ENTITY, **opt(CONF_CONSUMPTION_ENTITY)
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor")),
            vol.Required(CONF_PV_ENTITIES, **opt(CONF_PV_ENTITIES)): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", multiple=True)
            ),
            vol.Required(CONF_PV_ESTIMATE, **opt(CONF_PV_ESTIMATE)): selector.SelectSelector(
                selector.SelectSelectorConfig(options=PV_ESTIMATES)
            ),
            vol.Optional(CONF_TIBBER_HOME, **opt(CONF_TIBBER_HOME)): selector.TextSelector(),
            vol.Required(CONF_HISTORY_DAYS, **opt(CONF_HISTORY_DAYS)): _number(7, 90, 1, "d"),
            vol.Required(CONF_CAPACITY, **opt(CONF_CAPACITY)): _number(1, 100, 0.1, "kWh"),
            vol.Required(CONF_MIN_SOC, **opt(CONF_MIN_SOC)): _number(0, 80, 1, "%"),
            vol.Required(CONF_MAX_POWER, **opt(CONF_MAX_POWER)): _number(0.5, 20, 0.1, "kW"),
            vol.Required(CONF_CHARGE_POWER, **opt(CONF_CHARGE_POWER)): _number(0.1, 20, 0.1, "kW"),
            vol.Required(CONF_EFFICIENCY, **opt(CONF_EFFICIENCY)): _number(0.5, 1, 0.01),
            vol.Required(CONF_FEED_IN_PRICE, **opt(CONF_FEED_IN_PRICE)): _number(0, 1, 0.001, "EUR/kWh"),
            vol.Required(CONF_WEAR_COST, **opt(CONF_WEAR_COST)): _number(0, 1, 0.001, "EUR/kWh"),
            vol.Required(CONF_MIN_BENEFIT, **opt(CONF_MIN_BENEFIT)): _number(0, 1, 0.005, "EUR/kWh"),
            vol.Required(CONF_MODBUS_HUB, **opt(CONF_MODBUS_HUB)): selector.TextSelector(),
            vol.Required(CONF_MODBUS_SLAVE, **opt(CONF_MODBUS_SLAVE)): _number(1, 247, 1),
        }
    )


class SmartChargeConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        if user_input is not None:
            return self.async_create_entry(title="smartCharge", data=user_input)
        return self.async_show_form(step_id="user", data_schema=_schema({}))

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return SmartChargeOptionsFlow()


class SmartChargeOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        current = {**self.config_entry.data, **self.config_entry.options}
        return self.async_show_form(step_id="init", data_schema=_schema(current))
