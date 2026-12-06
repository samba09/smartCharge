"""End-to-end tests in a real Home Assistant core with mocked Tibber and modbus."""

from datetime import timedelta
from unittest.mock import patch

import pytest
import voluptuous as vol
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.smartcharge.const import DEFAULTS, DOMAIN

CONFIG = {
    **DEFAULTS,
    "soc_entity": "sensor.battery_soc",
    "reserve_entity": "sensor.si_reserve",
    "pv_entities": ["sensor.solcast_today"],
    "grid_import_power": "sensor.grid_import",
    "grid_export_power": "sensor.grid_export",
    "charge_power_entity": "sensor.bat_charge",
    "discharge_power_entity": "sensor.bat_discharge",
    "conflict_scripts": ["script.batterie_nachtladung"],
}
MODE = "sensor.smartcharge_mode"
PLAN = "sensor.smartcharge_plan"
PROBLEM = "binary_sensor.smartcharge_problem"
SWITCH = "switch.smartcharge_control_inverter"
CHARGE_2KW = [(44039, [65535, 59475]), (44041, [65535, 59475])]  # -60.61 % of 3.3 kW
HOLD = [(44039, [0, 0]), (44041, [65535, 55536])]
NORMAL = [(44039, [0, 10000]), (44041, [65535, 55536])]


class Env:
    def __init__(self, hass, entry, writes, tibber):
        self.hass, self.entry, self.writes, self.tibber = hass, entry, writes, tibber

    @property
    def runtime(self):
        return self.entry.runtime_data

    async def control(self, on: bool):
        await self.hass.services.async_call(
            "switch", "turn_on" if on else "turn_off", {"entity_id": SWITCH}, blocking=True
        )
        await self.hass.async_block_till_done()

    async def tick(self, freezer, minutes: float):
        freezer.tick(timedelta(minutes=minutes))
        async_fire_time_changed(self.hass, fire_all=True)
        await self.hass.async_block_till_done(wait_background_tasks=True)


def pv_forecast(start, kw=0.0):
    return [
        {"period_start": start + timedelta(minutes=30 * i), "pv_estimate": kw,
         "pv_estimate10": kw, "pv_estimate90": kw}
        for i in range(48 * 3)
    ]


