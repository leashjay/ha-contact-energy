"""Tests for ContactEnergyClient, with Contact's API mocked by requests-mock."""

from dataclasses import fields, is_dataclass, replace
from datetime import date
import threading
import logging
import time

import pytest
import requests

from custom_components.contact_energy.api import (
    API_KEYS,
    TOKEN_JUST_ISSUED,
    TOKEN_MAX_AGE,
    URL_BASE,
    CannotConnect,
    ContactEnergyClient,
    ContactEnergyError,
    InvalidAuth,
    NoAccount,
    Session,
)

LOGIN = f"{URL_BASE}/login/v2"
REFRESH = f"{URL_BASE}/login/v2/refresh"
CUSTOMER = f"{URL_BASE}/customer/v2"
EMAIL = "user@example.com"
PASSWORD = "hunter2-secret"


def usage_url(contract):
    return f"{URL_BASE}/usage/v2/{contract}"


def accounts(*contracts, account_id=1):
    return {
        "accounts": [
            {"id": account_id, "contracts": [{"contractId": c} for c in contracts]}
        ]
    }


@pytest.fixture
def client():
    return ContactEnergyClient(EMAIL, PASSWORD)


@pytest.fixture
def contact(requests_mock):
    """Contact's sign-in endpoints answering for a one-contract account."""

    class Contact:
        login = requests_mock.post(LOGIN, json={"token": "tok"})
        refresh = requests_mock.post(REFRESH, json={"session": "sess"})
        customer = requests_mock.get(CUSTOMER, json=accounts(2))
        mock = requests_mock

        @staticmethod
        def tokens(*tokens):
            """Make successive sign-ins issue these tokens."""
            requests_mock.post(LOGIN, [{"json": {"token": t}} for t in tokens])

        @staticmethod
        def sign_ins():
            return sum(1 for r in requests_mock.request_history if r.url == LOGIN)

    return Contact


def age(client, seconds):
    """Make the client's token look `seconds` old."""
    client._session = replace(client.session, issued_at=time.monotonic() - seconds)


# ---------------------------------------------------------------------------
# sign_in(): the three steps and how failures are reported
# ---------------------------------------------------------------------------


