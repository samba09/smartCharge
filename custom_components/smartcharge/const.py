"""Constants for smartCharge."""

DOMAIN = "smartcharge"

# Data sources
CONF_TIBBER_HOME = "tibber_home"
CONF_PV_ENTITIES = "pv_entities"
CONF_PV_ESTIMATE = "pv_estimate"
CONF_CONSUMPTION_ENTITY = "consumption_entity"
CONF_SOC_ENTITY = "soc_entity"
CONF_RESERVE_ENTITY = "reserve_entity"
CONF_CHARGE_POWER_ENTITY = "charge_power_entity"
CONF_HISTORY_DAYS = "history_days"

# Battery
CONF_CAPACITY = "capacity"
CONF_MIN_SOC = "min_soc"
CONF_MAX_POWER = "max_power"
CONF_CHARGE_POWER = "charge_power"
CONF_EFFICIENCY = "efficiency"
CONF_FEED_IN_PRICE = "feed_in_price"
CONF_WEAR_COST = "wear_cost"
CONF_MIN_BENEFIT = "min_benefit"

# Inverter (SMA Sunny Island via the HA modbus integration)
CONF_MODBUS_HUB = "modbus_hub"
CONF_MODBUS_SLAVE = "modbus_slave"

DEFAULTS = {
    CONF_TIBBER_HOME: "",
    CONF_PV_ENTITIES: [
        "sensor.solcast_pv_forecast_forecast_today",
        "sensor.solcast_pv_forecast_forecast_tomorrow",
    ],
    CONF_PV_ESTIMATE: "pv_estimate",
    CONF_HISTORY_DAYS: 28,
    CONF_CAPACITY: 20.0,
    CONF_MIN_SOC: 40.0,
    CONF_MAX_POWER: 3.3,
    CONF_CHARGE_POWER: 2.0,
    CONF_EFFICIENCY: 0.93,
    CONF_FEED_IN_PRICE: 0.11,
    CONF_WEAR_COST: 0.20,
    CONF_MIN_BENEFIT: 0.02,
    CONF_MODBUS_HUB: "modbus_hub",
    CONF_MODBUS_SLAVE: 3,
}

PV_ESTIMATES = ["pv_estimate", "pv_estimate10", "pv_estimate90"]

# Sunny Island battery power window, int32 in W, positive = discharge.
REG_UPPER = 44039  # maximum battery power (discharge limit)
REG_LOWER = 44041  # minimum battery power (charge limit, negative)
POWER_FREE = 10000  # W, window used in mode NORMAL
WRITE_GAP = 0.6  # seconds between the two register writes
REFRESH_INTERVAL = 120  # seconds, the inverter forgets the setpoint otherwise

OVERRIDE_AUTO = "auto"
SUMMARY_HOURS = 24  # window of the accumulated values
FULL_SOC = 99.5  # percent, above this the inverter stops charging
