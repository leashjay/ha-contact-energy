"""Tests for ContactEnergyClient, with Contact's API mocked by requests-mock."""

from dataclasses import fields, is_dataclass, replace
from datetime import date, timedelta
import threading
import time

import pytest
import requests

from custom_components.contact_energy.api import (
    API_KEYS,
    RANGE_CACHE_SECONDS,
    TOKEN_JUST_ISSUED,
    TOKEN_MAX_AGE,
    URL_BASE,
    CannotConnect,
    ContactEnergyClient,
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

    def test_token_and_session_are_not_in_the_repr(self, client, contact):
        contact.mock.post(LOGIN, json={"token": "t0ken-xyz"})
        contact.mock.post(REFRESH, json={"session": "s3ssion-xyz"})
        text = repr(client.sign_in())
        assert "t0ken-xyz" not in text
        assert "s3ssion-xyz" not in text
        assert "account_id='1'" in text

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
        [
            {"accounts": []},
            {},
            {"accounts": [{"id": 1, "contracts": []}]},
            {"accounts": [{"id": 1}]},
            {"accounts": [{"contracts": [{"contractId": 2}]}]},
            {"accounts": [{"id": 1, "contracts": [{"contractId": None}]}]},
            {"accounts": [{"id": None, "contracts": [{"contractId": 2}]}]},
            [],
        ],
    )
    def test_no_usable_account_is_no_account(self, client, contact, body):
        contact.mock.get(CUSTOMER, json=body)
        with pytest.raises(NoAccount):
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


# ---------------------------------------------------------------------------
# Date ranges: one request for several days, with a check every day is there
# ---------------------------------------------------------------------------

D1 = date(2026, 5, 1)


def point_on(day, hour=0, value="1.0"):
    return {
        "date": f"{day.isoformat()}T{hour:02d}:00:00.000+1200",
        "value": value,
    }


def week(first=D1, days=7):
    return [first + timedelta(days=i) for i in range(days)]


class RangeContact:
    """The usage endpoint for contract 2: points for each day in `published`,
    answering a range with every day (honoured) or only the first day."""

    def __init__(self, contact, *, honoured=True, published=()):
        self.honoured = honoured
        self.published = set(published)
        self.fail: dict[tuple[str, str], int] = {}
        self.usage = contact.mock.post(usage_url(2), json=self._answer)

    def _answer(self, request, context):
        first = date.fromisoformat(request.qs["from"][0])
        last = date.fromisoformat(request.qs["to"][0])
        if (status := self.fail.get((str(first), str(last)))) is not None:
            context.status_code = status
            return None
        if not self.honoured:
            last = first
        days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
        return [point_on(d, h) for d in days if d in self.published for h in (0, 1)]

    def requests(self):
        return [
            (date.fromisoformat(r.qs["from"][0]), date.fromisoformat(r.qs["to"][0]))
            for r in self.usage.request_history
        ]


def walk(client, days):
    """Ask for each day in turn, as the coordinator does; return points per day."""
    return {d: client.fetch_hourly_usage(d, days[-1]) for d in days}


