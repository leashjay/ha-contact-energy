"""Client for Contact Energy's usage API."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import logging
import math
import re
import threading
import time
from typing import Any
from urllib.parse import quote, urlencode

import requests

from .nz_time import contact_today

_LOGGER = logging.getLogger(__name__)


def has_usage_data(raw: Iterable[Any]) -> bool:
    """Return whether a day's answer has any hour with a value, even zero.

    An empty answer, or one whose hours have no value at all, says nothing
    about the day; hours with a value of 0 say it had no usage.
    """
    return any(
        isinstance(point, dict) and point.get("value") not in (None, "")
        for point in raw
    )


URL_BASE = "https://api.contact-digital-prod.net"

# The web app's API gateway key: the x-api-key in myaccount.contact.co.nz's
# main.<hash>.esm.js. Every visitor's browser gets it, so it isn't a user
# secret, but Contact can rotate it. The gateway currently accepts both; the
# second comes from the contact-energy-nz package. A client starts with the
# first and switches for good if the gateway rejects it (HTTP 403).
API_KEYS = (
    "z840P4lQCH9TqcjC9L2pP157DZcZJMcr5tVQCvyx",
    "kbIthASA7e1M3NmpMdGrn2Yqe0yHcCjL4QNPSUij",
)
CONTACT_ENERGY_API_KEY = API_KEYS[0]

_TIMEOUT = (10, 30)

# Contact answers an expired login token with HTTP 502, not 401/403, so the
# token cannot be detected as rejected. Sign in again once it is this old
# (seconds), and once more after a failed usage request unless it was issued
# just now.
TOKEN_MAX_AGE = 30 * 60
TOKEN_JUST_ISSUED = 60

# Answers to a usage request that may mean the login token is no longer accepted.
_AUTH_REJECTED = (requests.codes.unauthorized, requests.codes.forbidden)

# Spacing between requests a client makes in one call (a date range, then a
# day it didn't cover), matching the coordinator's spacing between days.
REQUEST_SPACING_SECONDS = 0.2

# Most days of hourly usage asked for in one request.
RANGE_DAYS = 31

# How long days fetched in one range request are kept for the calls that
# ask for them one by one (seconds). Long enough for the coordinator to walk
# through the range, short enough that a later run fetches afresh.
RANGE_CACHE_SECONDS = 600

_DATE_FORMAT = "%Y-%m-%dT%H:%M:%S.%f%z"

# A bill rate per kWh, or daily charge, outside these (NZD) is taken as
# misread rather than shown.
_MAX_RATE_PER_KWH = 2.0
# A non-zero rate below this is more likely dollars read as cents.
_MIN_RATE_PER_KWH = 0.02
_MAX_DAILY_CHARGE = 20.0


class ContactEnergyError(Exception):
    """Talking to Contact Energy failed."""


class CannotConnect(ContactEnergyError):
    """Contact Energy could not be reached or gave an unusable answer."""


class InvalidAuth(ContactEnergyError):
    """Contact Energy refused the email address or password."""


class NoAccount(ContactEnergyError):
    """The login has no account with a contract."""


@dataclass(frozen=True, slots=True)
class BillDetails:
    """The numbers read from the current bill; None for anything not read safely.

    Only these values are kept: never the bill itself, which carries the
    customer's name and address.
    """

    # NZD per kWh
    peak_rate: float | None = None
    offpeak_rate: float | None = None
    # NZD per day
    daily_charge: float | None = None
    next_bill_date: date | None = None
    # NZD
    next_bill_amount: float | None = None


@dataclass(slots=True)
class _RangeFetch:
    """The days of one range request not yet handed out."""

    first: date
    last: date
    fetched_at: float
    # Days the response had points for; any other day from first to last
    # wasn't covered and is fetched on its own.
    days: dict[date, list[dict[str, Any]]]
    # Days already returned: asking for one again starts a new fetch.
    handed_out: set[date] = field(default_factory=set)


@dataclass(frozen=True, slots=True)
class Session:
    """Everything a signed-in client knows about the login."""

    # Kept out of repr so a logged or printed Session can't leak them (the
    # account and contract numbers too).
    token: str = field(repr=False)
    # time.monotonic() when the token was issued
    issued_at: float
    session: str = field(repr=False)
    account_id: str = field(repr=False)
    electricity_contract: str = field(repr=False)
    gas_contract: str | None = field(repr=False)
    # Contact's business partner id, needed for the bill; None if the login
    # didn't give one.
    business_partner: str | None = field(default=None, repr=False)


class ContactEnergyClient:
    """Signs in to Contact Energy and fetches usage.

    Every method makes blocking HTTP requests, so Home Assistant calls them
    in its executor. The scheduled refresh and the background backfill share
    one client, so signing in is serialised with a lock.
    """

    def __init__(self, email: str, password: str) -> None:
        """Initialise the client; nothing is sent until the first sign-in."""
        self._email = email
        self._password = password
        self._session: Session | None = None
        # Set once Contact refuses the password. Sending it again could lock
        # the Contact account, so this client never tries again; Home
        # Assistant creates a new client after the user re-enters it.
        self._credentials_refused = False
        # Set once a rejected API key has been logged as a warning.
        self._api_key_warned = False
        self._api_key = API_KEYS[0]
        self._lock = threading.Lock()
        # Whether to ask for date ranges. Some clients have found Contact
        # answers a range with only its first day; once that is seen, this
        # client asks for one day per request.
        self._use_ranges = True
        # Whether a range request failed in this run (since forget_range); the
        # rest of the run then asks for one day per request.
        self._range_failed = False
        self._range: _RangeFetch | None = None
        self._range_lock = threading.Lock()

    @property
    def session(self) -> Session | None:
        """The current sign-in, or None before the first one."""
        return self._session

    def sign_in(self) -> Session:
        """Sign in, open a session and look up the account and contracts.

        Raises InvalidAuth if the email address or password is refused,
        NoAccount if the login has no usable account or contract, and
        CannotConnect for anything else that goes wrong.
        """
        with self._lock:
            return self._sign_in_locked()

    def ensure_signed_in(self) -> Session:
        """Return the current sign-in, signing in first if there is none or it is old."""
        with self._lock:
            current = self._session
            if current is None or _age(current) > TOKEN_MAX_AGE:
                if current is not None:
                    _LOGGER.debug(
                        "Login token is %d s old; signing in again", _age(current)
                    )
                return self._sign_in_locked()
            return current

    def fetch_hourly_usage(
        self, day: date, through: date | None = None
    ) -> list[dict[str, Any]]:
        """Return the hourly usage points for one day; empty if none are published yet.

        With `through` (the last day the caller will ask for), the first call
        asks Contact for the days from `day` to `through` (at most RANGE_DAYS)
        in one request and keeps them for the calls for the following days.
        A day the range didn't cover is requested on its own, so each day
        succeeds or fails exactly as a one-day request would. If such a day
        then has points, Contact didn't honour the range, and from then on
        this client requests one day at a time. Days not yet published (the
        API runs about two days late) are empty either way, so they don't
        count against the range. A range request that fails switches the
        rest of the run (until forget_range) to one day at a time.
        """
        with self._range_lock:
            current = self._range
            if (
                current is not None
                and current.first <= day <= current.last
                and day not in current.handed_out
                and time.monotonic() - current.fetched_at < RANGE_CACHE_SECONDS
            ):
                current.handed_out.add(day)
                if day in current.days:
                    return current.days.pop(day)
                return self._fetch_uncovered_day(day)
            self._range = None
            if (
                through is None
                or through <= day
                or not self._use_ranges
                or self._range_failed
            ):
                return self._fetch_day(day)
            last = min(through, day + timedelta(days=RANGE_DAYS - 1))
            session = self.ensure_signed_in()
            raw = self._request_range(session, day, last)
            if raw is None:
                # The day is then requested on its own, with the usual retry
                # and handling of a failing day, and so is every later one
                # in this run.
                self._range_failed = True
                time.sleep(REQUEST_SPACING_SECONDS)
                return self._fetch_day(day)
            self._range = _RangeFetch(
                day,
                last,
                time.monotonic(),
                _split_by_day(raw, day, last),
                handed_out={day},
            )
            if day in self._range.days:
                return self._range.days.pop(day)
            time.sleep(REQUEST_SPACING_SECONDS)
            return self._fetch_uncovered_day(day)

    def fetch_bill_details(self) -> BillDetails:
        """Return the rates, daily charge and next bill from the current bill.

        Only numbers and dates are read from the response; it is never kept,
        logged or put in an error. Raises NoAccount if the login gave no
        business partner id, CannotConnect if the bill can't be fetched.
        """
        session = self.ensure_signed_in()
        if not session.business_partner:
            raise NoAccount
        query = urlencode({"ba": session.account_id, "bp": session.business_partner})
        try:
            response = requests.get(
                f"{URL_BASE}/interactive-bill?{query}",
                # The same headers as the customer and usage requests: which
                # one this endpoint checks hasn't been confirmed.
                headers={
                    "x-api-key": self._api_key,
                    "session": session.session,
                    "authorization": session.token,
                },
                timeout=_TIMEOUT,
            )
        except requests.RequestException as err:
            _LOGGER.debug("Failed to fetch the bill: %s", type(err).__name__)
            raise CannotConnect from None
        if response.status_code != requests.codes.ok:
            _LOGGER.debug("Failed to fetch the bill: HTTP %s", response.status_code)
            raise CannotConnect
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            _LOGGER.debug("Failed to fetch the bill: unexpected response")
            raise CannotConnect
        return parse_bill(data)

    def forget_range(self) -> None:
        """Drop the days kept from a range request and allow ranges again."""
        with self._range_lock:
            self._range = None
            self._range_failed = False

    def _request_range(
        self, session: Session, first: date, last: date
    ) -> list[dict[str, Any]] | None:
        """Request hourly usage from first to last once; None if that fails.

        No signing in again and retrying, and only a debug message: a range
        is an optimisation, and the days it was for are then requested one
        at a time, which retries and reports failures as usual.
        """
        try:
            response = self._post_usage(
                session.token,
                session.account_id,
                session.electricity_contract,
                "hourly",
                first.isoformat(),
                last.isoformat(),
            )
        except requests.RequestException as err:
            _LOGGER.debug(
                "Usage request for %s to %s failed (%s); fetching one day at a time",
                first,
                last,
                type(err).__name__,
            )
            return None
        try:
            data = (
                response.json() if response.status_code == requests.codes.ok else None
            )
        except ValueError:
            data = None
        if not isinstance(data, list):
            _LOGGER.debug(
                "Usage request for %s to %s failed (HTTP %s); fetching one day at a time",
                first,
                last,
                response.status_code,
            )
            return None
        return data

    def _fetch_day(self, day: date) -> list[dict[str, Any]]:
        session = self.ensure_signed_in()
        day_text = day.isoformat()
        return self._fetch_usage(
            session, lambda s: s.electricity_contract, "hourly", day_text, day_text
        )

    def _fetch_uncovered_day(self, day: date) -> list[dict[str, Any]]:
        """Fetch a day a range request didn't cover, noting if it has points after all."""
        raw = self._fetch_day(day)
        if has_usage_data(raw) and self._use_ranges:
            _LOGGER.info(
                "Contact Energy left out days with usage when asked for a date "
                "range; fetching one day per request from now on"
            )
            self._use_ranges = False
        return raw

    def fetch_gas_usage(self, start: date, end: date) -> list[dict[str, Any]]:
        """Return the monthly gas usage points between two days; empty if none.

        Gas meters are read monthly, and Contact reports no cost for gas.
        Raises NoAccount if the login has no gas contract.
        """
        session = self.ensure_signed_in()
        return self._fetch_usage(
            session,
            _gas_contract,
            "monthly",
            start.isoformat(),
            end.isoformat(),
        )

    def _sign_in_locked(self) -> Session:
        if self._credentials_refused:
            # No request: the password was already refused once.
            raise InvalidAuth
        token, business_partner = self._request_token()
        issued_at = time.monotonic()
        session_id = self._request_session()
        account_id, contract_ids, customer_bp = self._load_account(session_id)
        electricity, gas = _pick_contracts(
            contract_ids,
            self._find_hourly_contract(token, account_id, contract_ids)
            if len(contract_ids) > 1
            else None,
        )
        # Assigned in one step so other threads never see a half-finished sign-in.
        self._session = Session(
            token=token,
            issued_at=issued_at,
            session=session_id,
            account_id=account_id,
            electricity_contract=electricity,
            gas_contract=gas,
            business_partner=business_partner or customer_bp,
        )
        _LOGGER.debug("Signed in")
        return self._session

    def _request_token(self) -> tuple[str, str | None]:
        """Return the login token, and the business partner id if the answer has one."""
        others = [k for k in API_KEYS if k != self._api_key]
        for key in (self._api_key, *others[:1]):
            try:
                response = requests.post(
                    f"{URL_BASE}/login/v2",
                    json={"username": self._email, "password": self._password},
                    headers={"x-api-key": key},
                    timeout=_TIMEOUT,
                    allow_redirects=False,
                )
            except requests.RequestException as err:
                # Only the exception type is logged: its text can include the URL.
                _LOGGER.debug("Failed to sign in: %s", type(err).__name__)
                raise CannotConnect from None
            if response.status_code != requests.codes.forbidden:
                # The gateway accepted this key; keep using it.
                self._api_key = key
                break
            log = _LOGGER.debug if self._api_key_warned else _LOGGER.warning
            log("Contact Energy's API rejected the API key; trying another")
            self._api_key_warned = True
        # Contact answers a wrong email or password with 401. Anything else
        # (400, 403 from its gateway, 429, 5xx) says nothing about the password.
        if response.status_code == requests.codes.unauthorized:
            _LOGGER.debug("Contact Energy refused the email address or password")
            self._credentials_refused = True
            self._session = None
            raise InvalidAuth
        if response.status_code != requests.codes.ok:
            _LOGGER.debug("Failed to sign in: HTTP %s", response.status_code)
            raise CannotConnect
        try:
            data = response.json()
            token = data["token"]
        except ValueError, KeyError, TypeError:
            _LOGGER.debug("Failed to sign in: unexpected response")
            raise CannotConnect from None
        if not isinstance(token, str) or not token:
            _LOGGER.debug("Failed to sign in: unexpected response")
            raise CannotConnect
        return token, _id_or_none(data.get("bp"))

    def _request_session(self) -> str:
        try:
            response = requests.post(
                f"{URL_BASE}/login/v2/refresh",
                json={"username": self._email, "password": self._password},
                headers={"x-api-key": self._api_key},
                timeout=_TIMEOUT,
                allow_redirects=False,
            )
        except requests.RequestException as err:
            _LOGGER.debug("Failed to open a session: %s", type(err).__name__)
            raise CannotConnect from None
        if response.status_code != requests.codes.ok:
            _LOGGER.debug("Failed to open a session: HTTP %s", response.status_code)
            raise CannotConnect
        try:
            session_id = response.json()["session"]
        except ValueError, KeyError, TypeError:
            _LOGGER.debug("Failed to open a session: unexpected response")
            raise CannotConnect from None
        if not isinstance(session_id, str) or not session_id:
            _LOGGER.debug("Failed to open a session: unexpected response")
            raise CannotConnect
        return session_id

    def _load_account(self, session_id: str) -> tuple[str, list[str], str | None]:
        """Return the first account's id, contract ids and business partner id.

        Contract ids are in listed order; the business partner id is None if
        the answer has none.
        """
        try:
            response = requests.get(
                f"{URL_BASE}/customer/v2?{urlencode({'fetchAccounts': 'true'})}",
                headers={"x-api-key": self._api_key, "session": session_id},
                timeout=_TIMEOUT,
                allow_redirects=False,
            )
        except requests.RequestException as err:
            _LOGGER.debug("Failed to fetch customer accounts: %s", type(err).__name__)
            raise CannotConnect from None
        if response.status_code != requests.codes.ok:
            _LOGGER.debug(
                "Failed to fetch customer accounts: HTTP %s", response.status_code
            )
            raise CannotConnect
        try:
            data = response.json()
        except ValueError:
            _LOGGER.debug("Failed to fetch customer accounts: unexpected response")
            raise CannotConnect from None
        # An empty account or contract list is NoAccount; any other unexpected
        # shape is CannotConnect, so it's retried.
        accounts = data.get("accounts") if isinstance(data, dict) else None
        if not isinstance(accounts, list):
            _LOGGER.debug("Failed to fetch customer accounts: unexpected response")
            raise CannotConnect
        if not accounts:
            _LOGGER.debug("Customer has no account")
            raise NoAccount
        account = accounts[0]
        contracts = account.get("contracts") if isinstance(account, dict) else None
        if not isinstance(contracts, list):
            _LOGGER.debug("Failed to fetch customer accounts: unexpected response")
            raise CannotConnect
        if not contracts:
            _LOGGER.debug("Customer's account has no contract")
            raise NoAccount
        account_id = account.get("id")
        first = (
            contracts[0].get("contractId") if isinstance(contracts[0], dict) else None
        )
        if account_id in (None, "") or first in (None, ""):
            _LOGGER.debug("Failed to fetch customer accounts: unexpected response")
            raise CannotConnect
        ids = [
            str(c["contractId"])
            for c in contracts
            if isinstance(c, dict) and c.get("contractId") not in (None, "")
        ]
        bp = data.get("bp") if isinstance(data, dict) else None
        return str(account_id), ids, _id_or_none(bp)

    def _find_hourly_contract(
        self, token: str, account_id: str, contract_ids: list[str]
    ) -> str | None:
        """Return the one contract that serves hourly usage, or None if unsure.

        Probes a day far enough back to have been published (Contact Energy
        runs about two days late). Gas contracts answer HTTP 502 here. A
        contract only counts if it returns usage data, and only when exactly
        one contract does: a one-off failure on the electricity contract must
        not swap the two. Runs while signing in, so it makes each request
        once and never signs in itself.
        """
        day = (contact_today() - timedelta(days=3)).isoformat()
        serving = []
        for contract_id in contract_ids:
            try:
                response = self._post_usage(
                    token, account_id, contract_id, "hourly", day, day
                )
            except requests.RequestException as err:
                _LOGGER.debug("Contract probe failed: %s", type(err).__name__)
                continue
            if response.status_code != requests.codes.ok:
                continue
            try:
                data = response.json()
            except ValueError:
                continue
            if isinstance(data, list) and data:
                serving.append(contract_id)
        if len(serving) == 1:
            return serving[0]
        if len(serving) > 1:
            _LOGGER.debug("Several contracts serve hourly usage; keeping listed order")
        return None

    def _fetch_usage(
        self,
        session: Session,
        contract_of: Callable[[Session], str],
        interval: str,
        date_from: str,
        date_to: str,
    ) -> list[dict[str, Any]]:
        """Request usage, signing in again and retrying once if the token may be stale.

        contract_of picks the contract from a session, so a retry uses the
        contract found by the new sign-in.
        """
        response = self._request_usage(
            session, contract_of(session), interval, date_from, date_to
        )
        if (
            response.status_code >= 500 or response.status_code in _AUTH_REJECTED
        ) and _age(session) > TOKEN_JUST_ISSUED:
            _LOGGER.debug(
                "Usage request returned HTTP %s; signing in again and retrying",
                response.status_code,
            )
            session = self._renew(session)
            response = self._request_usage(
                session, contract_of(session), interval, date_from, date_to
            )
        if response.status_code != requests.codes.ok:
            _LOGGER.debug(
                "Failed to fetch %s usage for %s to %s: HTTP %s",
                interval,
                date_from,
                date_to,
                response.status_code,
            )
            raise CannotConnect
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, list):
            _LOGGER.debug(
                "Failed to fetch %s usage for %s to %s: unexpected response",
                interval,
                date_from,
                date_to,
            )
            raise CannotConnect
        if not data:
            _LOGGER.debug(
                "No %s usage returned for %s to %s", interval, date_from, date_to
            )
        return data

    def _renew(self, stale: Session) -> Session:
        """Sign in again, unless another thread already did since `stale` was issued."""
        with self._lock:
            current = self._session
            if current is not None and current is not stale:
                return current
            return self._sign_in_locked()

    def _request_usage(
        self,
        session: Session,
        contract_id: str,
        interval: str,
        date_from: str,
        date_to: str,
    ) -> requests.Response:
        try:
            return self._post_usage(
                session.token,
                session.account_id,
                contract_id,
                interval,
                date_from,
                date_to,
            )
        except requests.RequestException as err:
            _LOGGER.debug(
                "Failed to fetch %s usage for %s to %s: %s",
                interval,
                date_from,
                date_to,
                type(err).__name__,
            )
            raise CannotConnect from None

    def _post_usage(
        self,
        token: str,
        account_id: str,
        contract_id: str,
        interval: str,
        date_from: str,
        date_to: str,
    ) -> requests.Response:
        """POST one usage request. Raises requests.RequestException like requests.post."""
        query = urlencode(
            {"ba": account_id, "interval": interval, "from": date_from, "to": date_to}
        )
        return requests.post(
            f"{URL_BASE}/usage/v2/{quote(contract_id, safe='')}?{query}",
            headers={"x-api-key": self._api_key, "authorization": token},
            timeout=_TIMEOUT,
            allow_redirects=False,
        )


