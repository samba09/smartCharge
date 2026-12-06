"""End-to-end test in a real Home Assistant core with mocked Tibber and modbus."""

from datetime import timedelta
from unittest.mock import patch

import pytest
import voluptuous as vol
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.util import dt as dt_util

from custom_components.smartcharge.const import DEFAULTS, DOMAIN

CONFIG = {
    **DEFAULTS,
    "soc_entity": "sensor.battery_soc",
    "consumption_entity": "sensor.house_power",
    "pv_entities": ["sensor.solcast_pv_forecast_forecast_today"],
    "reserve_entity": "sensor.si_reserve",
}


@pytest.fixture
async def setup(recorder_mock, enable_custom_integrations, hass: HomeAssistant):
    now = dt_util.now()
    start = dt_util.start_of_local_day(now)
    # Cheap until 4 h from now, expensive after that, prices for 2 days.
    prices = []
    for i in range(48):
        t = start + timedelta(hours=i)
        price = 0.15 if t < now + timedelta(hours=4) else 0.45
        prices.append({"start_time": t.isoformat(), "price": price})

    async def get_prices(call: ServiceCall):
        return {"prices": {"Home": prices}}

    hass.services.async_register(
        "tibber", "get_prices", get_prices, supports_response=SupportsResponse.ONLY
    )
    writes = []

    async def write_register(call: ServiceCall):
        writes.append((call.data["address"], call.data["value"]))

    hass.services.async_register(
        "modbus",
        "write_register",
        write_register,
        schema=vol.Schema(
            {"hub": str, "slave": int, "address": int, "value": [int]}
        ),
    )
    hass.states.async_set("sensor.battery_soc", "45", {"unit_of_measurement": "%"})
    hass.states.async_set("sensor.si_reserve", "40", {"unit_of_measurement": "%"})
    hass.states.async_set("sensor.house_power", "600", {"unit_of_measurement": "W"})
    hass.states.async_set(
        "sensor.solcast_pv_forecast_forecast_today",
        "0",
        {"detailedForecast": [
            {"period_start": start + timedelta(minutes=30 * i), "pv_estimate": 0.0,
             "pv_estimate10": 0.0, "pv_estimate90": 0.0}
            for i in range(48)
        ]},
    )
    entry = MockConfigEntry(domain=DOMAIN, data=CONFIG)
    entry.add_to_hass(hass)
    with patch("custom_components.smartcharge.controller.WRITE_GAP", 0):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield entry, writes


async def test_plans_and_controls(recorder_mock, enable_custom_integrations, hass: HomeAssistant, setup):
    entry, writes = setup
    mode = hass.states.get("sensor.smartcharge_mode")
    assert mode.state == "charge"  # empty-ish battery, cheap now, expensive later
    assert mode.attributes["source"] == "plan"

    plan = hass.states.get("sensor.smartcharge_plan")
    rows = plan.attributes["plan"]
    assert len(rows) > 90
    assert rows[0]["mode"] == "charge"
    assert float(hass.states.get("sensor.smartcharge_expected_savings").state) > 0
    assert hass.states.get("sensor.smartcharge_next_change").state not in ("unknown", None)

    # Control is off by default: nothing written yet.
    assert writes == []
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.smartcharge_control_inverter"}, blocking=True
    )
    assert writes == [(44039, [65535, 63536]), (44041, [65535, 63536])]  # -2000 W

    # Override to hold, then back to auto.
    writes.clear()
    await hass.services.async_call(
        "select", "select_option",
        {"entity_id": "select.smartcharge_override", "option": "hold"}, blocking=True,
    )
    assert writes == [(44039, [0, 0]), (44041, [65535, 55536])]
    assert hass.states.get("sensor.smartcharge_mode").attributes["source"] == "override"

    # Switching control off hands the battery back to the inverter.
    writes.clear()
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": "switch.smartcharge_control_inverter"}, blocking=True
    )
    assert writes == [(44039, [0, 10000]), (44041, [65535, 55536])]

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_soc_unavailable_falls_back_to_normal(recorder_mock, enable_custom_integrations, hass: HomeAssistant, setup):
    entry, writes = setup
    hass.states.async_set("sensor.battery_soc", "unavailable")
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    mode = hass.states.get("sensor.smartcharge_mode")
    assert mode.state == "normal"
    assert mode.attributes["source"] == "fallback"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_config_flow(recorder_mock, enable_custom_integrations, hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] == "form"
    with patch("custom_components.smartcharge.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CONFIG)
    assert result["type"] == "create_entry"


async def test_reserve_and_summaries(recorder_mock, enable_custom_integrations, hass: HomeAssistant, setup, freezer):
    entry, writes = setup
    plan = hass.states.get("sensor.smartcharge_plan").attributes
    assert plan["reserve_soc"] == 40.0
    assert plan["reserve_source"] == "inverter"
    assert plan["usable_capacity"] == 12.0  # 20 kWh x 60 %
    assert all(r["soc"] >= 40.0 - 1e-6 for r in plan["plan"])

    planned = hass.states.get("sensor.smartcharge_planned_grid_charging_next_24h")
    assert float(planned.state) > 1
    assert planned.attributes["charge_hours"] > 0
    assert abs(planned.attributes["avg_price"] - 0.15) < 1e-6  # only cheap hours
    hold = hass.states.get("sensor.smartcharge_planned_hold_time_next_24h")
    assert hold.attributes["unit_of_measurement"] == "h"
    assert float(hold.state) == planned.attributes["hold_hours"]

    grid = hass.states.get("sensor.smartcharge_grid_charging_last_24h")
    assert float(grid.state) == 0  # control was off

    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.smartcharge_control_inverter"}, blocking=True
    )
    freezer.tick(timedelta(minutes=2))
    async_fire_time_changed(hass, fire_all=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    grid = hass.states.get("sensor.smartcharge_grid_charging_last_24h")
    assert abs(float(grid.state) - 2.0 * 2 / 60) < 1e-3  # 2 kW for 2 minutes
    assert abs(grid.attributes["cost"] - 2.0 * 2 / 60 * 0.15) < 1e-3

    # Without the reserve sensor the configured value is used.
    hass.states.async_set("sensor.si_reserve", "unavailable")
    await entry.runtime_data.coordinator.async_refresh()
    assert hass.states.get("sensor.smartcharge_plan").attributes["reserve_source"] == "config"
    assert await hass.config_entries.async_unload(entry.entry_id)