@pytest.fixture
async def env(recorder_mock, enable_custom_integrations, hass: HomeAssistant):
    now = dt_util.now()
    start = dt_util.start_of_local_day(now)
    # Cheap until 4 h from now, expensive after that, prices for 2 days.
    prices = []
    for i in range(48):
        t = start + timedelta(hours=i)
        prices.append({"start_time": t.isoformat(), "price": 0.15 if t < now + timedelta(hours=4) else 0.45})
    tibber = {"fail": False}

    async def get_prices(call: ServiceCall):
        if tibber["fail"]:
            raise RuntimeError("Tibber offline")
        return {"prices": {"Home": prices}}

    hass.services.async_register("tibber", "get_prices", get_prices, supports_response=SupportsResponse.ONLY)
    writes = []

    async def write_register(call: ServiceCall):
        writes.append((call.data["address"], call.data["value"]))

    hass.services.async_register(
        "modbus", "write_register", write_register,
        schema=vol.Schema({"hub": str, "slave": int, "address": int, "value": [int]}),
    )
    hass.states.async_set("sensor.battery_soc", "45", {"unit_of_measurement": "%"})
    hass.states.async_set("sensor.si_reserve", "40", {"unit_of_measurement": "%"})
    for e, v in (("grid_import", "2500"), ("grid_export", "0"), ("bat_charge", "2000"), ("bat_discharge", "0")):
        hass.states.async_set(f"sensor.{e}", v, {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.solcast_today", "0", {"detailedForecast": pv_forecast(start)})
    entry = MockConfigEntry(domain=DOMAIN, data=CONFIG)
    entry.add_to_hass(hass)
    with patch("custom_components.smartcharge.controller.WRITE_GAP", 0):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield Env(hass, entry, writes, tibber)
        await hass.config_entries.async_unload(entry.entry_id)


async def test_plans_and_controls(env: Env):
    hass = env.hass
    mode = hass.states.get(MODE)
    assert mode.state == "charge"  # nearly empty battery, cheap now, expensive later
    assert mode.attributes["source"] == "plan"
    assert mode.attributes["applied"] is False  # control is off: dry run

    plan = hass.states.get(PLAN).attributes
    assert len(plan["plan"]) > 90
    assert plan["pv_forecast_ok"] is True
    assert plan["reserve_source"] == "inverter" and plan["usable_capacity"] == 12.0
    assert all(r["soc"] >= 40.0 - 1e-6 for r in plan["plan"])
    assert float(hass.states.get("sensor.smartcharge_expected_savings").state) > 0

    assert env.writes == []
    await env.control(True)
    assert env.writes == CHARGE_2KW
    assert hass.states.get(MODE).attributes["applied"] is True

    env.writes.clear()
    await env.control(False)  # hands the battery back to the inverter
    assert env.writes == NORMAL


async def test_override_with_expiry(env: Env, freezer):
    hass = env.hass
    await env.control(True)
    env.writes.clear()
    await hass.services.async_call(DOMAIN, "set_override", {"mode": "hold", "minutes": 15}, blocking=True)
    assert env.writes == HOLD
    mode = hass.states.get(MODE)
    assert mode.attributes["source"] == "override" and mode.attributes["override_until"]
    assert hass.states.get("select.smartcharge_override").state == "hold"

    await env.tick(freezer, 16)
    assert hass.states.get("select.smartcharge_override").state == "auto"
    assert hass.states.get(MODE).attributes["source"] == "plan"


async def test_select_uses_override_duration(env: Env, freezer):
    hass = env.hass
    await hass.services.async_call(
        "number", "set_value", {"entity_id": "number.smartcharge_override_duration", "value": 30}, blocking=True
    )
    await hass.services.async_call(
        "select", "select_option", {"entity_id": "select.smartcharge_override", "option": "normal"}, blocking=True
    )
    until = dt_util.parse_datetime(hass.states.get("select.smartcharge_override").attributes["until"])
    assert timedelta(minutes=29) < until - dt_util.now() <= timedelta(minutes=30)


async def test_soc_dropout_and_fallback(env: Env, freezer):
    hass, coordinator = env.hass, env.runtime.coordinator
    hass.states.async_set("sensor.battery_soc", "unavailable")
    await coordinator.async_refresh()
    assert hass.states.get(MODE).attributes["source"] == "plan"  # short dropout tolerated

    freezer.tick(timedelta(minutes=31))  # beyond SOC_MAX_AGE and PLAN_MAX_AGE (30 min)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    mode = hass.states.get(MODE)
    assert mode.state == "normal" and mode.attributes["source"] == "fallback"
    assert "soc_unavailable" in hass.states.get(PROBLEM).attributes["problems"]


async def test_soc_jump_rejected(env: Env):
    hass = env.hass
    hass.states.async_set("sensor.battery_soc", "100")
    await env.runtime.coordinator.async_refresh()
    assert hass.states.get(PLAN).attributes["soc_now"] == 45.0
    assert "soc_implausible" in hass.states.get(PROBLEM).attributes["problems"]


async def test_pv_missing_means_normal_only(env: Env):
    hass = env.hass
    hass.states.async_remove("sensor.solcast_today")
    await env.runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(MODE).state == "normal"
    assert {r["mode"] for r in hass.states.get(PLAN).attributes["plan"]} == {"normal"}
    assert hass.states.get(PROBLEM).state == "on"
    assert ir.async_get(hass).async_get_issue(DOMAIN, "pv_forecast_missing") is not None


async def test_tibber_failure_uses_cached_prices(env: Env):
    hass = env.hass
    env.tibber["fail"] = True
    await env.runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(MODE).state == "charge"
    assert hass.states.get(PLAN).attributes["prices_cached"] is True
    assert "prices_unavailable" in hass.states.get(PROBLEM).attributes["problems"]


async def test_conflicting_script_pauses_writes(env: Env):
    hass = env.hass
    await env.control(True)
    env.writes.clear()
    hass.states.async_set("script.batterie_nachtladung", "on")
    await env.runtime.controller.async_apply()
    assert env.writes == []
    assert hass.states.get(MODE).attributes["source"] == "paused"
    assert "conflicting_script" in hass.states.get(PROBLEM).attributes["problems"]


async def test_inverter_not_following(env: Env, freezer):
    hass = env.hass
    hass.states.async_set("sensor.bat_charge", "0", {"unit_of_measurement": "W"})
    await env.control(True)
    for _ in range(9):  # 18 minutes: 6 min grace + 10 min mismatch
        await env.tick(freezer, 2)
    assert "inverter_not_following" in hass.states.get(PROBLEM).attributes["problems"]
    assert ir.async_get(hass).async_get_issue(DOMAIN, "inverter_not_following") is not None


async def test_ledger_counts_grid_charging(env: Env, freezer):
    hass = env.hass
    await env.control(True)
    await env.tick(freezer, 2)
    kwh = 2.0 * 2 / 60  # min(charge 2 kW, import 2.5 kW) for 2 minutes
    assert abs(float(hass.states.get("sensor.smartcharge_grid_charged_total").state) - kwh) < 1e-3
    assert abs(float(hass.states.get("sensor.smartcharge_grid_charging_last_24h").state) - kwh) < 1e-3
    cost = float(hass.states.get("sensor.smartcharge_grid_charging_cost_total").state)
    assert abs(cost - kwh * 0.15) < 1e-3
    planned = hass.states.get("sensor.smartcharge_planned_grid_charging_next_24h")
    assert float(planned.state) > 1 and abs(planned.attributes["avg_price"] - 0.15) < 1e-6
    assert float(hass.states.get("sensor.smartcharge_planned_hold_time_next_24h").state) >= 0


async def test_limits_from_number_entities(env: Env):
    hass = env.hass
    await hass.services.async_call(
        "number", "set_value", {"entity_id": "number.smartcharge_max_grid_charging_per_24h", "value": 1}, blocking=True
    )
    await hass.async_block_till_done()
    planned = float(hass.states.get("sensor.smartcharge_planned_grid_charging_next_24h").state)
    assert planned <= 1.0 + 1e-6
    assert "max_grid_charge" in hass.states.get(PLAN).attributes["limits_applied"]

    # Grid charging only up to 40 %: SoC is 45 %, so the energy is held instead.
    await hass.services.async_call(
        "number", "set_value", {"entity_id": "number.smartcharge_max_soc_for_grid_charging", "value": 40}, blocking=True
    )
    await hass.services.async_call(DOMAIN, "set_override", {"mode": "charge", "minutes": 30}, blocking=True)
    mode = hass.states.get(MODE)
    assert mode.state == "hold" and mode.attributes["source"] == "charge_limit"


async def test_reserve_falls_back_to_setting(env: Env):
    hass = env.hass
    hass.states.async_set("sensor.si_reserve", "0")  # implausible
    await env.runtime.coordinator.async_refresh()
    assert hass.states.get(PLAN).attributes["reserve_source"] == "config"
    assert "reserve_implausible" in hass.states.get(PROBLEM).attributes["problems"]


async def test_config_flow(recorder_mock, enable_custom_integrations, hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] == "form"
    bad = {k: v for k, v in CONFIG.items() if k != "pv_energy"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], bad)
    assert result["errors"] == {"base": "consumption_source"}
    with patch("custom_components.smartcharge.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CONFIG)
    assert result["type"] == "create_entry"


async def test_auto_hold_strategy(env: Env, freezer):
    hass = env.hass
    savings_auto = "sensor.smartcharge_expected_savings_auto"
    savings_hold = "sensor.smartcharge_expected_savings_hold_only"
    # Both strategies are planned; in this scenario grid charging pays.
    auto = float(hass.states.get(savings_auto).state)
    hold_only = float(hass.states.get(savings_hold).state)
    assert auto > hold_only >= 0
    assert hass.states.get(savings_auto).attributes["active"] is True
    assert hass.states.get(savings_hold).attributes["grid_charge_kwh"] == 0

    await env.control(True)
    env.writes.clear()
    await hass.services.async_call(
        "select", "select_option", {"entity_id": "select.smartcharge_override", "option": "auto_hold"},
        blocking=True,
    )
    await hass.async_block_till_done()
    plan = hass.states.get(PLAN).attributes
    assert plan["hold_only"] is True
    assert "charge" not in {r["mode"] for r in plan["plan"]}
    mode = hass.states.get(MODE)
    assert mode.state != "charge" and mode.attributes["source"] == "plan"
    assert mode.attributes["strategy"] == "auto_hold"
    assert CHARGE_2KW[0] not in env.writes
    savings = hass.states.get("sensor.smartcharge_expected_savings")
    assert float(savings.state) == hold_only and savings.attributes["strategy"] == "auto_hold"
    assert hass.states.get(savings_hold).attributes["active"] is True

    # A manual charge still works and ends in auto_hold again.
    await hass.services.async_call(DOMAIN, "set_override", {"mode": "charge", "minutes": 15}, blocking=True)
    assert hass.states.get(MODE).state == "charge"
    await env.tick(freezer, 16)
    assert hass.states.get("select.smartcharge_override").state == "auto_hold"

    await hass.services.async_call(DOMAIN, "set_override", {"mode": "hold", "minutes": 60}, blocking=True)
    await hass.services.async_call(DOMAIN, "clear_override", blocking=True)
    assert hass.states.get("select.smartcharge_override").state == "auto_hold"

    await hass.services.async_call(DOMAIN, "set_override", {"mode": "auto"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(PLAN).attributes["hold_only"] is False
    assert hass.states.get(MODE).state == "charge"


async def test_charge_limit_no_flapping(env: Env):
    hass, controller = env.hass, env.runtime.controller
    await hass.services.async_call(
        "number", "set_value", {"entity_id": "number.smartcharge_max_soc_for_grid_charging", "value": 50}, blocking=True
    )
    await env.control(True)
    await hass.services.async_call(DOMAIN, "set_override", {"mode": "charge", "minutes": 120}, blocking=True)
    env.writes.clear()
    for soc in ("50", "49", "50", "49", "48.5"):  # around the limit: stays in hold
        hass.states.async_set("sensor.battery_soc", soc, {"unit_of_measurement": "%"})
        await controller.async_apply()
    assert hass.states.get(MODE).state == "hold"
    assert env.writes == HOLD  # one write, no flapping
    hass.states.async_set("sensor.battery_soc", "47.5", {"unit_of_measurement": "%"})
    await controller.async_apply()
    assert hass.states.get(MODE).state == "charge"  # below limit - 2


async def test_repeated_turn_on_writes_nothing(env: Env):
    await env.control(True)
    env.writes.clear()
    await env.control(True)
    assert env.writes == []


async def test_failed_write_backoff_and_handback_retry(env: Env, freezer):
    hass, controller = env.hass, env.runtime.controller
    await env.control(True)
    env.writes.clear()
    real = controller._write_register
    fail = {"on": True}

    async def flaky(address, value):
        if fail["on"]:
            raise RuntimeError("bus error")
        await real(address, value)

    controller._write_register = flaky
    await env.control(False)  # hand-back fails
    assert "handback_failed" in hass.states.get(PROBLEM).attributes["problems"]
    attempts = controller.writes_24h
    await env.tick(freezer, 2)  # retry after 2 min, fails again
    await env.tick(freezer, 2)  # backoff now 4 min: no attempt
    assert controller.writes_24h == attempts + 1
    fail["on"] = False
    await env.tick(freezer, 4)
    assert env.writes == NORMAL
    assert "handback_failed" not in hass.states.get(PROBLEM).attributes["problems"]


async def test_conflict_end_rewrites(env: Env):
    hass, controller = env.hass, env.runtime.controller
    await env.control(True)
    hass.states.async_set("script.batterie_nachtladung", "on")
    await controller.async_apply()
    env.writes.clear()
    hass.states.async_set("script.batterie_nachtladung", "off")
    await controller.async_apply()
    assert env.writes == CHARGE_2KW  # the script may have changed the registers


async def test_restart_adopts_inverter_setpoint(recorder_mock, enable_custom_integrations, hass: HomeAssistant):
    """Switch restored as on and 44039 already right: no write at all."""
    from pytest_homeassistant_custom_component.common import mock_restore_cache
    from homeassistant.core import State

    mock_restore_cache(hass, [State(SWITCH, "on")])
    writes = []

    async def get_prices(call):
        now = dt_util.now()
        start = dt_util.start_of_local_day(now)
        return {"prices": {"Home": [
            {"start_time": (start + timedelta(hours=i)).isoformat(),
             "price": 0.15 if start + timedelta(hours=i) < now + timedelta(hours=4) else 0.45}
            for i in range(48)]}}

    async def write_register(call):
        writes.append((call.data["address"], call.data["value"]))

    hass.services.async_register("tibber", "get_prices", get_prices, supports_response=SupportsResponse.ONLY)
    hass.services.async_register("modbus", "write_register", write_register)
    hass.states.async_set("sensor.battery_soc", "45", {"unit_of_measurement": "%"})
    hass.states.async_set("sensor.si_reserve", "40")
    hass.states.async_set("sensor.si_44039", "-6061")  # inverter already charging
    hass.states.async_set("sensor.solcast_today", "0", {"detailedForecast": pv_forecast(dt_util.start_of_local_day())})
    entry = MockConfigEntry(domain=DOMAIN, data={**CONFIG, "setpoint_entity": "sensor.si_44039"})
    entry.add_to_hass(hass)
    with patch("custom_components.smartcharge.controller.WRITE_GAP", 0):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert hass.states.get(SWITCH).state == "on"
        assert hass.states.get(MODE).state == "charge"
        assert hass.states.get(MODE).attributes["applied"] is True
        assert writes == []
        await hass.config_entries.async_unload(entry.entry_id)


async def test_setpoint_refreshed_cyclically(env: Env, freezer):
    """SMA manual chapter 6: the window is a cyclic setpoint with a timeout (41195)."""
    hass = env.hass
    await env.control(True)
    await hass.services.async_call(DOMAIN, "set_override", {"mode": "charge", "minutes": 120}, blocking=True)
    env.writes.clear()
    for _ in range(30):  # one hour of 2-minute checks
        await env.tick(freezer, 2)
    assert len(env.writes) == 2 * 30
    assert set(map(tuple, ((a, tuple(v)) for a, v in env.writes))) == {
        (a, tuple(v)) for a, v in CHARGE_2KW
    }
    assert hass.states.get(MODE).attributes["writes_24h"] >= 30


async def test_setpoint_readback(env: Env, freezer):
    hass = env.hass
    hass.config_entries.async_update_entry(env.entry, data={**env.entry.data, "setpoint_entity": "sensor.si_44039"})
    await hass.async_block_till_done()
    await env.control(True)
    await hass.services.async_call(DOMAIN, "set_override", {"mode": "charge", "minutes": 120}, blocking=True)
    hass.states.async_set("sensor.si_44039", "10000")  # inverter shows normal, not charge
    for _ in range(5):  # 10 minutes: beyond the sensor grace time
        await env.tick(freezer, 2)
    assert "setpoint_lost" in hass.states.get(PROBLEM).attributes["problems"]
    assert hass.states.get(MODE).attributes["applied"] is False
    hass.states.async_set("sensor.si_44039", "-2147483648")  # SMA NaN: no read-back
    await env.tick(freezer, 2)
    assert "setpoint_lost" not in hass.states.get(PROBLEM).attributes["problems"]
    hass.states.async_set("sensor.si_44039", "10000")
    for _ in range(4):
        await env.tick(freezer, 2)
    assert "setpoint_lost" in hass.states.get(PROBLEM).attributes["problems"]
    hass.states.async_set("sensor.si_44039", "-60.61")  # scaled 0.01 works too
    await env.tick(freezer, 2)
    assert "setpoint_lost" not in hass.states.get(PROBLEM).attributes["problems"]
    assert hass.states.get(MODE).attributes["applied"] is True