def _age(session: Session) -> float:
    """Seconds since the session's token was issued."""
    return time.monotonic() - session.issued_at


def _gas_contract(session: Session) -> str:
    if session.gas_contract is None:
        raise NoAccount
    return session.gas_contract


def _pick_contracts(
    contract_ids: list[str], hourly: str | None
) -> tuple[str, str | None]:
    """Return the electricity contract and the gas contract (if any).

    The API has no field distinguishing electricity from gas, and the
    contracts are not in a fixed order: on some dual-fuel accounts the gas
    contract comes first. Only the electricity contract serves hourly usage,
    so the one contract the probe found serving it is electricity. Unless
    exactly one did (e.g. the API is down), keep the listed order: first is
    electricity, second is gas.
    """
    if hourly is not None:
        others = [c for c in contract_ids if c != hourly]
        return hourly, (others[0] if others else None)
    return contract_ids[0], (contract_ids[1] if len(contract_ids) > 1 else None)


def _id_or_none(value: Any) -> str | None:
    """Return an id from a response as text; None if it is missing or not an id."""
    if isinstance(value, bool) or not isinstance(value, str | int) or value == "":
        return None
    return str(value)


def _split_by_day(
    raw: list[dict[str, Any]], first: date, last: date
) -> dict[date, list[dict[str, Any]]]:
    """Group usage points by the day Contact dated them, from first to last.

    Points dated outside those days are dropped. A point whose date can't be
    read goes with the first day, where reading the points reports it.
    """
    days: dict[date, list[dict[str, Any]]] = {}
    for point in raw:
        try:
            day = datetime.strptime(point["date"], _DATE_FORMAT).date()
        except AttributeError, KeyError, TypeError, ValueError:
            day = first
        if first <= day <= last:
            days.setdefault(day, []).append(point)
    return days


