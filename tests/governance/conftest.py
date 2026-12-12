"""Fixtures for the governance tests. The metadata store is a throwaway SQLite file
(``T2S_METADATA_URL=sqlite://``), so nothing is written into the repository."""
from __future__ import annotations

import pytest

#: A small but realistic schema: a patient table with sensitive columns, visits, and a
#: table no role in these tests is allowed to read.
SCHEMA = {
    "patients": {"columns": [{"name": "id"}, {"name": "name"}, {"name": "ssn"},
                             {"name": "ward"}, {"name": "dob"}]},
    "visits": {"columns": [{"name": "id"}, {"name": "patient_id"}, {"name": "ward"},
                           {"name": "cost"}]},
    "staff": {"columns": [{"name": "id"}, {"name": "name"}, {"name": "salary"}]},
    "billing": {"columns": [{"name": "id"}, {"name": "visit_id"}, {"name": "amount"}]},
}


@pytest.fixture(autouse=True)
def _throwaway_metadata(monkeypatch):
    from database import metadata

    monkeypatch.setenv("T2S_METADATA_URL", "sqlite://")
    metadata.reset_engine()
    yield
    metadata.reset_engine()


@pytest.fixture
def policy_store():
    from governance import PolicyStore

    store = PolicyStore()
    store.ensure_schema()
    return store


@pytest.fixture
def audit_store():
    from governance.audit import AuditStore

    store = AuditStore()
    store.ensure_schema()
    return store


@pytest.fixture
def schema():
    return SCHEMA
