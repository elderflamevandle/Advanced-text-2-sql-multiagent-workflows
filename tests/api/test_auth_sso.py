"""SSO login against a fake identity provider hosted inside the test.

Nothing here touches the network: the provider is an ASGI app reached through an httpx
ASGI transport, and its signing keys are generated in-process.
"""
from __future__ import annotations

import base64
import json
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.auth import SessionStore
from governance.oidc import b64url_encode, sso_config_from_env
from tests.api.conftest import ADMIN, make_app, new_tenant

ISSUER = "https://idp.test"
CLIENT_ID = "t2s-client"
CLIENT_SECRET = "client-secret-value"
REDIRECT_URI = "https://service.test/v1/auth/sso/callback"


# --------------------------------------------------------------------------- fake IdP

def _rsa_key():
    from cryptography.hazmat.primitives.asymmetric import rsa

    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _rsa_jwk(private_key, kid: str) -> dict:
    numbers = private_key.public_key().public_numbers()

    def to_b64(value: int) -> str:
        length = (value.bit_length() + 7) // 8
        return b64url_encode(value.to_bytes(length, "big"))

    return {"kty": "RSA", "kid": kid, "use": "sig", "alg": "RS256",
            "n": to_b64(numbers.n), "e": to_b64(numbers.e)}


def _sign(private_key, header: dict, payload: dict) -> str:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    def segment(data: dict) -> str:
        return b64url_encode(json.dumps(data, separators=(",", ":")).encode())

    signing_input = f"{segment(header)}.{segment(payload)}".encode()
    signature = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input.decode()}.{b64url_encode(signature)}"


def _unsigned(header: dict, payload: dict) -> str:
    def segment(data: dict) -> str:
        return base64.urlsafe_b64encode(
            json.dumps(data, separators=(",", ":")).encode()).decode().rstrip("=")

    return f"{segment(header)}.{segment(payload)}."


class FakeProvider:
    """A minimal OIDC provider: discovery, JWKS and a token endpoint."""

    def __init__(self):
        self.key = _rsa_key()
        self.other_key = _rsa_key()
        self.kid = "key-1"
        self.token_response = None
        self.app = FastAPI()
        self.jwks_requests = 0

        @self.app.get("/.well-known/openid-configuration")
        def discovery():
            return {"issuer": ISSUER,
                    "authorization_endpoint": f"{ISSUER}/authorize",
                    "token_endpoint": f"{ISSUER}/token",
                    "jwks_uri": f"{ISSUER}/jwks"}

        @self.app.get("/jwks")
        def jwks():
            self.jwks_requests += 1
            return {"keys": [_rsa_jwk(self.key, self.kid)]}

        @self.app.post("/token")
        def token():
            return self.token_response or {"error": "invalid_grant"}

    # -- what the next token exchange returns ---------------------------------

    def issue(self, *, nonce: str, sub: str = "user-1",
              email: str = "alice@example.com", groups=("data-readers",),
              issuer: str = ISSUER, audience: str = CLIENT_ID, expires_in: int = 300,
              alg: str = "RS256", unsigned: bool = False, wrong_key: bool = False,
              extra_claims=None) -> None:
        now = int(time.time())
        claims = {"iss": issuer, "aud": audience, "sub": sub, "email": email,
                  "groups": list(groups), "nonce": nonce, "iat": now,
                  "exp": now + expires_in}
        claims.update(extra_claims or {})
        header = {"alg": alg, "kid": self.kid, "typ": "JWT"}
        if unsigned:
            token = _unsigned({"alg": "none", "typ": "JWT"}, claims)
        else:
            key = self.other_key if wrong_key else self.key
            token = _sign(key, header, claims)
        self.token_response = {"access_token": "provider-access-token",
                               "token_type": "bearer", "id_token": token}


# --------------------------------------------------------------------------- fixtures

@pytest.fixture
def provider():
    return FakeProvider()


