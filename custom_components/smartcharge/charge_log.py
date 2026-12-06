"""Log of the energy charged while smartCharge forced mode CHARGE.

Kept in .storage so the 24 h totals survive a restart of Home Assistant.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

KEEP = timedelta(hours=48)
SAVE_DELAY = 60  # seconds


@dataclass
class ChargeTotals:
    energy: float  # kWh
    cost: float  # EUR
    minutes: float

    @property
    def avg_price(self) -> float | None:
        return self.cost / self.energy if self.energy > 0 else None


class ChargeLog:
    """Entries of (end time, kWh, EUR, minutes) for each accounted interval."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store: Store[dict] = Store(hass, 1, f"{DOMAIN}.{entry_id}.charge_log")
        self.entries: list[tuple[datetime, float, float, float]] = []

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        for ts, kwh, eur, minutes in data.get("entries", []):
            parsed = dt_util.parse_datetime(ts)
            if parsed is not None:
                self.entries.append((parsed, kwh, eur, minutes))

    def _data(self) -> dict:
        return {
            "entries": [
                (ts.isoformat(), round(kwh, 5), round(eur, 5), round(minutes, 3))
                for ts, kwh, eur, minutes in self.entries
            ]
        }

    def add(self, now: datetime, kwh: float, eur: float, minutes: float) -> None:
        self.entries.append((now, kwh, eur, minutes))
        cutoff = now - KEEP
        self.entries = [e for e in self.entries if e[0] >= cutoff]
        self._store.async_delay_save(self._data, SAVE_DELAY)

    async def async_save(self) -> None:
        await self._store.async_save(self._data())

    def totals(self, now: datetime, hours: float = 24) -> ChargeTotals:
        cutoff = now - timedelta(hours=hours)
        kwh = eur = minutes = 0.0
        for ts, e_kwh, e_eur, e_min in self.entries:
            if ts >= cutoff:
                kwh += e_kwh
                eur += e_eur
                minutes += e_min
        return ChargeTotals(kwh, eur, minutes)
