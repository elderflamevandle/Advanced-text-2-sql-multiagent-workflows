"""API-key authentication with roles, the admin role API, and the audit endpoint."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from governance import check_sql_against_policy, make_role
from tests.api.conftest import ADMIN, make_app, new_tenant
from tests.api.test_auth_sso import mount_probe


@pytest.fixture
def app():
    return mount_probe(make_app())


@pytest.fixture
def client(app):
    return TestClient(app, raise_server_exceptions=False)


def _put_role(client, tenant_id, name, **fields):
    body = {"name": name, "can_query": True, "allowed_tables": [], "denied_columns": []}
    body.update(fields)
    response = client.put(f"/v1/admin/tenants/{tenant_id}/roles/{name}", json=body,
                          headers=ADMIN)
    assert response.status_code == 200, response.text
    return response.json()


# --------------------------------------------------------------------------- API keys

def test_api_key_still_authenticates(client):
    tenant_id, headers, _ = new_tenant(client)
    response = client.get("/_probe", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["tenant_id"] == tenant_id
    assert response.json()["method"] == "api_key"


def test_the_deny_switch_refuses_a_key_with_no_role_assigned(client):
    """T2S_DENY_QUERIES_WITHOUT_A_ROLE turns the fail-open default into a denial."""
    strict = TestClient(mount_probe(make_app(deny_queries_without_a_role=True)),
                        raise_server_exceptions=False)
    tenant_id, headers, _ = new_tenant(strict)
    body = strict.get("/_probe", headers=headers).json()
    assert body["role"] == "no-role"
    assert body["can_query"] is False
    allowed, reason = check_sql_against_policy("SELECT 1 FROM Album",
                                               _role_from_probe(body), db_type="sqlite")
    assert allowed is False and reason


def test_the_deny_switch_still_honours_an_assigned_role(client):
    """The switch is a fallback, not a block: an assigned role works as before."""
    strict_app = mount_probe(make_app(deny_queries_without_a_role=True))
    strict = TestClient(strict_app, raise_server_exceptions=False)
    tenant_id, headers, key_id = new_tenant(strict)
    _put_role(strict, tenant_id, "analyst", allowed_tables=["Album"])
    assert strict.post(f"/v1/admin/tenants/{tenant_id}/assignments",
                       json={"subject": f"key:{key_id}", "role": "analyst"},
                       headers=ADMIN).status_code in (200, 201)
    body = strict.get("/_probe", headers=headers).json()
    assert body["role"] == "analyst"
    assert body["can_query"] is True


def test_the_switch_is_off_by_default_so_existing_keys_keep_working(client):
    """The permissive default is deliberate; this test is what makes it deliberate."""
    from api.settings import Settings
    assert Settings().deny_queries_without_a_role is False


def _role_from_probe(body) -> object:
    return make_role(name=body["role"], can_query=body["can_query"],
                     allowed_tables=body.get("allowed_tables") or [],
                     denied_columns=body.get("denied_columns") or [])


def test_a_role_less_key_gets_the_permissive_default_role(client):
    _, headers, key_id = new_tenant(client)
    body = client.get("/_probe", headers=headers).json()
    assert body["role"] == "default"
    assert body["can_query"] is True
    assert body["denied_columns"] == []
    assert body["subject"] == f"key:{key_id}"


def test_assigning_a_role_to_a_key_changes_the_caller_role(client):
    tenant_id, headers, key_id = new_tenant(client)
    _put_role(client, tenant_id, "analyst", allowed_tables=["patients"],
              denied_columns=["patients.ssn"])
    assert client.post(f"/v1/admin/tenants/{tenant_id}/assignments",
                       json={"subject": f"key:{key_id}", "role": "analyst"},
                       headers=ADMIN).status_code == 201
    body = client.get("/_probe", headers=headers).json()
    assert body["role"] == "analyst"
    assert body["denied_columns"] == ["patients.ssn"]


def test_a_role_that_cannot_query_is_still_authenticated(client):
    """Authentication and authorisation are separate: the role is reported, not a 401."""
    tenant_id, headers, key_id = new_tenant(client)
    _put_role(client, tenant_id, "suspended", can_query=False)
    client.post(f"/v1/admin/tenants/{tenant_id}/assignments",
                json={"subject": f"key:{key_id}", "role": "suspended"}, headers=ADMIN)
    body = client.get("/_probe", headers=headers).json()
    assert body["can_query"] is False
    allowed, reason = check_sql_against_policy(
        "SELECT 1", make_role(body["role"], body["can_query"]), db_type="sqlite")
    assert not allowed and "suspended" in reason


@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "nope"},
                                     {"X-API-Key": "t2s_wrong"}])
def test_missing_or_invalid_credentials_are_401(client, headers):
    response = client.get("/_probe", headers=headers)
    assert response.status_code == 401
    assert response.json()["error"]["type"] == "unauthorized"


def test_revoked_key_is_refused(client):
    _, headers, key_id = new_tenant(client)
    assert client.delete(f"/v1/admin/keys/{key_id}", headers=ADMIN).status_code == 204
    assert client.get("/_probe", headers=headers).status_code == 401


# --------------------------------------------------------------------------- admin API

def test_role_api_round_trip(client):
    tenant_id, _, key_id = new_tenant(client)
    created = _put_role(client, tenant_id, "analyst", allowed_tables=["Patients"],
                        denied_columns=["Patients.SSN", "dob"])
    assert created["allowed_tables"] == ["patients"]
    assert created["denied_columns"] == ["dob", "patients.ssn"]

    client.post(f"/v1/admin/tenants/{tenant_id}/assignments",
                json={"subject": f"key:{key_id}", "role": "analyst"}, headers=ADMIN)
    listing = client.get(f"/v1/admin/tenants/{tenant_id}/roles", headers=ADMIN).json()
    assert [r["name"] for r in listing["roles"]] == ["analyst"]
    assert listing["assignments"] == [{"tenant_id": tenant_id,
                                       "subject": f"key:{key_id}", "role": "analyst"}]

    effective = client.get(
        f"/v1/admin/tenants/{tenant_id}/subjects/key:{key_id}/role",
        headers=ADMIN).json()
    assert effective["assigned"] is True
    assert effective["role"]["denied_columns"] == ["dob", "patients.ssn"]

    unknown = client.get(f"/v1/admin/tenants/{tenant_id}/subjects/key:other/role",
                         headers=ADMIN).json()
    assert unknown["assigned"] is False
    assert unknown["role"]["name"] == "default"


def test_create_role_with_name_in_the_body(client):
    tenant_id, _, _ = new_tenant(client)
    response = client.post(f"/v1/admin/tenants/{tenant_id}/roles",
                           json={"name": "readers"}, headers=ADMIN)
    assert response.status_code == 201, response.text
    assert response.json()["name"] == "readers"


def test_delete_role_and_assignment(client):
    tenant_id, _, key_id = new_tenant(client)
    _put_role(client, tenant_id, "analyst")
    client.post(f"/v1/admin/tenants/{tenant_id}/assignments",
                json={"subject": f"key:{key_id}", "role": "analyst"}, headers=ADMIN)
    assert client.delete(f"/v1/admin/tenants/{tenant_id}/assignments/key:{key_id}",
                         headers=ADMIN).status_code == 204
    assert client.delete(f"/v1/admin/tenants/{tenant_id}/roles/analyst",
                         headers=ADMIN).status_code == 204
    assert client.delete(f"/v1/admin/tenants/{tenant_id}/roles/analyst",
                         headers=ADMIN).status_code == 404


def test_unknown_tenant_or_role_is_404(client):
    assert client.get("/v1/admin/tenants/ghost/roles", headers=ADMIN).status_code == 404
    tenant_id, _, _ = new_tenant(client)
    assert client.post(f"/v1/admin/tenants/{tenant_id}/assignments",
                       json={"subject": "key:x", "role": "ghost"},
                       headers=ADMIN).status_code == 404


def test_role_routes_need_the_admin_key(client):
    tenant_id, headers, _ = new_tenant(client)
    assert client.get(f"/v1/admin/tenants/{tenant_id}/roles").status_code == 401
    assert client.get(f"/v1/admin/tenants/{tenant_id}/roles",
                      headers={"X-Admin-Key": "wrong"}).status_code == 401
    assert client.get("/v1/admin/audit", headers=headers).status_code == 401


def test_role_routes_are_404_when_the_admin_key_is_unset(monkeypatch):
    monkeypatch.delenv("T2S_ADMIN_API_KEY", raising=False)
    local = TestClient(make_app(admin_api_key=None), raise_server_exceptions=False)
    for path in ("/v1/admin/tenants/t/roles", "/v1/admin/audit"):
        response = local.get(path, headers=ADMIN)
        assert response.status_code == 404, path


def test_tenants_cannot_see_each_others_roles(client):
    first, _, _ = new_tenant(client, "first")
    second, _, _ = new_tenant(client, "second")
    _put_role(client, first, "analyst", denied_columns=["patients.ssn"])
    assert client.get(f"/v1/admin/tenants/{second}/roles",
                      headers=ADMIN).json()["roles"] == []


# --------------------------------------------------------------------------- audit

def test_audit_records_authentication_outcomes(client):
    tenant_id, headers, key_id = new_tenant(client)
    client.get("/_probe", headers=headers)
    client.get("/_probe", headers={"X-API-Key": "t2s_wrong"})
    client.get("/_probe")

    page = client.get("/v1/admin/audit", headers=ADMIN, params={"limit": 200}).json()
    pairs = {(row["event"], row["outcome"]) for row in page["items"]}
    assert ("auth.api_key", "allowed") in pairs
    assert ("auth.api_key", "denied") in pairs
    assert ("auth.missing", "denied") in pairs
    allowed = [r for r in page["items"]
               if r["event"] == "auth.api_key" and r["outcome"] == "allowed"]
    assert allowed[0]["subject"] == f"key:{key_id}"
    assert allowed[0]["tenant_id"] == tenant_id
    assert allowed[0]["route"] == "/_probe"


def test_audit_records_role_changes(client):
    tenant_id, _, key_id = new_tenant(client)
    _put_role(client, tenant_id, "analyst", denied_columns=["patients.ssn"])
    client.post(f"/v1/admin/tenants/{tenant_id}/assignments",
                json={"subject": f"key:{key_id}", "role": "analyst"}, headers=ADMIN)
    client.delete(f"/v1/admin/tenants/{tenant_id}/roles/analyst", headers=ADMIN)

    page = client.get("/v1/admin/audit", headers=ADMIN,
                      params={"limit": 200, "tenant_id": tenant_id}).json()
    events = {row["event"] for row in page["items"]}
    assert {"role.set", "role.assigned", "role.deleted"} <= events
    # The denied column name is policy metadata, not data; the count is enough here.
    role_set = next(r for r in page["items"] if r["event"] == "role.set")
    assert role_set["detail"]["denied_column_count"] == 1
    assert role_set["tables"] == []


def test_audit_endpoint_pages_and_filters(client):
    first, first_headers, _ = new_tenant(client, "first")
    second, second_headers, _ = new_tenant(client, "second")
    for _ in range(3):
        client.get("/_probe", headers=first_headers)
    client.get("/_probe", headers=second_headers)

    page = client.get("/v1/admin/audit", headers=ADMIN,
                      params={"tenant_id": first, "event": "auth.api_key"}).json()
    assert page["total"] == 3
    assert {row["tenant_id"] for row in page["items"]} == {first}
    small = client.get("/v1/admin/audit", headers=ADMIN,
                       params={"tenant_id": first, "limit": 2, "offset": 1}).json()
    assert len(small["items"]) == 2 and small["offset"] == 1
    assert client.get("/v1/admin/audit", headers=ADMIN,
                      params={"tenant_id": second}).json()["total"] >= 1


def test_audit_never_contains_the_api_key(client):
    _, headers, _ = new_tenant(client)
    client.get("/_probe", headers=headers)
    client.get("/_probe", headers={"X-API-Key": "t2s_this_one_is_wrong"})
    text = client.get("/v1/admin/audit", headers=ADMIN, params={"limit": 200}).text
    assert headers["X-API-Key"] not in text
    assert "t2s_this_one_is_wrong" not in text