class TestSignIn:
    def test_success_returns_the_session(self, client, contact):
        session = client.sign_in()

        assert session == Session(
            token="tok",
            issued_at=session.issued_at,
            session="sess",
            account_id="1",
            electricity_contract="2",
            gas_contract=None,
        )
        assert client.session is session

    def test_sends_credentials_and_api_key(self, client, contact):
        client.sign_in()

        login = contact.login.last_request
        assert login.json() == {"username": EMAIL, "password": PASSWORD}
        assert login.headers["x-api-key"]
        assert contact.refresh.last_request.json() == login.json()
        assert contact.customer.last_request.headers["session"] == "sess"
        assert contact.customer.last_request.qs == {"fetchaccounts": ["true"]}

    def test_token_session_and_numbers_are_not_in_the_repr(self, client, contact):
        contact.mock.post(LOGIN, json={"token": "t0ken-xyz"})
        contact.mock.post(REFRESH, json={"session": "s3ssion-xyz"})
        text = repr(client.sign_in())
        assert "t0ken-xyz" not in text
        assert "s3ssion-xyz" not in text
        assert "account_id" not in text
        assert "contract" not in text
        assert "issued_at" in text

    @pytest.mark.parametrize("status", [301, 302, 307, 308])
    def test_a_redirect_is_not_followed(self, client, contact, status):
        """Following one could send the email and password somewhere else."""
        elsewhere = contact.mock.post("https://elsewhere.example/login", json={})
        contact.mock.post(
            LOGIN,
            status_code=status,
            headers={"Location": "https://elsewhere.example/login"},
        )
        with pytest.raises(CannotConnect):
            client.sign_in()
        assert not elsewhere.called

    def test_records_when_the_token_was_issued(self, client, contact):
        before = time.monotonic()
        session = client.sign_in()
        assert before <= session.issued_at <= time.monotonic()

    def test_401_means_the_password_was_refused(self, client, contact):
        contact.mock.post(LOGIN, status_code=401, json={"statusCode": 1501})
        with pytest.raises(InvalidAuth):
            client.sign_in()
        assert client.session is None

    @pytest.mark.parametrize("status", [400, 403, 404, 429, 500, 502, 503])
    def test_other_login_failures_are_cannot_connect(self, client, contact, status):
        """Only 401 means the password was refused: 400 is a malformed body,
        403 a rejected x-api-key at Contact's gateway, 429/5xx an outage."""
        contact.mock.post(LOGIN, status_code=status)
        with pytest.raises(CannotConnect):
            client.sign_in()

    @pytest.mark.parametrize(
        "error", [requests.ConnectionError, requests.Timeout, requests.TooManyRedirects]
    )
    def test_network_error_at_login_is_cannot_connect(self, client, contact, error):
        contact.mock.post(LOGIN, exc=error)
        with pytest.raises(CannotConnect):
            client.sign_in()

    @pytest.mark.parametrize(
        "kwargs", [{"json": {}}, {"text": "not json"}, {"json": {"token": ""}}]
    )
    def test_login_without_a_token_is_cannot_connect(self, client, contact, kwargs):
        contact.mock.post(LOGIN, **kwargs)
        with pytest.raises(CannotConnect):
            client.sign_in()

    @pytest.mark.parametrize("status", [401, 403, 500])
    def test_session_failure_is_cannot_connect(self, client, contact, status):
        contact.mock.post(REFRESH, status_code=status)
        with pytest.raises(CannotConnect):
            client.sign_in()

    @pytest.mark.parametrize(
        "kwargs",
        [{"exc": requests.Timeout}, {"json": {}}, {"json": {"session": ""}}],
    )
    def test_session_network_error_or_bad_answer(self, client, contact, kwargs):
        contact.mock.post(REFRESH, **kwargs)
        with pytest.raises(CannotConnect):
            client.sign_in()

    @pytest.mark.parametrize(
        "kwargs",
        [{"status_code": 500}, {"status_code": 503}, {"exc": requests.ConnectionError}],
    )
    def test_account_lookup_failure_is_cannot_connect(self, client, contact, kwargs):
        contact.mock.get(CUSTOMER, **kwargs)
        with pytest.raises(CannotConnect):
            client.sign_in()

    def test_unreadable_account_lookup_is_cannot_connect(self, client, contact):
        contact.mock.get(CUSTOMER, text="<html>")
        with pytest.raises(CannotConnect):
            client.sign_in()

    @pytest.mark.parametrize(
        "body",
        [{"accounts": []}, {"accounts": [{"id": 1, "contracts": []}]}],
        ids=["no account", "no contract"],
    )
    def test_a_login_with_nothing_to_set_up_is_no_account(self, client, contact, body):
        contact.mock.get(CUSTOMER, json=body)
        with pytest.raises(NoAccount):
            client.sign_in()

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"accounts": None},
            {"accounts": ["x"]},
            {"accounts": [{"id": 1}]},
            {"accounts": [{"contracts": [{"contractId": 2}]}]},
            {"accounts": [{"id": 1, "contracts": [{"contractId": None}]}]},
            {"accounts": [{"id": 1, "contracts": ["x"]}]},
            {"accounts": [{"id": None, "contracts": [{"contractId": 2}]}]},
            [],
            None,
        ],
    )
    def test_a_misshapen_answer_is_cannot_connect(self, client, contact, body):
        contact.mock.get(CUSTOMER, json=body)
        with pytest.raises(CannotConnect):
            client.sign_in()

    def test_integer_ids_become_strings(self, client, contact):
        """Regression: the API returns integer IDs."""
        contact.mock.get(CUSTOMER, json=accounts(22222, account_id=11111))
        session = client.sign_in()
        assert (session.account_id, session.electricity_contract) == ("11111", "22222")

    def test_failure_keeps_the_previous_session(self, client, contact):
        first = client.sign_in()
        contact.mock.post(LOGIN, status_code=503)
        with pytest.raises(CannotConnect):
            client.sign_in()
        assert client.session is first

    def test_nothing_secret_is_logged(self, client, contact, caplog):
        caplog.set_level("DEBUG")
        contact.mock.post(
            LOGIN, exc=requests.ConnectionError(f"https://secret-url/?ba=123 {EMAIL}")
        )
        with pytest.raises(CannotConnect):
            client.sign_in()
        contact.mock.post(LOGIN, status_code=401)
        with pytest.raises(InvalidAuth):
            client.sign_in()

        assert "secret-url" not in caplog.text
        assert EMAIL not in caplog.text
        assert PASSWORD not in caplog.text


# ---------------------------------------------------------------------------
# The refused-password latch
# ---------------------------------------------------------------------------


