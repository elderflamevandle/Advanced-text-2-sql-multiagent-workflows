"""SSO: OIDC authorization-code login with PKCE.

``GET /v1/auth/sso/login``     redirect to the provider, with ``state``, ``nonce`` and a
                               PKCE S256 challenge; the verifier and nonce stay here.
``GET /v1/auth/sso/callback``  exchange the code on the back channel, verify the ID token
                               (signature against the provider's JWKS, ``iss``, ``aud``,
                               ``exp``, ``nonce``), map the verified identity to a tenant
                               and a role, and issue this service's own short-lived
                               session token.

Both routes answer 404 when SSO is not configured, exactly as the admin routes do when
``T2S_ADMIN_API_KEY`` is unset -- an unconfigured feature is indistinguishable from a
route that does not exist. Configuration is read from the environment only; see
``governance/oidc.py`` for the variables.

The identity provider never learns about tenants. Mapping is an admin decision stored in
the policy store: an assignment whose subject is ``sub:<subject>``, ``email:<address>``
or ``group:<group name>`` (checked in that order) names the tenant and the role. An
identity with no matching assignment is refused.

No token, code, state, nonce or verifier is ever logged or returned in an error message.
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from api.auth import AuthStore, SessionStore
from api.deps import get_auth_store, get_policy_store, get_session_store
from api.errors import APIError, not_found
from governance import PolicyStore, audit, default_role
from governance.oidc import (OidcClient, OidcError, SsoConfig, http_client_factory,
                             pkce_pair, random_token, sso_config_from_env)

router = APIRouter(prefix="/v1/auth/sso", tags=["sso"])

MAX_RETURN_TO_CHARS = 500


class SsoSessionOut(BaseModel):
    """A session token issued after a verified login. The token is shown once."""

    access_token: str = Field(description="Send as ``Authorization: Bearer <token>``.")
    token_type: str = "bearer"
    expires_at: str
    tenant_id: str
    subject: str
    role: str
    return_to: str | None = None


def sso_config(request: Request) -> SsoConfig:
    """The SSO configuration, or 404 when SSO is not configured."""
    config = getattr(request.app.state, "sso_config", None)
    if config is None:
        config = sso_config_from_env()
    if config is None:
        raise not_found("Not Found")
    return config


def oidc_client(request: Request) -> OidcClient:
    client = getattr(request.app.state, "oidc_client", None)
    if client is not None:
        return client
    return OidcClient(sso_config(request), client_factory=http_client_factory())


@router.get("/login", summary="Start an SSO login (redirects to the identity provider)")
async def sso_login(
    request: Request,
    return_to: str | None = Query(default=None, max_length=MAX_RETURN_TO_CHARS),
    sessions: SessionStore = Depends(get_session_store),
):
    client = oidc_client(request)
    state = random_token()
    nonce = random_token()
    verifier, challenge = pkce_pair()
    try:
        url = await client.authorization_url(state=state, nonce=nonce,
                                             code_challenge=challenge)
    except OidcError as exc:
        await asyncio.to_thread(audit, "sso.login", route=request.url.path,
                                outcome="error", reason=str(exc))
        raise APIError(502, "sso_unavailable", str(exc)) from exc
    await asyncio.to_thread(sessions.start_login, state, verifier, nonce,
                            return_to=(return_to or None))
    await asyncio.to_thread(audit, "sso.login", route=request.url.path,
                            outcome="redirected")
    return RedirectResponse(url, status_code=307)


@router.get("/callback", response_model=SsoSessionOut,
            summary="Finish an SSO login and issue a session token")
async def sso_callback(
    request: Request,
    code: str | None = Query(default=None, max_length=2048),
    state: str | None = Query(default=None, max_length=512),
    error: str | None = Query(default=None, max_length=200),
    sessions: SessionStore = Depends(get_session_store),
    policy: PolicyStore = Depends(get_policy_store),
    auth: AuthStore = Depends(get_auth_store),
):
    route = request.url.path
    config = sso_config(request)
    client = oidc_client(request)

    async def deny(status: int, error_type: str, message: str, reason: str,
                   **fields) -> APIError:
        await asyncio.to_thread(audit, "sso.callback", route=route, outcome="denied",
                                reason=reason, **fields)
        return APIError(status, error_type, message)

    if error:
        raise await deny(400, "sso_error", "The identity provider rejected the login.",
                         "provider returned an error")
    login = await asyncio.to_thread(sessions.consume_login, state)
    if login is None:
        # Unknown, expired or already-used state: a replay finds no row.
        raise await deny(400, "sso_state_invalid",
                         "This login is unknown or has already been completed.",
                         "unknown, expired or replayed state")
    if not code:
        raise await deny(400, "bad_request", "No authorization code was presented.",
                         "no authorization code")

    try:
        tokens = await client.exchange_code(code, login["code_verifier"])
    except OidcError as exc:
        raise await deny(502, "sso_unavailable", str(exc), "code exchange failed") from exc
    try:
        claims = await client.verify_id_token(tokens["id_token"], nonce=login["nonce"])
        identity = client.identity(claims)
    except OidcError as exc:
        raise await deny(401, "unauthorized", str(exc), f"id token rejected: {exc}") \
            from exc

    subject = f"sub:{identity['subject']}"
    lookup = [subject]
    if identity["email"]:
        lookup.append(f"email:{identity['email']}")
    lookup.extend(f"group:{group}" for group in identity["groups"])
    mapping = await asyncio.to_thread(policy.find_subject, lookup)
    if mapping is None:
        raise await deny(403, "forbidden",
                         "This identity is not mapped to a tenant on this service.",
                         "no tenant mapping", subject=subject)
    tenant_id, role_name = mapping
    tenant = await asyncio.to_thread(auth.get_tenant, tenant_id)
    if tenant is None:
        raise await deny(403, "forbidden",
                         "This identity is not mapped to a tenant on this service.",
                         "mapped tenant does not exist", subject=subject)
    role = await asyncio.to_thread(policy.get_role, tenant_id, role_name) or default_role()

    session, token = await asyncio.to_thread(
        sessions.create_session, tenant_id, subject, role.name,
        ttl_seconds=config.session_ttl_seconds)
    await asyncio.to_thread(audit, "sso.callback", route=route, outcome="allowed",
                            tenant=tenant_id, subject=subject, role=role.name,
                            session_id=session.id)
    return SsoSessionOut(access_token=token, expires_at=session.expires_at,
                         tenant_id=tenant_id, subject=subject, role=role.name,
                         return_to=login.get("return_to"))
