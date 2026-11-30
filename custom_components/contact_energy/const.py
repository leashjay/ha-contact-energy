"""Constants for the Contact Energy integration."""

from datetime import timedelta

DOMAIN = "contact_energy"
TITLE = "Contact Energy"
SENSOR_USAGE_NAME = "Contact Energy Usage"
SENSOR_GAS_USAGE_NAME = "Contact Energy Gas Usage"
CONF_USAGE_DAYS = "usage_days"
CONF_ENABLE_GAS = "enable_gas"
CONF_GAS_PRICE_PER_KWH = "gas_price_per_kwh"
# Rates (NZD per kWh) that replace the bill's; absent means use the bill.
CONF_PEAK_RATE = "peak_rate"
CONF_OFFPEAK_RATE = "offpeak_rate"
DEFAULT_USAGE_DAYS = 90
# Upper bound for "days of usage": stops a typo sending thousands of requests to Contact.
MAX_USAGE_DAYS = 365

# The API has a ~2 day data lag (see README), so polling more often than
# this can't surface anything new.
UPDATE_INTERVAL = timedelta(hours=6)

# How many trailing days each scheduled refresh re-fetches: well beyond the
# ~2 day data lag, as a margin for late-settling data. Older days are only
# fetched by the background backfill.
RECENT_DAYS = 7

# Gas meters are read monthly, so one wide request per refresh is enough.
GAS_LOOKBACK_MONTHS = 24

KWH_STATISTIC_ID = f"{DOMAIN}:energy_consumption"
DOLLAR_STATISTIC_ID = f"{DOMAIN}:energy_consumption_dollars"
OFFPEAK_KWH_STATISTIC_ID = f"{DOMAIN}:free_energy_consumption"
GAS_KWH_STATISTIC_ID = f"{DOMAIN}:gas_consumption"
GAS_DOLLAR_STATISTIC_ID = f"{DOMAIN}:gas_consumption_dollars"
