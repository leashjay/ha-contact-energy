"""Client for Contact Energy's usage API."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
import logging
import threading
import time
from typing import Any
from urllib.parse import quote, urlencode

import requests

from .nz_time import contact_today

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


class ContactEnergyError(Exception):
    """Talking to Contact Energy failed."""


class CannotConnect(ContactEnergyError):
    """Contact Energy could not be reached or gave an unusable answer."""


class InvalidAuth(ContactEnergyError):
    """Contact Energy refused the email address or password."""


class NoAccount(ContactEnergyError):
    """The login has no account with a contract."""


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

    def fetch_hourly_usage(self, day: date) -> list[dict[str, Any]]:
        """Return the hourly usage points for one day; empty if none are published yet."""
        session = self.ensure_signed_in()
        day_text = day.isoformat()
        return self._fetch_usage(
            session, lambda s: s.electricity_contract, "hourly", day_text, day_text
        )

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
            token = response.json()["token"]
        except ValueError, KeyError, TypeError:
            _LOGGER.debug("Failed to sign in: unexpected response")
            raise CannotConnect from None
        if not isinstance(token, str) or not token:
            _LOGGER.debug("Failed to sign in: unexpected response")
            raise CannotConnect
        return token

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

    def _load_account(self, session_id: str) -> tuple[str, list[str]]:
        """Return the first account's id and its contract ids, in listed order."""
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