class TestRefusedPasswordLatch:
    def test_no_sign_in_is_sent_after_a_refusal(self, client, contact):
        contact.mock.post(LOGIN, status_code=401)
        with pytest.raises(InvalidAuth):
            client.sign_in()
        sent = contact.mock.call_count

        for attempt in (
            client.sign_in,
            client.ensure_signed_in,
            lambda: client.fetch_hourly_usage(date(2026, 5, 1)),
            lambda: client.fetch_gas_usage(date(2025, 1, 1), date(2026, 1, 1)),
        ):
            with pytest.raises(InvalidAuth):
                attempt()

        assert contact.mock.call_count == sent

    def test_refusal_while_renewing_stops_further_requests(self, client, contact):
        client.sign_in()
        age(client, TOKEN_MAX_AGE + 1)
        contact.mock.post(LOGIN, status_code=401)

        with pytest.raises(InvalidAuth):
            client.fetch_hourly_usage(date(2026, 5, 1))
        sent = contact.mock.call_count
        with pytest.raises(InvalidAuth):
            client.fetch_hourly_usage(date(2026, 5, 2))

        assert contact.mock.call_count == sent
        assert client.session is None

    def test_refusal_during_a_usage_retry_latches_too(self, client, contact):
        client.sign_in()
        age(client, TOKEN_JUST_ISSUED + 1)
        contact.mock.post(usage_url(2), status_code=502)
        contact.mock.post(LOGIN, status_code=401)

        with pytest.raises(InvalidAuth):
            client.fetch_hourly_usage(date(2026, 5, 1))
        sent = contact.mock.call_count
        with pytest.raises(InvalidAuth):
            client.fetch_hourly_usage(date(2026, 5, 1))
        assert contact.mock.call_count == sent

    def test_other_failures_do_not_latch(self, client, contact):
        contact.mock.post(LOGIN, status_code=503)
        with pytest.raises(CannotConnect):
            client.sign_in()
        contact.mock.post(LOGIN, json={"token": "tok"})

        assert client.sign_in().token == "tok"

    def test_a_new_client_tries_again(self, client, contact):
        contact.mock.post(LOGIN, status_code=401)
        with pytest.raises(InvalidAuth):
            client.sign_in()
        contact.mock.post(LOGIN, json={"token": "tok"})

        assert ContactEnergyClient(EMAIL, "new-password").sign_in().token == "tok"


# ---------------------------------------------------------------------------
# ensure_signed_in(): renewal and the lock
# ---------------------------------------------------------------------------


