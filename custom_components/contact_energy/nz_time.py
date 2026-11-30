"""New Zealand dates and times, for the API client and the coordinator."""

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

# Contact Energy only supplies New Zealand. Its days, and the times on its
# usage points, are New Zealand time whatever Home Assistant's time zone is.
CONTACT_TIME_ZONE = ZoneInfo("Pacific/Auckland")


def contact_today() -> date:
    """Return today's date in New Zealand."""
    return datetime.now(CONTACT_TIME_ZONE).date()


def contact_midnight(day: date) -> datetime:
    """Return the start of a New Zealand day."""
    return datetime.combine(day, time(), CONTACT_TIME_ZONE)
