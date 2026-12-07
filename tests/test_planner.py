from datetime import datetime, timedelta, timezone

from custom_components.smartcharge.controller import int32_words, power_window
from custom_components.smartcharge.forecast import (
    ConsumptionModel,
    build_slots,
    load_from_components,
    tail_forecast,
)
from zoneinfo import ZoneInfo

from custom_components.smartcharge.planner import (
    NO_GRID_CHARGE,
    NORMAL_ONLY,
    BatteryParams,
    Limits,
    Mode,
    Slot,
    Tail,
    make_plan,
    simulate_slot,
)

T0 = datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc)


def slots(prices, pv=None, load=0.5):
    """One slot per entry of prices (EUR/kWh), pv/load in kW."""
    pv = pv or [0.0] * len(prices)
    return [
        Slot(T0 + timedelta(minutes=15 * i), 0.25, p, pv[i] * 0.25, load * 0.25)
        for i, p in enumerate(prices)
    ]


PARAMS = BatteryParams(capacity=10, feed_in_price=0.08, wear_cost=0.02)


def modes(plan):
    return [r.mode for r in plan.slots]


def test_flat_price_never_charges_from_grid():
    plan = make_plan(slots([0.30] * 96), soc0=5, p=PARAMS)
    assert set(modes(plan)) == {Mode.NORMAL}
    assert abs(plan.savings) < 1e-6


def test_cheap_night_expensive_day_charges_in_the_cheap_window():
    prices = [0.20] * 16 + [0.45] * 64 + [0.30] * 16  # 4 h cheap, 16 h expensive
    plan = make_plan(slots(prices, load=0.6), soc0=0, p=PARAMS)
    m = modes(plan)
    assert Mode.CHARGE in m[:16]
    assert Mode.CHARGE not in m[16:]
    assert plan.savings > 0.5


def test_full_battery_in_cheap_time_holds():
    # Battery holds enough for the expensive evening: don't use it while cheap.
    prices = [0.20] * 16 + [0.50] * 24  # evening needs 6 kWh, 8 kWh stored
    plan = make_plan(slots(prices, load=1.0), soc0=8, p=PARAMS)
    m = modes(plan)
    assert Mode.CHARGE not in m
    assert m[:16].count(Mode.HOLD) >= 10  # only the surplus is used while cheap
    assert all(x is Mode.NORMAL for x in m[16:])
    assert plan.slots[-1].soc_end < 1.0  # stored energy went into the evening


def test_pv_surplus_ahead_prevents_grid_charging():
    # Cheap now, expensive later, but tomorrow's sun fills the battery anyway.
    prices = [0.25] * 16 + [0.40] * 80
    pv = [0.0] * 16 + [4.0] * 80
    plan = make_plan(slots(prices, pv=pv, load=0.5), soc0=2, p=PARAMS)
    assert Mode.CHARGE not in modes(plan)


def test_never_worse_than_baseline():
    import random

    rnd = random.Random(1)
    for _ in range(5):
        prices = [rnd.uniform(0.15, 0.6) for _ in range(96)]
        pv = [max(0.0, rnd.gauss(1, 1.5)) for _ in range(96)]
        plan = make_plan(slots(prices, pv=pv, load=0.7), soc0=rnd.uniform(0, 10), p=PARAMS)
        assert plan.savings >= -1e-3
        for r in plan.slots:
            assert -1e-9 <= r.soc_end <= PARAMS.capacity + 1e-9
            energy_in = r.slot.pv + r.grid_import + r.battery_discharge
            energy_out = r.slot.load + r.grid_export + r.battery_charge
            assert abs(energy_in - energy_out) < 1e-9


