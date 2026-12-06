# smartCharge – Specification

Version 0.1, 2026-12-06. Describes what the integration must do. Every
feature has an ID and acceptance criteria, so the implementation can be
checked against it. Tests covering a feature are listed in brackets.

## 1. Purpose

smartCharge controls the battery of an SMA Sunny Island 4.4M from Home
Assistant (HA). It lowers the electricity cost with a dynamic Tibber tariff
by deciding, ahead of time, when the battery should charge from the grid and
when it should not discharge. Most of the time the inverter keeps doing its
own self-consumption optimisation (Eigenverbrauchsoptimierung).

## 2. Modes

| ID | Mode | Meaning | 44039 (upper) | 44041 (lower) |
|---|---|---|---|---|
| M1 | `normal` | inverter does its own self-consumption optimisation | +10000 W | −10000 W |
| M2 | `charge` | battery charges with a fixed power, default 2 kW | −charge power | −charge power |
| M3 | `hold` | battery must not discharge, PV surplus may charge it | 0 W | −10000 W |

Registers are int32 in W, positive = discharge, high word first.

## 3. Inputs

| ID | Input | Source | Required |
|---|---|---|---|
| I1 | Import price per hour or 15 min, today and tomorrow | `tibber.get_prices` of the Tibber integration | yes |
| I2 | PV forecast (30-min periods, kW) | `detailedForecast` of the Solcast PV Forecast sensors (HACS) | yes |
| I3 | Battery SoC (%) | HA modbus sensor, register 30845 | yes |
| I4 | House consumption history | long-term statistics of a power (W/kW) or energy (kWh) sensor | yes |
| I5 | Reserve SoC for backup power (%) | HA modbus sensor, register 31009, else setting | no |
| I6 | Actual battery charge power (W) | HA modbus sensor, register 31393 | no |

## 4. Features

### F1 Forecast

* F1.1 Prices are expanded to 15-minute slots. Hourly and 15-minute Tibber
  prices both work. [test_build_slots_hourly_prices_and_partial_first_slot]
* F1.2 The horizon starts at the current slot and ends with the last known
  price, at most 48 h. The first slot covers only the rest of the current
  15 minutes.
* F1.3 PV energy per slot comes from the overlap with the Solcast periods. The
  setting *PV estimate* selects median, P10 or P90.
* F1.4 Consumption per hour = 50 % mean of the same weekday and hour over the
  history days (default 28) + 50 % mean of the same hour over the last 7 days.
  Without history a flat 0.4 kW is used.
  [test_consumption_model_mixes_weekday_and_recent]
* F1.5 Weather enters only through the Solcast forecast. No temperature model
  (no electric heating).

### F2 Planning

* F2.1 For every slot the planner chooses one of M1–M3 so that the total cost
  over the horizon is minimal (dynamic programming over the SoC).
* F2.2 Cost per slot = grid import × price − grid export × feed-in price +
  energy charged in `charge` × wear cost. Only the extra cycles caused by
  smartCharge (grid charging) carry wear. Cycles from PV happen in `normal`
  anyway and are not counted, so `hold` earns no fictitious wear savings.
* F2.3 Only the energy above the reserve SoC is planned with. Usable capacity
  = capacity × (100 − reserve) %. The planned SoC never goes below the
  reserve. [test_reserve_and_summaries]
* F2.4 Energy left at the end of the horizon is valued at the 30 % quantile
  of the horizon prices × discharge efficiency, at least the feed-in price.
* F2.5 With equal cost, `normal` is preferred (no switching without benefit).
  [test_flat_price_never_charges_from_grid]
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
  `charge` are only chosen when each shifted kWh (energy charged in `charge`,
  energy `normal` would have discharged in `hold`) earns at least this much.
  The margin steers decisions only; it is not part of the reported cost.
  [test_min_benefit_suppresses_small_gains]
* F2.11 When PV will refill the battery anyway (typical in spring), the
  planner does not hold energy overnight, because that only exports PV at the
  feed-in price the next day. [test_spring_no_needless_hold]

### F3 Adapting the plan

* F3.1 The plan is recalculated every 15 minutes (5 s after the quarter hour)
  with the current SoC, prices and forecasts.
* F3.2 Consumption history is reloaded at most once per hour.
* F3.3 Changing a setting reloads the integration and plans again.

### F4 Control

* F4.1 The switch *Control inverter* is off after installation. While off,
  smartCharge plans and shows everything but writes nothing.
  [test_plans_and_controls]
* F4.2 While on, the active mode is written: 44039 first, 600 ms pause, then
  44041. [test_plans_and_controls, test_register_encoding_matches_the_ha_scripts]
* F4.3 `charge` and `hold` are rewritten every 2 minutes. `normal` is written
  once on change.
* F4.4 Turning control off while `charge` or `hold` is active writes `normal`.
  Unloading the integration does the same. [test_plans_and_controls]
* F4.5 The select *Override* forces `normal`, `charge` or `hold`; `auto`
  follows the plan. [test_plans_and_controls]
* F4.6 Switch and select keep their state over an HA restart.
* F4.7 Without a valid plan (Tibber or SoC unavailable) the mode is `normal`
  (source `fallback`). [test_soc_unavailable_falls_back_to_normal]
* F4.8 A failed write is shown in `last_error` and retried at the next
  2-minute refresh.
* F4.9 The mode is applied right after startup, not only after 2 minutes.
* F4.10 The modbus call uses `slave`, and switches to `device_address` if the
  HA version requires it.

### F5 Reserve for backup power

* F5.1 If a reserve SoC sensor (register 31009) is set and valid, its value is
  the reserve. Otherwise the setting *Reserve SoC* (default 40 %) is used.
  [test_reserve_and_summaries]
