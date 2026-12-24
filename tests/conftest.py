"""Shared database fixture for tests that need real COMMITs."""

from importlib import import_module

import pytest

from adapter.contract import LOAN_TYPES
from adapter.models import DatasetState, Tenant

# NEDEN import_module: the module name starts with a digit; the tenant codes stay in one place.
TENANTS = import_module("adapter.migrations.0003_seed_tenants").TENANTS


@pytest.fixture(autouse=True)
def _no_llm(settings):
    """NEDEN: a developer's .env may switch the LLM on; tests must neither call nor pay for it."""
    settings.LLM_ENABLED = False
    settings.ANTHROPIC_API_KEY = ""


def _seed():
    for tenant_id, name in TENANTS:
        Tenant.objects.get_or_create(id=tenant_id, defaults={"name": name})
        for loan_type in LOAN_TYPES:
            DatasetState.unscoped.get_or_create(tenant_id=tenant_id, loan_type=loan_type)


@pytest.fixture(scope="module")
def _seed_after_module(django_db_setup, django_db_blocker):
    # NEDEN module scope: it is torn down after the last test's TRUNCATE, so tests of other
    # files find the rows of migration 0003 again, whatever the order of the files is.
    yield
    with django_db_blocker.unblock():
        _seed()


@pytest.fixture
def seeded_db(_seed_after_module, transactional_db):
    """The 3 tenants and 6 dataset_state rows, in a database where COMMIT is real.

    NEDEN: publish() must commit, so these tests cannot run inside pytest-django's usual
    rolled-back transaction. Django cleans up with TRUNCATE instead, which also removes the
    rows seeded by migration 0003; they are created again before every test.

    Use with `pytest.mark.django_db(transaction=True, available_apps=["adapter"])`.
    NEDEN available_apps: it makes the TRUNCATE use CASCADE. The dw_* tables are unmanaged,
    Django does not list them, and without CASCADE their foreign keys block the TRUNCATE.
    """
    _seed()