def test_build_slots_hourly_prices_and_partial_first_slot():
    now = datetime(2026, 12, 7, 10, 7, tzinfo=timezone.utc)
    prices = [(datetime(2026, 12, 7, h, tzinfo=timezone.utc), 0.2 + h / 100) for h in range(24)]
    pv = [(datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc), 2.0)]  # 30 min at 2 kW
    model = ConsumptionModel([], now, timezone.utc, base_load=0.4)
    s = build_slots(now, prices, pv, model)
    assert s[0].start == datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
    assert abs(s[0].hours - 8 / 60) < 1e-9
    assert s[0].price == s[3].price == prices[10][1] and s[4].price == prices[11][1]
    assert abs(s[0].pv - 2.0 * 8 / 60) < 1e-9
    assert abs(s[1].pv - 0.5) < 1e-9 and s[2].pv == 0
    assert s[-1].start == datetime(2026, 12, 7, 23, 45, tzinfo=timezone.utc)  # prices end


def test_consumption_model_mixes_weekday_and_recent():
    now = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)  # Monday
    hist = []
    for d in range(1, 29):
        day = now - timedelta(days=d)
        for h in range(24):
            kwh = 1.0 if day.weekday() == 0 else 0.5
            hist.append((day.replace(hour=h), kwh))
    m = ConsumptionModel(hist, now, timezone.utc)
    monday_14 = now.replace(hour=14)
    # weekday median 1.0, last 7 days at 14:00: median(1.0, 6x0.5) = 0.5
    assert abs(m.kw(monday_14) - (0.5 * 1.0 + 0.5 * 0.5)) < 1e-9


def test_register_encoding_matches_the_ha_scripts():
    assert int32_words(-10000) == [65535, 55536]
    assert int32_words(10000) == [0, 10000]
    assert int32_words(-1500) == [65535, 64036]
    # Percent of the nominal power (FIX2): measured 660 W for -2000 at 3.3 kW.
    assert power_window(Mode.NORMAL, 2.0, 3.3) == (10000, -10000)
    assert power_window(Mode.CHARGE, 2.0, 3.3) == (-6061, -6061)
    assert power_window(Mode.CHARGE, 5.0, 3.3) == (-10000, -10000)
    assert power_window(Mode.HOLD, 2.0, 3.3) == (0, -10000)


def spring_slots():
    """18:00 to 24:00 next day: moderate night prices, strong sun tomorrow."""
    import math

    out = []
    for i in range(120):
        h = (18 + i / 4) % 24
        if 18 <= h < 22:
            price = 0.34
        elif h >= 22 or h < 6:
            price = 0.27
        elif h < 10:
            price = 0.31
        elif h < 16:
            price = 0.22
        else:
            price = 0.33
        pv = max(0.0, 7 * math.sin(math.pi * (h - 6.5) / 13)) if 6.5 < h < 19.5 else 0.0
        load = 0.8 if 18 <= h < 23 else 0.35 if h < 6 or h >= 23 else 0.5
        out.append(Slot(T0 + timedelta(minutes=15 * i), 0.25, price, pv * 0.25, load * 0.25))
    return out


def test_spring_no_needless_hold():
    # The sun refills the battery tomorrow: holding overnight only exports PV.
    p = BatteryParams(capacity=12, feed_in_price=0.08, wear_cost=0.20)
    plan = make_plan(spring_slots(), soc0=6, p=p)
    assert Mode.HOLD not in modes(plan)
    assert Mode.CHARGE not in modes(plan)


def test_min_benefit_suppresses_small_gains():
    # Night 0.20, evening 0.24: holding pays only ~0.04/kWh minus losses.
    prices = [0.20] * 16 + [0.24] * 24
    cautious = BatteryParams(capacity=10, wear_cost=0.02, min_benefit=0.05)
    eager = BatteryParams(capacity=10, wear_cost=0.02, min_benefit=0.0)
    assert Mode.HOLD not in modes(make_plan(slots(prices, load=1.0), soc0=8, p=cautious))
    assert Mode.HOLD in modes(make_plan(slots(prices, load=1.0), soc0=8, p=eager))