# Words in a charge's description that mark the off-peak rate.
_OFFPEAK_WORDS = re.compile(r"off[\s-]?peak|night|free", re.IGNORECASE)
# A time range such as "9PM - 7AM" or "21:00-07:00".
_TIME_RANGE = re.compile(
    r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*(?:-|–|to)\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?",
    re.IGNORECASE,
)


def parse_bill(data: dict[str, Any]) -> BillDetails:
    """Read the rates, daily charge and next bill from a bill response.

    The format comes from another project's parser and hasn't been checked
    against a real bill, so anything unexpected is left as None rather than
    guessed. A variable charge is off-peak if its description says so or
    names a time range over midnight, otherwise peak; gas charges are
    ignored. A rate is only given when every charge of its kind has the same
    price, and neither is given if any charge is outside 2 cents to $2 per
    kWh (other than free).
    """
    peak: set[float] = set()
    offpeak: set[float] = set()
    for description, price in _charges(data.get("VariableCharges"), "cents"):
        if "gas" in description.lower():
            continue
        if price > _MAX_RATE_PER_KWH or 0 < price < _MIN_RATE_PER_KWH:
            # Not a rate per kWh, or in the wrong unit: neither rate can be
            # trusted.
            peak.add(math.nan)
            offpeak.add(math.nan)
            continue
        (offpeak if _is_offpeak(description) else peak).add(price)
    return BillDetails(
        peak_rate=_only(peak),
        offpeak_rate=_only(offpeak),
        daily_charge=_daily_charge(data.get("FixedCharges")),
        next_bill_date=_date(data.get("NextBillDate")),
        next_bill_amount=_amount(data.get("TotalAmount")),
    )


