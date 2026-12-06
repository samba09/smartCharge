"""Sensors: active mode, plan, next change, savings, 24 h values and counters."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import UnitOfEnergy, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from . import SmartChargeConfigEntry
from .const import AUTO_MODES, SUMMARY_HOURS
from .entity import SmartChargeEntity
from .planner import Mode


def _r(value, digits=2):
    return round(value, digits) if value is not None else None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


async def async_setup_entry(
    hass: HomeAssistant, entry: SmartChargeConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities(
        [
            ModeSensor(entry),
            PlanSensor(entry),
            NextChangeSensor(entry),
            SavingsSensor(entry),
            *[StrategySavingsSensor(entry, s) for s in AUTO_MODES],
            PlannedGridChargeSensor(entry),
            PlannedHoldSensor(entry),
            GridCharged24hSensor(entry),
            *[CounterSensor(entry, *spec) for spec in COUNTERS],
        ]
    )


class ModeSensor(SmartChargeEntity, SensorEntity):
    """Mode decided now. `applied` says whether the inverter got it."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [m.value for m in Mode]
    _attr_icon = "mdi:battery-charging-wireless"

    def __init__(self, entry: SmartChargeConfigEntry) -> None:
        super().__init__(entry, "mode")

    @property
    def available(self) -> bool:
        return True  # falls back to NORMAL without a plan

    @property
    def native_value(self) -> str:
        return self.controller.active_mode.value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        c = self.controller
        planned = c.planned_mode()
        return {
            "source": c.source,
            "applied": c.applied,
            "control_enabled": c.enabled,
            "planned_mode": planned.value if planned else None,
            "strategy": c.base,
            "override_until": _iso(c.override_until),
            "last_written": c.last_written.value if c.last_written else None,
            "last_write": _iso(c.last_write),
            "last_error": c.last_error,
            "writes_24h": c.writes_24h,
        }


class PlanSensor(SmartChargeEntity, SensorEntity):
    """State: time of the last planning. Attribute 'plan': one row per slot."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:chart-timeline"
    _unrecorded_attributes = frozenset({"plan"})
    _follow_controller = False  # ~20 KB of attributes: update with the plan only

    def __init__(self, entry: SmartChargeConfigEntry) -> None:
        super().__init__(entry, "plan")

    @property
    def native_value(self) -> datetime | None:
        return self.coordinator.data.created if self.coordinator.data else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        if data is None:
            return {}
        plan = data.plan
        rows = []
        for r in plan.slots:
            h = r.slot.hours
            rows.append(
                {
                    "start": dt_util.as_local(r.slot.start).isoformat(),
                    "mode": r.mode.value,
                    "price": round(r.slot.price, 4),
                    "pv": round(r.slot.pv / h, 2),  # kW
                    "load": round(r.slot.load / h, 2),  # kW
                    "grid": round((r.grid_import - r.grid_export) / h, 2),  # kW
                    "soc": round(data.soc_percent_of(r.soc_end), 1),  # % at slot end
                }
            )
        term = plan.terminal
        return {
            "soc_now": data.soc_percent,
            "reserve_soc": data.min_soc,
            "reserve_source": data.min_soc_source,
            "usable_capacity": round(data.capacity * (100 - data.min_soc) / 100, 2),
            "horizon_hours": round(data.horizon_hours, 2),
            "horizon_end": _iso(dt_util.as_local(plan.slots[-1].slot.start)) if plan.slots else None,
            "pv_forecast_ok": data.pv_ok,
            "hold_only": data.hold_only,
            "prices_cached": data.prices_cached,
            "consumption_history_hours": data.history_hours,
            "tomorrow_deficit_kwh": _r(data.tail.deficit) if data.tail else None,
            "tomorrow_refill_kwh": _r(data.tail.refill) if data.tail else None,
            "end_value_high": _r(term.high, 4) if term else None,
            "end_value_low": _r(term.low, 4) if term else None,
            "end_value_breakpoint_kwh": _r(term.breakpoint) if term else None,
            "limits_applied": plan.limits_applied,
            "smoothing_changes": plan.smoothed,
            "cost": round(plan.cost, 2),
            "cost_without_plan": round(plan.cost_baseline, 2),
            "plan": rows,
        }


class NextChangeSensor(SmartChargeEntity, SensorEntity):
    """When the planned mode changes next."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:clock-start"

    def __init__(self, entry: SmartChargeConfigEntry) -> None:
        super().__init__(entry, "next_change")

    def _next(self):
        data = self.coordinator.data
        if data is None or not data.plan.slots:
            return None
        current = data.plan.slots[0].mode
        for r in data.plan.slots[1:]:
            if r.mode is not current:
                return r
        return None

    @property
    def native_value(self) -> datetime | None:
        nxt = self._next()
        return nxt.slot.start if nxt else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        nxt = self._next()
        data = self.coordinator.data
        s = data.summary(48) if data else {}
        return {
            "next_mode": nxt.mode.value if nxt else None,
            "next_charge_start": _iso(s.get("first_charge")),
            "next_hold_start": _iso(s.get("first_hold")),
        }


