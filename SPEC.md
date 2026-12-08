# smartCharge – Specification

Version 0.2, 2026-12-06. Describes what the integration must do. Every
feature has an ID and acceptance criteria, so the implementation can be
checked against it. Tests covering a feature are listed in brackets
(`tests/test_planner.py`, `tests/test_integration.py`).

Changes from 0.1 after the feature review: end-of-plan value with tomorrow's
PV (F2.4), wear on the grid share only (F2.2), safety margin also for
`charge` (F2.10), hard limits (F2.12), anti-flapping (F2.13), input checks
(F1.6–F1.7, F5.1), Tibber cache (F3.4), override with expiry and services
(F4.5, F8), single writer (F4.11), inverter check (F4.12), problem sensor and
repairs (F9), counters and realised savings (F6), DST-safe slots (F1.1),
consumption calculated from energy counters (F1.4).

## 1. Purpose

smartCharge controls the battery of an SMA Sunny Island 4.4M from Home
Assistant (HA). It lowers the electricity cost with a dynamic Tibber tariff
by deciding, ahead of time, when the battery should charge from the grid and
when it should not discharge. Most of the time the inverter keeps doing its
own self-consumption optimisation (Eigenverbrauchsoptimierung).

## 2. Modes

| ID | Mode | Meaning | 44039 (upper) | 44041 (lower) |
|---|---|---|---|---|
| M1 | `normal` | inverter does its own self-consumption optimisation | +10000 (100 %) | −10000 |
| M2 | `charge` | battery charges with a fixed power, default 2 kW | −charge/nominal × 10000 | same |
| M3 | `hold` | battery must not discharge, PV surplus may charge it | 0 | −10000 |

Registers are int32 (S32, FIX2) in percent of the nominal power: 10000 =
100.00 % = *Maximum battery power* (3.3 kW). Positive = discharge, high word
first. 2 kW is −6061. Measured on 6 Dec 2026: −2000 gave 660 W (20 %),
−10000 gave 3280 W.

Source: SMA manual "Communication via SMA Modbus" SI-Modbus-BA-en-12 (for
SI4.4M-12/-13), chapter 6 "Power setpoint … in parallel grid operation": "The
Sunny Island can be cyclically controlled via specification of the minimum
and maximum active power. The originally configured operation mode (e.g.
increased self-consumption) is carried out within the limits." Prerequisites
(set once on the inverter, chapter 6.3): 40210 *Operating mode active power
setpoint* = 1079 (external setting), 41195 *timeout* (1–8000 s), 41193
*fallback behaviour* (2506 keep values / 2507 apply fallback values), 44037
fallback value. Setpoints no more often than every 500 ms. 40149/40151 are
for stand-alone mode with the grid on AC2 (chapter 7), not this installation.
The register list marks every RW parameter with "do not write cyclically";
44039/44041 additionally carry the grid-management symbol, which the manual
(chapter 2) allows to be written cyclically.

## 3. Inputs