class TestEnsureSignedIn:
    def test_signs_in_when_there_is_no_session(self, client, contact):
        assert client.ensure_signed_in().token == "tok"
        assert contact.sign_ins() == 1

    def test_reuses_a_recent_session(self, client, contact):
        first = client.ensure_signed_in()
        age(client, TOKEN_MAX_AGE - 5)
        assert client.ensure_signed_in() is client.session
        assert client.session.token == first.token
        assert contact.sign_ins() == 1

    def test_renews_a_session_older_than_30_minutes(self, client, contact):
        contact.tokens("old", "new")
        client.ensure_signed_in()
        age(client, TOKEN_MAX_AGE + 1)

        assert client.ensure_signed_in().token == "new"
        assert contact.sign_ins() == 2

    def test_failed_renewal_raises(self, client, contact):
        """The old token is probably expired (Contact answers 502 for it), so
        the request isn't attempted with it."""
        client.ensure_signed_in()
        age(client, TOKEN_MAX_AGE + 1)
        contact.mock.post(LOGIN, status_code=503)
        usage = contact.mock.post(usage_url(2), json=[])

        with pytest.raises(CannotConnect):
            client.fetch_hourly_usage(date(2026, 5, 1))
        assert usage.call_count == 0

    def test_concurrent_callers_sign_in_once(self, client, contact):
        active = most_active = 0
        counter = threading.Lock()

        def slow_token(request, context):
            nonlocal active, most_active
            with counter:
                active += 1
                most_active = max(most_active, active)
            time.sleep(0.05)
            with counter:
                active -= 1
            return {"token": "tok"}

        contact.mock.post(LOGIN, json=slow_token)
        threads = [threading.Thread(target=client.ensure_signed_in) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert most_active == 1
        assert contact.sign_ins() == 1
        assert client.session.electricity_contract == "2"

    def test_concurrent_sign_ins_do_not_overlap(self, client, contact):
        active = most_active = 0
        counter = threading.Lock()

        def slow(body):
            def respond(request, context):
                nonlocal active, most_active
                with counter:
                    active += 1
                    most_active = max(most_active, active)
                time.sleep(0.02)
                with counter:
                    active -= 1
                return body

            return respond

        contact.mock.post(LOGIN, json=slow({"token": "tok"}))
        contact.mock.post(REFRESH, json=slow({"session": "sess"}))
        contact.mock.get(CUSTOMER, json=slow(accounts(2)))
        threads = [threading.Thread(target=client.sign_in) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert most_active == 1
        assert contact.sign_ins() == 3


# ---------------------------------------------------------------------------
# fetch_hourly_usage()
# ---------------------------------------------------------------------------


class TestFetchHourlyUsage:
    def test_returns_the_points(self, client, contact):
        payload = [{"date": "2026-05-01T00:00:00.000+12:00", "value": "1.5"}]
        contact.mock.post(usage_url(2), json=payload)
        assert client.fetch_hourly_usage(date(2026, 5, 1)) == payload

    def test_signs_in_first_when_needed(self, client, contact):
        contact.mock.post(usage_url(2), json=[])
        client.fetch_hourly_usage(date(2026, 5, 1))
        assert contact.sign_ins() == 1

    def test_request_names_contract_account_day_and_interval(self, client, contact):
        contact.mock.get(CUSTOMER, json=accounts(99999, account_id=88888))
        usage = contact.mock.post(usage_url(99999), json=[])

        client.fetch_hourly_usage(date(2026, 3, 5))

        request = usage.last_request
        assert request.path == "/usage/v2/99999"
        assert request.qs == {
            "ba": ["88888"],
            "interval": ["hourly"],
            "from": ["2026-03-05"],
            "to": ["2026-03-05"],
        }
        assert request.headers["authorization"] == "tok"
        assert request.headers["x-api-key"]

    def test_ids_are_quoted_in_the_url(self, client, contact):
        contact.mock.get(CUSTOMER, json=accounts("a/b?c=d", account_id="1&x=2"))
        usage = contact.mock.post(f"{URL_BASE}/usage/v2/a%2Fb%3Fc%3Dd", json=[])

        client.fetch_hourly_usage(date(2026, 5, 1))

        assert usage.called
        assert usage.last_request.qs["ba"] == ["1&x=2"]
        assert "x" not in usage.last_request.qs

    def test_empty_answer_is_an_empty_list(self, client, contact):
        contact.mock.post(usage_url(2), json=[])
        assert client.fetch_hourly_usage(date(2026, 5, 1)) == []

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"status_code": 500},
            {"status_code": 404},
            {"exc": requests.ConnectionError("https://secret/?ba=1")},
            {"text": "not json"},
            {"json": {"error": "x"}},
        ],
    )
    def test_failures_raise_cannot_connect(self, client, contact, kwargs):
        contact.mock.post(usage_url(2), **kwargs)
        with pytest.raises(CannotConnect):
            client.fetch_hourly_usage(date(2026, 5, 1))

    @pytest.mark.parametrize(
        ("url", "kwargs"),
        [
            (LOGIN, {"status_code": 500}),
            (LOGIN, {"status_code": 401}),
            (REFRESH, {"exc": requests.ConnectionError}),
            (CUSTOMER, {"text": "not json"}),
            ("usage", {"status_code": 502}),
            ("usage", {"exc": requests.Timeout}),
        ],
    )
    def test_failures_are_only_debug_logs(self, client, contact, caplog, url, kwargs):
        if url == "usage":
            client.sign_in()
            contact.mock.post(usage_url(2), **kwargs)
        else:
            method = "GET" if url == CUSTOMER else "POST"
            contact.mock.register_uri(method, url, **kwargs)
        caplog.clear()

        with pytest.raises(ContactEnergyError):
            if url == "usage":
                client.fetch_hourly_usage(date(2026, 5, 1))
            else:
                client.sign_in()

        assert [r for r in caplog.records if r.levelno > logging.DEBUG] == []

    def test_a_rejected_api_key_is_warned_once(self, client, contact, caplog):
        contact.mock.post(LOGIN, status_code=403)
        for _ in range(3):
            with pytest.raises(CannotConnect):
                client.sign_in()

        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert [r.getMessage() for r in warnings] == [
            "Contact Energy's API rejected the API key; trying another"
        ]

    def test_network_error_text_is_not_logged(self, client, contact, caplog):
        contact.mock.post(usage_url(2), exc=requests.ConnectionError("https://secret"))
        with pytest.raises(CannotConnect):
            client.fetch_hourly_usage(date(2026, 5, 1))
        assert "https://secret" not in caplog.text


