"""Constants for smartCharge."""

DOMAIN = "smartcharge"

# Data sources
CONF_TIBBER_HOME = "tibber_home"
CONF_PV_ENTITIES = "pv_entities"
CONF_PV_ESTIMATE = "pv_estimate"
CONF_SOC_ENTITY = "soc_entity"
CONF_RESERVE_ENTITY = "reserve_entity"
CONF_HISTORY_DAYS = "history_days"
# Consumption: either one sensor, or calculated from these energy counters
CONF_CONSUMPTION_ENTITY = "consumption_entity"
CONF_GRID_IMPORT_ENERGY = "grid_import_energy"
CONF_GRID_EXPORT_ENERGY = "grid_export_energy"
CONF_PV_ENERGY = "pv_energy"
CONF_BATTERY_CHARGE_ENERGY = "battery_charge_energy"
CONF_BATTERY_DISCHARGE_ENERGY = "battery_discharge_energy"
# Live power sensors (ledger and inverter check)
CONF_GRID_IMPORT_POWER = "grid_import_power"
CONF_GRID_EXPORT_POWER = "grid_export_power"
CONF_CHARGE_POWER_ENTITY = "charge_power_entity"
CONF_DISCHARGE_POWER_ENTITY = "discharge_power_entity"
CONF_CONFLICT_SCRIPTS = "conflict_scripts"
# Optional modbus sensor reading register 44039 back (raw int32), to detect lost writes
CONF_SETPOINT_ENTITY = "setpoint_entity"

# Battery
CONF_CAPACITY = "capacity"
CONF_MIN_SOC = "min_soc"
CONF_MAX_POWER = "max_power"
CONF_CHARGE_POWER = "charge_power"
CONF_EFFICIENCY = "efficiency"
CONF_FEED_IN_PRICE = "feed_in_price"
CONF_WEAR_COST = "wear_cost"

# Inverter (SMA Sunny Island via the HA modbus integration)
CONF_MODBUS_HUB = "modbus_hub"
CONF_MODBUS_SLAVE = "modbus_slave"

DEFAULTS = {
    CONF_TIBBER_HOME: "",
    CONF_PV_ENTITIES: [
        "sensor.solar_solcast_pv_forecast_forecast_today",
        "sensor.solar_solcast_pv_forecast_forecast_tomorrow",
    ],
    CONF_PV_ESTIMATE: "pv_estimate",
    CONF_SOC_ENTITY: "sensor.sn_3001204277_battery_soc_total",
    CONF_RESERVE_ENTITY: "sensor.si_reserve_soc",
    CONF_HISTORY_DAYS: 28,
    CONF_GRID_IMPORT_ENERGY: "sensor.sn_3007912011_metering_total_absorbed",
    CONF_GRID_EXPORT_ENERGY: "sensor.sn_3007912011_metering_total_yield",
    CONF_PV_ENERGY: "sensor.sn_3007912011_pv_gen_meter",
    CONF_BATTERY_CHARGE_ENERGY: "sensor.sn_3001204277_battery_charge_total",
    CONF_BATTERY_DISCHARGE_ENERGY: "sensor.sn_3001204277_battery_discharge_total",
    CONF_GRID_IMPORT_POWER: "sensor.sn_3007912011_metering_power_absorbed",
    CONF_GRID_EXPORT_POWER: "sensor.sn_3007912011_metering_power_supplied",
    CONF_CHARGE_POWER_ENTITY: "sensor.sn_3001204277_battery_power_charge_total",
    CONF_DISCHARGE_POWER_ENTITY: "sensor.sn_3001204277_battery_power_discharge_total",
    CONF_CONFLICT_SCRIPTS: [
        "script.battery_charge",
        "script.lade_batterie_zwei_stunden_mit_voller_leistung",
        "script.batterie_nicht_entladen",
        "script.batterie_30_minuten_nicht_entladen",
        "script.batterie_nachtladung",
    ],
    CONF_CAPACITY: 20.0,
    CONF_MIN_SOC: 40.0,
    CONF_MAX_POWER: 3.3,
    CONF_CHARGE_POWER: 2.0,
    CONF_EFFICIENCY: 0.93,
    CONF_FEED_IN_PRICE: 0.11,
    CONF_WEAR_COST: 0.20,
    CONF_MODBUS_HUB: "modbus_hub",
    CONF_MODBUS_SLAVE: 3,
}

