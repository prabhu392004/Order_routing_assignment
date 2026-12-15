"""Pytest configuration to run Django tests against an isolated test database."""

import os
import django
from django.conf import settings
from django.test.utils import (
    setup_databases,
    setup_test_environment,
    teardown_databases,
    teardown_test_environment,
)
import pytest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "order_routing.settings")
django.setup()


@pytest.fixture(scope="session", autouse=True)
def django_test_db():
    """Set up and tear down an isolated Django test database for pytest runs."""
    # Disable startup auto-seeding during unit tests so each test controls its fixtures.
    settings.AUTO_SEED_ON_STARTUP = False
    setup_test_environment()
    old_config = setup_databases(verbosity=0, interactive=False)
    try:
        yield
    finally:
        teardown_databases(old_config, verbosity=0)
        teardown_test_environment()
