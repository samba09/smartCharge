# smartCharge

Home Assistant integration that plans the SMA Sunny Island battery from
Tibber prices, the Solcast PV forecast and the house consumption history.

Per 15-minute slot it chooses one of three modes:

| Mode | Meaning | 44039 (upper) | 44041 (lower) |
|---|---|---|---|
| `normal` | inverter does its own self-consumption optimisation | +100 % | −100 % |
| `charge` | charge with a fixed power (default 2 kW) | −60.61 % | −60.61 % |
| `hold` | do not discharge, PV surplus may still charge | 0 % | −100 % |

The registers hold a percentage of the nominal power (S32, FIX2: 10000 =
100.00 %, 3.3 kW). 2 kW at 3.3 kW is −6061.

Full feature list and acceptance criteria: [SPEC.md](SPEC.md).

## How it plans

* Horizon: from now until the last known Tibber price (up to 48 h).
* Forecasts:
  * price: `tibber.get_prices` (hourly or 15-minute prices)
  * PV: `detailedForecast` attribute of the Solcast PV Forecast sensors
  * consumption: calculated per hour from the long-term statistics of the
    energy counters (grid import − export + PV − battery charge + battery
    discharge), medians of the same weekday and hour over the last weeks
    mixed with the same hour over the last 7 days
* Optimisation: dynamic programming over the state of charge. Cost per slot =
  grid import × price − export × feed-in price + grid-charged energy × wear
  cost. Energy left at the end is valued at the 30 % quantile of the horizon
  prices times the discharge efficiency, so the planner neither hoards nor
  dumps.
* Strategy: `auto` plans with `charge` and `hold`; `auto_hold` (select
  *Override*, "Auto, hold only") never charges from the grid and only holds
  energy for expensive hours. Both are planned every time, and their expected
  savings are shown side by side.
* Safety: `hold` and `charge` are only planned when each shifted kWh earns at
  least *Minimum benefit* (default 0.02 EUR/kWh).
* Energy left at the end of the plan only counts at the night price as far as
  the house needs it until tomorrow's PV takes over; more is worth only the
  feed-in price.
* Hard limits (grid charging per day, hold time per day, maximum SoC for grid
  charging) and anti-flapping.
* The plan is recalculated every 15 minutes with the current SoC, so it adapts
  to new prices, forecasts and actual consumption. Missing or outdated PV
  forecasts mean `normal` only; Tibber outages use the cached prices.
* The active mode is written on change and rewritten every 2 minutes: SMA's
  Modbus manual (SI-Modbus-BA-en-12, chapter 6) describes 44039/44041 as the
  cyclic setpoint. On the inverter, 40210 must be 1079 (external setting) and
  the timeout 41195 longer than 2 minutes (SPEC.md O4). Without a plan (Tibber
  or SoC sensor unavailable) the mode falls back to `normal`.
* An optional modbus sensor reading 44039 back confirms the writes; HA's
  `modbus.write_register` does not report bus errors.

## Entities

Mode, plan, next change, expected savings, planned grid charging / hold time
for the next 24 h, grid charging of the last 24 h, counters with long-term
statistics (grid charged, cost, charge/hold time, held energy, realised
savings), a problem sensor, number entities for the safety margin and the
limits, the override select (with duration) and the control switch. Services:
`smartcharge.set_override`, `smartcharge.clear_override`, `smartcharge.replan`.
Details in [SPEC.md](SPEC.md), section F7.

## Installation

1. Requirements in HA: Tibber integration, Solcast PV Forecast (detailed forecast
   attribute enabled), the SMA integration (SoC, power and energy
   counters), the `modbus_hub` with the reserve sensor (register 31009) and,
   recommended, the read-back of 44039 (SPEC.md section 8).
2. Copy `custom_components/smartcharge` to `/config/custom_components/` and
   restart HA.
3. Settings → Devices & services → Add integration → smartCharge. The form is
   prefilled with the owner's entity names.
4. Add `dashboard/smartcharge.yaml` to a dashboard (built-in cards only). If HA
   put an area prefix into the entity IDs (e.g. `sensor.solar_smartcharge_mode`),
   replace `.smartcharge_` with that prefix.
5. Replace the battery scripts with `ha/battery_scripts.yaml` and remove the
   old pyscript.
6. Watch the plan for a day or two, then turn on
   `switch.smartcharge_control_inverter`.

## Development

```
uv venv --python 3.13 && uv pip install pytest-homeassistant-custom-component
.venv/bin/python -m pytest
```

`docs/sma/` holds the Sunny Island modbus register lists.