PV_ESTIMATES = ["pv_estimate", "pv_estimate10", "pv_estimate90"]

# Runtime settings (number entities, changeable without reload)
SET_MIN_BENEFIT = "min_benefit"
SET_MAX_GRID_CHARGE = "max_grid_charge"
SET_MAX_HOLD_HOURS = "max_hold_hours"
SET_MAX_CHARGE_SOC = "max_charge_soc"
SET_OVERRIDE_MINUTES = "override_minutes"
SETTING_DEFAULTS = {
    SET_MIN_BENEFIT: 0.02,  # EUR/kWh
    SET_MAX_GRID_CHARGE: 12.0,  # kWh per 24 h of plan
    SET_MAX_HOLD_HOURS: 24.0,  # h per 24 h of plan
    SET_MAX_CHARGE_SOC: 100.0,  # % up to which grid charging may go
    SET_OVERRIDE_MINUTES: 120.0,  # duration of a manual override
}

# Sunny Island battery power window: S32 FIX2 in percent of the nominal power,
# positive = discharge. SMA manual SI-Modbus-BA-en-12, chapter 6: "The Sunny
# Island can be cyclically controlled via specification of the minimum and
# maximum active power" (grid management parameters, cyclic writing allowed).
# Needs 40210 = 1079 (external setting); after 41195 s without a new setpoint the
# inverter applies 41193 (keep values / fallback values).
REG_UPPER = 44039  # maximum battery power (discharge limit)
REG_LOWER = 44041  # minimum battery power (charge limit, negative)
POWER_FREE = 10000  # 100.00 % of the nominal power
WRITE_GAP = 0.6  # seconds between the two register writes
CHECK_INTERVAL = 120  # s, decide, account, check and rewrite the setpoint this often
BACKOFF_MAX = 1800  # s, longest wait between retries after failed writes
SMA_NAN = (-2147483648.0, 2147483648.0, -21474836.48)  # S32 NaN, raw / unsigned / scaled 0.01
REFRESH_SLACK = 10  # s, timer jitter: a rewrite is due after CHECK_INTERVAL - this
CHARGE_LIMIT_HYSTERESIS = 2.0  # percent points below the limit before charging again
PLAN_MAX_AGE = 1800  # s a plan stays valid when refreshes fail
FOLLOW_FULL_SOC = 90.0  # percent, above this a low charge power is no mismatch

OVERRIDE_AUTO = "auto"
OVERRIDE_AUTO_HOLD = "auto_hold"  # plan without grid charging
AUTO_MODES = (OVERRIDE_AUTO, OVERRIDE_AUTO_HOLD)  # permanent, no expiry
SUMMARY_HOURS = 24  # window of the accumulated values
FULL_SOC = 99.5  # percent, above this the inverter stops charging

# Input checks
SOC_MAX_AGE = 1800  # s a last valid SoC may be reused during a dropout
SOC_MAX_JUMP = 15.0  # percent points within SOC_JUMP_WINDOW = glitch
SOC_JUMP_WINDOW = 1800  # s
RESERVE_MAX_DEVIATION = 10.0  # percent points from the configured reserve
PV_MAX_AGE = 86400  # s, older Solcast data counts as stale

# Inverter check
FOLLOW_GRACE = 360  # s after a mode change before checking (sensor lag)
FOLLOW_MISMATCH = 600  # s of mismatch before raising a problem
WRITE_FAIL_PROBLEM = 3  # consecutive failed writes before a problem
