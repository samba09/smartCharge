"""Collects forecasts from Home Assistant and recalculates the plan."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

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
    CONF_PV_ENTITIES,
    CONF_PV_ESTIMATE,
    CONF_RESERVE_ENTITY,
    CONF_SOC_ENTITY,
    CONF_TIBBER_HOME,
    CONF_WEAR_COST,
    DOMAIN,
)
from .forecast import ConsumptionModel, build_slots
from .planner import BatteryParams, Mode, Plan, make_plan

_LOGGER = logging.getLogger(__name__)

HISTORY_REFRESH = timedelta(hours=1)


@dataclass
class PlanData:
    plan: Plan
    created: datetime
    soc_percent: float
    capacity: float  # gross kWh
    min_soc: float  # percent

    min_soc_source: str  # "inverter" or "config"

    def soc_percent_of(self, usable_kwh: float) -> float:
        return self.min_soc + usable_kwh / self.capacity * 100

    def summary(self, hours: float) -> dict[str, Any]:
        """Accumulated values of the plan for the next hours."""
        end = self.created + timedelta(hours=hours)
        grid_charge = grid_charge_cost = charge_h = hold_h = 0.0
        imp = exp = cost = 0.0
        first_charge = None
        for r in self.plan.slots:
            if r.slot.start >= end:
                break
            if r.mode is Mode.CHARGE:
                charge_h += r.slot.hours
                # Grid share of the forced charging: what PV did not cover.
                from_grid = min(r.battery_charge, r.grid_import)
                grid_charge += from_grid
                grid_charge_cost += from_grid * r.slot.price
                if first_charge is None:
                    first_charge = r.slot.start
            elif r.mode is Mode.HOLD:
                hold_h += r.slot.hours
            imp += r.grid_import
            exp += r.grid_export
            cost += r.cost
        return {
            "grid_charge": grid_charge,
            "grid_charge_cost": grid_charge_cost,
            "charge_hours": charge_h,
            "hold_hours": hold_h,
            "first_charge": first_charge,
            "grid_import": imp,
            "grid_export": exp,
            "cost": cost,
        }


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return dt_util.parse_datetime(value)
    return None


class SmartChargeCoordinator(DataUpdateCoordinator[PlanData]):
    """Recalculates the plan every 15 minutes and when forecasts change."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass, _LOGGER, name=DOMAIN, config_entry=entry, update_interval=None
        )
        self._history: list[tuple[datetime, float]] = []
        self._history_time: datetime | None = None
        self._unsub: list = []

    @property
    def options(self) -> dict[str, Any]:
        return {**self.config_entry.data, **self.config_entry.options}

    @callback
    def async_start(self) -> None:
        # A few seconds after each quarter hour, so new slots and prices apply.
        self._unsub.append(
            async_track_time_change(
                self.hass, self._scheduled_refresh, minute=[0, 15, 30, 45], second=5
            )
        )

    @callback
    def async_stop(self) -> None:
        for unsub in self._unsub:
            unsub()
        self._unsub.clear()

    async def _scheduled_refresh(self, _now: datetime) -> None:
        await self.async_request_refresh()

    # ---------------------------------------------------------------- inputs

    async def _get_prices(self, now: datetime) -> list[tuple[datetime, float]]:
        start = dt_util.start_of_local_day(now)
        response = await self.hass.services.async_call(
            "tibber",
            "get_prices",
            {"start": start.isoformat(), "end": (start + timedelta(days=3)).isoformat()},
            blocking=True,
            return_response=True,
        )
        homes: dict[str, list[dict]] = (response or {}).get("prices", {})
        if not homes:
            raise UpdateFailed("tibber.get_prices returned no prices")
        wanted = self.options.get(CONF_TIBBER_HOME) or next(iter(homes))
        if wanted not in homes:
            raise UpdateFailed(f"Tibber home '{wanted}' not found, have {list(homes)}")
        prices = []
        for item in homes[wanted]:
            start_time = _parse_time(item.get("start_time"))
            if start_time is not None and item.get("price") is not None:
                prices.append((start_time, float(item["price"])))
        return sorted(prices)

    def _get_pv(self) -> list[tuple[datetime, float]]:
        key = self.options[CONF_PV_ESTIMATE]
        pv: dict[datetime, float] = {}
        for entity_id in self.options[CONF_PV_ENTITIES]:
            state = self.hass.states.get(entity_id)
            if state is None:
                _LOGGER.warning("PV forecast entity %s not found", entity_id)
                continue
            forecast = state.attributes.get("detailedForecast")
            if not forecast:
                _LOGGER.warning(
                    "%s has no detailedForecast attribute (enable it in the Solcast options)",
                    entity_id,
                )
                continue
            for item in forecast:
                start = _parse_time(item.get("period_start"))
                if start is not None:
                    pv[start] = float(item.get(key) or 0.0)
        return sorted(pv.items())

    def _get_soc(self) -> float:
        entity_id = self.options[CONF_SOC_ENTITY]
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            raise UpdateFailed(f"SoC sensor {entity_id} is unavailable")
        try:
            return float(state.state)
        except ValueError as err:
            raise UpdateFailed(f"SoC sensor {entity_id} is not a number") from err

    def _get_reserve(self) -> tuple[float, str]:
        """Reserve SoC in percent: from the inverter if configured, else config."""
        entity_id = self.options.get(CONF_RESERVE_ENTITY)
        if entity_id:
            state = self.hass.states.get(entity_id)
            try:
                value = float(state.state) if state else None
            except ValueError:
                value = None
            if value is not None and 0 <= value < 100:
                return value, "inverter"
            _LOGGER.warning(
                "Reserve SoC sensor %s unavailable, using the configured value", entity_id
            )
        return float(self.options[CONF_MIN_SOC]), "config"

    async def _get_history(self, now: datetime) -> list[tuple[datetime, float]]:
        if self._history_time and now - self._history_time < HISTORY_REFRESH:
            return self._history
        entity_id = self.options[CONF_CONSUMPTION_ENTITY]
        state = self.hass.states.get(entity_id)
        unit = (state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) if state else "") or ""
        is_energy = unit.lower() in ("wh", "kwh", "mwh")
        start = now - timedelta(days=int(self.options[CONF_HISTORY_DAYS]))
        stats = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            start,
            None,
            {entity_id},
            "hour",
            {"energy": "kWh", "power": "kW"},
            {"change"} if is_energy else {"mean"},
        )
        history = []
        for row in stats.get(entity_id, []):
            value = row.get("change" if is_energy else "mean")
            if value is None:
                continue
            start_time = row["start"]
            if not isinstance(start_time, datetime):
                start_time = dt_util.utc_from_timestamp(start_time)
            history.append((dt_util.as_local(start_time), float(value)))
        if not history:
            _LOGGER.warning(
                "No long-term statistics for %s, using a flat base load", entity_id
            )
        self._history = history
        self._history_time = now
        return history

    # ------------------------------------------------------------------ plan

    async def _async_update_data(self) -> PlanData:
        now = dt_util.now()
        opts = self.options
        try:
            prices = await self._get_prices(now)
        except UpdateFailed:
            raise
        except Exception as err:  # service missing, Tibber offline, ...
            raise UpdateFailed(f"Could not get Tibber prices: {err}") from err
        pv = self._get_pv()
        soc_percent = self._get_soc()
        history = await self._get_history(now)

        capacity = float(opts[CONF_CAPACITY])
        min_soc, min_soc_source = self._get_reserve()
        usable = capacity * (100 - min_soc) / 100
        soc0 = capacity * max(0.0, soc_percent - min_soc) / 100
        eff = float(opts[CONF_EFFICIENCY])
        params = BatteryParams(
            capacity=usable,
            max_power=float(opts[CONF_MAX_POWER]),
            charge_power=float(opts[CONF_CHARGE_POWER]),
            eff_charge=eff,
            eff_discharge=eff,
            feed_in_price=float(opts[CONF_FEED_IN_PRICE]),
            wear_cost=float(opts[CONF_WEAR_COST]),
            min_benefit=float(opts.get(CONF_MIN_BENEFIT, 0.02)),
        )
        model = ConsumptionModel(history, now)
        slots = build_slots(dt_util.as_local(now), prices, pv, model)
        if not slots:
            raise UpdateFailed("No prices for the current time")
        plan = await self.hass.async_add_executor_job(make_plan, slots, soc0, params)
        _LOGGER.debug(
            "Plan with %d slots, now %s, savings %.2f EUR",
            len(plan.slots),
            plan.current_mode.value,
            plan.savings,
        )
        return PlanData(plan, now, soc_percent, capacity, min_soc, min_soc_source)