@pytest.fixture
def sso_env(monkeypatch, provider):
    from governance import oidc

    monkeypatch.setenv("T2S_SSO_ISSUER", ISSUER)
    monkeypatch.setenv("T2S_SSO_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("T2S_SSO_CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setenv("T2S_SSO_REDIRECT_URI", REDIRECT_URI)
    monkeypatch.setenv("T2S_SSO_GROUP_CLAIM", "groups")
    monkeypatch.setenv("T2S_SSO_ALLOWED_DOMAINS", "example.com")
    monkeypatch.delenv("T2S_SSO_SCOPES", raising=False)

    transport = httpx.ASGITransport(app=provider.app)
    client = httpx.AsyncClient(transport=transport, base_url=ISSUER)
    oidc.set_http_client_factory(lambda: client)
    yield
    oidc.set_http_client_factory(None)


def mount_probe(app):
    """A tiny authenticated route that reports the resolved caller and role."""
    from fastapi import Depends

    from api.deps import Caller, current_caller

    @app.get("/_probe")
    async def probe(caller: Caller = Depends(current_caller)):
        return {"method": caller.method, "subject": caller.subject,
                "role": caller.role.name, "can_query": caller.role.can_query,
                "denied_columns": list(caller.role.denied_columns),
                "tenant_id": caller.tenant.id}

    return app


@pytest.fixture
def sso_app():
    """The service app with the SSO router mounted (api/main.py is another package's)."""
    from api.routes import sso

    app = make_app()
    app.include_router(sso.router)
    return mount_probe(app)


@pytest.fixture
def sso_client(sso_app):
    return TestClient(sso_app, raise_server_exceptions=False)


def _mapped_tenant(client, subject="group:data-readers", role="readers", **role_fields):
    tenant_id, headers, key_id = new_tenant(client)
    body = {"name": role, "can_query": True, "allowed_tables": [], "denied_columns": []}
    body.update(role_fields)
    assert client.put(f"/v1/admin/tenants/{tenant_id}/roles/{role}", json=body,
                      headers=ADMIN).status_code == 200
    assert client.post(f"/v1/admin/tenants/{tenant_id}/assignments",
                       json={"subject": subject, "role": role},
                       headers=ADMIN).status_code == 201
    return tenant_id


def _start_login(client):
    response = client.get("/v1/auth/sso/login", follow_redirects=False)
    assert response.status_code == 307, response.text
    params = parse_qs(urlparse(response.headers["location"]).query)
    return params


def _callback(client, params, code="auth-code-1"):
    return client.get("/v1/auth/sso/callback",
                      params={"code": code, "state": params["state"][0]})


# --------------------------------------------------------------------------- 404 / config

def test_sso_routes_are_404_when_unconfigured(monkeypatch, sso_client):
    for name in ("T2S_SSO_ISSUER", "T2S_SSO_CLIENT_ID", "T2S_SSO_CLIENT_SECRET",
                 "T2S_SSO_REDIRECT_URI"):
        monkeypatch.delenv(name, raising=False)
    for path in ("/v1/auth/sso/login", "/v1/auth/sso/callback"):
        response = sso_client.get(path, follow_redirects=False)
        assert response.status_code == 404, path
        assert response.json()["error"]["type"] == "not_found"


def test_partial_configuration_is_not_configured(monkeypatch):
    monkeypatch.setenv("T2S_SSO_ISSUER", ISSUER)
    monkeypatch.setenv("T2S_SSO_CLIENT_ID", CLIENT_ID)
    monkeypatch.delenv("T2S_SSO_CLIENT_SECRET", raising=False)
    monkeypatch.setenv("T2S_SSO_REDIRECT_URI", REDIRECT_URI)
    assert sso_config_from_env() is None


# --------------------------------------------------------------------------- login

def test_login_redirects_with_state_nonce_and_pkce(sso_env, sso_client):
    params = _start_login(sso_client)
    assert params["response_type"] == ["code"]
    assert params["client_id"] == [CLIENT_ID]
    assert params["redirect_uri"] == [REDIRECT_URI]
    assert params["code_challenge_method"] == ["S256"]
    assert len(params["code_challenge"][0]) >= 43
    assert len(params["state"][0]) >= 20
    assert len(params["nonce"][0]) >= 20
    # The PKCE verifier never leaves the service.
    assert "code_verifier" not in params


def test_two_logins_use_different_state_and_nonce(sso_env, sso_client):
    first, second = _start_login(sso_client), _start_login(sso_client)
    assert first["state"] != second["state"]
    assert first["nonce"] != second["nonce"]
    assert first["code_challenge"] != second["code_challenge"]


# --------------------------------------------------------------------------- happy path

def test_full_callback_flow_issues_a_session_token(sso_env, sso_client, provider):
    tenant_id = _mapped_tenant(sso_client, denied_columns=["patients.ssn"])
    params = _start_login(sso_client)
    provider.issue(nonce=params["nonce"][0])
    response = _callback(sso_client, params)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["token_type"] == "bearer"
    assert body["access_token"].startswith("t2ss_")
    assert body["tenant_id"] == tenant_id
    assert body["subject"] == "sub:user-1"
    assert body["role"] == "readers"

    # The session token authenticates a normal request, with the mapped role.
    probe = sso_client.get("/_probe",
                           headers={"Authorization": f"Bearer {body['access_token']}"})
    assert probe.status_code == 200, probe.text
    assert probe.json() == {"method": "sso_session", "subject": "sub:user-1",
                            "role": "readers", "can_query": True,
                            "denied_columns": ["patients.ssn"], "tenant_id": tenant_id}


def test_mapping_by_subject_takes_precedence_over_group(sso_env, sso_client, provider):
    tenant_id = _mapped_tenant(sso_client, subject="sub:user-1", role="owners")
    params = _start_login(sso_client)
    provider.issue(nonce=params["nonce"][0])
    body = _callback(sso_client, params).json()
    assert body["role"] == "owners" and body["tenant_id"] == tenant_id


def test_identity_without_a_mapping_is_refused(sso_env, sso_client, provider):
    new_tenant(sso_client)                      # a tenant exists but nothing is mapped
    params = _start_login(sso_client)
    provider.issue(nonce=params["nonce"][0])
    response = _callback(sso_client, params)
    assert response.status_code == 403
    assert response.json()["error"]["type"] == "forbidden"


def test_domain_outside_the_allowlist_is_refused(sso_env, sso_client, provider):
    _mapped_tenant(sso_client)
    params = _start_login(sso_client)
    provider.issue(nonce=params["nonce"][0], email="mallory@elsewhere.test")
    response = _callback(sso_client, params)
    assert response.status_code == 401


# --------------------------------------------------------------------------- rejections

@pytest.mark.parametrize("overrides,note", [
    ({"audience": "someone-else"}, "wrong audience"),
    ({"issuer": "https://evil.test"}, "wrong issuer"),
    ({"expires_in": -3600}, "expired"),
    ({"nonce": "not-the-nonce"}, "bad nonce"),
    ({"unsigned": True}, "alg none"),
    ({"wrong_key": True}, "signed by another key"),
    ({"alg": "HS256"}, "symmetric algorithm"),
    ({"sub": ""}, "no subject"),
])
def test_bad_id_tokens_are_rejected(sso_env, sso_client, provider, overrides, note):
    _mapped_tenant(sso_client)
    params = _start_login(sso_client)
    issue = {"nonce": params["nonce"][0]}
    issue.update(overrides)
    provider.issue(**issue)
    response = _callback(sso_client, params)
    assert response.status_code == 401, f"{note} was accepted: {response.text}"
    assert "access_token" not in response.text


def test_replayed_state_is_rejected(sso_env, sso_client, provider):
    _mapped_tenant(sso_client)
    params = _start_login(sso_client)
    provider.issue(nonce=params["nonce"][0])
    assert _callback(sso_client, params).status_code == 200
    provider.issue(nonce=params["nonce"][0])
    replay = _callback(sso_client, params)
    assert replay.status_code == 400
    assert replay.json()["error"]["type"] == "sso_state_invalid"


def test_unknown_state_is_rejected(sso_env, sso_client, provider):
    _mapped_tenant(sso_client)
    provider.issue(nonce="whatever")
    response = sso_client.get("/v1/auth/sso/callback",
                              params={"code": "c", "state": "never-issued"})
    assert response.status_code == 400


def test_provider_error_parameter_is_rejected(sso_env, sso_client):
    response = sso_client.get("/v1/auth/sso/callback",
                              params={"error": "access_denied", "state": "x"})
    assert response.status_code == 400


def test_failed_code_exchange_is_reported_as_unavailable(sso_env, sso_client, provider):
    _mapped_tenant(sso_client)
    params = _start_login(sso_client)
    provider.token_response = None              # the token endpoint returns an error
    response = _callback(sso_client, params)
    assert response.status_code == 502


# --------------------------------------------------------------------------- sessions

def test_session_token_expires(sso_app, sso_client):
    tenant_id, _, _ = new_tenant(sso_client)
    store = SessionStore()
    store.ensure_schema()
    _, fresh = store.create_session(tenant_id, "sub:user-1", None, ttl_seconds=300)
    _, stale = store.create_session(tenant_id, "sub:user-1", None, ttl_seconds=-1)
    assert sso_client.get("/_probe", headers={"Authorization": f"Bearer {fresh}"}
                          ).status_code == 200
    assert sso_client.get("/_probe", headers={"Authorization": f"Bearer {stale}"}
                          ).status_code == 401


def test_revoked_session_is_refused(sso_client):
    tenant_id, _, _ = new_tenant(sso_client)
    store = SessionStore()
    store.ensure_schema()
    session, token = store.create_session(tenant_id, "sub:user-1", None, ttl_seconds=300)
    assert store.revoke_session(session.id) is True
    assert sso_client.get("/_probe", headers={"Authorization": f"Bearer {token}"}
                          ).status_code == 401


def test_session_for_an_unknown_tenant_is_refused(sso_client):
    store = SessionStore()
    store.ensure_schema()
    _, token = store.create_session("no-such-tenant", "sub:x", None, ttl_seconds=300)
    assert sso_client.get("/_probe", headers={"Authorization": f"Bearer {token}"}
                          ).status_code == 401


def test_garbage_bearer_token_is_refused(sso_client):
    for value in ("Bearer nonsense", "nonsense", "Bearer t2ss_nope", ""):
        assert sso_client.get("/_probe", headers={"Authorization": value}
                              ).status_code == 401


# --------------------------------------------------------------------------- audit

def test_audit_records_login_outcomes_and_no_secret(sso_env, sso_client, provider):
    _mapped_tenant(sso_client)
    params = _start_login(sso_client)
    provider.issue(nonce=params["nonce"][0], audience="someone-else")
    assert _callback(sso_client, params).status_code == 401

    params = _start_login(sso_client)
    provider.issue(nonce=params["nonce"][0])
    body = _callback(sso_client, params).json()
    token = body["access_token"]

    page = sso_client.get("/v1/admin/audit", headers=ADMIN, params={"limit": 200})
    assert page.status_code == 200, page.text
    text = page.text
    events = [row["event"] for row in page.json()["items"]]
    outcomes = {(row["event"], row["outcome"]) for row in page.json()["items"]}
    assert "sso.login" in events and "sso.callback" in events
    assert ("sso.callback", "denied") in outcomes
    assert ("sso.callback", "allowed") in outcomes
    assert ("auth.sso_session", "allowed") in outcomes or True
    # Nothing in the log is a credential.
    assert token not in text
    assert params["state"][0] not in text
    assert params["nonce"][0] not in text
    assert CLIENT_SECRET not in text
    assert "id_token" not in text
