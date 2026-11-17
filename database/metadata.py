"""Shared SQLAlchemy engine for service metadata (tenants, API keys, connections).

``T2S_METADATA_URL=sqlite://`` (or ``:memory:``) asks for a throwaway store: nothing
survives the process and no encryption key is required. It is backed by a private
temporary SQLite file, not by an in-memory database: an in-memory SQLite database can
only be shared between threads through one connection, and concurrent use of that one
connection (a background catalog build next to a request, two Streamlit visitors at the
same moment) can crash the process. A file gives every thread its own connection with
SQLite's normal locking. The file is deleted when the engine is reset and at exit.
"""
from __future__ import annotations

import atexit
import os
import tempfile
import threading
import weakref
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine

DEFAULT_METADATA_URL = "sqlite:///.t2s/metadata.db"

_engine: Engine | None = None
_lock = threading.Lock()
_ephemeral_engines: "weakref.WeakSet[Engine]" = weakref.WeakSet()
_temp_files: dict[int, str] = {}          # id(engine) -> temporary database path


def metadata_url() -> str:
    return os.getenv("T2S_METADATA_URL", DEFAULT_METADATA_URL)


def is_persistent(url: str | None = None) -> bool:
    """False for in-memory SQLite, where an ephemeral encryption key is acceptable."""
    url = url or metadata_url()
    return not (url.startswith("sqlite") and (":memory:" in url or url.endswith("sqlite://")))


def is_ephemeral_engine(engine: Engine) -> bool:
    """True for an engine created for a throwaway (``sqlite://``) metadata store."""
    return engine in _ephemeral_engines


def _sqlite_pragmas(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection, _record):  # pragma: no cover - trivial
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.close()


def create_ephemeral_engine() -> Engine:
    """A metadata engine on a private temporary SQLite file (see the module docstring)."""
    fd, path = tempfile.mkstemp(prefix="t2s-metadata-", suffix=".db")
    os.close(fd)
    engine = create_engine(
        f"sqlite:///{Path(path).as_posix()}",
        future=True,
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    _sqlite_pragmas(engine)
    _ephemeral_engines.add(engine)
    _temp_files[id(engine)] = path
    return engine


def dispose_engine(engine: Engine) -> None:
    """Dispose an engine; for a throwaway store also delete its temporary file."""
    engine.dispose()
    path = _temp_files.pop(id(engine), None)
    if path:
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                os.remove(path + suffix)
            except OSError:
                pass


def get_engine() -> Engine:
    """Return the process-wide metadata engine, creating it on first use."""
    global _engine
    if _engine is None:
        with _lock:
            if _engine is None:
                url = metadata_url()
                if url.startswith("sqlite") and not is_persistent(url):
                    _engine = create_ephemeral_engine()
                elif url.startswith("sqlite"):
                    path = url.split("///", 1)[-1]
                    if path:
                        Path(path).parent.mkdir(parents=True, exist_ok=True)
                    _engine = create_engine(
                        url, future=True,
                        connect_args={"check_same_thread": False, "timeout": 30},
                    )
                    _sqlite_pragmas(_engine)
                else:
                    _engine = create_engine(url, future=True, pool_pre_ping=True)
    return _engine


def reset_engine() -> None:
    """Dispose the cached engine (tests, or after changing T2S_METADATA_URL)."""
    global _engine
    with _lock:
        if _engine is not None:
            dispose_engine(_engine)
        _engine = None


@atexit.register
def _remove_temp_files() -> None:  # pragma: no cover - runs at interpreter exit
    for path in list(_temp_files.values()):
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                os.remove(path + suffix)
            except OSError:
                pass
    _temp_files.clear()