def test_afternoon_dip_no_hold_when_tomorrow_is_sunny():
    # Plan ends at midnight (no prices for tomorrow yet). A dip in the afternoon
    # would tempt a hold, but tomorrow's sun refills the battery anyway.
    prices = [0.30] * 20 + [0.20] * 16 + [0.30] * 24  # 09:00 .. 24:00
    s = slots(prices, load=0.5)
    p = BatteryParams(capacity=12, feed_in_price=0.11, wear_cost=0.2)
    sunny = Tail(deficit=3.0, refill=20.0)  # 3 kWh overnight, then plenty of sun
    # Full battery: 7.5 kWh used until midnight, 3 kWh overnight, rest is surplus.
    plan = make_plan(s, soc0=12, p=p, tail=sunny)
    assert Mode.HOLD not in modes(plan)
    # Without knowledge of tomorrow (old behaviour) it holds in the dip.
    assert Mode.HOLD in modes(make_plan(s, soc0=12, p=p, tail=None))


def test_terminal_value_counts_only_needed_energy():
    from custom_components.smartcharge.planner import terminal_value

    p = BatteryParams(capacity=12, feed_in_price=0.11)
    term = terminal_value(slots([0.3] * 8), p, Tail(deficit=3.72, refill=10.0))
    assert abs(term.breakpoint - (3.72 / 0.93 + (12 - 9.3))) < 1e-9
    assert term.low == 0.11


def test_wear_only_on_grid_share():
    # PV covers the 2 kW charge completely: no grid share, no wear.
    s = Slot(T0, 0.25, 0.30, pv=3.0 * 0.25, load=0.5 * 0.25)
    p = BatteryParams(capacity=10, wear_cost=0.2, feed_in_price=0.11)
    *_, cost = simulate_slot(5, Mode.CHARGE, s, p)
    export = 3.0 * 0.25 - 0.5 * 0.25 - 2.0 * 0.25
    assert abs(cost - (-export * 0.11)) < 1e-9


def test_limit_max_hold_hours():
    prices = [0.20] * 16 + [0.50] * 24
    plan = make_plan(slots(prices, load=1.0), soc0=8, p=PARAMS, limits=Limits(max_hold_hours=1.0))
    assert modes(plan).count(Mode.HOLD) <= 4
    assert "max_hold_hours" in plan.limits_applied


def test_limit_max_grid_charge():
    prices = [0.10] * 16 + [0.50] * 64
    plan = make_plan(slots(prices, load=0.6), soc0=0, p=PARAMS, limits=Limits(max_grid_charge=2.0))
    assert sum(r.grid_charge for r in plan.slots) <= 2.0 + 1e-6
    assert "max_grid_charge" in plan.limits_applied


def test_charge_limit_soc():
    prices = [0.10] * 16 + [0.50] * 64
    p = BatteryParams(capacity=10, feed_in_price=0.08, wear_cost=0.02, charge_limit=4.0)
    plan = make_plan(slots(prices, load=0.6), soc0=0, p=p)
    assert max(r.soc_end for r in plan.slots if r.mode is Mode.CHARGE) <= 4.0 + 1e-6


def test_allowed_modes_normal_only():
    prices = [0.10] * 16 + [0.50] * 64
    plan = make_plan(slots(prices), soc0=0, p=PARAMS, allowed=[NORMAL_ONLY] * 80)
    assert set(modes(plan)) == {Mode.NORMAL}


def test_no_single_slot_flapping():
    import random

    rnd = random.Random(3)
    prices = [0.25 + rnd.uniform(-0.03, 0.03) for _ in range(96)]
    plan = make_plan(slots(prices, load=0.8), soc0=6, p=PARAMS)
    m = modes(plan)
    runs, start = [], 0
    for i in range(1, len(m) + 1):
        if i == len(m) or m[i] is not m[start]:
            runs.append((m[start], i - start, i == len(m)))
            start = i
    assert all(length >= 2 or mode is Mode.NORMAL or last for mode, length, last in runs)


