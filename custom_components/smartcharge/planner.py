"""Battery planner: chooses one of three modes per 15-minute slot.

Pure Python without Home Assistant imports, so it can be tested offline.

Modes
-----
NORMAL  the inverter does its own self-consumption optimisation
CHARGE  the battery charges with a fixed power (grid and/or PV)
HOLD    the battery may charge from PV surplus but must not discharge

The planner minimises the electricity cost over the horizon with dynamic
programming over the state of charge (SoC). The value function is stored on a
SoC grid and interpolated linearly, the forward pass simulates the exact SoC.
Afterwards hard limits are enforced and very short mode changes are removed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum


class Mode(str, Enum):
    NORMAL = "normal"
    CHARGE = "charge"
    HOLD = "hold"


ALL_MODES: tuple[Mode, ...] = (Mode.NORMAL, Mode.CHARGE, Mode.HOLD)
NORMAL_ONLY: tuple[Mode, ...] = (Mode.NORMAL,)
NO_GRID_CHARGE: tuple[Mode, ...] = (Mode.NORMAL, Mode.HOLD)


@dataclass
class Slot:
    """Forecast for one slot. Energies in kWh for the whole slot."""

    start: datetime
    hours: float  # slot length in hours (0.25, the first slot may be shorter)
    price: float  # import price in EUR/kWh
    pv: float  # PV production in kWh
    load: float  # house consumption in kWh


@dataclass
class BatteryParams:
    capacity: float  # usable capacity in kWh (between reserve and 100 %)
    max_power: float = 3.3  # kW, charge and discharge limit of the inverter
    charge_power: float = 2.0  # kW, power used in mode CHARGE
    eff_charge: float = 0.93
    eff_discharge: float = 0.93
    feed_in_price: float = 0.11  # EUR/kWh paid for exported energy
    # EUR per kWh charged from the grid in mode CHARGE: the extra cycle
    # smartCharge causes. Cycles from PV happen in NORMAL anyway.
    wear_cost: float = 0.04
    # Safety margin: HOLD and CHARGE must earn at least this much per kWh
    # shifted, otherwise NORMAL is kept. Not part of the reported cost.
    min_benefit: float = 0.02
    # Usable kWh up to which CHARGE may charge (maximum SoC for grid charging).
    charge_limit: float | None = None
    # Price quantile of the horizon used to value energy left at the end.
    terminal_quantile: float = 0.3


@dataclass
class Tail:
    """Forecast after the end of the horizon (from the PV forecast)."""

    deficit: float  # kWh the house needs from the battery until PV covers the load
    refill: float  # kWh PV surplus afterwards that would charge the battery


@dataclass
class Limits:
    """Hard limits within the first window_hours of the plan."""

    max_grid_charge: float | None = None  # kWh charged from the grid
    max_hold_hours: float | None = None  # hours in mode HOLD
    window_hours: float = 24.0
    min_run_slots: int = 2  # shorter HOLD/CHARGE runs are removed if cheap
    smoothing_tolerance: float = 0.02  # EUR a smoothing step may cost


@dataclass
class TerminalValue:
    """Value of the energy left at the end: concave, piecewise linear.

    The first `breakpoint` kWh are worth `high` EUR/kWh, every kWh above that
    only `low` EUR/kWh (it would push tomorrow's PV into the grid).
    """

    high: float
    low: float
    breakpoint: float

    def value(self, soc: float) -> float:
        if soc <= self.breakpoint:
            return soc * self.high
        return self.breakpoint * self.high + (soc - self.breakpoint) * self.low


@dataclass
class SlotResult:
    slot: Slot
    mode: Mode
    soc_start: float  # kWh usable energy
    soc_end: float
    grid_import: float  # kWh
    grid_export: float  # kWh
    battery_charge: float  # kWh into the battery (before losses)
    battery_discharge: float  # kWh out of the battery (after losses)
    cost: float  # EUR

    @property
    def grid_charge(self) -> float:
        """kWh charged from the grid (only in mode CHARGE)."""
        if self.mode is not Mode.CHARGE:
            return 0.0
        return min(self.battery_charge, self.grid_import)


@dataclass
class Plan:
    slots: list[SlotResult] = field(default_factory=list)
    cost: float = 0.0  # EUR for the plan, minus the value of the energy left
    cost_baseline: float = 0.0  # EUR when always NORMAL
    terminal: TerminalValue | None = None
    limits_applied: list[str] = field(default_factory=list)
    smoothed: int = 0  # number of smoothing changes

    @property
    def savings(self) -> float:
        return self.cost_baseline - self.cost

    @property
    def current_mode(self) -> Mode:
        return self.slots[0].mode if self.slots else Mode.NORMAL


# Tiny cost added to non-NORMAL modes, so NORMAL wins on ties even when
# min_benefit is 0.
_TIE_BREAK = 1e-4


def simulate_slot(
    soc: float, mode: Mode, slot: Slot, p: BatteryParams
) -> tuple[float, float, float, float, float, float]:
    """Simulate one slot.

    Returns (soc_end, grid_import, grid_export, charge_in, discharge_out, cost).
    """
    h = slot.hours
    room = max(0.0, p.capacity - soc)  # kWh the battery can still store
    net = slot.pv - slot.load  # surplus (>0) or deficit (<0)
    charge_in = 0.0
    discharge_out = 0.0

    if mode is Mode.CHARGE:
        # Both power limits are set to -charge_power: the battery takes exactly
        # this power (or less when full), the rest comes from PV or grid.
        limit = p.capacity if p.charge_limit is None else min(p.capacity, p.charge_limit)
        charge_in = min(p.charge_power * h, max(0.0, limit - soc) / p.eff_charge)
        balance = slot.load + charge_in - slot.pv
    elif net >= 0:
        # NORMAL and HOLD behave the same with PV surplus: store it.
        charge_in = min(net, p.max_power * h, room / p.eff_charge)
        balance = -(net - charge_in)
    elif mode is Mode.NORMAL:
        discharge_out = min(-net, p.max_power * h, soc * p.eff_discharge)
        balance = -net - discharge_out
    else:  # HOLD with deficit: grid covers it
        balance = -net

    grid_import = max(0.0, balance)
    grid_export = max(0.0, -balance)
    soc_end = soc + charge_in * p.eff_charge - discharge_out / p.eff_discharge
    soc_end = min(max(soc_end, 0.0), p.capacity)
    cost = grid_import * slot.price - grid_export * p.feed_in_price
    if mode is Mode.CHARGE:
        cost += min(charge_in, grid_import) * p.wear_cost
    return soc_end, grid_import, grid_export, charge_in, discharge_out, cost


_NO_CHARGE = 1e-6  # kWh: CHARGE storing less than this is not considered


def penalty(soc: float, mode: Mode, slot: Slot, p: BatteryParams, res: tuple) -> float:
    """Decision penalty for leaving NORMAL (safety margin, not real money)."""
    if mode is Mode.NORMAL:
        return 0.0
    # Both HOLD and CHARGE stop the discharge NORMAL would have done.
    deficit = max(0.0, slot.load - slot.pv)
    shifted = min(deficit, p.max_power * slot.hours, soc * p.eff_discharge)
    if mode is Mode.CHARGE:
        shifted += min(res[3], res[1])  # plus the grid share of the charged energy
    return _TIE_BREAK + p.min_benefit * shifted


def _quantile(values: list[float], q: float) -> float:
    s = sorted(values)
    if not s:
        return 0.0
    idx = min(len(s) - 1, max(0, round(q * (len(s) - 1))))
    return s[idx]


def terminal_value(slots: list[Slot], p: BatteryParams, tail: Tail | None) -> TerminalValue:
    """Value of energy left at the end of the horizon.

    Without a tail forecast every kWh is worth the reference price. With it,
    only the energy needed until PV covers the load, plus what tomorrow's PV
    surplus cannot refill, keeps that value; the rest is worth the feed-in.
    """
    ref = _quantile([s.price for s in slots], p.terminal_quantile)
    high = max(p.feed_in_price, ref * p.eff_discharge)
    low = min(high, p.feed_in_price)
    if tail is None:
        return TerminalValue(high, low, p.capacity)
    needed = tail.deficit / p.eff_discharge
    not_refilled = max(0.0, p.capacity - tail.refill * p.eff_charge)
    return TerminalValue(high, low, min(p.capacity, needed + not_refilled))


def _interp(values: list[float], step: float, soc: float) -> float:
    x = soc / step
    i = int(x)
    if i >= len(values) - 1:
        return values[-1]
    frac = x - i
    return values[i] + (values[i + 1] - values[i]) * frac


def _dp(
    slots: list[Slot],
    soc0: float,
    p: BatteryParams,
    allowed: list[tuple[Mode, ...]],
    term: TerminalValue,
    grid_step: float,
) -> list[Mode]:
    """Optimal modes per slot (dynamic programming)."""
    n_grid = max(2, int(round(p.capacity / grid_step)) + 1)
    step = p.capacity / (n_grid - 1)
    grid = [i * step for i in range(n_grid)]

    value_next = [-term.value(s) for s in grid]
    values: list[list[float]] = [value_next]
    for t in range(len(slots) - 1, -1, -1):
        slot, modes = slots[t], allowed[t]
        value_now = []
        for soc in grid:
            best = float("inf")
            for mode in modes:
                res = simulate_slot(soc, mode, slot, p)
                if mode is Mode.CHARGE and res[3] <= _NO_CHARGE:
                    continue  # battery full or at the limit: that would be a HOLD
                total = res[5] + penalty(soc, mode, slot, p, res)
                total += _interp(value_next, step, res[0])
                if total < best:
                    best = total
            value_now.append(best)
        values.append(value_now)
        value_next = value_now
    values.reverse()  # values[t] belongs to slot t, values[len] is the end

    chosen = []
    soc = min(max(soc0, 0.0), p.capacity)
    for t, slot in enumerate(slots):
        best = None
        for mode in allowed[t]:
            res = simulate_slot(soc, mode, slot, p)
            if mode is Mode.CHARGE and res[3] <= _NO_CHARGE:
                continue
            score = res[5] + penalty(soc, mode, slot, p, res)
            score += _interp(values[t + 1], step, res[0])
            if best is None or score < best[0]:
                best = (score, mode, res[0])
        mode = best[1]
        if mode is not Mode.CHARGE and slot.pv >= slot.load and Mode.HOLD in allowed[t] and Mode.NORMAL in allowed[t]:
            mode = _surplus_mode(slot, p, values[t + 1], step, best[2])
        chosen.append(mode)
        soc = best[2]
    return chosen


def _surplus_mode(slot: Slot, p: BatteryParams, value_next: list[float], step: float, soc: float) -> Mode:
    """NORMAL or HOLD for a slot whose average PV covers the load.

    On average both modes do the same (the surplus charges the battery), but
    short load peaks inside the slot come from the battery in NORMAL and from
    the grid in HOLD. Hold if a stored kWh is worth more later than the grid
    price now (plus the safety margin). The size of the peaks does not matter
    for this decision, only the comparison per kWh.
    """
    hi = min(soc + step, p.capacity)
    lo = max(0.0, hi - step)
    if hi - lo <= 0:
        return Mode.NORMAL
    # Cost-to-go falls as the stored energy rises: EUR per kWh in the battery.
    worth_stored = (_interp(value_next, step, lo) - _interp(value_next, step, hi)) / (hi - lo)
    # A peak of x kWh taken from the battery removes x / eff_discharge stored.
    if worth_stored / p.eff_discharge > slot.price + p.min_benefit:
        return Mode.HOLD
    return Mode.NORMAL


def simulate_modes(
    slots: list[Slot], soc0: float, p: BatteryParams, modes: list[Mode], term: TerminalValue
) -> Plan:
    """Simulate fixed modes and return the plan with its cost."""
    plan = Plan(terminal=term)
    soc = min(max(soc0, 0.0), p.capacity)
    total = 0.0
    for slot, mode in zip(slots, modes):
        soc_end, imp, exp, ch, dis, cost = simulate_slot(soc, mode, slot, p)
        plan.slots.append(SlotResult(slot, mode, soc, soc_end, imp, exp, ch, dis, cost))
        total += cost
        soc = soc_end
    plan.cost = total - term.value(soc)
    return plan


def _window(slots: list[Slot], hours: float) -> int:
    """Number of slots within the first `hours` of the plan."""
    if not slots:
        return 0
    end = slots[0].start + timedelta(hours=hours)
    return sum(1 for s in slots if s.start < end)


def _enforce_limits(
    plan: Plan, allowed: list[tuple[Mode, ...]], limits: Limits
) -> tuple[list[tuple[Mode, ...]], list[str]]:
    """Restrict allowed modes so the plan stays within the limits.

    Keeps CHARGE in the cheapest planned charge slots until the grid charge
    budget is used, and HOLD in the cheapest planned hold slots until the hold
    budget is used. All other slots of the window lose that mode.
    """
    n = _window([r.slot for r in plan.slots], limits.window_hours)
    rows = plan.slots[:n]
    allowed = list(allowed)
    applied = []

    def restrict(mode: Mode, keep: set[int]) -> None:
        for i in range(n):
            if i not in keep and mode in allowed[i]:
                allowed[i] = tuple(m for m in allowed[i] if m is not mode)

    if limits.max_grid_charge is not None:
        planned = [(r.slot.price, i, r.grid_charge) for i, r in enumerate(rows) if r.mode is Mode.CHARGE]
        if sum(x[2] for x in planned) > limits.max_grid_charge + 1e-6:
            keep, used = set(), 0.0
            for _, i, kwh in sorted(planned):
                if used + kwh > limits.max_grid_charge + 1e-6:
                    break
                keep.add(i)
                used += kwh
            restrict(Mode.CHARGE, keep)
            applied.append("max_grid_charge")

    if limits.max_hold_hours is not None:
        planned = [(r.slot.price, i, r.slot.hours) for i, r in enumerate(rows) if r.mode is Mode.HOLD]
        if sum(x[2] for x in planned) > limits.max_hold_hours + 1e-6:
            keep, used = set(), 0.0
            for _, i, hours in sorted(planned):
                if used + hours > limits.max_hold_hours + 1e-6:
                    break
                keep.add(i)
                used += hours
            restrict(Mode.HOLD, keep)
            applied.append("max_hold_hours")
    return allowed, applied


def _runs(modes: list[Mode]) -> list[tuple[int, int, Mode]]:
    """(start, end exclusive, mode) of consecutive equal modes."""
    runs = []
    start = 0
    for i in range(1, len(modes) + 1):
        if i == len(modes) or modes[i] is not modes[start]:
            runs.append((start, i, modes[start]))
            start = i
    return runs


def _smooth(
    slots: list[Slot],
    soc0: float,
    p: BatteryParams,
    modes: list[Mode],
    allowed: list[tuple[Mode, ...]],
    term: TerminalValue,
    limits: Limits,
) -> tuple[list[Mode], int]:
    """Remove HOLD/CHARGE runs and NORMAL gaps shorter than min_run_slots.

    A change is kept only if it raises the plan cost by at most
    smoothing_tolerance. Runs touching the end of the plan are left alone.
    """
    changes = 0
    cost = simulate_modes(slots, soc0, p, modes, term).cost
    rejected: set[tuple[int, int, Mode]] = set()
    for _ in range(len(modes)):
        changed = False
        runs = _runs(modes)
        for k, (start, end, mode) in enumerate(runs):
            if end - start >= limits.min_run_slots or end == len(modes):
                continue
            if mode is not Mode.NORMAL:
                candidate = Mode.NORMAL  # drop a short HOLD/CHARGE run
            elif 0 < k < len(runs) - 1 and runs[k - 1][2] is runs[k + 1][2]:
                candidate = runs[k - 1][2]  # fill a short NORMAL gap
            else:
                continue
            if (start, end, candidate) in rejected:
                continue
            if any(candidate not in allowed[i] for i in range(start, end)):
                continue
            trial = modes[:start] + [candidate] * (end - start) + modes[end:]
            trial_cost = simulate_modes(slots, soc0, p, trial, term).cost
            if trial_cost - cost <= limits.smoothing_tolerance:
                modes, cost = trial, trial_cost
                changes += 1
                changed = True
                break
            rejected.add((start, end, candidate))
        if not changed:
            break
    return modes, changes


def make_plan(
    slots: list[Slot],
    soc0: float,
    p: BatteryParams,
    tail: Tail | None = None,
    limits: Limits | None = None,
    allowed: list[tuple[Mode, ...]] | None = None,
    grid_step: float = 0.05,
) -> Plan:
    """Plan the modes for all slots, starting with soc0 kWh usable energy."""
    if not slots or p.capacity <= 0:
        return Plan()
    limits = limits or Limits()
    allowed = list(allowed) if allowed else [ALL_MODES] * len(slots)
    term = terminal_value(slots, p, tail)

    modes = _dp(slots, soc0, p, allowed, term, grid_step)
    plan = simulate_modes(slots, soc0, p, modes, term)
    applied: list[str] = []
    for _ in range(3):  # restricting one mode can push the other over its limit
        allowed, new = _enforce_limits(plan, allowed, limits)
        if not new:
            break
        applied += [a for a in new if a not in applied]
        modes = _dp(slots, soc0, p, allowed, term, grid_step)
        plan = simulate_modes(slots, soc0, p, modes, term)
    modes, changes = _smooth(slots, soc0, p, modes, allowed, term, limits)

    plan = simulate_modes(slots, soc0, p, modes, term)
    baseline = simulate_modes(slots, soc0, p, [Mode.NORMAL] * len(slots), term)
    if plan.cost > baseline.cost:
        plan = baseline  # smoothing must never make the plan worse than doing nothing
    plan.limits_applied = applied
    plan.smoothed = changes
    plan.cost_baseline = baseline.cost
    return plan
