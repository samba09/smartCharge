"""Sensors showing the active mode and the plan."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import UnitOfEnergy, UnitOfTime
from homeassistant.util import dt as dt_util
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import SmartChargeConfigEntry
from .const import SUMMARY_HOURS
from .entity import SmartChargeEntity
from .planner import Mode


async def async_setup_entry(
    hass: HomeAssistant, entry: SmartChargeConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities(
        [
            ModeSensor(entry),
            PlanSensor(entry),
            NextChangeSensor(entry),
            SavingsSensor(entry),
            GridChargedSensor(entry),
            PlannedGridChargeSensor(entry),
            PlannedHoldSensor(entry),
        ]
    )


class ModeSensor(SmartChargeEntity, SensorEntity):
    """Mode that is active now (written to the inverter when control is on)."""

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
            "planned_mode": planned.value if planned else None,
            "control_enabled": c.enabled,
            "last_written": c.last_written.value if c.last_written else None,
            "last_write": c.last_write.isoformat() if c.last_write else None,
            "last_error": c.last_error,
        }


class PlanSensor(SmartChargeEntity, SensorEntity):
    """State: time of the last planning. Attribute 'plan': one entry per slot."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:chart-timeline"
    _unrecorded_attributes = frozenset({"plan"})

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
                    "start": r.slot.start.isoformat(),
                    "mode": r.mode.value,
                    "price": round(r.slot.price, 4),
                    "pv": round(r.slot.pv / h, 2),  # kW
                    "load": round(r.slot.load / h, 2),  # kW
                    "grid": round((r.grid_import - r.grid_export) / h, 2),  # kW
                    "soc": round(data.soc_percent_of(r.soc_end), 1),  # % at slot end
                }
            )
        return {
            "soc_now": data.soc_percent,
            "reserve_soc": data.min_soc,
            "reserve_source": data.min_soc_source,
            "usable_capacity": round(data.capacity * (100 - data.min_soc) / 100, 2),
            "horizon_end": plan.slots[-1].slot.start.isoformat() if plan.slots else None,
            "cost": round(plan.cost, 2),
            "cost_without_plan": round(plan.cost_baseline, 2),
            "terminal_value": round(plan.terminal_value, 4),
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
        return {"next_mode": nxt.mode.value if nxt else None}


class SavingsSensor(SmartChargeEntity, SensorEntity):
    """Expected savings of the plan over the horizon versus always NORMAL."""

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "EUR"
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:piggy-bank"

    def __init__(self, entry: SmartChargeConfigEntry) -> None:
        super().__init__(entry, "savings")

    @property
    def native_value(self) -> float | None:
        data = self.coordinator.data
        return round(data.plan.savings, 3) if data else None


def _r(value, digits=2):
    return round(value, digits) if value is not None else None


class GridChargedSensor(SmartChargeEntity, SensorEntity):
    """Energy charged while smartCharge forced mode charge, last 24 hours."""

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
        return round(self.controller.charge_log.totals(dt_util.now(), SUMMARY_HOURS).energy, 3)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        t = self.controller.charge_log.totals(dt_util.now(), SUMMARY_HOURS)
        return {
            "cost": _r(t.cost),
            "avg_price": _r(t.avg_price, 4),
            "charge_hours": _r(t.minutes / 60),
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
            "first_charge": s["first_charge"].isoformat() if s["first_charge"] else None,
            "grid_import": _r(s["grid_import"]),
            "grid_export": _r(s["grid_export"]),
            "plan_cost": _r(s["cost"]),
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