class TestRangeFetching:
    def test_an_honoured_range_is_one_request(self, client, contact):
        days = week()
        api = RangeContact(contact, published=days)

        got = walk(client, days)

        assert api.requests() == [(days[0], days[-1])]
        assert got == {d: [point_on(d, 0), point_on(d, 1)] for d in days}
        assert client._use_ranges

    def test_unpublished_recent_days_are_not_a_dishonoured_range(self, client, contact):
        """The last two days aren't published yet (Contact's lag). They are
        checked one by one, come back empty too, and ranges stay in use."""
        days = week()
        api = RangeContact(contact, published=days[:5])

        got = walk(client, days)

        assert api.requests() == [
            (days[0], days[-1]),
            (days[5], days[5]),
            (days[6], days[6]),
        ]
        assert got[days[5]] == got[days[6]] == []
        assert client._use_ranges
        # The next run still asks for a range.
        walk(client, week(days[1]))
        assert api.requests()[3] == (days[1], days[1] + timedelta(days=6))

    def test_a_range_answered_with_the_first_day_only(self, client, contact):
        """Contact has been seen answering a range with only its first day:
        the rest is fetched day by day, and from then on every day is."""
        days = week()
        api = RangeContact(contact, honoured=False, published=days)

        got = walk(client, days)

        assert got == {d: [point_on(d, 0), point_on(d, 1)] for d in days}
        assert api.requests() == [(days[0], days[-1])] + [(d, d) for d in days[1:]]
        assert not client._use_ranges

        later = week(date(2026, 6, 1), 3)
        api.published.update(later)
        walk(client, later)
        assert api.requests()[7:] == [(d, d) for d in later]

    def test_a_missing_day_in_the_middle(self, client, contact):
        """A day with no points before days that have them is fetched on its
        own; if it is empty on its own too, ranges stay in use."""
        days = week()
        api = RangeContact(contact, published=[d for d in days if d != days[2]])

        got = walk(client, days)

        assert got[days[2]] == []
        assert api.requests() == [(days[0], days[-1]), (days[2], days[2])]
        assert client._use_ranges

    @pytest.mark.parametrize(
        "failure",
        [
            {"status_code": 500},
            {"status_code": 502},
            {"status_code": 401},
            {"text": "not json"},
            {"json": {"error": "x"}},
            {"exc": requests.ConnectionError},
        ],
    )
    def test_a_failed_range_switches_to_one_day_at_a_time(
        self, client, contact, caplog, failure
    ):
        """No sign-in and retry for the range, no error logged, and no range
        again: a 7-day refresh costs 8 requests once, then 7, as before."""
        client.sign_in()
        age(client, TOKEN_JUST_ISSUED + 1)
        days = week()
        api = RangeContact(contact, published=days)
        ranged = contact.mock.post(
            usage_url(2),
            additional_matcher=lambda r: r.qs["from"] != r.qs["to"],
            **failure,
        )

        got = walk(client, days)

        assert got == {d: [point_on(d, 0), point_on(d, 1)] for d in days}
        assert ranged.call_count == 1
        assert api.requests() == [(d, d) for d in days]
        assert contact.sign_ins() == 1
        assert not client._use_ranges
        assert not [r for r in caplog.records if r.levelname in ("ERROR", "WARNING")]

        walk(client, week(days[1]))
        assert ranged.call_count == 1
        assert len(api.requests()) == 14

    def test_days_still_fail_one_by_one_after_a_failed_range(self, client, contact):
        days = week()
        api = RangeContact(contact, published=days)
        api.fail[(str(days[0]), str(days[-1]))] = 500
        api.fail[(str(days[0]), str(days[0]))] = 500
        client.sign_in()

        with pytest.raises(CannotConnect):
            client.fetch_hourly_usage(days[0], days[-1])
        assert client.fetch_hourly_usage(days[1], days[-1]) == [
            point_on(days[1], 0),
            point_on(days[1], 1),
        ]

    def test_a_day_the_range_left_out_can_still_fail(self, client, contact):
        days = week()
        api = RangeContact(contact, published=days[:2])
        api.fail[(str(days[3]), str(days[3]))] = 500

        assert client.fetch_hourly_usage(days[2], days[-1]) == []
        with pytest.raises(CannotConnect):
            client.fetch_hourly_usage(days[3], days[-1])

    def test_a_refused_password_is_raised(self, client, contact):
        client.sign_in()
        contact.mock.post(LOGIN, status_code=401)
        contact.mock.post(usage_url(2), status_code=401)
        age(client, TOKEN_JUST_ISSUED + 1)
        with pytest.raises(InvalidAuth):
            client.fetch_hourly_usage(D1, D1 + timedelta(days=6))

    def test_ranges_are_at_most_31_days(self, client, contact):
        days = week(D1, 40)
        api = RangeContact(contact, published=days)

        walk(client, days)

        assert api.requests() == [
            (days[0], days[30]),
            (days[31], days[39]),
        ]

    @pytest.mark.parametrize("through", [None, D1, D1 - timedelta(days=1)])
    def test_a_single_day(self, client, contact, through):
        api = RangeContact(contact, published=[D1])
        assert client.fetch_hourly_usage(D1, through) == [
            point_on(D1, 0),
            point_on(D1, 1),
        ]
        assert api.requests() == [(D1, D1)]

    def test_points_outside_the_range_are_dropped(self, client, contact):
        unreadable = {"date": "garbage", "value": "1"}
        contact.mock.post(
            usage_url(2),
            json=[
                point_on(D1 - timedelta(days=1)),
                point_on(D1),
                unreadable,
                point_on(D1 + timedelta(days=1)),
                point_on(D1 + timedelta(days=9)),
            ],
        )
        last = D1 + timedelta(days=1)
        assert client.fetch_hourly_usage(D1, last) == [point_on(D1), unreadable]
        assert client.fetch_hourly_usage(last, last) == [point_on(last)]

    def test_kept_days_expire(self, client, contact, monkeypatch):
        days = week()
        api = RangeContact(contact, published=days)
        client.fetch_hourly_usage(days[0], days[-1])
        now = time.monotonic()
        monkeypatch.setattr(
            "custom_components.contact_energy.api.time.monotonic",
            lambda: now + RANGE_CACHE_SECONDS + 1,
        )

        client.fetch_hourly_usage(days[1], days[-1])

        assert api.requests() == [(days[0], days[-1]), (days[1], days[-1])]

    def test_asking_for_a_day_again_fetches_it_again(self, client, contact):
        """A second run soon after the first must see fresh data."""
        days = week()
        api = RangeContact(contact, published=days[:5])
        walk(client, days)
        api.published.add(days[5])

        got = walk(client, days)

        assert got[days[5]] == [point_on(days[5], 0), point_on(days[5], 1)]
        assert api.requests()[3] == (days[0], days[-1])

    def test_spaces_a_range_and_the_day_after_it(self, client, contact, monkeypatch):
        sleeps = []
        monkeypatch.setattr(
            "custom_components.contact_energy.api.time.sleep", sleeps.append
        )
        monkeypatch.setattr(
            "custom_components.contact_energy.api.REQUEST_SPACING_SECONDS", 0.2
        )
        RangeContact(contact, published=[])
        client.fetch_hourly_usage(D1, D1 + timedelta(days=6))
        assert sleeps == [0.2]


def test_forget_range_fetches_afresh(client, contact):
    days = week()
    api = RangeContact(contact, published=days)
    client.fetch_hourly_usage(days[0], days[-1])

    client.forget_range()
    client.fetch_hourly_usage(days[1], days[-1])

    assert api.requests() == [(days[0], days[-1]), (days[1], days[-1])]