def _charges(raw: Any, default_currency: str) -> list[tuple[str, float]]:
    """Return (description, NZD price) for each readable charge."""
    charges = []
    for charge in raw if isinstance(raw, list) else []:
        if not isinstance(charge, dict):
            continue
        price = _amount(charge.get("Price"))
        if price is None or price < 0:
            continue
        currency = str(charge.get("CurrencyType") or default_currency).lower()
        if currency == "cents":
            price /= 100
        elif currency != "dollars":
            continue
        description = charge.get("Description")
        charges.append((description if isinstance(description, str) else "", price))
    return charges


def _is_offpeak(description: str) -> bool:
    if _OFFPEAK_WORDS.search(description):
        return True
    if (match := _TIME_RANGE.search(description)) is None:
        return False
    start = _hour(match.group(1), match.group(2), match.group(3))
    end = _hour(match.group(4), match.group(5), match.group(6))
    return start is not None and end is not None and end <= start


def _hour(hour: str, minute: str | None, meridiem: str | None) -> float | None:
    """Return a time of day in hours (e.g. 21.5), or None if it isn't one."""
    value = int(hour)
    if meridiem:
        if not 1 <= value <= 12:
            return None
        value = value % 12 + (12 if meridiem.lower() == "pm" else 0)
    elif value > 24:
        return None
    return value % 24 + int(minute or 0) / 60


def _only(prices: set[float]) -> float | None:
    """Return the one price in the set, or None if there are none or several."""
    if len(prices) != 1:
        return None
    price = next(iter(prices))
    return None if math.isnan(price) else round(price, 5)


def _daily_charge(raw: Any) -> float | None:
    """Return the daily charge: the ZCODLY line, else the only fixed charge."""
    lines = [c for c in raw if isinstance(c, dict)] if isinstance(raw, list) else []
    daily = [c for c in lines if c.get("LineItemType") == "ZCODLY"] or (
        lines if len(lines) == 1 else []
    )
    charges = _charges(daily, "dollars")
    if len(charges) != 1 or charges[0][1] > _MAX_DAILY_CHARGE:
        return None
    return round(charges[0][1], 5)


def _amount(value: Any) -> float | None:
    """Return a money amount from a number or text such as "$1,234.50"."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip().replace("$", "").replace(",", "")
    try:
        amount = float(value)
    except TypeError, ValueError:
        return None
    return amount if math.isfinite(amount) else None


def _date(value: Any) -> date | None:
    """Return the date from text such as "2026-09-17T00:00:00+13:00"."""
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None
