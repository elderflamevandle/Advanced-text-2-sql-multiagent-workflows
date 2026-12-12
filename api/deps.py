"""FastAPI dependencies: settings, collaborators from ``app.state``, caller and admin auth.

A caller authenticates with either an API key (``X-API-Key``, as before) or an SSO
session token issued by ``/v1/auth/sso/callback`` (``Authorization: Bearer t2ss_...``).
Both paths end in a :class:`Caller`: tenant, subject and the caller's
``governance.Role``. A subject with no role assigned gets
``governance.default_role()``, which may read everything -- existing API keys keep
working unchanged (this is a security-relevant default). A deployment that wants least
privilege sets ``T2S_DENY_QUERIES_WITHOUT_A_ROLE=true``, and then an unassigned subject
gets ``governance.denying_role()`` and is refused until a role is assigned to it.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from fastapi import Depends, Request, Security
from fastapi.security import APIKeyHeader

from api.auth import AuthStore, Session, SessionStore, Tenant, constant_time_equals
from api.context import tenant_id_var
from api.errors import APIError
from api.settings import Settings
from governance import PolicyStore, Role, audit, default_role, denying_role

_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False,
                               description="Tenant API key.")
_admin_key_header = APIKeyHeader(name="X-Admin-Key", auto_error=False,
                                 scheme_name="AdminKey",
                                 description="Value of T2S_ADMIN_API_KEY.")
_bearer_header = APIKeyHeader(name="Authorization", auto_error=False,
                              scheme_name="SsoSession",
                              description="``Bearer <session token>`` from SSO login.")

_UNAUTHORIZED = "Missing or invalid API key."


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_auth_store(request: Request) -> AuthStore:
    return request.app.state.auth_store


def _require(request: Request, name: str):
    value = getattr(request.app.state, name, None)
    if value is None:
        raise APIError(503, "unavailable", "Service is not ready.")
    return value


def get_registry(request: Request):
    return _require(request, "registry")


def get_rate_limiter(request: Request):
    return _require(request, "rate_limiter")


def get_graph(request: Request):
    return _require(request, "graph")


def optional_catalog(request: Request):
    """The schema catalog service, or None when it is not available."""
    service = getattr(request.app.state, "catalog", None)
    if service is None:
        from agents.services import catalog_service
        service = catalog_service()
    return service


def optional_memory(request: Request):
    """The query memory service, or None when it is not available."""
    service = getattr(request.app.state, "memory", None)
    if service is None:
        from agents.services import memory_service
        service = memory_service()
    return service


def get_catalog(request: Request):
    service = optional_catalog(request)
    if service is None:
        raise APIError(503, "catalog_unavailable",
                       "The schema catalog is not available on this server.")
    return service


def get_memory(request: Request):
    service = optional_memory(request)
    if service is None:
        raise APIError(503, "memory_unavailable",
                       "Query feedback is not available on this server.")
    return service


def get_policy_store(request: Request) -> PolicyStore:
    """The role store; created on first use so the app wiring needs no change."""
    store = getattr(request.app.state, "policy_store", None)
    if store is None:
        store = PolicyStore()
        store.ensure_schema()
        request.app.state.policy_store = store
    return store


def get_session_store(request: Request) -> SessionStore:
    """The SSO login/session store; created on first use."""
    store = getattr(request.app.state, "session_store", None)
    if store is None:
        store = SessionStore()
        store.ensure_schema()
        request.app.state.session_store = store
    return store


@dataclass(frozen=True)
class Caller:
    """An authenticated caller: which tenant, which subject, and what it may read."""

    tenant: Tenant
    subject: str
    role: Role
    method: str                     # "api_key" | "sso_session"
    session_id: str | None = None

    @property
    def tenant_id(self) -> str:
        return self.tenant.id


def _bearer_token(header_value: str | None) -> str | None:
    if not header_value:
        return None
    value = header_value.strip()
    if value.lower().startswith("bearer "):
        value = value[7:].strip()
    return value or None


async def current_caller(
    request: Request,
    api_key: str | None = Security(_api_key_header),
    authorization: str | None = Security(_bearer_header),
    store: AuthStore = Depends(get_auth_store),
    policy: PolicyStore = Depends(get_policy_store),
    sessions: SessionStore = Depends(get_session_store),
    settings: Settings = Depends(get_settings),
) -> Caller:
    """Resolve the caller from an API key or an SSO session token."""
    route = request.url.path
    fallback = denying_role() if settings.deny_queries_without_a_role else default_role()
    token = _bearer_token(authorization)

    if api_key:
        found = await asyncio.to_thread(store.authenticate_with_key, api_key)
        if found is None:
            await asyncio.to_thread(audit, "auth.api_key", route=route,
                                    outcome="denied", reason="invalid or revoked key")
            raise APIError(401, "unauthorized", _UNAUTHORIZED)
        tenant, key_id = found
        subject = f"key:{key_id}"
        # No role assigned: the deployment's fallback. Permissive by default, so
        # existing keys keep working; denying when the operator asked for that.
        role = await asyncio.to_thread(policy.role_for, tenant.id, subject) or fallback
        caller = Caller(tenant=tenant, subject=subject, role=role, method="api_key")
    elif token:
        session = await asyncio.to_thread(sessions.authenticate_session, token)
        if session is None:
            await asyncio.to_thread(audit, "auth.session", route=route, outcome="denied",
                                    reason="unknown, expired or revoked session")
            raise APIError(401, "unauthorized", _UNAUTHORIZED)
        caller = await asyncio.to_thread(_caller_for_session, store, policy, session,
                                         fallback)
        if caller is None:
            await asyncio.to_thread(audit, "auth.session", route=route, outcome="denied",
                                    tenant=session.tenant_id, subject=session.subject,
                                    reason="tenant missing or disabled")
            raise APIError(401, "unauthorized", _UNAUTHORIZED)
    else:
        await asyncio.to_thread(audit, "auth.missing", route=route, outcome="denied",
                                reason="no credential presented")
        raise APIError(401, "unauthorized", _UNAUTHORIZED)

    request.state.tenant_id = caller.tenant.id      # read by the access log
    request.state.caller = caller
    tenant_id_var.set(caller.tenant.id)
    await asyncio.to_thread(audit, f"auth.{caller.method}", route=route,
                            outcome="allowed", tenant=caller.tenant.id,
                            subject=caller.subject, role=caller.role.name)
    return caller


def _caller_for_session(store: AuthStore, policy: PolicyStore, session: Session,
                        fallback: Role | None = None) -> Caller | None:
    tenant = store.get_tenant(session.tenant_id)
    if tenant is None:
        return None
    role = policy.role_for(tenant.id, session.subject)
    if role is None and session.role_name:
        role = policy.get_role(tenant.id, session.role_name)
    return Caller(tenant=tenant, subject=session.subject,
                  role=role or fallback or default_role(),
                  method="sso_session", session_id=session.id)


async def current_tenant(caller: Caller = Depends(current_caller)) -> Tenant:
    """The caller's tenant. Unchanged for API-key callers."""
    return caller.tenant


async def current_role(caller: Caller = Depends(current_caller)) -> Role:
    """What the caller may read (``governance.Role``)."""
    return caller.role


async def require_admin(
    admin_key: str | None = Security(_admin_key_header),
    settings: Settings = Depends(get_settings),
) -> None:
    expected = settings.admin_key
    if expected is None:
        # Admin API disabled: indistinguishable from a route that does not exist.
        raise APIError(404, "not_found", "Not Found")
    if not admin_key or not constant_time_equals(admin_key, expected):
        raise APIError(401, "unauthorized", _UNAUTHORIZED)