class SavingsSensor(SmartChargeEntity, SensorEntity):
    """Expected savings of the plan over the horizon versus always NORMAL."""

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "EUR"
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:piggy-bank-outline"

    def __init__(self, entry: SmartChargeConfigEntry) -> None:
        super().__init__(entry, "savings")

    @property
    def native_value(self) -> float | None:
        data = self.coordinator.data
        return round(data.plan.savings, 3) if data else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        if data is None:
            return {}
        return {
            "horizon_hours": round(data.horizon_hours, 2),
            "strategy": "auto_hold" if data.hold_only else "auto",
            **{f"savings_{k}": round(p.savings, 3) for k, p in data.alternatives.items()},
        }


class StrategySavingsSensor(SmartChargeEntity, SensorEntity):
    """Expected savings if this strategy (auto or auto_hold) were selected."""

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "EUR"
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:scale-balance"

    def __init__(self, entry: SmartChargeConfigEntry, strategy: str) -> None:
        super().__init__(entry, f"savings_{strategy}")
        self._strategy = strategy

    def _plan(self):
        data = self.coordinator.data
        return data.alternatives.get(self._strategy) if data else None

    @property
    def native_value(self) -> float | None:
        plan = self._plan()
        return round(plan.savings, 3) if plan else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        plan = self._plan()
        if plan is None:
            return {}
        rows = plan.slots
        return {
            "active": self.coordinator.data.hold_only == (self._strategy == "auto_hold"),
            "cost": round(plan.cost, 2),
            "cost_without_plan": round(plan.cost_baseline, 2),
            "grid_charge_kwh": round(sum(r.grid_charge for r in rows), 2),
            "charge_hours": round(sum(r.slot.hours for r in rows if r.mode is Mode.CHARGE), 2),
            "hold_hours": round(sum(r.slot.hours for r in rows if r.mode is Mode.HOLD), 2),
        }


