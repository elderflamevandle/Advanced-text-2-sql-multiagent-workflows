"""Role and assignment storage, in the shared metadata engine (database/metadata.py).

Tables ``t2s_policy_roles`` and ``t2s_policy_assignments``. Every statement names the
tenant in SQL, so one tenant can never read or overwrite another tenant's roles. Only
portable column types and plain SQLAlchemy Core are used (SQLite and PostgreSQL).
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone

import sqlalchemy as sa

from governance.roles import Role, default_role, make_role

metadata = sa.MetaData()

roles_table = sa.Table(
    "t2s_policy_roles", metadata,
    sa.Column("tenant_id", sa.String(128), primary_key=True),
    sa.Column("name", sa.String(128), primary_key=True),
    sa.Column("can_query", sa.Integer, nullable=False, default=1),
    sa.Column("allowed_tables", sa.Text, nullable=False, default="[]"),
    sa.Column("denied_columns", sa.Text, nullable=False, default="[]"),
    sa.Column("created_at", sa.String(40), nullable=False),
    sa.Column("updated_at", sa.String(40), nullable=False),
)

assignments_table = sa.Table(
    "t2s_policy_assignments", metadata,
    sa.Column("tenant_id", sa.String(128), primary_key=True),
    sa.Column("subject", sa.String(256), primary_key=True),
    sa.Column("role_name", sa.String(128), nullable=False),
    sa.Column("created_at", sa.String(40), nullable=False),
)


class RoleNotFound(LookupError):
    """Raised when an assignment names a role the tenant does not have."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row_to_role(row) -> Role:
    return make_role(name=row.name, can_query=bool(row.can_query),
                     allowed_tables=json.loads(row.allowed_tables or "[]"),
                     denied_columns=json.loads(row.denied_columns or "[]"))


class PolicyStore:
    """Synchronous and thread-safe; the API calls it through ``asyncio.to_thread``."""

    def __init__(self, engine_factory=None):
        if engine_factory is None:
            from database.metadata import get_engine
            engine_factory = get_engine
        self._engine_factory = engine_factory
        self._lock = threading.RLock()
        self._schema_engine = None

    def _engine(self) -> sa.Engine:
        engine = self._engine_factory()
        if self._schema_engine is not engine:
            metadata.create_all(engine)
            self._schema_engine = engine
        return engine

    def ensure_schema(self) -> None:
        with self._lock:
            self._engine()

    # -- roles -----------------------------------------------------------------

    def set_role(self, tenant_id: str, name: str, **fields) -> Role:
        """Create or replace a role for one tenant. Returns the stored role."""
        role = make_role(name=name, can_query=fields.get("can_query", True),
                         allowed_tables=fields.get("allowed_tables", ()),
                         denied_columns=fields.get("denied_columns", ()))
        values = {
            "can_query": 1 if role.can_query else 0,
            "allowed_tables": json.dumps(list(role.allowed_tables)),
            "denied_columns": json.dumps(list(role.denied_columns)),
            "updated_at": _now(),
        }
        with self._lock, self._engine().begin() as conn:
            updated = conn.execute(
                roles_table.update()
                .where(sa.and_(roles_table.c.tenant_id == tenant_id,
                               roles_table.c.name == role.name))
                .values(**values)).rowcount
            if not updated:
                conn.execute(roles_table.insert().values(
                    tenant_id=tenant_id, name=role.name, created_at=_now(), **values))
        return role

    def get_role(self, tenant_id: str, name: str) -> Role | None:
        with self._lock, self._engine().connect() as conn:
            row = conn.execute(
                sa.select(roles_table).where(
                    sa.and_(roles_table.c.tenant_id == tenant_id,
                            roles_table.c.name == name))).first()
        return _row_to_role(row) if row else None

    def list_roles(self, tenant_id: str) -> list[Role]:
        with self._lock, self._engine().connect() as conn:
            rows = conn.execute(
                sa.select(roles_table)
                .where(roles_table.c.tenant_id == tenant_id)
                .order_by(roles_table.c.name)).all()
        return [_row_to_role(r) for r in rows]

    def delete_role(self, tenant_id: str, name: str) -> bool:
        with self._lock, self._engine().begin() as conn:
            deleted = conn.execute(
                roles_table.delete().where(
                    sa.and_(roles_table.c.tenant_id == tenant_id,
                            roles_table.c.name == name))).rowcount
            conn.execute(assignments_table.delete().where(
                sa.and_(assignments_table.c.tenant_id == tenant_id,
                        assignments_table.c.role_name == name)))
        return bool(deleted)

    # -- assignments -----------------------------------------------------------

    def assign(self, tenant_id: str, subject: str, role_name: str) -> None:
        """Point a subject at a role. Raises RoleNotFound when the role does not exist."""
        if self.get_role(tenant_id, role_name) is None:
            raise RoleNotFound(role_name)
        with self._lock, self._engine().begin() as conn:
            updated = conn.execute(
                assignments_table.update()
                .where(sa.and_(assignments_table.c.tenant_id == tenant_id,
                               assignments_table.c.subject == subject))
                .values(role_name=role_name)).rowcount
            if not updated:
                conn.execute(assignments_table.insert().values(
                    tenant_id=tenant_id, subject=subject, role_name=role_name,
                    created_at=_now()))

    def unassign(self, tenant_id: str, subject: str) -> bool:
        with self._lock, self._engine().begin() as conn:
            return bool(conn.execute(assignments_table.delete().where(
                sa.and_(assignments_table.c.tenant_id == tenant_id,
                        assignments_table.c.subject == subject))).rowcount)

    def list_assignments(self, tenant_id: str) -> list[tuple[str, str]]:
        with self._lock, self._engine().connect() as conn:
            rows = conn.execute(
                sa.select(assignments_table.c.subject, assignments_table.c.role_name)
                .where(assignments_table.c.tenant_id == tenant_id)
                .order_by(assignments_table.c.subject)).all()
        return [(r.subject, r.role_name) for r in rows]

    def role_for(self, tenant_id: str, subject: str) -> Role | None:
        """The role assigned to one subject of one tenant, or None when there is none."""
        with self._lock, self._engine().connect() as conn:
            row = conn.execute(
                sa.select(roles_table)
                .select_from(assignments_table.join(
                    roles_table,
                    sa.and_(roles_table.c.tenant_id == assignments_table.c.tenant_id,
                            roles_table.c.name == assignments_table.c.role_name)))
                .where(sa.and_(assignments_table.c.tenant_id == tenant_id,
                               assignments_table.c.subject == subject))).first()
        return _row_to_role(row) if row else None

    def effective_role(self, tenant_id: str, subject: str) -> Role:
        """The role used at request time: the assigned one, else the permissive default."""
        return self.role_for(tenant_id, subject) or default_role()

    def find_subject(self, subjects) -> tuple[str, str] | None:
        """First (tenant_id, role_name) matching one of ``subjects``, in the given order.

        Used by SSO to map a verified identity (``sub:``, ``email:``, ``group:`` keys) to
        a tenant without the identity provider knowing anything about tenants.
        """
        for subject in subjects:
            with self._lock, self._engine().connect() as conn:
                row = conn.execute(
                    sa.select(assignments_table.c.tenant_id,
                              assignments_table.c.role_name)
                    .where(assignments_table.c.subject == subject)
                    .order_by(assignments_table.c.tenant_id)).first()
            if row is not None:
                return row.tenant_id, row.role_name
        return None


__all__ = ["PolicyStore", "RoleNotFound", "assignments_table", "roles_table"]
