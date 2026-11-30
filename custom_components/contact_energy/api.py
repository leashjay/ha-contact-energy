"""Client for Contact Energy's usage API."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import logging
import threading
import time
from typing import Any
from urllib.parse import quote, urlencode

import requests

_LOGGER = logging.getLogger(__name__)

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


class ContactEnergyError(Exception):
    """Talking to Contact Energy failed."""


class CannotConnect(ContactEnergyError):
    """Contact Energy could not be reached or gave an unusable answer."""


class InvalidAuth(ContactEnergyError):
    """Contact Energy refused the email address or password."""


class NoAccount(ContactEnergyError):
    """The login has no account with a contract."""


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

    # Kept out of repr so a logged or printed Session can't leak them.
    token: str = field(repr=False)
    # time.monotonic() when the token was issued
    issued_at: float
    session: str = field(repr=False)
    account_id: str
    electricity_contract: str
    gas_contract: str | None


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
        self._api_key = API_KEYS[0]
        self._lock = threading.Lock()
        # Whether to ask for date ranges. Some clients have found Contact
        # answers a range with only its first day; once that is seen, or a
        # range request fails, this client asks for one day per request.
        self._use_ranges = True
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
        count against the range. A range request that fails also switches
        the client to one day at a time.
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
            if through is None or through <= day or not self._use_ranges:
                return self._fetch_day(day)
            last = min(through, day + timedelta(days=RANGE_DAYS - 1))
            session = self.ensure_signed_in()
            raw = self._request_range(session, day, last)
            if raw is None:
                # The day is then requested on its own, with the usual retry
                # and handling of a failing day, and so is every later one.
                self._use_ranges = False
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

    def forget_range(self) -> None:
        """Drop the days kept from a range request, so the next call fetches afresh."""
        with self._range_lock:
            self._range = None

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
        if raw and self._use_ranges:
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
        token = self._request_token()
        issued_at = time.monotonic()
        session_id = self._request_session()
        account_id, contract_ids = self._load_account(session_id)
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
        )
        _LOGGER.debug("Signed in")
        return self._session

    def _request_token(self) -> str:
        others = [k for k in API_KEYS if k != self._api_key]
        for key in (self._api_key, *others[:1]):
            try:
                response = requests.post(
                    f"{URL_BASE}/login/v2",
                    json={"username": self._email, "password": self._password},
                    headers={"x-api-key": key},
                    timeout=_TIMEOUT,
                )
            except requests.RequestException as err:
                # Only the exception type is logged: its text can include the URL.
                _LOGGER.error("Failed to sign in: %s", type(err).__name__)
                raise CannotConnect from None
            if response.status_code != requests.codes.forbidden:
                # The gateway accepted this key; keep using it.
                self._api_key = key
                break
            _LOGGER.warning("Contact Energy's API rejected the API key; trying another")
        # Contact answers a wrong email or password with 401. Anything else
        # (400, 403 from its gateway, 429, 5xx) says nothing about the password.
        if response.status_code == requests.codes.unauthorized:
            _LOGGER.error("Contact Energy refused the email address or password")
            self._credentials_refused = True
            self._session = None
            raise InvalidAuth
        if response.status_code != requests.codes.ok:
            _LOGGER.error("Failed to sign in: HTTP %s", response.status_code)
            raise CannotConnect
        try:
            token = response.json()["token"]
        except ValueError, KeyError, TypeError:
            _LOGGER.error("Failed to sign in: unexpected response")
            raise CannotConnect from None
        if not isinstance(token, str) or not token:
            _LOGGER.error("Failed to sign in: unexpected response")
            raise CannotConnect
        return token

    def _request_session(self) -> str:
        try:
            response = requests.post(
                f"{URL_BASE}/login/v2/refresh",
                json={"username": self._email, "password": self._password},
                headers={"x-api-key": self._api_key},
                timeout=_TIMEOUT,
            )
        except requests.RequestException as err:
            _LOGGER.error("Failed to open a session: %s", type(err).__name__)
            raise CannotConnect from None
        if response.status_code != requests.codes.ok:
            _LOGGER.error("Failed to open a session: HTTP %s", response.status_code)
            raise CannotConnect
        try:
            session_id = response.json()["session"]
        except ValueError, KeyError, TypeError:
            _LOGGER.error("Failed to open a session: unexpected response")
            raise CannotConnect from None
        if not isinstance(session_id, str) or not session_id:
            _LOGGER.error("Failed to open a session: unexpected response")
            raise CannotConnect
        return session_id

    def _load_account(self, session_id: str) -> tuple[str, list[str]]:
        """Return the first account's id and its contract ids, in listed order."""
        try:
            response = requests.get(
                f"{URL_BASE}/customer/v2?{urlencode({'fetchAccounts': 'true'})}",
                headers={"x-api-key": self._api_key, "session": session_id},
                timeout=_TIMEOUT,
            )
        except requests.RequestException as err:
            _LOGGER.error("Failed to fetch customer accounts: %s", type(err).__name__)
            raise CannotConnect from None
        if response.status_code != requests.codes.ok:
            _LOGGER.error(
                "Failed to fetch customer accounts: HTTP %s", response.status_code
            )
            raise CannotConnect
        try:
            data = response.json()
        except ValueError:
            _LOGGER.error("Failed to fetch customer accounts: unexpected response")
            raise CannotConnect from None
        try:
            account = data["accounts"][0]
            account_id = account["id"]
            contracts = account["contracts"]
            first = contracts[0]["contractId"]
        except KeyError, IndexError, TypeError:
            _LOGGER.error("Customer has no usable account or contract")
            raise NoAccount from None
        if account_id in (None, "") or first in (None, ""):
            _LOGGER.error("Customer has no usable account or contract")
            raise NoAccount
        ids = [
            str(c["contractId"])
            for c in contracts
            if isinstance(c, dict) and c.get("contractId") not in (None, "")
        ]
        return str(account_id), ids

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
        day = (date.today() - timedelta(days=3)).isoformat()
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
            _LOGGER.info(
                "Usage request returned HTTP %s; signing in again and retrying",
                response.status_code,
            )
            session = self._renew(session)
            response = self._request_usage(
                session, contract_of(session), interval, date_from, date_to
            )
        if response.status_code != requests.codes.ok:
            _LOGGER.error(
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
            _LOGGER.error(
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
            _LOGGER.error(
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
