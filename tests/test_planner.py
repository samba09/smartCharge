from datetime import datetime, timedelta, timezone

from custom_components.smartcharge.controller import int32_words, power_window
from custom_components.smartcharge.forecast import ConsumptionModel, build_slots
from custom_components.smartcharge.planner import BatteryParams, Mode, Slot, make_plan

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
    model = ConsumptionModel([], now, base_load=0.4)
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
    m = ConsumptionModel(hist, now)
    monday_14 = now.replace(hour=14)
    # weekday mean 1.0, last 7 days at 14:00: (1x1.0 + 6x0.5)/7
    assert abs(m.kw(monday_14) - (0.5 * 1.0 + 0.5 * (4.0 / 7))) < 1e-9


def test_register_encoding_matches_the_ha_scripts():
    assert int32_words(-10000) == [65535, 55536]
    assert int32_words(10000) == [0, 10000]
    assert int32_words(-1500) == [65535, 64036]
    assert power_window(Mode.NORMAL, 2000) == (10000, -10000)
    assert power_window(Mode.CHARGE, 2000) == (-2000, -2000)
    assert power_window(Mode.HOLD, 2000) == (0, -10000)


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
