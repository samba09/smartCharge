# smartCharge

Home Assistant integration that plans the SMA Sunny Island battery from
Tibber prices, the Solcast PV forecast and the house consumption history.

Per 15-minute slot it chooses one of three modes:

| Mode | Meaning | 44039 (upper) | 44041 (lower) |
|---|---|---|---|
| `normal` | inverter does its own self-consumption optimisation | +10000 W | −10000 W |
| `charge` | charge with a fixed power (default 2 kW) | −2000 W | −2000 W |
| `hold` | do not discharge, PV surplus may still charge | 0 W | −10000 W |

Full feature list and acceptance criteria: [SPEC.md](SPEC.md).

## How it plans

* Horizon: from now until the last known Tibber price (up to 48 h).
* Forecasts:
  * price: `tibber.get_prices` (hourly or 15-minute prices)
  * PV: `detailedForecast` attribute of the Solcast PV Forecast sensors
  * consumption: hourly long-term statistics of the consumption sensor, mixing
    the same weekday and hour over the last weeks with the same hour over the
    last 7 days
* Optimisation: dynamic programming over the state of charge. Cost per slot =
  grid import × price − export × feed-in price + grid-charged energy × wear
  cost. Energy left at the end is valued at the 30 % quantile of the horizon
  prices times the discharge efficiency, so the planner neither hoards nor
  dumps.
* Safety: `hold` and `charge` are only planned when each shifted kWh earns at
  least *Minimum benefit* (default 0.02 EUR/kWh).
* The plan is recalculated every 15 minutes with the current SoC, so it adapts
  to new prices, forecasts and actual consumption.
* `charge` and `hold` are rewritten to the inverter every 2 minutes. Without a
  plan (Tibber or SoC sensor unavailable) the mode falls back to `normal`.

## Entities

| Entity | |
|---|---|
| `sensor.smartcharge_mode` | active mode, attributes: source (plan/override/fallback), last write, last error |
| `sensor.smartcharge_plan` | time of the last planning, attribute `plan` with one row per slot (mode, price, PV kW, load kW, grid kW, SoC %) |
| `sensor.smartcharge_next_change` | when the planned mode changes, attribute `next_mode` |
| `sensor.smartcharge_expected_savings` | EUR over the horizon compared with always `normal` |
| `sensor.smartcharge_planned_grid_charging_next_24h` | grid energy the plan charges in the next 24 h, attributes: cost, avg price, charge/hold hours, first charge, grid import/export, plan cost |
| `sensor.smartcharge_planned_hold_time_next_24h` | hours in mode `hold` in the next 24 h |
| `sensor.smartcharge_grid_charging_last_24h` | energy charged while mode `charge` was forced in the last 24 h, attributes: cost, avg price, charge hours |
| `select.smartcharge_override` | `auto` (plan) or force `normal` / `charge` / `hold` |
| `switch.smartcharge_control_inverter` | off = plan only (dry run), on = write to the inverter |

## Installation

1. Requirements in HA: Tibber integration, Solcast PV Forecast (HACS,
   with the detailed forecast attribute enabled), the `modbus_hub` with a SoC
   sensor (register 30845), a house consumption sensor with statistics
   (`state_class` set).
2. Copy `custom_components/smartcharge` to `/config/custom_components/` and
   restart HA.
3. Settings → Devices & services → Add integration → smartCharge.
4. Add `dashboard/smartcharge.yaml` to a dashboard (needs `apexcharts-card`).
5. Watch the plan for a day, then turn on `switch.smartcharge_control_inverter`.

While control is on, do not run the battery scripts in `scripts.yaml`
(`batterie_nachtladung` etc.): both would write the same registers. To steer
by hand, use the override select or turn control off.

## Development

```
uv venv --python 3.13 && uv pip install pytest-homeassistant-custom-component
.venv/bin/python -m pytest
```

`docs/sma/` holds the Sunny Island modbus register lists.
