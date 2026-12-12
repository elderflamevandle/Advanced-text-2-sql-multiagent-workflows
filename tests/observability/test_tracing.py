"""observability/tracing.py: disabled by default, enabled with keys, and never harmful."""
import sys

import pytest

from observability import tracing

from .conftest import FakeClient

QUESTION = "Which 3 artists have earned the most revenue?"


# -- disabled (the default) ---------------------------------------------------

def test_disabled_without_keys_and_langfuse_is_never_imported():
    tracing.configure()
    assert tracing.is_enabled() is False
    assert tracing.current_trace_id() is None
    assert tracing.trace_url("whatever") is None
    with tracing.span("query", tenant_id="t1") as observation:
        assert observation is None
        tracing.set_attributes(row_count=3)
    tracing.flush()
    tracing.flush(timeout=0.1)
    tracing.shutdown()
    assert "langfuse" not in sys.modules, "langfuse must not be imported when disabled"


def test_one_key_is_not_enough(monkeypatch):
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    tracing.configure()
    assert tracing.is_enabled() is False
    assert "langfuse" not in sys.modules


def test_switch_overrides_present_keys(monkeypatch):
    monkeypatch.setattr(tracing, "_create_client",
                        lambda public_key, secret_key, host: FakeClient())
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    monkeypatch.setenv("T2S_TRACING_ENABLED", "false")
    tracing.configure()
    assert tracing.is_enabled() is False


def test_configure_is_idempotent(monkeypatch):
    calls = []

    def factory(public_key, secret_key, host):
        calls.append((public_key, secret_key, host))
        return FakeClient()

    monkeypatch.setattr(tracing, "_create_client", factory)
    tracing.configure(public_key="pk", secret_key="sk")
    tracing.configure()
    tracing.configure()
    assert len(calls) == 1


def test_an_unimportable_or_broken_client_disables_tracing(monkeypatch):
    def factory(public_key, secret_key, host):
        raise ImportError("No module named 'langfuse'")

    monkeypatch.setattr(tracing, "_create_client", factory)
    tracing.configure(public_key="pk", secret_key="sk")
    assert tracing.is_enabled() is False
    with tracing.span("query") as observation:
        assert observation is None


# -- enabled ------------------------------------------------------------------

def test_query_span_records_the_expected_attributes(fake_client):
    with tracing.span("query", tenant_id="t1", connection_id="c1", db_type="sqlite",
                      query_id="q1", model=None):
        tracing.set_attributes(tables_selected=["Artist", "InvoiceLine"], table_count=2,
                               retries=1, row_count=3, total_tokens=280,
                               estimated_cost_usd=0.0002, error_type=None,
                               provider="groq", node_name="query")
    assert len(fake_client.observations) == 1
    record = fake_client.observations[0]
    assert record["name"] == "query" and record["ended"] is True
    assert record["metadata"] == {
        "tenant_id": "t1", "connection_id": "c1", "db_type": "sqlite", "query_id": "q1",
        "tables_selected": ["Artist", "InvoiceLine"], "table_count": 2, "retries": 1,
        "row_count": 3, "total_tokens": 280, "estimated_cost_usd": 0.0002,
        "provider": "groq", "node_name": "query",
    }
    # error_type=None was dropped rather than recorded as a null.
    assert "error_type" not in record["metadata"]


def test_child_spans_nest_under_the_query_span(fake_client):
    with tracing.span("query", tenant_id="t1"):
        with tracing.span("node.schema_linker", node_name="schema_linker"):
            with tracing.span("llm.schema_linker", as_type="generation", model="gpt-4o-mini",
                              provider="openai"):
                pass
        with tracing.span("node.executor", node_name="executor"):
            pass
    parents = {record["name"]: record["parent"] for record in fake_client.observations}
    assert parents == {"query": None, "node.schema_linker": "query",
                       "llm.schema_linker": "node.schema_linker", "node.executor": "query"}
    generation = fake_client.named("llm.schema_linker")[0]
    assert generation["as_type"] == "generation" and generation["model"] == "gpt-4o-mini"
    assert generation["metadata"]["provider"] == "openai"
    assert all(record["ended"] for record in fake_client.observations)


def test_caller_exception_is_reraised_and_marked(fake_client):
    with pytest.raises(ValueError, match="boom"):
        with tracing.span("node.executor", node_name="executor"):
            raise ValueError("boom")
    record = fake_client.observations[0]
    assert record["metadata"]["error_type"] == "ValueError"
    assert record["exception"] == "ValueError" and record["ended"] is True