def test_dst_days_have_92_and_100_slots():
    tz = ZoneInfo("Europe/Berlin")
    model = ConsumptionModel([], T0, tz)
    for day, expected in ((datetime(2027, 3, 28, tzinfo=tz), 92), (datetime(2027, 10, 31, tzinfo=tz), 100)):
        end = day + timedelta(days=1)
        hours = int((end.astimezone(timezone.utc) - day.astimezone(timezone.utc)).total_seconds() // 3600)
        prices = [(day.astimezone(timezone.utc) + timedelta(hours=h), 0.3) for h in range(hours)]
        s = build_slots(day, prices, [], model)
        assert len(s) == expected
        assert all(b.start - a.start == timedelta(minutes=15) for a, b in zip(s, s[1:]))


def test_load_from_components_skips_glitches():
    h = [T0 + timedelta(hours=i) for i in range(3)]
    series = {
        "grid_import": {h[0]: 1.0, h[1]: 0.5, h[2]: 0.2},
        "grid_export": {h[0]: 0.0, h[1]: 0.0, h[2]: 0.0},
        "pv": {h[0]: 0.0, h[1]: 1.0, h[2]: 0.0},
        "battery_charge": {h[0]: 0.0, h[1]: 0.8, h[2]: 0.0},
        "battery_discharge": {h[0]: 0.3, h[1]: 0.0, h[2]: -1555.0},
    }
    assert load_from_components(series) == [(h[0], 1.3), (h[1], 0.7)]


def test_tail_forecast_night_then_sun():
    tz = timezone.utc
    end = datetime(2027, 4, 15, 22, 0, tzinfo=tz)
    model = ConsumptionModel([], end, tz, base_load=0.4)
    pv = [(datetime(2027, 4, 16, 0, tzinfo=tz) + timedelta(minutes=30 * i),
           3.0 if 8 <= i / 2 < 16 else 0.0) for i in range(48)]
    tail = tail_forecast(end, pv, model)
    assert abs(tail.deficit - 0.4 * 10) < 1e-6  # 22:00 .. 08:00
    assert abs(tail.refill - (3.0 - 0.4) * 8) < 1e-6  # 08:00 .. 16:00
    assert tail_forecast(end, pv[:10], model) is None  # forecast ends before sunrise


def test_charge_at_limit_is_planned_as_hold_not_charge():
    """Review finding: CHARGE storing nothing tied with HOLD and won."""
    from dataclasses import replace

    p = replace(PARAMS, capacity=11.6, charge_limit=8.0)
    plan = make_plan(slots([0.25] * 16 + [0.45] * 16, load=2.0), soc0=8.0, p=p)
    first = [r.mode for r in plan.slots[:16]]
    assert Mode.CHARGE not in first
    assert Mode.HOLD in first


def test_surplus_slots_hold_when_stored_energy_is_worth_more_later():
    # Cheap sunny midday (PV above load), expensive evening, battery not full:
    # short load peaks at midday should come from the grid, not the battery.
    s = slots([0.25] * 16 + [0.50] * 24, pv=[2.0] * 16 + [0.0] * 24, load=0.5)
    for slot in s[16:]:
        slot.load = 2.0 * 0.25  # evening needs 12 kWh, more than the battery gets
    # Without grid charging (strategy "hold only"), else CHARGE wins at 0.25.
    plan = make_plan(s, soc0=2, p=PARAMS, allowed=[NO_GRID_CHARGE] * 40)
    assert all(m is Mode.HOLD for m in modes(plan)[:16])
    # Same energy flows as with NORMAL: the model cost does not change.
    normal = make_plan(s, soc0=2, p=PARAMS, allowed=[NORMAL_ONLY] * 40)
    assert abs(plan.cost - normal.cost) < 1e-9


def test_surplus_slots_stay_normal_when_battery_has_enough_for_later():
    # The evening needs only 3 kWh, the battery gets 7.6 kWh: peaks may use it.
    s = slots([0.25] * 16 + [0.50] * 24, pv=[2.0] * 16 + [0.0] * 24, load=0.5)
    assert Mode.HOLD not in modes(make_plan(s, soc0=2, p=PARAMS))


def test_surplus_slots_stay_normal_with_flat_prices():
    prices = [0.30] * 40
    pv = [2.0] * 16 + [0.0] * 24
    plan = make_plan(slots(prices, pv=pv, load=0.5), soc0=2, p=PARAMS)
    assert Mode.HOLD not in modes(plan)
