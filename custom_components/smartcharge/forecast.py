"""Turn raw price, PV and consumption data into 15-minute planner slots.

Pure Python without Home Assistant imports. All slot arithmetic is done in
UTC, so days with a daylight-saving change have 92 or 100 slots; local time
is only used to look up the consumption profile.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta, tzinfo
from statistics import median

from .planner import Slot, Tail

SLOT = timedelta(minutes=15)
PV_PERIOD = timedelta(minutes=30)
MAX_HOURLY_KWH = 20.0  # larger hourly changes are counter glitches


def floor_slot(t: datetime) -> datetime:
    t = t.astimezone(UTC)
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


def pv_energy(pv: list[tuple[datetime, float]], start: datetime, end: datetime) -> float:
    """PV energy in kWh between start and end.

    pv holds (period_start, average kW) of 30-minute periods (Solcast).
    """
    total = 0.0
    for p_start, kw in pv:
        overlap = (min(end, p_start + PV_PERIOD) - max(start, p_start)).total_seconds()
        if overlap > 0:
            total += kw * overlap / 3600
    return total


def pv_covered_until(pv: list[tuple[datetime, float]]) -> datetime | None:
    return max(p for p, _ in pv) + PV_PERIOD if pv else None


def load_from_components(
    series: dict[str, dict[datetime, float]],
) -> list[tuple[datetime, float]]:
    """Hourly house consumption from energy counter changes.

    series maps "grid_import", "grid_export", "pv", "battery_charge" and
    "battery_discharge" to {hour start: kWh change}. Consumption =
    import - export + pv - battery charge + battery discharge. Hours where a
    component is missing or a change is negative or implausibly large
    (counter reset) are skipped.
    """
    keys = ("grid_import", "grid_export", "pv", "battery_charge", "battery_discharge")
    hours = set.intersection(*(set(series.get(k, {})) for k in keys))
    out = []
    for hour in sorted(hours):
        v = {k: series[k][hour] for k in keys}
        if any(x is None or x < 0 or x > MAX_HOURLY_KWH for x in v.values()):
            continue
        load = (
            v["grid_import"] - v["grid_export"] + v["pv"]
            - v["battery_charge"] + v["battery_discharge"]
        )
        if -0.05 <= load <= MAX_HOURLY_KWH:
            out.append((hour, max(0.0, load)))
    return out


class ConsumptionModel:
    """Expected consumption per hour from the hourly history.

    For a future hour the forecast mixes
      * the median of the same weekday and hour over the history, and
      * the median of the same hour over the last days,
    and falls back to the overall median, or to base_load without history.
    Medians keep single unusual days (guests, sauna) from skewing it.
    """

    def __init__(
        self,
        history: list[tuple[datetime, float]],
        now: datetime,
        tz: tzinfo,
        base_load: float = 0.4,
        recent_days: int = 7,
        weight_weekday: float = 0.5,
    ) -> None:
        # history: (hour start, kWh in that hour), any timezone
        self.tz = tz
        self.base_load = base_load
        self.weight_weekday = weight_weekday
        self.hours = len(history)
        by_weekday_hour: dict[tuple[int, int], list[float]] = defaultdict(list)
        by_hour: dict[int, list[float]] = defaultdict(list)
        recent_start = now - timedelta(days=recent_days)
        values = []
        for start, kwh in history:
            if kwh < 0:
                continue
            local = start.astimezone(tz)
            values.append(kwh)
            by_weekday_hour[(local.weekday(), local.hour)].append(kwh)
            if start >= recent_start:
                by_hour[local.hour].append(kwh)
        self.overall = median(values) if values else base_load
        self.weekday_hour = {k: median(v) for k, v in by_weekday_hour.items()}
        self.hour = {k: median(v) for k, v in by_hour.items()}

    def kw(self, t: datetime) -> float:
        """Expected average power in kW for the hour containing t."""
        local = t.astimezone(self.tz)
        wh = self.weekday_hour.get((local.weekday(), local.hour))
        h = self.hour.get(local.hour)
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
    now = now.astimezone(UTC)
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


def tail_forecast(
    end: datetime,
    pv: list[tuple[datetime, float]],
    consumption: ConsumptionModel,
    max_hours: float = 30,
) -> Tail | None:
    """Energy balance after the end of the horizon.

    deficit: kWh the house draws until PV covers the load again.
    refill:  kWh PV surplus after that, until the surplus ends.
    None if the PV forecast does not reach beyond the end of the horizon.
    """
    covered = pv_covered_until(pv)
    if covered is None or covered <= end:
        return None
    deficit = refill = 0.0
    phase = "deficit"
    t = end.astimezone(UTC)
    stop = min(covered, t + timedelta(hours=max_hours))
    while t < stop:
        net = pv_energy(pv, t, t + SLOT) - consumption.kw(t) * 0.25
        if phase == "deficit":
            if net >= 0:
                phase = "refill"
            else:
                deficit -= net
        if phase == "refill":
            if net < 0:
                break
            refill += net
        t += SLOT
    else:
        if phase == "deficit":
            # The forecast ended before PV covered the load: unknown refill.
            return None
    return Tail(deficit=deficit, refill=refill)
