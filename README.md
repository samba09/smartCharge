# smartCharge

Home Assistant integration that plans the SMA Sunny Island battery from
Tibber prices, the Solcast PV forecast and the house consumption history.

Per 15-minute slot it chooses one of three modes:

* `normal`: the inverter does its own self-consumption optimisation.
* `charge`: charge from the grid with a fixed power (default 2 kW).
* `hold`: do not discharge; PV surplus may still charge the battery.

Full feature list and acceptance criteria: [SPEC.md](SPEC.md).

## How the algorithm works

The idea in one sentence: smartCharge simulates the next one or two days in
15-minute steps for every possible state of charge, and picks the mode per
step so that the electricity bill over the whole period is as low as
possible.

### 1. Forecast: one row per 15 minutes

Every quarter of an hour (5 s after :00, :15, :30, :45) smartCharge builds a
table from now until the last known Tibber price, which is the end of today
or, after about 13:00, the end of tomorrow (up to 48 h):

| Input | Source |
|---|---|
| price | `tibber.get_prices` (hourly or 15-minute prices) |
| PV | Solcast `detailedForecast` (median by default; P10/P90 selectable) |
| consumption | HA long-term statistics of the energy counters: grid import − export + PV − battery charge + battery discharge, per hour. Median of the same weekday and hour over the last weeks, mixed 50/50 with the median of the same hour over the last 7 days |
| state of charge | SMA SoC now; usable energy = SoC above the backup reserve (register 31009, e.g. 43 % → 11.4 kWh of 20 kWh) |

Slots are computed in UTC, so the 23- and 25-hour days at the clock changes
work.

### 2. A model of the battery per mode

For each slot and mode the planner calculates what the house would do:

* `normal`: PV covers the load first. A surplus charges the battery (max.
  3.3 kW), the rest is fed in. A deficit comes from the battery, and from the
  grid once the battery is at the reserve.
* `hold`: like `normal` with a PV surplus, but a deficit always comes from
  the grid. The battery keeps its energy.
* `charge`: the battery takes the fixed 2 kW; the house load plus these 2 kW
  come from PV first, then from the grid.

Losses are 7 % per direction (0.93 × 0.93 = 0.865 comes back out). The cost of
a slot is:

```
grid import × price − feed-in × 0.11 EUR + grid-charged kWh × wear cost
```

The wear cost (default 0.12 EUR/kWh) is only charged on energy charged from
the grid. Charging from PV happens anyway.

### 3. Dynamic programming over the state of charge

The usable capacity is divided into steps of 0.05 kWh (about 230 states for
11.4 kWh). Going **backwards** from the last slot to now, the planner
calculates for every state of charge: *what does the rest of the period cost
at best, if the battery is at this level at this time?* For each slot it tries
`normal`, `charge` and `hold`, adds the slot cost and the best remaining cost
of the state it ends in, and keeps the cheapest. Then it walks **forwards**
from the real state of charge and reads off the best mode per slot. This finds
the optimum over the whole horizon, for example "charge at 04:15 because of
the peak at 08:00", and takes about 0.1 s.

Energy left at the end of the plan still has a value, otherwise the planner
would empty the battery at any price. It is valued at the 30 % quantile of
the horizon prices × 0.93, but only as much as the house needs until
tomorrow's PV takes over. More than that is only worth the feed-in price.
So the planner neither hoards nor dumps.

### 4. Safety margins and limits

* **Minimum benefit** (default 0.02 EUR/kWh): `hold` and `charge` only win if
  every shifted kWh saves at least this much. This stops it from holding or
  charging for a few tenths of a cent, which forecast errors would eat up
  (typical in spring, when the sun refills the battery anyway).
* A `charge` slot that would store nothing (battery full or at the limit) is
  not considered; that is a `hold`.
* **Sunny slots** (PV above the load on average): `normal` and `hold` do the
  same in the model, but short load peaks inside the slot come from the
  battery in `normal` and from the grid in `hold`. The planner holds if a
  stored kWh is worth more later (value from the DP, divided by 0.93) than
  the grid price now plus the minimum benefit, otherwise it stays `normal`.
* **Hard limits** for the next 24 h (number entities): maximum grid charging
  in kWh, maximum hold time in hours, maximum SoC for grid charging. If the
  plan exceeds one, the mode is kept only in the cheapest slots and the
  planning repeats.
* **Anti-flapping**: `charge`/`hold` runs and `normal` gaps shorter than
  30 minutes are removed if that costs at most 0.02 EUR.
* **Never worse than doing nothing**: if the result costs more than "always
  `normal`", the plan is "always `normal`".
* No PV forecast, or one older than 24 h: only `normal`. Tibber unavailable:
  cached prices.

### 5. Two strategies

Both are planned every time; the dashboard shows their expected savings side
by side:

* `auto`: `normal`, `charge` and `hold`.
* `auto_hold` ("Auto, hold only"): `normal` and `hold` only. smartCharge
  never charges from the grid on its own, it only keeps stored energy for
  expensive hours.

### 6. Executing the plan

The plan is recalculated every 15 minutes with the current SoC, so it follows
new prices, forecasts and the real consumption. The controller runs every
2 minutes: it takes the mode of the current slot (or a manual override),
writes it to the Sunny Island and checks that the battery follows.

| Mode | 44039 (upper) | 44041 (lower) |
|---|---|---|
| `normal` | +100 % | −100 % |
| `charge` | −60.61 % (2 kW of 3.3 kW) | −60.61 % |
| `hold` | 0 % | −100 % |

The registers hold a percentage of the nominal power (S32, FIX2: 10000 =
100.00 %). SMA's Modbus manual (SI-Modbus-BA-en-12, chapter 6) describes this
window as the cyclic setpoint: "The originally configured operation mode (e.g.
increased self-consumption) is carried out within the limits." On the
inverter 40210 must be 1079 (external setting). The window is rewritten every
2 minutes; if the writes stop, the inverter returns to its own behaviour
after the timeout 41195 (300 s on the owner's installation, fallback 41193 =
2507). When the actual SoC reaches *Max SoC for grid charging*, `charge`
becomes `hold` until the SoC is 2 points below the limit. Without a valid
plan the mode is `normal`.

### Example: Monday, 7 Dec 2026 (planned with a wear cost of 0.20)

Prices: about 0.46 EUR at night, 0.87–1.04 EUR from 07:00 to 09:15. The
battery is at the reserve.

| Time | Mode | Why |
|---|---|---|
| 04:15–05:00 | `charge` 1.5 kWh | cheapest block of the night |
| 05:00–07:00 | `hold` | prices 0.48–0.73: the energy is worth more later |
| 07:00–09:15 | `normal` | the battery supplies the house at 0.87–1.04 EUR |
| 17:00–18:00 | `hold` | keeps the afternoon PV for the evening peak |

A grid-charged kWh costs (0.46 + 0.20 wear) / 0.865 ≈ 0.76 EUR when it comes
back out. Only the hours above that are worth charging for, and the house
needs about 1.3 kWh in them: exactly the 1.5 kWh × 0.865 that is charged.
With a wear cost of 0.12 the break-even falls to 0.67 EUR and it charges
2.0 kWh (04:00–05:00). With a full battery on Sunday afternoon it would instead cover the
Sunday evening, hold about 5 kWh through the cheap night and use it for the
Monday morning peak (1.04 EUR more savings than the inverter alone).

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
