"""Append-only audit log.

One row per security-relevant event: authentication outcomes, policy denials, role
changes, connection registration and deletion. The store only ever inserts and selects;
there is no update or delete method.

What a row holds
----------------
timestamp, tenant, subject, event, route, outcome, and for a query the SHA-256 hash of
the SQL plus the names of the tables it reads.

What a row can never hold
-------------------------
Result rows, question text, answer text, and credentials. Two filters make that
structural rather than a convention:

* by field name -- the same credential-looking names the tracing package drops
  (``*_key``, ``secret``, ``password``, ``token``, ``authorization``, ``cookie`` ...)
  plus the names that would carry data or free text (``rows``, ``question``, ``answer``,
  ``sql`` is hashed, never stored);
* by value -- a value that looks like one of this service's API keys, a bearer/JWT
  token or a long opaque secret is replaced with ``[redacted]`` whatever it is called.

Both run inside :meth:`AuditStore.record`, so no caller can write a credential by
choosing a different field name.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from datetime import datetime, timezone

import sqlalchemy as sa

logger = logging.getLogger(__name__)

REDACTED = "[redacted]"
MAX_DETAIL_CHARS = 300
MAX_TABLES = 50

metadata = sa.MetaData()

audit_table = sa.Table(
    "t2s_audit_log", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("created_at", sa.String(40), nullable=False),
    sa.Column("tenant_id", sa.String(128), nullable=False, default=""),
    sa.Column("subject", sa.String(256), nullable=False, default=""),
    sa.Column("event", sa.String(64), nullable=False),
    sa.Column("route", sa.String(256), nullable=False, default=""),
    sa.Column("outcome", sa.String(64), nullable=False, default=""),
    sa.Column("sql_hash", sa.String(64), nullable=True),
    sa.Column("tables", sa.Text, nullable=True),
    sa.Column("detail", sa.Text, nullable=True),
    sa.Index("ix_t2s_audit_log_scope", "tenant_id", "created_at"),
)

# Field names that may carry a credential (substring match, so "total_tokens" survives
# while "access_token" and "groq_api_key" do not).
_SECRET_HINTS = ("api_key", "apikey", "_key", "key_", "secret", "password", "passwd",
                 "credential", "authorization", "access_token", "auth_token",
                 "refresh_token", "id_token", "bearer", "cookie", "session_token",
                 "code_verifier", "client_secret", "signature", "private")
_SECRET_NAMES = {"key", "keys", "token", "tokens", "secret", "password", "auth",
                 "authorization", "credentials", "code", "state", "nonce"}
# Field names that would carry data read from a database or free text from a user.
_BANNED_NAMES = ("rows", "db_results", "result_rows", "sample_values", "row_values",
                 "question", "prompt", "answer", "final_answer", "text", "content",
                 "values", "data", "sql")

_JWT = re.compile(r"^[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*$")
_OPAQUE = re.compile(r"^[A-Za-z0-9_\-+/=]{40,}$")
_KEY_PREFIXES = ("t2s_", "t2ss_", "bearer ", "basic ", "sk-", "eyj")


def sql_fingerprint(sql: str | None) -> str | None:
    """SHA-256 of the normalised SQL. The statement itself is never stored."""
    if not sql or not str(sql).strip():
        return None
    normalised = " ".join(str(sql).split()).lower()
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()


def _name_is_secret(name: str) -> bool:
    lowered = str(name).strip().lower()
    return lowered in _SECRET_NAMES or any(hint in lowered for hint in _SECRET_HINTS)


def _name_is_banned(name: str) -> bool:
    lowered = str(name).strip().lower()
    return any(banned == lowered or lowered.endswith("_" + banned)
               for banned in _BANNED_NAMES)


def looks_like_secret(value) -> bool:
    """True when a value looks like a key, a bearer/JWT token or a long opaque secret."""
    if not isinstance(value, str):
        return False
    text = value.strip()
    lowered = text.lower()
    if lowered.startswith(("bearer ", "basic ")):
        return True
    if " " in text or len(text) < 8:
        return False
    if lowered.startswith(("t2s_", "t2ss_", "sk-", "eyj")):
        return True
    return bool(_JWT.match(text) or _OPAQUE.match(text))


def scrub_value(value):
    """Replace a credential-looking value; clip anything else to a short string."""
    if isinstance(value, bool) or isinstance(value, (int, float)) or value is None:
        return value
    if not isinstance(value, str):
        value = json.dumps(value, default=str) if isinstance(value, (list, dict)) \
            else str(value)
    if looks_like_secret(value):
        return REDACTED
    return value[:MAX_DETAIL_CHARS]


def sanitize_detail(fields: dict) -> dict:
    """Drop credential-looking and data-carrying fields; scrub what is left."""
    clean = {}
    for name, value in (fields or {}).items():
        if _name_is_secret(name) or _name_is_banned(name):
            continue
        scrubbed = scrub_value(value)
        if scrubbed is None or scrubbed == "":
            continue
        clean[str(name)[:64]] = scrubbed
    return clean


class AuditStore:
    """Append-only audit store. Synchronous and thread-safe."""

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

    def record(self, event: str, *, tenant: str | None = None, subject: str | None = None,
               route: str | None = None, outcome: str | None = None,
               sql: str | None = None, tables=None, **detail) -> dict:
        """Append one row. Returns the row as stored (after filtering)."""
        tables_list = [str(t)[:128] for t in (tables or [])][:MAX_TABLES]
        extra = sanitize_detail(detail)
        row = {
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "tenant_id": str(tenant or detail.get("tenant_id") or "")[:128],
            "subject": scrub_value(str(subject or "")[:256]) or "",
            "event": str(event)[:64],
            "route": str(route or "")[:256],
            "outcome": str(outcome or "")[:64],
            "sql_hash": sql_fingerprint(sql),
            "tables": ",".join(tables_list) or None,
            "detail": json.dumps(extra, sort_keys=True) if extra else None,
        }
        with self._lock, self._engine().begin() as conn:
            conn.execute(audit_table.insert().values(**row))
        return row

    def list(self, *, tenant_id: str | None = None, event: str | None = None,
             limit: int = 50, offset: int = 0) -> tuple[list[dict], int]:
        """A page of rows, newest first, plus the total number of matching rows."""
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        where = []
        if tenant_id:
            where.append(audit_table.c.tenant_id == tenant_id)
        if event:
            where.append(audit_table.c.event == event)
        condition = sa.and_(*where) if where else sa.true()
        with self._lock, self._engine().connect() as conn:
            total = conn.execute(sa.select(sa.func.count())
                                 .select_from(audit_table)
                                 .where(condition)).scalar_one()
            rows = conn.execute(
                sa.select(audit_table).where(condition)
                .order_by(audit_table.c.id.desc())
                .limit(limit).offset(offset)).all()
        items = []
        for row in rows:
            items.append({
                "id": row.id, "created_at": row.created_at, "tenant_id": row.tenant_id,
                "subject": row.subject, "event": row.event, "route": row.route,
                "outcome": row.outcome, "sql_hash": row.sql_hash,
                "tables": [t for t in (row.tables or "").split(",") if t],
                "detail": json.loads(row.detail) if row.detail else None,
            })
        return items, int(total)


_default_store: AuditStore | None = None
_default_lock = threading.RLock()


def get_audit_store() -> AuditStore:
    global _default_store
    with _default_lock:
        if _default_store is None:
            _default_store = AuditStore()
        return _default_store


def set_audit_store(store: AuditStore | None) -> None:
    """Install (or, with None, forget) the process-wide store. Used by the app and tests."""
    global _default_store
    with _default_lock:
        _default_store = store


def audit(event: str, **fields) -> None:
    """Append one audit row through the process-wide store.

    Never raises: a failure to write the audit log is logged as a warning and the request
    continues. That is a deliberate availability choice -- see the report; a deployment
    that needs guaranteed audit capture should ship the log to an external sink as well.
    """
    try:
        get_audit_store().record(event, **fields)
    except Exception as exc:  # noqa: BLE001 - auditing never breaks the caller
        logger.warning("audit: could not record %s (%s: %s)", event, type(exc).__name__, exc)


__all__ = ["AuditStore", "audit", "audit_table", "get_audit_store", "looks_like_secret",
           "sanitize_detail", "set_audit_store", "sql_fingerprint"]
