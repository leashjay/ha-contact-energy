"""Test helpers shared by the Home Assistant level tests."""

from datetime import date, datetime
import time
from zoneinfo import ZoneInfo

from custom_components.contact_energy.api import (
    BillDetails,
    CannotConnect,
    NoAccount,
    Session,
)

NZ = ZoneInfo("Pacific/Auckland")


class FakeClient:
    """Stands in for ContactEnergyClient; runs in the executor like it."""

    def __init__(self, *, gas: bool = False) -> None:
        self.session: Session | None = Session(
            token="tok",
            issued_at=time.monotonic(),
            session="sess",
            account_id="1",
            electricity_contract="10",
            gas_contract="20" if gas else None,
        )
        self.hourly: dict[date, list[dict]] = {}
        self.gas: list[dict] = []
        self.errors: dict[object, Exception] = {}
        # Days that fail on the next request only.
        self.fail_once: set[date] = set()
        self.days: list[date] = []
        self.gas_requests: list[tuple[date, date]] = []
        self.sign_in_calls = 0
        self.events: list[str] | None = None
        # The last day each hourly request said it would ask for.
        self.throughs: list[date | None] = []
        self.bill: BillDetails | Exception = BillDetails()
        self.bill_requests = 0
        self.forgets = 0

    def ensure_signed_in(self) -> Session:
        self.sign_in_calls += 1
        if "sign_in" in self.errors:
            raise self.errors["sign_in"]
        return self.session

    def fetch_hourly_usage(self, day: date, through: date | None = None) -> list[dict]:
        self.days.append(day)
        self.throughs.append(through)
        if self.events is not None:
            self.events.append("fetch")
            time.sleep(0.002)
        if day in self.errors:
            raise self.errors[day]
        if day in self.fail_once:
            self.fail_once.discard(day)
            raise CannotConnect
        return self.hourly.get(day, [])

    def forget_range(self) -> None:
        self.forgets += 1

    def fetch_bill_details(self) -> BillDetails:
        self.bill_requests += 1
        if self.events is not None:
            self.events.append("bill")
        if isinstance(self.bill, Exception):
            raise self.bill
        return self.bill

    def fetch_gas_usage(self, start: date, end: date) -> list[dict]:
        self.gas_requests.append((start, end))
        if self.session is None or self.session.gas_contract is None:
            raise NoAccount
        if "gas" in self.errors:
            raise self.errors["gas"]
        return self.gas


def hour_point(day, hour, value, dollars="0.10", offpeak="0.00"):
    """A usage point as Contact sends it, at New Zealand time for that day."""
    start = datetime(day.year, day.month, day.day, hour, tzinfo=NZ)
    return {
        "date": start.strftime("%Y-%m-%dT%H:%M:%S.000%z"),
        "value": value,
        "dollarValue": dollars,
        "offpeakValue": offpeak,
        "currency": "NZD",
    }
