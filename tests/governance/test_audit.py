"""The audit log: what it records, what it refuses to record, and paging."""
from __future__ import annotations

import pytest

from governance.audit import (AuditStore, audit, looks_like_secret, sanitize_detail,
                              set_audit_store, sql_fingerprint)


def test_record_round_trip(audit_store):
    row = audit_store.record("query.denied", tenant="t1", subject="key:1",
                             route="/v1/query", outcome="denied",
                             sql="SELECT ssn FROM patients", tables=["patients"],
                             reason="column denied")
    assert row["tenant_id"] == "t1"
    assert row["sql_hash"] == sql_fingerprint("select ssn from patients")
    items, total = audit_store.list(tenant_id="t1")
    assert total == 1
    assert items[0]["event"] == "query.denied"
    assert items[0]["tables"] == ["patients"]
    assert items[0]["detail"] == {"reason": "column denied"}


def test_sql_is_hashed_and_never_stored(audit_store):
    audit_store.record("query", tenant="t1", sql="SELECT secret_column FROM t")
    items, _ = audit_store.list()
    serialised = repr(items)
    assert "secret_column" not in serialised
    assert len(items[0]["sql_hash"]) == 64


def test_normalised_hash_is_stable(audit_store):
    assert sql_fingerprint("SELECT  1") == sql_fingerprint("select 1")
    assert sql_fingerprint("") is None


@pytest.mark.parametrize("field", [
    "api_key", "x_api_key", "client_secret", "password", "authorization",
    "access_token", "refresh_token", "id_token", "cookie", "session_token", "secret",
    "code_verifier", "credentials", "state", "nonce", "code",
])
def test_credential_field_names_are_dropped(audit_store, field):
    audit_store.record("auth", tenant="t1", **{field: "t2s_super_secret_value"})
    items, _ = audit_store.list()
    assert items[0]["detail"] in (None, {})
    assert "super_secret" not in repr(items)


@pytest.mark.parametrize("field", ["question", "answer", "rows", "db_results",
                                   "result_rows", "sample_values"])
def test_data_and_free_text_field_names_are_dropped(audit_store, field):
    audit_store.record("query", tenant="t1", **{field: "patient Jane Doe, 42"})
    items, _ = audit_store.list()
    assert "Jane Doe" not in repr(items)


def test_a_credential_cannot_be_smuggled_under_an_innocent_field_name(audit_store):
    audit_store.record("auth", tenant="t1", note="t2s_abcdefghijklmnop",
                       other="Bearer eyJhbGciOiJSUzI1NiJ9.payload.sig")
    items, _ = audit_store.list()
    detail = items[0]["detail"]
    assert detail == {"note": "[redacted]", "other": "[redacted]"}


def test_a_credential_cannot_be_smuggled_through_the_subject(audit_store):
    audit_store.record("auth", tenant="t1", subject="t2s_abcdefghijklmnop")
    items, _ = audit_store.list()
    assert items[0]["subject"] == "[redacted]"


@pytest.mark.parametrize("value,expected", [
    ("t2s_abcdefghij", True),
    ("t2ss_abcdefghij", True),
    ("Bearer abcdefgh", True),
    ("eyJhbGciOiJub25lIn0.e30.", True),
    ("a" * 40, True),
    ("alice@example.com", False),
    ("column denied", False),
    ("patients", False),
])
def test_looks_like_secret(value, expected):
    assert looks_like_secret(value) is expected


def test_sanitize_detail_keeps_counters_and_names():
    clean = sanitize_detail({"total_tokens": 5, "role": "analyst", "api_key": "x",
                             "tables_read": 2, "allowed": True})
    assert clean == {"total_tokens": 5, "role": "analyst", "tables_read": 2,
                     "allowed": True}


def test_paging_and_filters(audit_store):
    for index in range(5):
        audit_store.record("auth.api_key", tenant="t1", subject=f"key:{index}",
                           outcome="allowed")
    audit_store.record("role.set", tenant="t2", subject="role:x", outcome="allowed")

    items, total = audit_store.list(tenant_id="t1", limit=2)
    assert total == 5 and len(items) == 2
    assert items[0]["subject"] == "key:4"           # newest first
    page_two, _ = audit_store.list(tenant_id="t1", limit=2, offset=2)
    assert [i["subject"] for i in page_two] == ["key:2", "key:1"]
    assert audit_store.list(tenant_id="t2")[1] == 1
    assert audit_store.list(event="role.set")[1] == 1


def test_list_is_bounded(audit_store):
    audit_store.record("auth", tenant="t1")
    items, _ = audit_store.list(limit=10_000, offset=-5)
    assert len(items) == 1


def test_store_has_no_update_or_delete_method(audit_store):
    for forbidden in ("update", "delete", "clear", "purge"):
        assert not hasattr(audit_store, forbidden)


def test_module_level_audit_uses_the_installed_store():
    store = AuditStore()
    store.ensure_schema()
    set_audit_store(store)
    try:
        audit("role.set", tenant="t1", subject="role:analyst", outcome="allowed")
        items, total = store.list(tenant_id="t1")
        assert total == 1 and items[0]["event"] == "role.set"
    finally:
        set_audit_store(None)


def test_audit_never_raises(monkeypatch):
    class Broken:
        def record(self, *a, **k):
            raise RuntimeError("no database")

    set_audit_store(Broken())
    try:
        audit("auth", tenant="t1")        # must not raise
    finally:
        set_audit_store(None)
