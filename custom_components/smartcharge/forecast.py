"""Turn raw price, PV and consumption data into 15-minute planner slots.

Pure Python without Home Assistant imports.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from statistics import mean

from .planner import Slot

SLOT = timedelta(minutes=15)


def floor_slot(t: datetime) -> datetime:
    return t.replace(minute=t.minute - t.minute % 15, second=0, microsecond=0)


def step_lookup(
    points: list[tuple[datetime, float]], t: datetime, max_len: timedelta
) -> float | None:
    """Value of the last point starting at or before t, if it still covers t."""
    found = None
    for start, value in points:  # points are sorted by start
        if start <= t:
            found = (start, value)
        else:
            break
    if found is None or t - found[0] >= max_len:
        return None
    return found[1]


def price_resolution(prices: list[tuple[datetime, float]]) -> timedelta:
    if len(prices) < 2:
        return timedelta(hours=1)
    return min(b[0] - a[0] for a, b in zip(prices, prices[1:]))


def pv_energy(
    pv: list[tuple[datetime, float]], start: datetime, end: datetime
) -> float:
    """PV energy in kWh between start and end.

    pv holds (period_start, average kW) of 30-minute periods (Solcast).
    """
    total = 0.0
    for p_start, kw in pv:
        p_end = p_start + timedelta(minutes=30)
        overlap = (min(end, p_end) - max(start, p_start)).total_seconds()
        if overlap > 0:
            total += kw * overlap / 3600
    return total


class ConsumptionModel:
    """Expected consumption per hour from the hourly history.

    For a future hour the forecast mixes
      * the mean of the same weekday and hour over the last weeks, and
      * the mean of the same hour over the last days,
    and falls back to the overall mean, or to base_load without history.
    """

    def __init__(
        self,
        history: list[tuple[datetime, float]],
        now: datetime,
        base_load: float = 0.4,
        recent_days: int = 7,
        weight_weekday: float = 0.5,
    ) -> None:
        # history: (hour start in local time, kWh in that hour)
        self.base_load = base_load
        self.weight_weekday = weight_weekday
        by_weekday_hour: dict[tuple[int, int], list[float]] = defaultdict(list)
        by_hour: dict[int, list[float]] = defaultdict(list)
        recent_start = now - timedelta(days=recent_days)
        values = []
        for start, kwh in history:
            if kwh < 0:
                continue
            values.append(kwh)
            by_weekday_hour[(start.weekday(), start.hour)].append(kwh)
            if start >= recent_start:
                by_hour[start.hour].append(kwh)
        self.overall = mean(values) if values else base_load
        self.weekday_hour = {k: mean(v) for k, v in by_weekday_hour.items()}
        self.hour = {k: mean(v) for k, v in by_hour.items()}

    def kw(self, t: datetime) -> float:
        """Expected average power in kW for the hour containing local time t."""
        wh = self.weekday_hour.get((t.weekday(), t.hour))
        h = self.hour.get(t.hour)
        if wh is not None and h is not None:
            return self.weight_weekday * wh + (1 - self.weight_weekday) * h
        if wh is not None:
            return wh
        if h is not None:
            return h
        return self.overall


def build_slots(
    now: datetime,
    prices: list[tuple[datetime, float]],
    pv: list[tuple[datetime, float]],
    consumption: ConsumptionModel,
    max_hours: float = 48,
) -> list[Slot]:
    """Slots from the current 15-minute slot until prices run out.

    All datetimes must be timezone aware. The first slot only covers the time
    from now to the end of the current slot.
    """
    prices = sorted(prices)
    res = price_resolution(prices)
    slots: list[Slot] = []
    t = floor_slot(now)
    end_limit = now + timedelta(hours=max_hours)
    while t < end_limit:
        price = step_lookup(prices, t, res)
        if price is None:
            break
        start = max(t, now)
        end = t + SLOT
        hours = (end - start).total_seconds() / 3600
        if hours > 0:
            slots.append(
                Slot(
                    start=t,
                    hours=hours,
                    price=price,
                    pv=pv_energy(pv, start, end),
                    load=consumption.kw(start) * hours,
                )
            )
        t = end
    return slots