# ---------------------------------------------------------------------------
# fetch_gas_usage()
# ---------------------------------------------------------------------------


class TestFetchGasUsage:
    @pytest.fixture(autouse=True)
    def dual_fuel(self, contact):
        contact.mock.get(CUSTOMER, json=accounts(10, 20))
        # probe: electricity serves hourly usage, gas answers 502
        contact.mock.post(usage_url(10), json=[{"value": "1"}])
        contact.mock.post(usage_url(20), status_code=502)

    def test_returns_the_points(self, client, contact):
        payload = [{"date": "2025-07-01T00:00:00.000+12:00", "value": "733.543"}]
        contact.mock.post(usage_url(20), json=payload)
        assert client.fetch_gas_usage(date(2025, 7, 1), date(2026, 9, 1)) == payload

    def test_request_names_gas_contract_dates_and_monthly(self, client, contact):
        client.sign_in()
        gas = contact.mock.post(usage_url(20), json=[])

        client.fetch_gas_usage(date(2025, 7, 1), date(2026, 9, 1))

        assert gas.last_request.path == "/usage/v2/20"
        assert gas.last_request.qs == {
            "ba": ["1"],
            "interval": ["monthly"],
            "from": ["2025-07-01"],
            "to": ["2026-09-01"],
        }

    def test_empty_answer_is_an_empty_list(self, client, contact):
        client.sign_in()
        contact.mock.post(usage_url(20), json=[])
        assert client.fetch_gas_usage(date(2025, 1, 1), date(2025, 2, 1)) == []

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"status_code": 500},
            {"exc": requests.ConnectionError("https://secret/?ba=1")},
            {"text": "not json"},
        ],
    )
    def test_failures_raise_cannot_connect(self, client, contact, kwargs):
        client.sign_in()
        contact.mock.post(usage_url(20), **kwargs)
        with pytest.raises(CannotConnect):
            client.fetch_gas_usage(date(2025, 1, 1), date(2025, 2, 1))

    def test_no_gas_contract_makes_no_usage_request(self, client, contact):
        contact.mock.get(CUSTOMER, json=accounts(10))
        sent = contact.mock.call_count
        with pytest.raises(NoAccount):
            client.fetch_gas_usage(date(2025, 1, 1), date(2025, 2, 1))
        urls = [r.path for r in contact.mock.request_history[sent:]]
        assert not [u for u in urls if u.startswith("/usage/")]


# ---------------------------------------------------------------------------
# Retrying a usage request after signing in again
# ---------------------------------------------------------------------------


def respond_by_token(old_status=502, body=None):
    """A usage endpoint that refuses the "old" token and serves any other."""
    body = [{"value": "1"}] if body is None else body

    def respond(request, context):
        if request.headers["authorization"] == "old":
            context.status_code = old_status
            return None
        return body

    return respond