* F5.2 The plan sensor shows `reserve_soc`, `reserve_source` (`inverter` or
  `config`) and `usable_capacity`.
* F5.3 smartCharge does not protect the reserve itself. In `normal` the
  inverter discharges by its own limits, which must be set in the Sunny
  Island.

### F6 Accumulated values

* F6.1 *Planned grid charging next 24h* (kWh): sum over the `charge` slots in
  the next 24 h of the grid share of the charged energy
  (min(battery charge, grid import) per slot). Attributes: `cost` (EUR),
  `avg_price`, `charge_hours`, `hold_hours`, `first_charge`, `grid_import`,
  `grid_export`, `plan_cost`. [test_reserve_and_summaries]
* F6.2 *Planned hold time next 24h* (h): sum of the `hold` slots in the next
  24 h. [test_reserve_and_summaries]
* F6.3 *Grid charging last 24h* (kWh): energy charged while control was on
  and `charge` was written, over the last 24 h. Measured with the charge
  power sensor (register 31393) if set, else charge power × time (0 when
  SoC ≥ 99.5 %). Attributes: `cost` (energy × price of the slot), `avg_price`,
  `charge_hours`. [test_reserve_and_summaries]
* F6.4 The log behind F6.3 is stored in `.storage` and survives a restart.
  Gaps longer than 4 minutes count as 4 minutes at most.
* F6.5 *Expected savings* (EUR): cost of always `normal` minus cost of the
  plan over the horizon, including the value of the energy left at the end
  (F2.4) and the wear of grid charging. No safety margin included.

### F7 Display

* F7.1 Entities:

| Entity | State | Attributes |
|---|---|---|
| `sensor.smartcharge_mode` | active mode | `source`, `planned_mode`, `control_enabled`, `last_written`, `last_write`, `last_error` |
| `sensor.smartcharge_plan` | time of the last planning | `plan` (per slot: start, mode, price, pv kW, load kW, grid kW, soc %), `soc_now`, `reserve_soc`, `reserve_source`, `usable_capacity`, `horizon_end`, `cost`, `cost_without_plan`, `terminal_value` |
| `sensor.smartcharge_next_change` | time of the next mode change | `next_mode` |
| `sensor.smartcharge_expected_savings` | EUR | |
| `sensor.smartcharge_planned_grid_charging_next_24h` | kWh | see F6.1 |
| `sensor.smartcharge_planned_hold_time_next_24h` | h | |
| `sensor.smartcharge_grid_charging_last_24h` | kWh | see F6.3 |
| `select.smartcharge_override` | auto / normal / charge / hold | |
| `switch.smartcharge_control_inverter` | on / off | |

* F7.2 The `plan` attribute is not written to the recorder database.
* F7.3 `dashboard/smartcharge.yaml` shows the entities and a chart (needs
  apexcharts-card) with price, PV, consumption, planned SoC and colored bands
  for `charge` and `hold`.

## 5. Settings

| Setting | Default | |
|---|---|---|
| Battery SoC sensor | – | I3 |
| Reserve SoC sensor | – | I5, optional |
| Battery charge power sensor | – | I6, optional |
| House consumption sensor | – | I4 |
| PV forecast sensors | Solcast today + tomorrow | I2 |
| PV estimate | `pv_estimate` | median / P10 / P90 |
| Tibber home name | first home | |
| Consumption history | 28 days | |
| Battery capacity | 20 kWh | gross |
| Reserve SoC | 40 % | used without reserve sensor |
| Maximum battery power | 3.3 kW | |
| Charge power | 2.0 kW | mode `charge` |
| Efficiency per direction | 0.93 | |
| Feed-in price | 0.11 EUR/kWh | |
| Wear cost | 0.20 EUR/kWh grid-charged | battery price / (cycles × usable kWh); with 0.20 grid charging needs a spread of roughly 0.25 EUR/kWh |
| Minimum benefit | 0.02 EUR/kWh | safety margin for `hold` and `charge` (F2.10) |
| Modbus hub | `modbus_hub` | |
| Modbus slave | 3 | |

Other safety levers: *PV estimate* P10 (cautious about sun, more grid
charging) or P90 (trusts the sun, more `normal`); replanning every 15 min
corrects forecast errors during the day.

Fixed in the code: end-of-horizon quantile 0.3, tie-break 0.0001 EUR, SoC
grid 0.05 kWh, consumption mix 50/50, fallback load 0.4 kW, horizon ≤ 48 h,
refresh 2 min, summary window 24 h.

## 6. Out of scope

* Variable charge power (only fixed power in `charge`).
* Discharging to the grid / selling stored energy.
* Temperature-dependent consumption.
* E-ink display output (the old PNG).
* Protecting the backup reserve (done by the inverter, F5.3).

## 7. Open points

* O1 Check that register 31009 shows the 40 % of the Sunny Island display.
  The old code added register 40719 (Tiefentladungsgrenze) to it; if the
  displayed reserve is the sum, use a template sensor with the sum as reserve
  sensor.
* O2 F6.3 counts all energy charged in mode `charge`. PV surplus during those
  slots is counted too, so the value is an upper bound for grid charging.
  A grid power sensor would allow an exact split.
* O3 While control is on, the battery scripts in `scripts.yaml` and the old
  pyscript must not run: they write the same registers.

## 8. Example modbus sensors (configuration.yaml)

```yaml
modbus:
  - name: modbus_hub
    # ... existing hub settings ...
    sensors:
      - name: SI Reserve SoC
        slave: 3
        address: 31009
        input_type: input
        data_type: uint32
        unit_of_measurement: "%"
        scan_interval: 300
      - name: SI Battery charge power
        slave: 3
        address: 31393
        input_type: input
        data_type: uint32
        unit_of_measurement: W
        device_class: power
        state_class: measurement
        scan_interval: 30
```
