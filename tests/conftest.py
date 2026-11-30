"""Shared fixtures.

Tests run against a real Home Assistant from pytest-homeassistant-custom-component,
and pytest-socket blocks the network, so no test can reach Contact Energy.
Modules that need Home Assistant use HA_FIXTURES, which sets up the recorder
before `hass` as the harness requires.
"""

from collections.abc import Generator
from unittest.mock import patch

import pytest

HA_FIXTURES = pytest.mark.usefixtures("recorder_mock", "enable_custom_integrations")


@pytest.fixture(autouse=True)
def no_request_spacing() -> Generator[None]:
    """Don't wait between usage requests in tests."""
    with (
        patch(
            "custom_components.contact_energy.coordinator.REQUEST_SPACING_SECONDS", 0
        ),
        patch("custom_components.contact_energy.api.REQUEST_SPACING_SECONDS", 0),
    ):
        yield