class TestUsageRetry:
    @pytest.mark.parametrize("status", [500, 502, 503, 401, 403])
    def test_signs_in_again_and_retries_once(self, client, contact, status):
        contact.tokens("old", "new")
        client.sign_in()
        age(client, TOKEN_JUST_ISSUED + 1)
        usage = contact.mock.post(usage_url(2), json=respond_by_token(status))

        assert client.fetch_hourly_usage(date(2026, 11, 20)) == [{"value": "1"}]
        assert contact.sign_ins() == 2
        assert usage.call_count == 2

    def test_gas_is_retried_the_same_way(self, client, contact):
        contact.mock.get(CUSTOMER, json=accounts(10, 20))
        contact.mock.post(usage_url(10), json=[{"value": "1"}])
        contact.mock.post(usage_url(20), status_code=502)
        contact.tokens("old", "new")
        client.sign_in()
        age(client, TOKEN_JUST_ISSUED + 1)
        contact.mock.post(usage_url(20), json=respond_by_token(502))

        assert client.fetch_gas_usage(date(2025, 1, 1), date(2025, 2, 1)) == [
            {"value": "1"}
        ]
        assert contact.sign_ins() == 2

    @pytest.mark.parametrize("status", [502, 401])
    def test_not_retried_right_after_signing_in(self, client, contact, status):
        usage = contact.mock.post(usage_url(2), status_code=status)
        with pytest.raises(CannotConnect):
            client.fetch_hourly_usage(date(2026, 11, 20))
        assert contact.sign_ins() == 1
        assert usage.call_count == 1

    def test_persistent_502_signs_in_only_once(self, client, contact):
        client.sign_in()
        age(client, TOKEN_JUST_ISSUED + 1)
        usage = contact.mock.post(usage_url(2), status_code=502)

        with pytest.raises(CannotConnect):
            client.fetch_hourly_usage(date(2026, 11, 20))
        assert contact.sign_ins() == 2
        assert usage.call_count == 2

    @pytest.mark.parametrize("status", [400, 404, 429])
    def test_other_errors_are_not_retried(self, client, contact, status):
        client.sign_in()
        age(client, TOKEN_JUST_ISSUED + 1)
        usage = contact.mock.post(usage_url(2), status_code=status)
        with pytest.raises(CannotConnect):
            client.fetch_hourly_usage(date(2026, 11, 20))
        assert usage.call_count == 1
        assert contact.sign_ins() == 1

    def test_network_error_is_not_retried(self, client, contact):
        client.sign_in()
        age(client, TOKEN_JUST_ISSUED + 1)
        usage = contact.mock.post(usage_url(2), exc=requests.ConnectionError)
        with pytest.raises(CannotConnect):
            client.fetch_hourly_usage(date(2026, 11, 20))
        assert usage.call_count == 1

    def test_old_token_is_renewed_before_the_request(self, client, contact):
        contact.tokens("old", "new")
        client.sign_in()
        age(client, TOKEN_MAX_AGE + 1)
        usage = contact.mock.post(usage_url(2), json=respond_by_token(200))

        client.fetch_hourly_usage(date(2026, 11, 20))

        assert usage.call_count == 1
        assert usage.last_request.headers["authorization"] == "new"

    def test_retry_uses_a_renewal_another_caller_already_made(self, client, contact):
        stale = client.sign_in()
        fresh = replace(stale, token="new", issued_at=time.monotonic())
        client._session = fresh

        assert client._renew(stale) is fresh
        assert contact.sign_ins() == 1

    def test_retry_signs_in_when_nobody_renewed(self, client, contact):
        contact.tokens("old", "new")
        stale = client.sign_in()
        assert client._renew(stale).token == "new"


# ---------------------------------------------------------------------------
# Which contract is electricity: the probe made while signing in
# ---------------------------------------------------------------------------


def serving(request, context):
    return [{"value": "1.5"}]


