"""Test helpers shared by the Home Assistant level tests."""

from datetime import date
import time

from custom_components.contact_energy.api import NoAccount, Session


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
        self.days: list[date] = []
        self.gas_requests: list[tuple[date, date]] = []
        self.sign_in_calls = 0
        self.events: list[str] | None = None

    def ensure_signed_in(self) -> Session:
        self.sign_in_calls += 1
        if "sign_in" in self.errors:
            raise self.errors["sign_in"]
        return self.session

    def fetch_hourly_usage(self, day: date) -> list[dict]:
        self.days.append(day)
        if self.events is not None:
            self.events.append("fetch")
            time.sleep(0.002)
        if day in self.errors:
            raise self.errors[day]
        return self.hourly.get(day, [])

    def fetch_gas_usage(self, start: date, end: date) -> list[dict]:
        self.gas_requests.append((start, end))
        if self.session is None or self.session.gas_contract is None:
            raise NoAccount
        if "gas" in self.errors:
            raise self.errors["gas"]
        return self.gas


def hour_point(day, hour, value, dollars="0.10", offpeak="0.00"):
    return {
        "date": f"{day.isoformat()}T{hour:02d}:00:00.000+1300",
        "value": value,
        "dollarValue": dollars,
        "offpeakValue": offpeak,
        "currency": "NZD",
    }
