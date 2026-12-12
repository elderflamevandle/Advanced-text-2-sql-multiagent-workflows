"""The throwaway metadata store must be safe under concurrent use from many threads."""
import os
import threading

import pytest

from database import metadata


@pytest.fixture
def throwaway(monkeypatch):
    monkeypatch.setenv("T2S_METADATA_URL", "sqlite://")
    metadata.reset_engine()
    yield
    metadata.reset_engine()


def test_throwaway_store_uses_a_private_temp_file_and_cleans_up(throwaway):
    engine = metadata.get_engine()
    assert metadata.is_ephemeral_engine(engine)
    path = engine.url.database
    assert os.path.exists(path) and "t2s-metadata-" in os.path.basename(path)
    assert not metadata.is_persistent()
    metadata.reset_engine()
    assert not os.path.exists(path)
    fresh = metadata.get_engine()
    assert fresh.url.database != path  # a reset gives an empty store


def test_registry_treats_the_throwaway_store_as_not_persistent(throwaway, monkeypatch):
    monkeypatch.delenv("T2S_SECRET_KEY", raising=False)
    from database.registry import ConnectionRegistry

    ConnectionRegistry(engine=metadata.get_engine())  # no SecretKeyError


def test_concurrent_registry_store_and_memory_use_does_not_crash(throwaway, monkeypatch,
                                                                 tmp_path):
    import sqlite3

    monkeypatch.setenv("T2S_ALLOW_FILE_DATABASES", "true")
    db = tmp_path / "shop.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
        conn.executemany("INSERT INTO items(name) VALUES (?)", [("a",), ("b",)])

    from catalog.builder import build_catalog
    from catalog.store import CatalogStore
    from database.registry import ConnectionRegistry
    from memory.service import MemoryService

    engine = metadata.get_engine()
    registry = ConnectionRegistry(engine=engine)
    store = CatalogStore(engine)
    memory = MemoryService(engine=engine, embedder=None)
    errors: list[BaseException] = []

    def worker(n: int) -> None:
        try:
            tenant = f"t{n}"
            info = registry.register(tenant, "shop", "sqlite", {"db_path": str(db)})
            for _ in range(5):
                registry.get_info(tenant, info.id)
                registry.get_schema(tenant, info.id)
                memory.log_query(tenant, info.id, question="how many items",
                                 sql="SELECT COUNT(*) FROM items", status="completed")
            build_catalog(tenant, info.id, registry=registry, store=store,
                          embedder=None, describe=False)
            assert store.load(tenant, info.id) is not None
            registry.delete(tenant, info.id)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    registry.close_all()
    assert not errors, errors[:3]
