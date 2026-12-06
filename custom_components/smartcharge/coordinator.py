"""Collects and checks the inputs, then recalculates the plan."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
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
    CONF_BATTERY_CHARGE_ENERGY,
    CONF_BATTERY_DISCHARGE_ENERGY,
    CONF_CAPACITY,
    CONF_CHARGE_POWER,
    CONF_CONSUMPTION_ENTITY,
    CONF_EFFICIENCY,
    CONF_FEED_IN_PRICE,
    CONF_GRID_EXPORT_ENERGY,
    CONF_GRID_IMPORT_ENERGY,
    CONF_HISTORY_DAYS,
    CONF_MAX_POWER,
    CONF_MIN_SOC,
    CONF_PV_ENERGY,
    CONF_PV_ENTITIES,
    CONF_PV_ESTIMATE,
    CONF_RESERVE_ENTITY,
    CONF_SOC_ENTITY,
    CONF_TIBBER_HOME,
    CONF_WEAR_COST,
    DOMAIN,
    OVERRIDE_AUTO,
    OVERRIDE_AUTO_HOLD,
    PV_MAX_AGE,
    RESERVE_MAX_DEVIATION,
    SET_MAX_CHARGE_SOC,
    SET_MAX_GRID_CHARGE,
    SET_MAX_HOLD_HOURS,
    SET_MIN_BENEFIT,
    SOC_JUMP_WINDOW,
    SOC_MAX_AGE,
    SOC_MAX_JUMP,
    SUMMARY_HOURS,
)
from .forecast import (
    SLOT,
    ConsumptionModel,
    build_slots,
    load_from_components,
    pv_covered_until,
    tail_forecast,
)
from .health import Health
from .planner import NO_GRID_CHARGE, NORMAL_ONLY, BatteryParams, Limits, Mode, Plan, make_plan

_LOGGER = logging.getLogger(__name__)

HISTORY_REFRESH = timedelta(hours=1)
COMPONENTS = {
    "grid_import": CONF_GRID_IMPORT_ENERGY,
    "grid_export": CONF_GRID_EXPORT_ENERGY,
    "pv": CONF_PV_ENERGY,
    "battery_charge": CONF_BATTERY_CHARGE_ENERGY,
    "battery_discharge": CONF_BATTERY_DISCHARGE_ENERGY,
}


@dataclass
class PlanData:
    plan: Plan
    created: datetime
    soc_percent: float
    capacity: float  # gross kWh
    min_soc: float  # percent
    min_soc_source: str  # "inverter" or "config"
    pv_ok: bool = True
    prices_cached: bool = False
    history_hours: int = 0
    tail: Any = None
    hold_only: bool = False
    alternatives: dict[str, Plan] = field(default_factory=dict)  # strategy -> plan
    notes: list[str] = field(default_factory=list)

    def soc_percent_of(self, usable_kwh: float) -> float:
        return self.min_soc + usable_kwh / self.capacity * 100

    @property
    def horizon_hours(self) -> float:
        return sum(r.slot.hours for r in self.plan.slots)

    def summary(self, hours: float) -> dict[str, Any]:
        """Accumulated values of the plan for the next hours."""
        end = self.created + timedelta(hours=hours)
        grid_charge = grid_charge_cost = charge_h = hold_h = 0.0
        imp = exp = cost = covered = 0.0
        first_charge = first_hold = None
        for r in self.plan.slots:
            if r.slot.start >= end:
                break
            covered += r.slot.hours
            if r.mode is Mode.CHARGE:
                charge_h += r.slot.hours
                grid_charge += r.grid_charge
                grid_charge_cost += r.grid_charge * r.slot.price
                first_charge = first_charge or r.slot.start
            elif r.mode is Mode.HOLD:
                hold_h += r.slot.hours
                first_hold = first_hold or r.slot.start
            imp += r.grid_import
            exp += r.grid_export
            cost += r.cost
        return {
            "grid_charge": grid_charge,
            "grid_charge_cost": grid_charge_cost,
            "charge_hours": charge_h,
            "hold_hours": hold_h,
            "first_charge": first_charge,
            "first_hold": first_hold,
            "grid_import": imp,
            "grid_export": exp,
            "cost": cost,
            "covered_hours": covered,
        }


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return dt_util.parse_datetime(value)
    return None


class SmartChargeCoordinator(DataUpdateCoordinator[PlanData]):
    """Recalculates the plan every 15 minutes."""

    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, health: Health, settings: dict[str, float]
    ) -> None:
        super().__init__(hass, _LOGGER, name=DOMAIN, config_entry=entry, update_interval=None)
        self.health = health
        self.settings = settings
        self.hold_only = False  # set by the controller (override auto_hold)
        self._history: list[tuple[datetime, float]] = []
        self._history_time: datetime | None = None
        self._prices: list[tuple[datetime, float]] = []
        self._soc: tuple[float, datetime] | None = None  # last accepted SoC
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

    # ---------------------------------------------------------------- prices

    async def _fetch_prices(self, now: datetime) -> list[tuple[datetime, float]]:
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
            self.health.set("tibber_home_not_found", True, f"{wanted} not in {list(homes)}")
            raise UpdateFailed(f"Tibber home '{wanted}' not found")
        self.health.set("tibber_home_not_found", False)
        prices = []
        for item in homes[wanted]:
            start_time = _parse_time(item.get("start_time"))
            if start_time is not None and item.get("price") is not None:
                prices.append((start_time, float(item["price"])))
        return sorted(prices)

    async def _get_prices(self, now: datetime) -> tuple[list[tuple[datetime, float]], bool]:
        """Fresh prices, or the cached ones if Tibber fails. (prices, cached)"""
        try:
            prices = await self._fetch_prices(now)
            if not prices:
                raise UpdateFailed("no prices")
            self._prices = prices
            self.health.set("prices_unavailable", False)
            return prices, False
        except Exception as err:  # noqa: BLE001 - Tibber offline, service missing, ...
            if self._prices and self._prices[-1][0] >= now - timedelta(hours=1):
                self.health.set("prices_unavailable", True, str(err))
                return self._prices, True
            self.health.set("prices_missing", True, str(err))
            raise UpdateFailed(f"No Tibber prices: {err}") from err

    # -------------------------------------------------------------------- PV

    def _get_pv(self, now: datetime) -> list[tuple[datetime, float]]:
        key = self.options[CONF_PV_ESTIMATE]
        pv: dict[datetime, float] = {}
        newest: datetime | None = None
        for entity_id in self.options[CONF_PV_ENTITIES]:
            state = self.hass.states.get(entity_id)
            if state is None:
                continue
            for item in state.attributes.get("detailedForecast") or []:
                start = _parse_time(item.get("period_start"))
                try:
                    value = float(item.get(key) or 0.0)
                except (TypeError, ValueError):
                    continue
                if start is not None:
                    pv[start] = value
            newest = max(newest, state.last_updated) if newest else state.last_updated
        if newest is not None and (now - newest).total_seconds() > PV_MAX_AGE:
            self.health.set("pv_forecast_stale", True, f"last update {newest.isoformat()}")
        else:
            self.health.set("pv_forecast_stale", False)
        return sorted(pv.items())

    def _check_pv(self, pv: list, horizon_end: datetime) -> bool:
        """The PV forecast must cover the whole horizon and be fresh."""
        covered = pv_covered_until(pv)
        missing = covered is None or covered < horizon_end
        self.health.set(
            "pv_forecast_missing",
            missing,
            "no detailedForecast attribute" if covered is None
            else f"forecast ends {covered.isoformat()}, plan ends {horizon_end.isoformat()}",
        )
        return not missing and not self.health.has("pv_forecast_stale")

    # ------------------------------------------------------------ SoC, reserve

    def _float_state(self, entity_id: str | None) -> float | None:
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        try:
            return float(state.state)
        except ValueError:
            return None

    def _get_soc(self, now: datetime) -> float:
        value = self._float_state(self.options[CONF_SOC_ENTITY])
        last = self._soc
        if value is not None and not 0 <= value <= 100:
            value = None
        if value is not None and last is not None:
            jump = abs(value - last[0])
            if jump > SOC_MAX_JUMP and (now - last[1]).total_seconds() < SOC_JUMP_WINDOW:
                self.health.set("soc_implausible", True, f"{last[0]} -> {value}")
                return last[0]
        if value is not None:
            self._soc = (value, now)
            self.health.set("soc_implausible", False)
            self.health.set("soc_unavailable", False)
            return value
        if last is not None and (now - last[1]).total_seconds() <= SOC_MAX_AGE:
            return last[0]  # short dropout of the SMA integration
        self.health.set("soc_unavailable", True, self.options[CONF_SOC_ENTITY])
        raise UpdateFailed("SoC sensor unavailable")

    def _get_reserve(self) -> tuple[float, str]:
        """Reserve SoC: from the inverter if plausible, else the setting."""
        configured = float(self.options[CONF_MIN_SOC])
        entity_id = self.options.get(CONF_RESERVE_ENTITY)
        if not entity_id:
            return configured, "config"
        value = self._float_state(entity_id)
        if value is not None and 5 <= value <= 95 and abs(value - configured) <= RESERVE_MAX_DEVIATION:
            self.health.set("reserve_implausible", False)
            return value, "inverter"
        self.health.set("reserve_implausible", True, f"{entity_id} = {value}")
        return configured, "config"

    # -------------------------------------------------------------- history

    async def _statistics(self, entity_ids: set[str], start: datetime, kind: str) -> dict:
        return await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            start,
            None,
            entity_ids,
            "hour",
            {"energy": "kWh", "power": "kW"},
            {kind},
        )

    @staticmethod
    def _row_time(row: dict) -> datetime:
        start = row["start"]
        return start if isinstance(start, datetime) else dt_util.utc_from_timestamp(start)

    async def _get_history(self, now: datetime) -> list[tuple[datetime, float]]:
        if self._history_time and now - self._history_time < HISTORY_REFRESH:
            return self._history
        start = now - timedelta(days=int(self.options[CONF_HISTORY_DAYS]))
        single = self.options.get(CONF_CONSUMPTION_ENTITY)
        history: list[tuple[datetime, float]] = []
        if single:
            state = self.hass.states.get(single)
            unit = (state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) if state else "") or ""
            kind = "change" if unit.lower() in ("wh", "kwh", "mwh") else "mean"
            stats = await self._statistics({single}, start, kind)
            for row in stats.get(single, []):
                if row.get(kind) is not None:
                    history.append((self._row_time(row), float(row[kind])))
        else:
            ids = {name: self.options.get(conf) for name, conf in COMPONENTS.items()}
            if all(ids.values()):
                stats = await self._statistics(set(ids.values()), start, "change")
                series = {
                    name: {
                        self._row_time(row): row["change"]
                        for row in stats.get(entity_id, [])
                        if row.get("change") is not None
                    }
                    for name, entity_id in ids.items()
                }
                history = load_from_components(series)
        self.health.set(
            "consumption_history_missing",
            not history,
            "no hours with complete statistics" if not history else "",
        )
        self._history = history
        self._history_time = now
        return history

    # ------------------------------------------------------------------ plan

    def battery_params(self, capacity: float, min_soc: float) -> BatteryParams:
        opts = self.options
        usable = capacity * (100 - min_soc) / 100
        max_soc = float(self.settings[SET_MAX_CHARGE_SOC])
        charge_limit = None if max_soc >= 100 else max(0.0, capacity * (max_soc - min_soc) / 100)
        eff = float(opts[CONF_EFFICIENCY])
        return BatteryParams(
            capacity=usable,
            max_power=float(opts[CONF_MAX_POWER]),
            charge_power=float(opts[CONF_CHARGE_POWER]),
            eff_charge=eff,
            eff_discharge=eff,
            feed_in_price=float(opts[CONF_FEED_IN_PRICE]),
            wear_cost=float(opts[CONF_WEAR_COST]),
            min_benefit=float(self.settings[SET_MIN_BENEFIT]),
            charge_limit=charge_limit,
        )

    async def _async_update_data(self) -> PlanData:
        now = dt_util.now()
        prices, cached = await self._get_prices(now)
        self.health.set("prices_missing", False)
        pv = self._get_pv(now)
        soc_percent = self._get_soc(now)
        min_soc, min_soc_source = self._get_reserve()
        history = await self._get_history(now)

        capacity = float(self.options[CONF_CAPACITY])
        params = self.battery_params(capacity, min_soc)
        soc0 = capacity * max(0.0, soc_percent - min_soc) / 100
        model = ConsumptionModel(history, now, dt_util.get_default_time_zone())
        slots = build_slots(now, prices, pv, model)
        if not slots:
            self.health.set("prices_missing", True, "no price for the current slot")
            raise UpdateFailed("No prices for the current time")

        horizon_end = slots[-1].start + SLOT
        pv_ok = self._check_pv(pv, horizon_end)
        tail = tail_forecast(horizon_end, pv, model) if pv_ok else None
        limits = Limits(
            max_grid_charge=float(self.settings[SET_MAX_GRID_CHARGE]),
            max_hold_hours=float(self.settings[SET_MAX_HOLD_HOURS]),
            window_hours=SUMMARY_HOURS,
        )
        n = len(slots)
        if pv_ok:
            # Both strategies, so the dashboard can compare them.
            plans = await self.hass.async_add_executor_job(
                lambda: {
                    OVERRIDE_AUTO: make_plan(slots, soc0, params, tail, limits),
                    OVERRIDE_AUTO_HOLD: make_plan(
                        slots, soc0, params, tail, limits, [NO_GRID_CHARGE] * n
                    ),
                }
            )
        else:
            only = await self.hass.async_add_executor_job(
                make_plan, slots, soc0, params, tail, limits, [NORMAL_ONLY] * n
            )
            plans = {OVERRIDE_AUTO: only, OVERRIDE_AUTO_HOLD: only}
        plan = plans[OVERRIDE_AUTO_HOLD if self.hold_only else OVERRIDE_AUTO]
        _LOGGER.debug(
            "Plan with %d slots, now %s, savings %.2f EUR, pv_ok %s",
            len(plan.slots), plan.current_mode.value, plan.savings, pv_ok,
        )
        return PlanData(
            plan, now, soc_percent, capacity, min_soc, min_soc_source,
            pv_ok=pv_ok, prices_cached=cached, history_hours=len(history), tail=tail,
            hold_only=self.hold_only,
            alternatives=plans,
        )
