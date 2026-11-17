"""Optional Langfuse tracing for the answer path.

Enabled only when ``LANGFUSE_PUBLIC_KEY`` and ``LANGFUSE_SECRET_KEY`` are both set and the
``langfuse`` package imports. Otherwise every function here is a cheap no-op: ``langfuse``
is never imported, no client is built, no background thread starts and nothing touches the
network. A failure inside tracing never propagates to the caller; it is logged at debug.

What is recorded
----------------
Identifiers and counters only: tenant id, connection id, query id, db type, provider,
model, node name, table count, the names of the selected tables, retry counts, row counts,
token counts, cost, error type and durations.

What is never recorded
----------------------
Credentials (any attribute whose name looks like a key, secret, token or password is
dropped), result rows, and the values of PII columns -- no attribute carries data read from
a database. Question text and SQL are recorded only when ``T2S_TRACE_CONTENT=true``
(default false); otherwise only their character count and a short SHA-256 prefix, which is
enough to tell two runs of the same question apart without storing the question.

Environment
-----------
``LANGFUSE_PUBLIC_KEY``, ``LANGFUSE_SECRET_KEY``, ``LANGFUSE_HOST`` (optional),
``T2S_TRACE_CONTENT`` (default false), ``T2S_TRACING_ENABLED`` (set false to switch
tracing off even when keys are present).
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import logging
import os
import threading
from typing import Any

logger = logging.getLogger(__name__)

_TRUE = {"1", "true", "yes", "on"}
#: Attribute strings longer than this are truncated.
MAX_ATTRIBUTE_CHARS = 2000
#: Lists longer than this are truncated.
MAX_LIST_ITEMS = 50
#: Hash prefix length used for redacted content.
HASH_CHARS = 16

# Attribute names that may carry a credential. Matched as substrings, so "total_tokens"
# and "input_tokens" are kept while "groq_api_key" and "access_token" are dropped.
_SECRET_HINTS = ("api_key", "apikey", "_key", "secret", "password", "passwd", "credential",
                 "authorization", "access_token", "auth_token", "refresh_token", "bearer",
                 "cookie")
_SECRET_NAMES = {"key", "keys", "token", "secret", "password", "auth", "authorization",
                 "credentials"}
# Attribute names that would carry data read from the database.
_BANNED_KEYS = ("rows", "db_results", "result_rows", "sample_values", "row_values")

_lock = threading.RLock()
_configured = False
_enabled = False
_client: Any = None
_trace_content = False


# -- configuration ------------------------------------------------------------

def _flag(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in _TRUE


def _create_client(public_key: str, secret_key: str, host: str | None):
    """Build the Langfuse client. Patched in tests; the only place langfuse is imported."""
    from langfuse import Langfuse

    kwargs = {"public_key": public_key, "secret_key": secret_key}
    if host:
        kwargs["host"] = host
    return Langfuse(**kwargs)


def configure(**overrides) -> None:
    """Read the environment once and build the client if tracing is enabled.

    Safe to call repeatedly: without overrides a second call does nothing. Recognised
    overrides: ``public_key``, ``secret_key``, ``host``, ``trace_content``, ``enabled``.
    """
    global _configured, _enabled, _client, _trace_content
    with _lock:
        if _configured and not overrides:
            return
        public_key = overrides.get("public_key", os.getenv("LANGFUSE_PUBLIC_KEY"))
        secret_key = overrides.get("secret_key", os.getenv("LANGFUSE_SECRET_KEY"))
        host = overrides.get("host", os.getenv("LANGFUSE_HOST"))
        _trace_content = _flag(overrides.get("trace_content", os.getenv("T2S_TRACE_CONTENT")))
        switch = _flag(overrides.get("enabled", os.getenv("T2S_TRACING_ENABLED")), default=True)
        _configured = True
        _enabled = False
        _client = None
        if not switch:
            logger.debug("tracing: disabled by configuration switch")
            return
        if not ((public_key or "").strip() and (secret_key or "").strip()):
            logger.debug("tracing: disabled (both Langfuse keys are required)")
            return
        try:
            _client = _create_client(public_key.strip(), secret_key.strip(), host)
        except Exception as exc:  # noqa: BLE001 - langfuse missing or misconfigured
            logger.debug("tracing: disabled (%s: %s)", type(exc).__name__, exc)
            _client = None
            return
        _enabled = _client is not None
        logger.info("tracing: Langfuse tracing enabled (content=%s)", _trace_content)


def reset() -> None:
    """Forget the configuration (used by tests). Does not flush or shut down the client."""
    global _configured, _enabled, _client, _trace_content
    with _lock:
        _configured = False
        _enabled = False
        _client = None
        _trace_content = False


def _get_client():
    if not _configured:
        configure()
    return _client if _enabled else None


def is_enabled() -> bool:
    """True when a Langfuse client is configured and spans are recorded."""
    return _get_client() is not None


def trace_content_enabled() -> bool:
    """True when ``T2S_TRACE_CONTENT`` allows question text and SQL to be recorded."""
    _get_client()
    return bool(_trace_content)


# -- attribute hygiene --------------------------------------------------------

def _is_secret(name: str) -> bool:
    lowered = name.lower()
    return lowered in _SECRET_NAMES or any(hint in lowered for hint in _SECRET_HINTS)


def _scalar(value: Any) -> Any:
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    text = value if isinstance(value, str) else str(value)
    return text[:MAX_ATTRIBUTE_CHARS]


def metadata(attributes: dict) -> dict:
    """Clean a dict of span attributes: drop None, credentials and row data, truncate."""
    clean: dict[str, Any] = {}
    for name, value in (attributes or {}).items():
        key = str(name)
        if value is None or _is_secret(key) or key.lower() in _BANNED_KEYS:
            continue
        if isinstance(value, (list, tuple, set, frozenset)):
            clean[key] = [_scalar(item) for item in list(value)[:MAX_LIST_ITEMS]]
        elif isinstance(value, dict):
            clean[key] = metadata(value)
        else:
            clean[key] = _scalar(value)
    return clean


def content_hash(text: str) -> str:
    """Short, stable hash of a piece of content (never reversible to the text)."""
    return hashlib.sha256((text or "").encode("utf-8", "replace")).hexdigest()[:HASH_CHARS]


def content_attributes(prefix: str, text: str | None) -> dict:
    """Attributes describing a piece of content.

    Always ``<prefix>_chars`` and ``<prefix>_sha256``; the text itself under ``<prefix>``
    only when ``T2S_TRACE_CONTENT=true``.
    """
    if text is None:
        return {}
    text = str(text)
    attributes: dict[str, Any] = {f"{prefix}_chars": len(text),
                                  f"{prefix}_sha256": content_hash(text)}
    if trace_content_enabled():
        attributes[prefix] = text[:MAX_ATTRIBUTE_CHARS]
    return attributes


# -- spans --------------------------------------------------------------------

def _safe(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - tracing must never break the caller
        logger.debug("tracing: %s failed (%s: %s)", getattr(call, "__name__", call),
                     type(exc).__name__, exc)
        return None


@contextlib.contextmanager
def span(name: str, *, as_type: str = "span", model: str | None = None, **attributes):
    """Context manager recording one span. A no-op (yielding None) when disabled.

    The caller's exception is marked on the span and re-raised unchanged. Any failure of
    the tracing backend is swallowed.
    """
    client = _get_client()
    if client is None:
        yield None
        return
    extra = {"model": model} if model else {}
    manager = _safe(client.start_as_current_observation, name=str(name), as_type=as_type,
                    metadata=metadata(attributes) or None, **extra)
    if manager is None:
        yield None
        return
    try:
        observation = manager.__enter__()
    except Exception as exc:  # noqa: BLE001
        logger.debug("tracing: could not start span %s (%s)", name, type(exc).__name__)
        yield None
        return
    try:
        yield observation
    except BaseException as exc:
        _safe(set_attributes, error_type=type(exc).__name__)
        _safe(manager.__exit__, type(exc), exc, exc.__traceback__)
        raise
    _safe(manager.__exit__, None, None, None)


def set_attributes(**attributes) -> None:
    """Add attributes to the current span. Ignored when disabled or outside a span."""
    client = _get_client()
    if client is None:
        return
    clean = metadata(attributes)
    if not clean:
        return
    _safe(client.update_current_span, metadata=clean)


def current_trace_id() -> str | None:
    """Id of the trace the current span belongs to, or None."""
    client = _get_client()
    if client is None:
        return None
    return _safe(client.get_current_trace_id)


def trace_url(trace_id: str | None = None) -> str | None:
    """Langfuse UI URL for a trace id (the current trace when none is given), or None."""
    client = _get_client()
    if client is None:
        return None
    if trace_id is None:
        trace_id = current_trace_id()
    if not trace_id:
        return None
    return _safe(client.get_trace_url, trace_id=trace_id)


def flush(timeout: float | None = None) -> None:  # noqa: ARG001 - langfuse.flush() blocks
    """Send everything buffered. ``timeout`` is accepted for callers but unused."""
    client = _get_client()
    if client is not None:
        _safe(client.flush)


def shutdown() -> None:
    """Flush and release the client. Tracing is disabled until ``configure()`` runs again."""
    global _enabled, _client
    with _lock:
        client, _client, _enabled = _client, None, False
    if client is not None:
        _safe(client.shutdown)


# -- per-node latency ---------------------------------------------------------
# Durations are collected in a list held in a context variable, not in the graph state:
# nothing extra goes through the checkpointer, and it works whether or not Langfuse is
# configured. ``collect_timings()`` is entered by whoever drives the graph; the node
# wrapper (graph/resilience.py) appends one entry per node execution. Nodes run as asyncio
# tasks created from the collecting context, so they share the same list object.

MAX_TIMING_ENTRIES = 100

_timings_var: contextvars.ContextVar = contextvars.ContextVar("t2s_node_timings",
                                                              default=None)


@contextlib.contextmanager
def collect_timings():
    """Collect per-node durations for the run inside this block. Yields the live list."""
    entries: list[dict] = []
    token = _timings_var.set(entries)
    try:
        yield entries
    finally:
        _timings_var.reset(token)


def record_node_timing(node: str, duration_ms: float) -> None:
    """Record one node execution. Ignored when nobody is collecting."""
    entries = _timings_var.get()
    if entries is None or len(entries) >= MAX_TIMING_ENTRIES:
        return
    entries.append({"node": str(node), "duration_ms": round(float(duration_ms), 1)})


def node_timings() -> list[dict]:
    """A copy of the durations collected so far in this context."""
    return list(_timings_var.get() or [])