| ID | Input | Source (owner's installation) | Required |
|---|---|---|---|
| I1 | Import price per hour or 15 min, today and tomorrow | `tibber.get_prices` | yes |
| I2 | PV forecast (30-min periods, kW) | `detailedForecast` of `sensor.solar_solcast_pv_forecast_forecast_today/_tomorrow` | yes |
| I3 | Battery SoC (%) | `sensor.sn_3001204277_battery_soc_total` (SMA integration) | yes |
| I4 | Consumption history | either one consumption sensor with statistics, or five energy counters (I4a–e) | yes |
| I4a–e | Grid import, grid export, PV, battery charge, battery discharge (kWh, total_increasing) | `sn_3007912011_metering_total_absorbed/_total_yield`, `sn_3007912011_pv_gen_meter`, `sn_3001204277_battery_charge_total/_discharge_total` | with I4 |
| I5 | Reserve SoC for backup power (%) | modbus sensor, register 31009 | no |
| I6 | Live power: grid import/export, battery charge/discharge (W) | `sn_3007912011_metering_power_absorbed/_supplied`, `sn_3001204277_battery_power_charge_total/_discharge_total` | no |

## 4. Features

### F1 Forecast and input checks

* F1.1 Slots are 15 minutes, computed in UTC. Days with a daylight-saving
  change have 92 or 100 slots; prices are matched by absolute time. Hourly
  and 15-minute prices both work.
  [test_dst_days_have_92_and_100_slots, test_build_slots_hourly_prices_and_partial_first_slot]
* F1.2 The horizon starts at the current slot and ends with the last known
  price, at most 48 h. The first slot covers only the rest of the current
  15 minutes. The plan shows `horizon_hours`; the 24 h sensors show
  `covered_hours`.
* F1.3 PV energy per slot comes from the overlap with the Solcast periods. The
  setting *PV estimate* selects median, P10 or P90.
* F1.4 Consumption per hour comes either from the consumption sensor, or is
  calculated from the energy counters: grid import − grid export + PV −
  battery charge + battery discharge. Hours with a missing component, a
  negative change or a change above 20 kWh (counter reset) are skipped.
  [test_load_from_components_skips_glitches]
* F1.5 Consumption forecast per hour = 50 % median of the same weekday and
  hour over the history days (default 28) + 50 % median of the same hour over
  the last 7 days, in local time. Without history a flat 0.4 kW is used.
  [test_consumption_model_mixes_weekday_and_recent]
* F1.6 PV check: the forecast must cover the whole horizon and be updated
  within 24 h. Otherwise the plan uses only `normal` (problem
  `pv_forecast_missing` or `pv_forecast_stale`). [test_pv_missing_means_normal_only]
* F1.7 SoC check: values outside 0–100 are invalid. During a dropout the last
  valid value is used for up to 30 min, then the plan fails (fallback, F4.7).
  A jump of more than 15 points within 30 min is rejected as a glitch.
  [test_soc_dropout_and_fallback, test_soc_jump_rejected]
* F1.8 Weather enters only through the Solcast forecast. No temperature model
  (no electric heating).

### F2 Planning

* F2.1 For every slot the planner chooses one of M1–M3 so that the total cost
  over the horizon is minimal (dynamic programming over the SoC).
* F2.2 Cost per slot = grid import × price − grid export × feed-in price +
  grid share of the energy charged in `charge` × wear cost. Grid share =
  min(battery charge, grid import). Cycles from PV happen in `normal` anyway
  and carry no wear. [test_wear_only_on_grid_share]
* F2.3 Only the energy above the reserve SoC is planned with. Usable capacity
  = capacity × (100 − reserve) %. The planned SoC never goes below the
  reserve. [test_plans_and_controls]
* F2.4 Value of the energy left at the end of the horizon (concave):
  * reference = 30 % quantile of the horizon prices × discharge efficiency
  * from the PV forecast after the horizon: *deficit* = energy the house
    draws until PV covers the load, *refill* = PV surplus after that
  * the first deficit / efficiency + max(0, usable − refill × efficiency) kWh
    are worth the reference, every kWh above only the feed-in price
  * without a PV forecast beyond the horizon, every kWh is worth the reference
  [test_afternoon_dip_no_hold_when_tomorrow_is_sunny, test_terminal_value_counts_only_needed_energy, test_tail_forecast_night_then_sun]
* F2.5 With equal cost, `normal` is preferred. [test_flat_price_never_charges_from_grid]
* F2.6 The plan is never more expensive than always `normal`.
  [test_never_worse_than_baseline]
* F2.7 Typical decisions:
  * cheap now, expensive later, battery empty → `charge` in the cheap slots
    [test_cheap_night_expensive_day_charges_in_the_cheap_window]
  * cheap now, enough energy stored for the expensive time → `hold`
    [test_full_battery_in_cheap_time_holds]
  * enough PV expected before the expensive time → no grid charging
    [test_pv_surplus_ahead_prevents_grid_charging]
* F2.8 The planner models the inverter: with `charge` the battery takes
  exactly the charge power (PV surplus above it is exported). With `normal`
  and `hold` PV surplus charges up to the maximum power. The energy balance
  holds in every slot. [test_never_worse_than_baseline]
* F2.9 Planning a 48 h horizon takes well under 1 s and runs outside the
  event loop.
* F2.10 Safety margin *Minimum benefit* (default 0.02 EUR/kWh): `hold` and
  `charge` are only chosen when each shifted kWh earns at least this much.
  Shifted = the discharge `normal` would have done, plus for `charge` the
  grid share of the charged energy. The margin steers decisions only; it is
  not part of the reported cost. [test_min_benefit_suppresses_small_gains]
* F2.11 When PV will refill the battery anyway (typical in spring), the
  planner does not hold energy overnight. [test_spring_no_needless_hold]
* F2.11a In a slot where PV covers the load on average, `normal` and `hold`
  cost the same in the model. Short load peaks inside the slot would come from
  the battery in `normal` and from the grid in `hold`, so the planner chooses
  `hold` if a stored kWh (marginal value of the DP, divided by the discharge
  efficiency) is worth more than the grid price plus *Minimum benefit*,
  otherwise `normal`. The size of the peaks is not needed for this decision.
  [test_surplus_slots_hold_when_stored_energy_is_worth_more_later,
  test_surplus_slots_stay_normal_when_battery_has_enough_for_later,
  test_surplus_slots_stay_normal_with_flat_prices]
* F2.12 Hard limits within the next 24 h of the plan, set with number
  entities and applied without reload:
  * *Max grid charging per 24h* (kWh, default 12): `charge` is kept in the
    cheapest planned slots until the budget is used.
  * *Max hold time per 24h* (h, default 24 = off): `hold` is kept in the
    cheapest planned slots until the budget is used.
  * *Max SoC for grid charging* (%, default 100 = off): `charge` never plans
    above it. When the actual SoC reaches it, the controller switches to
    `hold` (source `charge_limit`, the energy is kept) and charges again only
    below the limit − 2 points (no flapping). [test_charge_limit_no_flapping]
  * A `charge` slot that would store nothing (battery full or at the limit)
    is not planned; such a slot is a `hold`.
    [test_charge_at_limit_is_planned_as_hold_not_charge]
  * Restricting one mode can push the other over its limit: limits and
    planning repeat until stable (at most 3 passes).
  The plan shows `limits_applied`.
  [test_limit_max_hold_hours, test_limit_max_grid_charge, test_charge_limit_soc, test_limits_from_number_entities]
* F2.13 Anti-flapping: `hold`/`charge` runs and `normal` gaps shorter than
  30 min are removed when each change costs at most 0.02 EUR (runs at the end
  of the plan stay). [test_no_single_slot_flapping]

### F3 Adapting the plan

* F3.1 The plan is recalculated every 15 minutes (5 s after the quarter hour)
  with the current SoC, prices and forecasts, and after a change of a number
  entity.
* F3.2 Consumption history is reloaded at most once per hour.
* F3.3 Changing an option reloads the integration and plans again.
* F3.4 If Tibber fails, the last prices are used while they cover the
  current time (problem `prices_unavailable`, attribute `prices_cached`).
  [test_tibber_failure_uses_cached_prices]

### F4 Control

* F4.1 The switch *Control inverter* is off after installation. While off,
  smartCharge plans and shows everything but writes nothing; the mode sensor
  shows `applied: false`. [test_plans_and_controls]
* F4.2 While on, the active mode is written: 44039 first, 600 ms pause, then
  44041. [test_plans_and_controls, test_register_encoding_matches_the_ha_scripts]
* F4.3 The active mode is written on every change and rewritten every
  2 minutes (cyclic setpoint, see section 2; the inverter applies its
  fallback after 41195 s without a write). `writes_24h` on the mode sensor
  counts the writes. [test_setpoint_refreshed_cyclically]
* F4.4 Turning control off while `charge` or `hold` is active writes `normal`.
  If that fails, it is retried with backoff (problem `handback_failed`).
  Unloading the integration writes `normal` too. When HA stops without
  unloading, the inverter applies 41193/41195 (O4).
  [test_plans_and_controls, test_failed_write_backoff_and_handback_retry]
* F4.5 Override: the select *Override* forces `normal`, `charge` or `hold`
  for the *Override duration* (number entity, default 120 min), then returns
  to `auto`. The end time is shown (`until`, `override_until`). After a
  restart an override is restored only while it has not expired.
  [test_override_with_expiry, test_select_uses_override_duration]
* F4.5a Strategy: the select also offers `auto_hold` ("Auto, hold only").
  Like `auto` it has no end time, but the plan uses only `normal` and `hold`,
  so smartCharge never charges from the grid on its own. A manual override
  ends in the strategy that was active before (`auto` or `auto_hold`).
  `clear_override` returns to it as well. The strategy survives a restart.
  A manual `charge` override still works in `auto_hold`.
  [test_auto_hold_strategy]
* F4.5b Both strategies are planned at every replan. The active one drives
  the inverter; the other is only for comparison (F7.1 savings sensors).
  [test_auto_hold_strategy]
* F4.6 The switch keeps its state over an HA restart.
* F4.7 Without a valid plan (prices missing or SoC unavailable beyond
  tolerance) the mode is `normal` (source `fallback`). A failed refresh keeps
  the last plan for up to 30 min. [test_soc_dropout_and_fallback]
* F4.8 A failed write is shown in `last_error` and retried with backoff
  (2, 4, 8 … 30 min). After 3 failures in a row: problem `write_failed`.
  `modbus.write_register` does not report bus errors (it only logs them), so
  only the read-back (F4.13) or the inverter check (F4.12) confirm a write.
* F4.9 The mode is applied right after startup. A restored switch does not
  force a write; with a read-back that already matches nothing is written.
  A repeated `turn_on` writes nothing extra.
  [test_restart_adopts_inverter_setpoint, test_repeated_turn_on_writes_nothing]
* F4.10 The device address field of `modbus.write_register` (`slave`, or
  `device_address`/`unit` in other HA versions) is taken from the registered
  service description.
* F4.11 Single writer: while one of the *conflicting scripts* (option,
  default: the old battery scripts) is running, smartCharge writes nothing
  (source `paused`, problem `conflicting_script`). `ha/battery_scripts.yaml`
  replaces the old scripts with calls to `smartcharge.set_override`. When the
  script ends, the mode is written again at once (the script changed the
  registers); while paused the ledger books nothing.
  [test_conflicting_script_pauses_writes, test_conflict_end_rewrites]
* F4.12 Inverter check, 6 min after a mode change: in `charge` the battery
  must charge with at least half the charge power (unless SoC ≥ 90 %, the
  Sunny Island tapers near full); in `hold` it must not discharge more than
  0.2 kW. A mismatch lasting 10 min raises `inverter_not_following`.
  [test_inverter_not_following]
* F4.13 Read-back (option *Read-back of register 44039*, a modbus sensor,
  raw or scaled 0.01): 6 min after a mode change it must match the written
  value, otherwise problem `setpoint_lost` and `applied: false`.
  [test_setpoint_readback]

### F5 Reserve for backup power

* F5.1 If a reserve sensor (register 31009) is set, its value is the reserve
  when it is between 5 and 95 % and within 10 points of the setting
  *Reserve SoC* (default 40 %). Otherwise the setting is used and problem
  `reserve_implausible` is raised. [test_reserve_falls_back_to_setting]
* F5.2 The plan sensor shows `reserve_soc`, `reserve_source` and
  `usable_capacity`.
* F5.3 smartCharge does not protect the reserve itself. In `normal` the
  inverter discharges by its own limits, which must be set in the Sunny
  Island.

### F6 Accumulated values

* F6.1 *Planned grid charging next 24h* (kWh): sum of the grid share of the
  `charge` slots in the next 24 h. Attributes: `cost`, `avg_price`,
  `charge_hours`, `hold_hours`, `first_charge`, `grid_import`, `grid_export`,
  `plan_cost`, `covered_hours`. [test_ledger_counts_grid_charging]
* F6.2 *Planned hold time next 24h* (h). Attribute `covered_hours`.
* F6.3 *Grid charging last 24h* (kWh): grid share of the charging while
  `charge` was applied, over the last 24 h; same definition as F6.1, measured
  as min(battery charge power, grid import power) every 2 minutes. Without
  power sensors charge power × time is used (`estimated: true`).
  Attributes: `cost`, `avg_price`, `charge_hours`, `hold_hours`.
  [test_ledger_counts_grid_charging]
* F6.4 Counters with long-term statistics (for `utility_meter` or the
  statistics card): *Grid charged total* (kWh), *Grid charging cost total*
  (EUR), *Charge time total* (h), *Hold time total* (h), *Held energy total*
  (kWh, grid import that replaced the battery in `hold`), *Realised savings
  total* (EUR).
* F6.5 Realised savings (estimate): shifted energy goes into a pool with its
  cost (grid charging: price + wear, after losses; holding: price of the
  grid import). When the battery later discharges in `normal`, pooled energy
  is valued at the current price; when the battery is full and PV is
  exported while the pool is not empty, at the feed-in price. Savings =
  value − cost. The pool never exceeds the usable energy in the battery.
* F6.6 The values of F6.3–F6.5 are stored in `.storage` and survive a
  restart. Gaps longer than 4 minutes count as 4 minutes at most.
* F6.7 *Expected savings* (EUR): cost of always `normal` minus cost of the
  plan over the horizon, including the value of the energy left (F2.4) and
  the wear of grid charging. Attribute `horizon_hours`.

### F7 Display

* F7.1 Entities:

| Entity | State | Attributes |
|---|---|---|
| `sensor.smartcharge_mode` | decided mode | `source` (plan, override, fallback, charge_limit, paused), `applied`, `control_enabled`, `planned_mode`, `strategy`, `override_until`, `last_written`, `last_write`, `last_error` |
| `sensor.smartcharge_plan` | time of the last planning | `plan` (per slot: start, mode, price, pv kW, load kW, grid kW, soc %), `soc_now`, `reserve_soc`, `reserve_source`, `usable_capacity`, `horizon_hours`, `horizon_end`, `pv_forecast_ok`, `hold_only`, `prices_cached`, `consumption_history_hours`, `tomorrow_deficit_kwh`, `tomorrow_refill_kwh`, `end_value_*`, `limits_applied`, `smoothing_changes`, `cost`, `cost_without_plan` |
| `sensor.smartcharge_next_change` | time of the next mode change | `next_mode`, `next_charge_start`, `next_hold_start` |
| `sensor.smartcharge_expected_savings` | EUR, active strategy | `horizon_hours`, `strategy`, `savings_auto`, `savings_auto_hold` |
| `sensor.smartcharge_expected_savings_auto` | EUR if `auto` were active | `active`, `cost`, `cost_without_plan`, `grid_charge_kwh`, `charge_hours`, `hold_hours` (whole horizon) |
| `sensor.smartcharge_expected_savings_hold_only` | EUR if `auto_hold` were active | as above |
| `sensor.smartcharge_planned_grid_charging_next_24h` | kWh | F6.1 |
| `sensor.smartcharge_planned_hold_time_next_24h` | h | `covered_hours` |
| `sensor.smartcharge_grid_charging_last_24h` | kWh | F6.3 |
| `sensor.smartcharge_*_total` | counters | F6.4 |
| `binary_sensor.smartcharge_problem` | on/off | `problems`, `details` |
| `number.smartcharge_*` | settings | F2.10, F2.12, F4.5 |
| `select.smartcharge_override` | auto / auto_hold / normal / charge / hold | `until`, `strategy` |
| `switch.smartcharge_control_inverter` | on / off | |

* F7.2 The `plan` attribute is not written to the recorder database.
* F7.3 `dashboard/smartcharge.yaml`, built-in cards only: status, 24 h
  values, savings of both strategies, limits, and a Markdown table of the
  plan with one row per block of equal mode (time, mode, price range, average PV
  and load, SoC at the end). No chart: apexcharts-card is archived (Dec
  2026).

### F8 Services

* F8.1 `smartcharge.set_override`: `mode` (auto/auto_hold/normal/charge/hold),
  and `minutes` or `until` (ignored for auto/auto_hold). Without both, the override duration setting applies.
  [test_override_with_expiry]
* F8.2 `smartcharge.clear_override`: back to the active strategy (`auto` or
  `auto_hold`).
* F8.3 `smartcharge.replan`: recalculate the plan now.

### F9 Problems

* F9.1 `binary_sensor.smartcharge_problem` is on while any problem is active;
  `problems` lists the codes, `details` the reasons.
* F9.2 Codes: `prices_unavailable`, `prices_missing`, `tibber_home_not_found`,
  `pv_forecast_missing`, `pv_forecast_stale`, `soc_unavailable`,
  `soc_implausible`, `reserve_implausible`, `consumption_history_missing`,
  `write_failed`, `inverter_not_following`, `conflicting_script`,
  `setpoint_lost`, `handback_failed`.
* F9.3 Persistent ones (`tibber_home_not_found`, `pv_forecast_*`,
  `consumption_history_missing`, `write_failed`, `inverter_not_following`,
  `setpoint_lost`, `handback_failed`)
  also appear as repair issues under Settings and disappear when solved.
  [test_pv_missing_means_normal_only, test_inverter_not_following]

## 5. Settings

Options (setup form, change reloads the integration):

| Setting | Default | |
|---|---|---|
| Battery SoC sensor | SMA Sunny Island SoC | I3 |
| Reserve SoC sensor | `sensor.si_reserve_soc` | I5, optional |
| PV forecast sensors | Solcast today + tomorrow | I2 |
| PV estimate | median | P90 = trusts the sun = cautious about money (less grid charging and hold); P10 = the opposite |
| Tibber home name | first home | |
| House consumption sensor | – | I4, optional |
| Energy counters (5) | owner's SMA counters | I4a–e |
| Power sensors (4) | owner's SMA sensors | I6 |
| Conflicting scripts | the old battery scripts | F4.11 |
| Read-back of register 44039 | – | F4.13, optional, recommended |
| Consumption history | 28 days | |
| Battery capacity | 20 kWh | gross |
| Reserve SoC | 40 % | F5.1 |
| Maximum battery power | 3.3 kW | |
| Charge power | 2.0 kW | mode `charge` |
| Efficiency per direction | 0.93 | |
| Feed-in price | 0.11 EUR/kWh | |
| Wear cost | 0.12 EUR/kWh grid-charged | battery price / (cycles × capacity); typical LFP 0.05–0.10, 0.12 keeps a margin. Grid charging pays off when price_later × 0.865 > price_now + wear, e.g. 0.46 now needs ≥ 0.67 later (0.76 with 0.20). Owner changed 0.20 → 0.12 on 6 Dec 2026 |
| Modbus hub / slave | `modbus_hub` / 3 | |

Number entities (no reload): Minimum benefit 0.02 EUR/kWh, Max grid charging
per 24h 12 kWh, Max hold time per 24h 24 h, Max SoC for grid charging 100 %,
Override duration 120 min.

Fixed in the code: end-value quantile 0.3, tie-break 0.0001 EUR, SoC grid
0.05 kWh, consumption mix 50/50 with medians, fallback load 0.4 kW, horizon
≤ 48 h, rewrite every 2 min, write backoff up to 30 min, plan kept 30 min
after a failed refresh, smoothing 30 min / 0.02 EUR,
input and inverter check thresholds (`const.py`).

## 6. Out of scope

* Variable charge power (only fixed power in `charge`).
* Discharging to the grid / selling stored energy.
* Temperature-dependent consumption.
* E-ink display output (the old PNG).
* Protecting the backup reserve (done by the inverter, F5.3).
* Calendar entity, target-SoC service (later). A diagnostics download exists
  (device page → Download diagnostics).

## 7. Open points

* O1 Check that register 31009 shows the 40 % of the Sunny Island. The old
  code added register 40719 (Tiefentladungsgrenze); if the real reserve is
  the sum, use a template sensor with the sum.
* O2 Realised savings (F6.5) is an estimate; compare it with the Tibber bill
  over a few months.
* O3 While control is on, the old scripts must be replaced
  (`ha/battery_scripts.yaml`) and the old pyscript removed.
* O4 Settled on 6 Dec 2026 by reading the inverter: 40210 = 1079 (external
  setting), 41195 = 300 s timeout, 41193 = 2507 (apply fallback values). So
  the 2-minute rewrite is needed, and when HA stops the Sunny Island returns
  to its own behaviour after 5 minutes. Reading 44039 back returns the SMA
  NaN 0x80000000 on this installation: the read-back (F4.13) is not
  available here and NaN is treated as "no read-back".
* O5 Community reports differ on whether `hold` (44039 = 0) still lets PV
  surplus charge the battery. The manual says the configured mode runs
  within the limits, so it should; check on a sunny day.

## 8. Modbus sensor (configuration.yaml)

Everything else comes from the SMA integration; only the reserve needs modbus:

```yaml
      - name: SI Reserve SoC
        unique_id: si_reserve_soc
        address: 31009
        slave: 3
        data_type: uint32
        input_type: input
        unit_of_measurement: "%"
        nan_value: 0xFFFFFFFF
        scan_interval: 600
```

Optional read-back of the setpoint (F4.13), and the settings of O4 (read only):

```yaml
      - name: SI Setpoint 44039
        unique_id: si_setpoint_44039
        address: 44039
        slave: 3
        data_type: int32
        input_type: holding
        scan_interval: 60
      - name: SI Active power setpoint mode 40210
        unique_id: si_40210
        address: 40210
        slave: 3
        data_type: uint32
        input_type: holding
        scan_interval: 3600
      - name: SI External setpoint timeout 41195
        unique_id: si_41195
        address: 41195
        slave: 3
        data_type: uint32
        input_type: holding
        unit_of_measurement: s
        scan_interval: 3600
      - name: SI External setpoint fallback 41193
        unique_id: si_41193
        address: 41193
        slave: 3
        data_type: uint32
        input_type: holding
        scan_interval: 3600
```
