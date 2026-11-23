"""Access control, column policy and audit (phase 5, package E1).

Public surface (docs/phase5-contracts.md)::

    Role, make_role, default_role
    PolicyStore          roles and subject -> role assignments, tenant-scoped in SQL
    check_sql_against_policy(sql, role, *, db_type, schema=None) -> (allowed, reason)
    audit(event, **fields)   append-only, never records credentials, rows or questions

Also here: ``AuditStore`` (the store behind ``audit``) and ``governance.oidc`` (OIDC
login configuration and ID-token verification used by ``api/routes/sso.py``).
"""
from __future__ import annotations

from governance.audit import (AuditStore, audit, get_audit_store, set_audit_store,
                              sql_fingerprint)
from governance.policy import check_sql_against_policy
from governance.roles import (DEFAULT_ROLE_NAME, DENYING_ROLE_NAME, Role,
                              default_role, denying_role, make_role,
                              normalize_column, normalize_table)
from governance.store import PolicyStore, RoleNotFound

__all__ = ["DEFAULT_ROLE_NAME", "AuditStore", "PolicyStore", "Role", "RoleNotFound",
           "audit", "check_sql_against_policy", "default_role", "denying_role",
           "DENYING_ROLE_NAME", "get_audit_store",
           "make_role", "normalize_column", "normalize_table", "set_audit_store",
           "sql_fingerprint"]
