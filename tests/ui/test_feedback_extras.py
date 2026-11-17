"""The tables an answer used and its Langfuse trace link (chat.py)."""
import pytest
from streamlit.testing.v1 import AppTest

from observability import tracing


class _FakeClient:
    """Minimal Langfuse stand-in: no network, no langfuse import."""

    def start_as_current_observation(self, **kwargs):
        raise AssertionError("no span is started by these tests")

    def get_trace_url(self, *, trace_id=None):
        return f"https://langfuse.example/project/p/traces/{trace_id}"


@pytest.fixture(autouse=True)
def _reset_tracing(monkeypatch):
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    monkeypatch.delenv("T2S_DEMO_MODE", raising=False)
    tracing.reset()
    yield
    tracing.reset()


def _enable_tracing(monkeypatch):
    monkeypatch.setattr(tracing, "_create_client",
                        lambda public_key, secret_key, host: _FakeClient())
    tracing.configure(public_key="pk-lf-test", secret_key="sk-lf-test")
    assert tracing.is_enabled()


def _script():
    import streamlit as st

    from components.chat import _render_tables_used, _render_trace_link

    _render_tables_used(st.session_state["state"])
    _render_trace_link(st.session_state["state"])


def _run(state):
    at = AppTest.from_function(_script, default_timeout=30)
    at.session_state["state"] = state
    return at.run()


def test_tables_used_are_listed():
    at = _run({"relevant_tables": ["Artist", "InvoiceLine"]})
    assert "Tables used: Artist, InvoiceLine" in [caption.value for caption in at.caption]


def test_no_caption_when_no_tables_were_selected():
    at = _run({"relevant_tables": []})
    assert at.caption.values == []


def test_trace_link_is_shown_when_tracing_is_on(monkeypatch):
    _enable_tracing(monkeypatch)
    at = _run({"trace_id": "trace-1234"})
    assert any("traces/trace-1234" in caption.value for caption in at.caption)


def test_no_trace_link_without_tracing():
    at = _run({"trace_id": "trace-1234"})
    assert at.caption.values == []


def test_no_trace_link_without_a_trace_id(monkeypatch):
    _enable_tracing(monkeypatch)
    at = _run({"relevant_tables": ["Artist"]})
    assert not any("traces/" in caption.value for caption in at.caption)


def test_demo_mode_hides_the_trace_link(monkeypatch):
    _enable_tracing(monkeypatch)
    monkeypatch.setenv("T2S_DEMO_MODE", "true")
    at = _run({"trace_id": "trace-1234"})
    assert at.caption.values == []