class PlannedGridChargeSensor(SmartChargeEntity, SensorEntity):
    """Grid energy the plan charges into the battery in the next 24 hours."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:battery-clock"

    def __init__(self, entry: SmartChargeConfigEntry) -> None:
        super().__init__(entry, "planned_grid_charge_24h")

    @property
    def native_value(self) -> float | None:
        data = self.coordinator.data
        return round(data.summary(SUMMARY_HOURS)["grid_charge"], 3) if data else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        if data is None:
            return {}
        s = data.summary(SUMMARY_HOURS)
        return {
            "cost": _r(s["grid_charge_cost"]),
            "avg_price": _r(s["grid_charge_cost"] / s["grid_charge"], 4) if s["grid_charge"] else None,
            "charge_hours": _r(s["charge_hours"]),
            "hold_hours": _r(s["hold_hours"]),
            "first_charge": _iso(s["first_charge"]),
            "grid_import": _r(s["grid_import"]),
            "grid_export": _r(s["grid_export"]),
            "plan_cost": _r(s["cost"]),
            "covered_hours": _r(s["covered_hours"]),
        }


class PlannedHoldSensor(SmartChargeEntity, SensorEntity):
    """Hours in mode hold (do not discharge) in the next 24 hours."""

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.HOURS
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:battery-lock"

    def __init__(self, entry: SmartChargeConfigEntry) -> None:
        super().__init__(entry, "planned_hold_24h")

    @property
    def native_value(self) -> float | None:
        data = self.coordinator.data
        return _r(data.summary(SUMMARY_HOURS)["hold_hours"]) if data else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        return {"covered_hours": _r(data.summary(SUMMARY_HOURS)["covered_hours"]) if data else None}


class GridCharged24hSensor(SmartChargeEntity, SensorEntity):
    """Grid energy charged by smartCharge in the last 24 hours."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:transmission-tower-import"

    def __init__(self, entry: SmartChargeConfigEntry) -> None:
        super().__init__(entry, "grid_charged_24h")

    @property
    def available(self) -> bool:
        return True

    @property
    def native_value(self) -> float:
        return round(self.runtime.ledger.window(dt_util.now(), SUMMARY_HOURS).grid_charged, 3)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        w = self.runtime.ledger.window(dt_util.now(), SUMMARY_HOURS)
        return {
            "cost": _r(w.grid_charge_cost),
            "avg_price": _r(w.avg_price, 4),
            "charge_hours": _r(w.charge_hours),
            "hold_hours": _r(w.hold_hours),
            "estimated": self.runtime.ledger.totals.estimated,
        }


# key, Totals field, device class, unit, state class, icon
COUNTERS = [
    ("grid_charged_total", "grid_charged", SensorDeviceClass.ENERGY,
     UnitOfEnergy.KILO_WATT_HOUR, SensorStateClass.TOTAL_INCREASING, "mdi:transmission-tower-import"),
    ("grid_charge_cost_total", "grid_charge_cost", SensorDeviceClass.MONETARY,
     "EUR", SensorStateClass.TOTAL, "mdi:cash"),
    ("charge_time_total", "charge_hours", SensorDeviceClass.DURATION,
     UnitOfTime.HOURS, SensorStateClass.TOTAL_INCREASING, "mdi:battery-charging"),
    ("hold_time_total", "hold_hours", SensorDeviceClass.DURATION,
     UnitOfTime.HOURS, SensorStateClass.TOTAL_INCREASING, "mdi:battery-lock"),
    ("held_energy_total", "held_energy", SensorDeviceClass.ENERGY,
     UnitOfEnergy.KILO_WATT_HOUR, SensorStateClass.TOTAL_INCREASING, "mdi:battery-lock-open"),
    ("realised_savings_total", "realised_savings", SensorDeviceClass.MONETARY,
     "EUR", SensorStateClass.TOTAL, "mdi:piggy-bank"),
]


class CounterSensor(SmartChargeEntity, SensorEntity):
    """Ever-growing totals with long-term statistics (use utility_meter for periods)."""

    _attr_suggested_display_precision = 2

    def __init__(self, entry, key, field, device_class, unit, state_class, icon) -> None:
        super().__init__(entry, key)
        self._field = field
        self._attr_device_class = device_class
        self._attr_native_unit_of_measurement = unit
        self._attr_state_class = state_class
        self._attr_icon = icon

    @property
    def available(self) -> bool:
        return True

    @property
    def native_value(self) -> float:
        return round(getattr(self.runtime.ledger.totals, self._field), 4)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self._field != "realised_savings":
            return None
        t = self.runtime.ledger.totals
        return {
            "pool_kwh": round(t.pool_kwh, 3),
            "pool_avg_cost": round(t.pool_cost / t.pool_kwh, 4) if t.pool_kwh else None,
            "estimated": t.estimated,
        }
