"""Admin API: tenants and API keys. Guarded by T2S_ADMIN_API_KEY (X-Admin-Key header)."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Response

from api.auth import ApiKeyRecord, AuthStore, Tenant
from api.deps import get_auth_store, require_admin
from api.errors import not_found
from api.schemas import (ApiKeyCreated, TenantCreate, TenantCreated, TenantList, TenantOut,
                         TenantWithKeys)

router = APIRouter(prefix="/v1/admin", tags=["admin"], dependencies=[Depends(require_admin)])


def _tenant_out(tenant: Tenant) -> dict:
    return {"id": tenant.id, "name": tenant.name, "created_at": tenant.created_at}


def _key_created(record: ApiKeyRecord, plaintext: str) -> ApiKeyCreated:
    return ApiKeyCreated(id=record.id, tenant_id=record.tenant_id, prefix=record.prefix,
                         created_at=record.created_at, key=plaintext)


@router.post("/tenants", status_code=201, response_model=TenantCreated,
             summary="Create a tenant and its first API key (the key is shown once)")
async def create_tenant(body: TenantCreate, store: AuthStore = Depends(get_auth_store)):
    def work():
        tenant = store.create_tenant(body.name)
        return tenant, store.create_key(tenant.id)

    tenant, (record, plaintext) = await asyncio.to_thread(work)
    return TenantCreated(tenant=TenantOut(**_tenant_out(tenant)),
                         api_key=_key_created(record, plaintext))


@router.get("/tenants", response_model=TenantList, summary="List tenants and key metadata")
async def list_tenants(store: AuthStore = Depends(get_auth_store)):
    def work():
        return store.list_tenants(), store.list_keys()

    tenants, keys = await asyncio.to_thread(work)
    by_tenant: dict[str, list[dict]] = {}
    for key in keys:
        by_tenant.setdefault(key.tenant_id, []).append({
            "id": key.id, "tenant_id": key.tenant_id, "prefix": key.prefix,
            "created_at": key.created_at, "revoked_at": key.revoked_at,
            "last_used_at": key.last_used_at})
    return TenantList(tenants=[
        TenantWithKeys(**_tenant_out(t), keys=by_tenant.get(t.id, [])) for t in tenants])


@router.post("/tenants/{tenant_id}/keys", status_code=201, response_model=ApiKeyCreated,
             summary="Create another API key for a tenant (shown once)")
async def create_key(tenant_id: str, store: AuthStore = Depends(get_auth_store)):
    def work():
        if store.get_tenant(tenant_id) is None:
            return None
        return store.create_key(tenant_id)

    created = await asyncio.to_thread(work)
    if created is None:
        raise not_found("Tenant not found.")
    return _key_created(*created)


@router.delete("/keys/{key_id}", status_code=204, summary="Revoke an API key")
async def revoke_key(key_id: str, store: AuthStore = Depends(get_auth_store)):
    if not await asyncio.to_thread(store.revoke_key, key_id):
        raise not_found("API key not found.")
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# Roles, assignments and the audit log (E1)
# ---------------------------------------------------------------------------
#
# Same guard as the rest of this router: 404 when T2S_ADMIN_API_KEY is unset, 401 for a
# wrong admin key. Request and response models live here because api/schemas.py belongs
# to another package.

from pydantic import BaseModel, Field  # noqa: E402

from api.deps import get_policy_store  # noqa: E402
from governance import PolicyStore, Role, audit, default_role  # noqa: E402
from governance.audit import AuditStore, get_audit_store  # noqa: E402
from governance.store import RoleNotFound  # noqa: E402

MAX_NAME_CHARS = 128
MAX_LIST_ITEMS = 500


class RoleIn(BaseModel):
    """A role to create or replace. Empty ``allowed_tables`` means every table."""

    name: str = Field(min_length=1, max_length=MAX_NAME_CHARS)
    can_query: bool = True
    allowed_tables: list[str] = Field(default_factory=list, max_length=MAX_LIST_ITEMS)
    denied_columns: list[str] = Field(default_factory=list, max_length=MAX_LIST_ITEMS,
                                      description="``table.column`` or bare ``column``.")


class RoleOut(BaseModel):
    name: str
    can_query: bool
    allowed_tables: list[str]
    denied_columns: list[str]


class AssignmentIn(BaseModel):
    subject: str = Field(min_length=1, max_length=256,
                         description="``key:<api key id>``, ``sub:<oidc subject>``, "
                                     "``email:<address>`` or ``group:<group name>``.")
    role: str = Field(min_length=1, max_length=MAX_NAME_CHARS)


class AssignmentOut(BaseModel):
    tenant_id: str
    subject: str
    role: str


class RoleList(BaseModel):
    roles: list[RoleOut]
    assignments: list[AssignmentOut]


class EffectiveRoleOut(BaseModel):
    tenant_id: str
    subject: str
    assigned: bool = Field(description="False when the permissive default role applies.")
    role: RoleOut


class AuditRowOut(BaseModel):
    id: int
    created_at: str
    tenant_id: str
    subject: str
    event: str
    route: str
    outcome: str
    sql_hash: str | None = None
    tables: list[str] = Field(default_factory=list)
    detail: dict | None = None


class AuditPage(BaseModel):
    items: list[AuditRowOut]
    total: int
    limit: int
    offset: int


def _role_out(role: Role) -> RoleOut:
    return RoleOut(name=role.name, can_query=role.can_query,
                   allowed_tables=list(role.allowed_tables),
                   denied_columns=list(role.denied_columns))


async def _require_tenant(store: AuthStore, tenant_id: str) -> Tenant:
    tenant = await asyncio.to_thread(store.get_tenant, tenant_id)
    if tenant is None:
        raise not_found("Tenant not found.")
    return tenant


@router.put("/tenants/{tenant_id}/roles/{name}", response_model=RoleOut,
            summary="Create or replace a role")
async def put_role(tenant_id: str, name: str, body: RoleIn,
                   store: AuthStore = Depends(get_auth_store),
                   policy: PolicyStore = Depends(get_policy_store)):
    await _require_tenant(store, tenant_id)
    role = await asyncio.to_thread(
        policy.set_role, tenant_id, name,
        can_query=body.can_query, allowed_tables=body.allowed_tables,
        denied_columns=body.denied_columns)
    await asyncio.to_thread(audit, "role.set", tenant=tenant_id, subject=f"role:{name}",
                            route=f"/v1/admin/tenants/{tenant_id}/roles/{name}",
                            outcome="allowed", can_query=role.can_query,
                            tables=role.allowed_tables,
                            denied_column_count=len(role.denied_columns))
    return _role_out(role)


@router.post("/tenants/{tenant_id}/roles", status_code=201, response_model=RoleOut,
             summary="Create or replace a role (name in the body)")
async def create_role(tenant_id: str, body: RoleIn,
                      store: AuthStore = Depends(get_auth_store),
                      policy: PolicyStore = Depends(get_policy_store)):
    return await put_role(tenant_id, body.name, body, store, policy)


@router.get("/tenants/{tenant_id}/roles", response_model=RoleList,
            summary="List a tenant's roles and subject assignments")
async def list_roles(tenant_id: str, store: AuthStore = Depends(get_auth_store),
                     policy: PolicyStore = Depends(get_policy_store)):
    await _require_tenant(store, tenant_id)

    def work():
        return policy.list_roles(tenant_id), policy.list_assignments(tenant_id)

    roles, assignments = await asyncio.to_thread(work)
    return RoleList(
        roles=[_role_out(r) for r in roles],
        assignments=[AssignmentOut(tenant_id=tenant_id, subject=s, role=r)
                     for s, r in assignments])


@router.delete("/tenants/{tenant_id}/roles/{name}", status_code=204,
               summary="Delete a role and every assignment to it")
async def delete_role(tenant_id: str, name: str,
                      store: AuthStore = Depends(get_auth_store),
                      policy: PolicyStore = Depends(get_policy_store)):
    await _require_tenant(store, tenant_id)
    if not await asyncio.to_thread(policy.delete_role, tenant_id, name):
        raise not_found("Role not found.")
    await asyncio.to_thread(audit, "role.deleted", tenant=tenant_id,
                            subject=f"role:{name}", outcome="allowed",
                            route=f"/v1/admin/tenants/{tenant_id}/roles/{name}")
    return Response(status_code=204)


@router.post("/tenants/{tenant_id}/assignments", status_code=201,
             response_model=AssignmentOut, summary="Assign a subject to a role")
async def assign_subject(tenant_id: str, body: AssignmentIn,
                         store: AuthStore = Depends(get_auth_store),
                         policy: PolicyStore = Depends(get_policy_store)):
    await _require_tenant(store, tenant_id)
    try:
        await asyncio.to_thread(policy.assign, tenant_id, body.subject, body.role)
    except RoleNotFound as exc:
        raise not_found("Role not found.") from exc
    await asyncio.to_thread(audit, "role.assigned", tenant=tenant_id,
                            subject=body.subject, role=body.role, outcome="allowed",
                            route=f"/v1/admin/tenants/{tenant_id}/assignments")
    return AssignmentOut(tenant_id=tenant_id, subject=body.subject, role=body.role)


@router.delete("/tenants/{tenant_id}/assignments/{subject}", status_code=204,
               summary="Remove a subject's assignment")
async def unassign_subject(tenant_id: str, subject: str,
                           store: AuthStore = Depends(get_auth_store),
                           policy: PolicyStore = Depends(get_policy_store)):
    await _require_tenant(store, tenant_id)
    if not await asyncio.to_thread(policy.unassign, tenant_id, subject):
        raise not_found("Assignment not found.")
    await asyncio.to_thread(audit, "role.unassigned", tenant=tenant_id, subject=subject,
                            outcome="allowed",
                            route=f"/v1/admin/tenants/{tenant_id}/assignments")
    return Response(status_code=204)


@router.get("/tenants/{tenant_id}/subjects/{subject}/role",
            response_model=EffectiveRoleOut,
            summary="The role that applies to a subject at request time")
async def effective_role(tenant_id: str, subject: str,
                         store: AuthStore = Depends(get_auth_store),
                         policy: PolicyStore = Depends(get_policy_store)):
    await _require_tenant(store, tenant_id)
    assigned = await asyncio.to_thread(policy.role_for, tenant_id, subject)
    return EffectiveRoleOut(tenant_id=tenant_id, subject=subject,
                            assigned=assigned is not None,
                            role=_role_out(assigned or default_role()))


@router.get("/audit", response_model=AuditPage, summary="Read the audit log")
async def read_audit(tenant_id: str | None = None, event: str | None = None,
                     limit: int = 50, offset: int = 0,
                     audit_store: AuditStore = Depends(get_audit_store)):
    items, total = await asyncio.to_thread(
        audit_store.list, tenant_id=tenant_id, event=event, limit=limit, offset=offset)
    return AuditPage(items=[AuditRowOut(**row) for row in items], total=total,
                     limit=max(1, min(int(limit), 500)), offset=max(0, int(offset)))