class TestContractDetection:
    def test_single_contract_is_electricity_and_not_probed(self, client, contact):
        session = client.sign_in()
        assert (session.electricity_contract, session.gas_contract) == ("2", None)
        assert not [r for r in contact.mock.request_history if "/usage/" in r.path]

    def test_listed_order_when_the_probe_finds_nothing(self, client, contact):
        contact.mock.get(CUSTOMER, json=accounts(10, 20))
        contact.mock.post(usage_url(10), status_code=502)
        contact.mock.post(usage_url(20), status_code=502)

        session = client.sign_in()

        assert (session.electricity_contract, session.gas_contract) == ("10", "20")

    def test_gas_listed_first_is_detected_by_the_probe(self, client, contact):
        contact.mock.get(CUSTOMER, json=accounts(20, 10))
        electricity = contact.mock.post(usage_url(10), json=serving)
        contact.mock.post(usage_url(20), status_code=502)

        session = client.sign_in()

        assert (session.electricity_contract, session.gas_contract) == ("10", "20")
        assert electricity.last_request.qs["interval"] == ["hourly"]
        assert electricity.last_request.headers["authorization"] == "tok"

    def test_probes_three_days_before_today_in_new_zealand(
        self, client, contact, freezer
    ):
        # Already 11 June in New Zealand, still 10 June in UTC.
        freezer.move_to("2026-06-10T13:00:00+00:00")
        contact.mock.get(CUSTOMER, json=accounts(20, 10))
        electricity = contact.mock.post(usage_url(10), json=serving)
        contact.mock.post(usage_url(20), status_code=502)

        client.sign_in()

        assert electricity.last_request.qs["from"] == ["2026-06-08"]
        assert electricity.last_request.qs["to"] == ["2026-06-08"]

    def test_all_probes_failing_keeps_listed_order(self, client, contact):
        contact.mock.get(CUSTOMER, json=accounts(20, 10))
        a = contact.mock.post(usage_url(20), status_code=502)
        b = contact.mock.post(usage_url(10), status_code=502)

        session = client.sign_in()

        assert (session.electricity_contract, session.gas_contract) == ("20", "10")
        assert a.call_count + b.call_count == 2

    def test_empty_answer_does_not_count_as_electricity(self, client, contact):
        """Electricity probe fails once, gas answers 200 with no data: no swap."""
        contact.mock.get(CUSTOMER, json=accounts(10, 20))
        contact.mock.post(usage_url(10), status_code=502)
        contact.mock.post(usage_url(20), json=[])

        session = client.sign_in()

        assert (session.electricity_contract, session.gas_contract) == ("10", "20")

    @pytest.mark.parametrize("kwargs", [{"text": "not json"}, {"json": {"a": 1}}])
    def test_unreadable_answer_does_not_count(self, client, contact, kwargs):
        contact.mock.get(CUSTOMER, json=accounts(20, 10))
        contact.mock.post(usage_url(20), **kwargs)
        contact.mock.post(usage_url(10), status_code=502)

        session = client.sign_in()

        assert (session.electricity_contract, session.gas_contract) == ("20", "10")

    def test_several_serving_contracts_keep_listed_order(self, client, contact):
        contact.mock.get(CUSTOMER, json=accounts(20, 10))
        contact.mock.post(usage_url(20), json=serving)
        contact.mock.post(usage_url(10), json=serving)

        session = client.sign_in()

        assert (session.electricity_contract, session.gas_contract) == ("20", "10")

    def test_network_error_falls_back_to_listed_order(self, client, contact):
        contact.mock.get(CUSTOMER, json=accounts(10, 20))
        contact.mock.post(usage_url(10), exc=requests.ConnectionError)
        contact.mock.post(usage_url(20), exc=requests.ConnectionError)

        session = client.sign_in()

        assert (session.electricity_contract, session.gas_contract) == ("10", "20")

    def test_malformed_second_contract_does_not_break_electricity(
        self, client, contact
    ):
        contact.mock.get(
            CUSTOMER,
            json={"accounts": [{"id": 1, "contracts": [{"contractId": 10}, {}]}]},
        )
        session = client.sign_in()
        assert (session.electricity_contract, session.gas_contract) == ("10", None)

    def test_third_contract_is_ignored(self, client, contact):
        contact.mock.get(CUSTOMER, json=accounts(30, 20, 10))
        contact.mock.post(usage_url(10), json=serving)
        contact.mock.post(usage_url(20), status_code=502)
        contact.mock.post(usage_url(30), status_code=502)

        session = client.sign_in()

        assert (session.electricity_contract, session.gas_contract) == ("10", "30")

    def test_session_is_not_changed_during_the_probe(self, client, contact):
        """The refresh and backfill share the client; they must never see a
        half-finished sign-in."""
        first = client.sign_in()
        seen = []

        def probe(request, context):
            seen.append(client.session)
            context.status_code = 502

        contact.mock.get(CUSTOMER, json=accounts(20, 10))
        contact.mock.post(usage_url(20), json=probe)
        contact.mock.post(usage_url(10), json=probe)

        second = client.sign_in()

        assert seen == [first, first]
        assert client.session is second

    @pytest.mark.parametrize("status", [401, 403, 500, 502])
    def test_probe_never_signs_in(self, client, contact, status):
        """Even with an old token around, a failing probe makes one request
        per contract and no further sign-in."""
        client.sign_in()
        age(client, TOKEN_MAX_AGE + 1)
        contact.mock.get(CUSTOMER, json=accounts(10, 20))
        a = contact.mock.post(usage_url(10), status_code=status)
        b = contact.mock.post(usage_url(20), status_code=status)

        client.sign_in()

        assert contact.sign_ins() == 2
        assert (a.call_count, b.call_count) == (1, 1)


# ---------------------------------------------------------------------------
# API key fallback: the gateway answers 403 for a key it no longer accepts
# ---------------------------------------------------------------------------


def keys_sent(contact, path="/login/v2"):
    return [
        r.headers["x-api-key"] for r in contact.mock.request_history if r.path == path
    ]