def test_a_failing_tracer_does_not_break_the_caller(monkeypatch):
    client = FakeClient(start_raises=True)
    monkeypatch.setattr(tracing, "_create_client",
                        lambda public_key, secret_key, host: client)
    tracing.configure(public_key="pk", secret_key="sk")
    ran = []
    with tracing.span("query", tenant_id="t1") as observation:
        assert observation is None
        tracing.set_attributes(row_count=1)   # no current span: must not raise
        ran.append(True)
    assert ran == [True]


def test_set_attributes_outside_a_span_is_ignored(fake_client):
    tracing.set_attributes(row_count=1)       # FakeClient raises; tracing swallows it
    assert fake_client.observations == []


def test_trace_id_and_url(fake_client):
    with tracing.span("query"):
        trace_id = tracing.current_trace_id()
        assert trace_id == "trace-1234"
        assert tracing.trace_url() == tracing.trace_url(trace_id)
    assert tracing.trace_url("trace-1234").endswith("traces/trace-1234")
    assert tracing.trace_url(None) is None     # no current span, no explicit id


def test_flush_and_shutdown(fake_client):
    tracing.flush()
    tracing.flush(timeout=5.0)
    assert fake_client.flushes == 2
    tracing.shutdown()
    assert fake_client.shutdowns == 1
    assert tracing.is_enabled() is False      # shut down: every call is a no-op again


# -- content redaction --------------------------------------------------------

def test_content_is_redacted_by_default(fake_client):
    with tracing.span("query", **tracing.content_attributes("question", QUESTION)):
        tracing.set_attributes(**tracing.content_attributes("sql", "SELECT 1"))
    record = fake_client.observations[0]
    assert QUESTION not in fake_client.all_attribute_text()
    assert "SELECT 1" not in fake_client.all_attribute_text()
    assert record["metadata"]["question_chars"] == len(QUESTION)
    assert record["metadata"]["question_sha256"] == tracing.content_hash(QUESTION)
    assert len(record["metadata"]["question_sha256"]) == tracing.HASH_CHARS
    assert record["metadata"]["sql_chars"] == len("SELECT 1")
    assert "question" not in record["metadata"] and "sql" not in record["metadata"]


def test_content_is_recorded_when_switched_on(monkeypatch, fake_client):
    tracing.configure(public_key="pk", secret_key="sk", trace_content=True)
    with tracing.span("query", **tracing.content_attributes("question", QUESTION)):
        pass
    record = fake_client.observations[0]
    assert record["metadata"]["question"] == QUESTION
    assert record["metadata"]["question_sha256"] == tracing.content_hash(QUESTION)


def test_trace_content_env_variable(monkeypatch):
    monkeypatch.setattr(tracing, "_create_client",
                        lambda public_key, secret_key, host: FakeClient())
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk")
    monkeypatch.setenv("T2S_TRACE_CONTENT", "TRUE")
    tracing.configure()
    assert tracing.trace_content_enabled() is True


# -- credentials, rows and PII never reach an attribute -----------------------

def test_credentials_and_row_data_are_dropped(fake_client):
    rows = [{"PatientName": "Jane Doe", "phone": "555-0100"}]
    with tracing.span("query", tenant_id="t1", groq_api_key="gsk_secret",
                      openai_api_key="sk-secret", langfuse_secret_key="sk-lf",
                      authorization="Bearer abc", password="hunter2",
                      rows=rows, db_results=rows, sample_values=["Jane Doe"]):
        tracing.set_attributes(api_key="gsk_secret2", row_values=rows)
    text = fake_client.all_attribute_text()
    for forbidden in ("gsk_secret", "sk-secret", "sk-lf", "Bearer abc", "hunter2",
                      "Jane Doe", "555-0100", "gsk_secret2"):
        assert forbidden not in text, forbidden
    assert fake_client.observations[0]["metadata"] == {"tenant_id": "t1"}


def test_long_values_and_lists_are_truncated(fake_client):
    with tracing.span("query", note="x" * 5000, tables_selected=[f"T{i}" for i in range(200)]):
        pass
    metadata = fake_client.observations[0]["metadata"]
    assert len(metadata["note"]) == tracing.MAX_ATTRIBUTE_CHARS
    assert len(metadata["tables_selected"]) == tracing.MAX_LIST_ITEMS
