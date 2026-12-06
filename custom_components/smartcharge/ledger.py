"""What smartCharge actually did: counters, 24 h log and realised savings.

Sampled by the controller every 2 minutes and kept in .storage, so the values
survive a restart of Home Assistant.

Realised savings (an estimate)
------------------------------
Energy smartCharge "shifts" goes into a pool with its cost:
  * forced grid charging: grid kWh x price + wear, deliverable kWh after losses
  * holding: the grid import that replaced the battery, at its price
When the battery later discharges in NORMAL, pooled energy is taken out at the
current price; if the battery is full and PV is exported while the pool is
not empty, that energy is taken out at the feed-in price (held energy pushed
PV into the grid). Realised savings = value taken out - cost of the pool.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .planner import Mode

KEEP = timedelta(hours=48)
SAVE_DELAY = 60  # seconds


@dataclass
class Readings:
    """Instantaneous values at a sample, None when unavailable."""

    grid_import_kw: float | None = None
    grid_export_kw: float | None = None
    charge_kw: float | None = None
    discharge_kw: float | None = None
    soc: float | None = None  # percent
    reserve: float | None = None  # percent
    price: float = 0.0  # EUR/kWh


@dataclass
class Totals:
    grid_charged: float = 0.0  # kWh, grid share of forced charging
    grid_charge_cost: float = 0.0  # EUR (price only)
    charge_hours: float = 0.0
    hold_hours: float = 0.0
    held_energy: float = 0.0  # kWh grid import that replaced the battery in HOLD
    realised_savings: float = 0.0  # EUR, estimate
    pool_kwh: float = 0.0
    pool_cost: float = 0.0
    estimated: bool = False  # True once a value was estimated (sensors missing)


@dataclass
class Window:
    grid_charged: float = 0.0
    grid_charge_cost: float = 0.0
    charge_hours: float = 0.0
    hold_hours: float = 0.0

    @property
    def avg_price(self) -> float | None:
        return self.grid_charge_cost / self.grid_charged if self.grid_charged > 0 else None


@dataclass
class Ledger:
    hass: HomeAssistant
    entry_id: str
    totals: Totals = field(default_factory=Totals)
    log: list[tuple[datetime, float, float, float, float]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._store: Store[dict] = Store(self.hass, 1, f"{DOMAIN}.{self.entry_id}.ledger")

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        if "totals" in data:
            self.totals = Totals(**data["totals"])
        for ts, kwh, eur, ch, hold in data.get("log", []):
            parsed = dt_util.parse_datetime(ts)
            if parsed is not None:
                self.log.append((parsed, kwh, eur, ch, hold))

    def _data(self) -> dict:
        return {
            "totals": asdict(self.totals),
            "log": [
                (ts.isoformat(), round(kwh, 5), round(eur, 5), round(ch, 5), round(hold, 5))
                for ts, kwh, eur, ch, hold in self.log
            ],
        }

    async def async_save(self) -> None:
        await self._store.async_save(self._data())

    async def async_remove(self) -> None:
        await self._store.async_remove()

    def window(self, now: datetime, hours: float = 24) -> Window:
        cutoff = now - timedelta(hours=hours)
        w = Window()
        for ts, kwh, eur, ch, hold in self.log:
            if ts >= cutoff:
                w.grid_charged += kwh
                w.grid_charge_cost += eur
                w.charge_hours += ch
                w.hold_hours += hold
        return w

    def account(
        self,
        now: datetime,
        hours: float,
        mode: Mode | None,
        r: Readings,
        *,
        charge_power: float,
        max_power: float,
        capacity: float,
        efficiency: float,
        wear_cost: float,
        feed_in_price: float,
        full_soc: float,
    ) -> None:
        """Book `hours` since the last sample. mode = mode applied to the inverter."""
        if hours <= 0:
            return
        t = self.totals
        grid_kwh = cost = charge_h = hold_h = 0.0

        if mode is Mode.CHARGE:
            charge_h = hours
            if r.charge_kw is not None and r.grid_import_kw is not None:
                kw = min(r.charge_kw, r.grid_import_kw)
            else:
                t.estimated = True
                kw = 0.0 if (r.soc is not None and r.soc >= full_soc) else charge_power
            grid_kwh = max(0.0, kw) * hours
            cost = grid_kwh * r.price
            t.pool_kwh += grid_kwh * efficiency * efficiency
            t.pool_cost += cost + grid_kwh * wear_cost
        elif mode is Mode.HOLD:
            hold_h = hours
            can_discharge = r.soc is None or r.reserve is None or r.soc > r.reserve + 1
            if r.grid_import_kw is not None and can_discharge:
                held = min(r.grid_import_kw, max_power) * hours
                t.held_energy += held
                t.pool_kwh += held
                t.pool_cost += held * r.price
        else:
            # NORMAL or not controlled: pooled energy is used or pushes PV out.
            out_value = 0.0
            if r.discharge_kw:
                out = min(r.discharge_kw * hours, t.pool_kwh)
                out_value += self._take(out, r.price)
            if r.grid_export_kw and r.soc is not None and r.soc >= full_soc - 1.5:
                out = min(r.grid_export_kw * hours, t.pool_kwh)
                out_value += self._take(out, feed_in_price)
            t.realised_savings += out_value

        # The pool cannot hold more than the usable energy in the battery.
        if r.soc is not None and r.reserve is not None:
            usable = max(0.0, capacity * (r.soc - r.reserve) / 100)
            if t.pool_kwh > usable:
                self._take(t.pool_kwh - usable, None)

        t.grid_charged += grid_kwh
        t.grid_charge_cost += cost
        t.charge_hours += charge_h
        t.hold_hours += hold_h
        if grid_kwh or charge_h or hold_h:
            self.log.append((now, grid_kwh, cost, charge_h, hold_h))
        cutoff = now - KEEP
        self.log = [e for e in self.log if e[0] >= cutoff]
        self._store.async_delay_save(self._data, SAVE_DELAY)

    def _take(self, kwh: float, price: float | None) -> float:
        """Take kWh out of the pool. Returns value minus cost (0 if price None)."""
        t = self.totals
        if kwh <= 0 or t.pool_kwh <= 0:
            return 0.0
        kwh = min(kwh, t.pool_kwh)
        avg = t.pool_cost / t.pool_kwh
        t.pool_kwh -= kwh
        t.pool_cost -= kwh * avg
        if t.pool_kwh < 1e-9:
            t.pool_kwh = t.pool_cost = 0.0
        return 0.0 if price is None else kwh * (price - avg)