class TestApiKeyFallback:
    def test_starts_with_the_first_key(self, client, contact):
        client.sign_in()
        assert keys_sent(contact) == [API_KEYS[0]]

    def test_403_then_401_is_a_refused_password(self, client, contact):
        contact.mock.post(LOGIN, [{"status_code": 403}, {"status_code": 401}])
        with pytest.raises(InvalidAuth):
            client.sign_in()
        assert keys_sent(contact) == list(API_KEYS)

    def test_403_then_200_keeps_using_the_second_key(self, client, contact):
        contact.mock.post(LOGIN, [{"status_code": 403}, {"json": {"token": "tok"}}])
        usage = contact.mock.post(usage_url(2), json=[])

        client.fetch_hourly_usage(date(2026, 5, 1))
        client.sign_in()

        assert keys_sent(contact) == [API_KEYS[0], API_KEYS[1], API_KEYS[1]]
        assert contact.refresh.last_request.headers["x-api-key"] == API_KEYS[1]
        assert contact.customer.last_request.headers["x-api-key"] == API_KEYS[1]
        assert usage.last_request.headers["x-api-key"] == API_KEYS[1]

    def test_403_with_both_keys_is_cannot_connect(self, client, contact):
        contact.mock.post(LOGIN, status_code=403)
        with pytest.raises(CannotConnect):
            client.sign_in()
        assert keys_sent(contact) == list(API_KEYS)
        # Not a refused password: a later sign-in is still sent.
        contact.mock.post(LOGIN, json={"token": "tok"})
        assert client.sign_in().token == "tok"

    def test_other_failures_do_not_switch_keys(self, client, contact):
        contact.mock.post(LOGIN, status_code=503)
        with pytest.raises(CannotConnect):
            client.sign_in()
        assert keys_sent(contact) == [API_KEYS[0]]


# ---------------------------------------------------------------------------
# Data minimisation: only account and contract IDs are kept
# ---------------------------------------------------------------------------

ADDRESS = "1 Example Street"


def everything_reachable(obj, seen=None):
    """Yield obj and every value reachable from it through attributes and containers."""
    seen = set() if seen is None else seen
    if id(obj) in seen:
        return
    seen.add(id(obj))
    yield obj
    if isinstance(obj, dict):
        children = [*obj.keys(), *obj.values()]
    elif isinstance(obj, (list, tuple, set, frozenset)):
        children = list(obj)
    elif is_dataclass(obj):
        children = [getattr(obj, f.name) for f in fields(obj)]
    elif hasattr(obj, "__dict__") and not isinstance(obj, type):
        children = list(vars(obj).values())
    else:
        children = []
    for child in children:
        yield from everything_reachable(child, seen)


class TestDataMinimisation:
    CUSTOMER = {
        "id": "bp-1",
        "firstName": "Test",
        "accounts": [
            {
                "id": 1,
                "nickname": "Home",
                "address": ADDRESS,
                "premiseId": "premise-77",
                "contracts": [
                    {"contractId": 2, "premiseId": "premise-77", "address": ADDRESS}
                ],
            }
        ],
    }

    def test_the_address_is_not_kept_or_logged(self, client, contact, caplog):
        caplog.set_level("DEBUG")
        contact.mock.get(CUSTOMER, json=self.CUSTOMER)
        contact.mock.post(usage_url(2), json=[])

        client.sign_in()
        client.fetch_hourly_usage(date(2026, 5, 1))

        for value in everything_reachable(client):
            if isinstance(value, str):
                assert ADDRESS not in value
                assert "premise-77" not in value
                assert value != "Home"
        assert ADDRESS not in repr(client.session)
        for record in caplog.records:
            assert ADDRESS not in record.getMessage()
            assert "premise-77" not in record.getMessage()

    def test_a_failed_lookup_does_not_carry_the_response(self, client, contact, caplog):
        caplog.set_level("DEBUG")
        body = {"accounts": [{"id": 1, "address": ADDRESS, "contracts": []}]}
        contact.mock.get(CUSTOMER, json=body)

        with pytest.raises(NoAccount) as err:
            client.sign_in()

        assert err.value.args == ()
        assert err.value.__cause__ is None
        assert ADDRESS not in caplog.text

    def test_accounts_endpoint_is_never_called(self, client, contact):
        contact.mock.post(usage_url(2), json=[])
        client.sign_in()
        client.fetch_hourly_usage(date(2026, 5, 1))
        assert not [r for r in contact.mock.request_history if "/accounts" in r.path]
