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
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum


class Mode(str, Enum):
    NORMAL = "normal"
    CHARGE = "charge"
    HOLD = "hold"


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
    capacity: float  # usable capacity in kWh (between min SoC and 100 %)
    max_power: float = 3.3  # kW, charge and discharge limit of the inverter
    charge_power: float = 2.0  # kW, power used in mode CHARGE
    eff_charge: float = 0.93
    eff_discharge: float = 0.93
    feed_in_price: float = 0.08  # EUR/kWh paid for exported energy
    # EUR per kWh charged in mode CHARGE: the extra cycle smartCharge causes.
    # Cycles from PV happen in NORMAL anyway and are not counted.
    wear_cost: float = 0.04
    # Safety margin: HOLD and CHARGE must earn at least this much per kWh
    # shifted, otherwise NORMAL is kept. Not part of the reported cost.
    min_benefit: float = 0.02
    # Value of energy left in the battery at the end of the horizon is the
    # price at this quantile of the horizon prices (times discharge efficiency).
    terminal_quantile: float = 0.3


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


@dataclass
class Plan:
    slots: list[SlotResult] = field(default_factory=list)
    cost: float = 0.0  # EUR for the plan, including terminal value
    cost_baseline: float = 0.0  # EUR when always NORMAL
    terminal_value: float = 0.0  # EUR/kWh used for the energy at the end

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
        charge_in = min(p.charge_power * h, room / p.eff_charge)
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
        cost += charge_in * p.wear_cost
    return soc_end, grid_import, grid_export, charge_in, discharge_out, cost


def penalty(soc: float, mode: Mode, slot: Slot, p: BatteryParams) -> float:
    """Decision penalty for leaving NORMAL (safety margin, not real money)."""
    if mode is Mode.NORMAL:
        return 0.0
    if mode is Mode.CHARGE:
        shifted = min(p.charge_power * slot.hours, max(0.0, p.capacity - soc) / p.eff_charge)
    else:  # HOLD: the energy NORMAL would have taken from the battery
        deficit = max(0.0, slot.load - slot.pv)
        shifted = min(deficit, p.max_power * slot.hours, soc * p.eff_discharge)
    return _TIE_BREAK + p.min_benefit * shifted


def _quantile(values: list[float], q: float) -> float:
    s = sorted(values)
    if not s:
        return 0.0
    idx = min(len(s) - 1, max(0, round(q * (len(s) - 1))))
    return s[idx]


def terminal_value(slots: list[Slot], p: BatteryParams) -> float:
    """EUR per kWh stored at the end of the horizon."""
    price = _quantile([s.price for s in slots], p.terminal_quantile)
    return max(p.feed_in_price, price * p.eff_discharge)


def _interp(values: list[float], step: float, soc: float) -> float:
    x = soc / step
    i = int(x)
    if i >= len(values) - 1:
        return values[-1]
    frac = x - i
    return values[i] + (values[i + 1] - values[i]) * frac


def _run(
    slots: list[Slot],
    soc0: float,
    p: BatteryParams,
    modes: tuple[Mode, ...],
    v_end: float,
    grid_step: float,
) -> Plan:
    n_grid = max(2, int(round(p.capacity / grid_step)) + 1)
    step = p.capacity / (n_grid - 1)
    grid = [i * step for i in range(n_grid)]

    # Backward pass: value[t][i] = minimal cost from slot t on with SoC grid[i].
    value_next = [-s * v_end for s in grid]
    values: list[list[float]] = [value_next]
    for slot in reversed(slots):
        value_now = []
        for soc in grid:
            best = float("inf")
            for mode in modes:
                soc_end, *_, cost = simulate_slot(soc, mode, slot, p)
                total = cost + penalty(soc, mode, slot, p)
                total += _interp(value_next, step, soc_end)
                if total < best:
                    best = total
            value_now.append(best)
        values.append(value_now)
        value_next = value_now
    values.reverse()  # values[t] belongs to slot t, values[len] is the end

    # Forward pass with the exact SoC.
    plan = Plan(terminal_value=v_end)
    soc = min(max(soc0, 0.0), p.capacity)
    total = 0.0
    for t, slot in enumerate(slots):
        best = None
        for mode in modes:
            res = simulate_slot(soc, mode, slot, p)
            score = res[5] + penalty(soc, mode, slot, p)
            score += _interp(values[t + 1], step, res[0])
            if best is None or score < best[0]:
                best = (score, mode, res)
        _, mode, (soc_end, imp, exp, ch, dis, cost) = best
        plan.slots.append(
            SlotResult(slot, mode, soc, soc_end, imp, exp, ch, dis, cost)
        )
        total += cost
        soc = soc_end
    plan.cost = total - soc * v_end
    return plan


def make_plan(
    slots: list[Slot],
    soc0: float,
    p: BatteryParams,
    grid_step: float = 0.05,
) -> Plan:
    """Plan the modes for all slots, starting with soc0 kWh usable energy."""
    if not slots or p.capacity <= 0:
        return Plan()
    v_end = terminal_value(slots, p)
    plan = _run(slots, soc0, p, tuple(Mode), v_end, grid_step)
    baseline = _run(slots, soc0, p, (Mode.NORMAL,), v_end, grid_step)
    plan.cost_baseline = baseline.cost
    return plan
