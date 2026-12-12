"""Fakes for the tracing tests. No test here may import langfuse or touch the network."""
import pytest

from observability import tracing

_LANGFUSE_ENV = ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_HOST",
                 "T2S_TRACE_CONTENT", "T2S_TRACING_ENABLED")


class FakeObservation:
    """What langfuse's start_as_current_observation() yields."""

    def __init__(self, record):
        self.record = record

    def update(self, **kwargs):
        self.record["updates"].append(kwargs)


class FakeSpanContext:
    def __init__(self, client, record):
        self._client = client
        self._record = record

    def __enter__(self):
        self._client.stack.append(self._record)
        return FakeObservation(self._record)

    def __exit__(self, exc_type, exc, tb):
        self._client.stack.pop()
        self._record["ended"] = True
        self._record["exception"] = None if exc_type is None else exc_type.__name__
        return False


class FakeClient:
    """Enough of the Langfuse 4.x client surface for the tracing module."""

    def __init__(self, *, start_raises=False, exit_raises=False):
        self.observations: list[dict] = []
        self.stack: list[dict] = []
        self.flushes = 0
        self.shutdowns = 0
        self.start_raises = start_raises
        self.exit_raises = exit_raises

    def start_as_current_observation(self, *, name, as_type="span", metadata=None,
                                     model=None, **_ignored):
        if self.start_raises:
            raise RuntimeError("langfuse exploded")
        record = {"name": name, "as_type": as_type, "model": model,
                  "metadata": dict(metadata or {}),
                  "parent": self.stack[-1]["name"] if self.stack else None,
                  "updates": [], "ended": False, "exception": None}
        self.observations.append(record)
        context = FakeSpanContext(self, record)
        if self.exit_raises:
            context.__exit__ = lambda *a: (_ for _ in ()).throw(RuntimeError("exit boom"))
        return context

    def update_current_span(self, *, metadata=None, **_ignored):
        if not self.stack:
            raise RuntimeError("no current span")
        self.stack[-1]["metadata"].update(metadata or {})

    def get_current_trace_id(self):
        return "trace-1234" if self.stack else None

    def get_trace_url(self, *, trace_id=None):
        return f"https://langfuse.example/project/p/traces/{trace_id}"

    def flush(self):
        self.flushes += 1

    def shutdown(self):
        self.shutdowns += 1

    # -- helpers for assertions ---------------------------------------------
    def named(self, name):
        return [record for record in self.observations if record["name"] == name]

    def all_attribute_text(self) -> str:
        return repr(self.observations)


@pytest.fixture(autouse=True)
def clean_tracing(monkeypatch):
    """No Langfuse environment leaks into a test, and tracing is reset afterwards."""
    for name in _LANGFUSE_ENV:
        monkeypatch.delenv(name, raising=False)
    tracing.reset()
    yield
    tracing.reset()


@pytest.fixture
def fake_client(monkeypatch):
    """Tracing enabled against a FakeClient (the real client factory is never called)."""
    client = FakeClient()
    monkeypatch.setattr(tracing, "_create_client",
                        lambda public_key, secret_key, host: client)
    tracing.configure(public_key="pk-lf-test", secret_key="sk-lf-test")
    assert tracing.is_enabled()
    return client
