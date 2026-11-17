"""Node spans and per-node latency: graph/resilience.py and the API query response."""
import asyncio
from types import SimpleNamespace

import pytest

from graph.resilience import resilient_node
from observability import tracing

PII_ROWS = [{"PatientName": "Jane Doe", "MRN": "MRN-00042", "phone": "555-0100"}]


async def _good_node(state):
    await asyncio.sleep(0.01)
    return {"relevant_tables": ["Artist", "InvoiceLine"],
            "generated_sql": "SELECT Name FROM Artist",
            "db_results": PII_ROWS,
            "execution_metadata": {"row_count": 1},
            "query_id": "q-1"}


async def _failing_node(state):
    raise ValueError("a real bug")


# -- timings ------------------------------------------------------------------

def test_node_durations_are_collected_without_touching_the_state():
    async def run():
        with tracing.collect_timings() as timings:
            update = await resilient_node(_good_node, "executor")({"retry_count": 0})
        return update, timings

    update, timings = asyncio.run(run())
    assert [entry["node"] for entry in timings] == ["executor"]
    assert timings[0]["duration_ms"] > 0
    # Nothing extra goes through the checkpointer: the node's update is unchanged.
    assert "node_timings" not in update and "trace_id" not in update


def test_timings_are_recorded_even_when_the_node_raises():
    async def run():
        with tracing.collect_timings() as timings:
            with pytest.raises(ValueError):
                await resilient_node(_failing_node, "sql_generator")({})
        return timings

    timings = asyncio.run(run())
    assert [entry["node"] for entry in timings] == ["sql_generator"]


def test_recording_a_timing_outside_a_collector_is_a_no_op():
    tracing.record_node_timing("executor", 5.0)
    assert tracing.node_timings() == []


def test_timing_entries_are_capped():
    with tracing.collect_timings():
        for _ in range(tracing.MAX_TIMING_ENTRIES + 25):
            tracing.record_node_timing("executor", 1.0)
        assert len(tracing.node_timings()) == tracing.MAX_TIMING_ENTRIES


# -- node spans ---------------------------------------------------------------

def test_node_span_attributes_carry_no_row_data(fake_client):
    async def run():
        with tracing.span("query", tenant_id="t1"):
            await resilient_node(_good_node, "executor")({"retry_count": 1})

    asyncio.run(run())
    node_span = fake_client.named("node.executor")[0]
    assert node_span["parent"] == "query"
    assert node_span["metadata"]["node_name"] == "executor"
    assert node_span["metadata"]["retries"] == 1
    assert node_span["metadata"]["table_count"] == 2
    assert node_span["metadata"]["tables_selected"] == ["Artist", "InvoiceLine"]
    assert node_span["metadata"]["row_count"] == 1
    assert node_span["metadata"]["query_id"] == "q-1"
    # SQL is hashed, not recorded, and no PII value appears anywhere.
    text = fake_client.all_attribute_text()
    assert "SELECT Name FROM Artist" not in text
    assert node_span["metadata"]["sql_sha256"] == tracing.content_hash(
        "SELECT Name FROM Artist")
    for value in ("Jane Doe", "MRN-00042", "555-0100"):
        assert value not in text, value


def test_an_llm_unavailable_node_records_the_error_type(fake_client):
    from llm.errors import LLMUnavailableError

    async def node(state):
        raise LLMUnavailableError("All LLM providers failed (groq). Last error: boom")

    async def run():
        with tracing.span("query"):
            return await resilient_node(node, "sql_generator")({"db_type": "duckdb"})

    update = asyncio.run(run())
    assert update["error_log"]["error_type"] == "llm_all_providers_failed"
    span = fake_client.named("node.sql_generator")[0]
    assert span["metadata"]["error_type"] == "llm_all_providers_failed"


def test_a_broken_tracer_does_not_fail_the_node(monkeypatch):
    from .conftest import FakeClient

    monkeypatch.setattr(tracing, "_create_client",
                        lambda public_key, secret_key, host: FakeClient(start_raises=True))
    tracing.configure(public_key="pk", secret_key="sk")
    update = asyncio.run(resilient_node(_good_node, "executor")({}))
    assert update["query_id"] == "q-1"


# -- API response -------------------------------------------------------------

def test_build_timings_shape():
    from api.query_service import build_timings

    assert build_timings(None, []) == {"total_ms": 0.0, "nodes": []}
    entries = [{"node": "gatekeeper", "duration_ms": 1.25}, {"node": "executor",
                                                             "duration_ms": 4.0}]
    assert build_timings(None, entries)["total_ms"] == 5.2
    assert build_timings(12.345, entries) == {
        "total_ms": 12.3,
        "nodes": [{"node": "gatekeeper", "duration_ms": 1.25},
                  {"node": "executor", "duration_ms": 4.0}]}


class _StubGraph:
    """A graph whose astream runs two resilience-wrapped nodes, like the real one."""

    def __init__(self):
        self.values = {}

    async def astream(self, graph_input, config=None, stream_mode=None, **kwargs):
        for name, node in (("gatekeeper", _good_node), ("executor", _good_node)):
            update = await resilient_node(node, name)(dict(graph_input or {}))
            self.values.update(update)
            yield {name: update}

    async def aget_state(self, config):
        values = dict(self.values)
        values["usage_metadata"] = [
            {"total_tokens": 10, "estimated_cost_usd": 0.001},
            {"total_tokens": 5, "estimated_cost_usd": None},   # unpriced model
        ]
        values["final_answer"] = "1 row(s)."
        return SimpleNamespace(values=values, next=())


def test_query_response_carries_timings_trace_id_and_unknown_cost(fake_client):
    from api import query_service as qs

    settings = SimpleNamespace(max_result_rows=100)
    result = asyncio.run(qs.run_query(
        _StubGraph(), initial_state={"user_query": "how many artists?", "tenant_id": "t1",
                                     "connection_id": "c1", "db_type": "sqlite"},
        tenant_id="t1", thread_id="th1", require_approval=False, settings=settings))

    assert [entry["node"] for entry in result["timings"]["nodes"]] == ["gatekeeper",
                                                                      "executor"]
    assert result["timings"]["total_ms"] >= sum(
        entry["duration_ms"] for entry in result["timings"]["nodes"])
    assert result["trace_id"] == "trace-1234"
    # One call has no price: the total is unknown, not a wrong number.
    assert result["usage"]["estimated_cost_usd"] is None
    assert result["usage"]["total_tokens"] == 15

    query_span = fake_client.named("query")[0]
    assert query_span["parent"] is None
    assert query_span["metadata"]["tenant_id"] == "t1"
    assert query_span["metadata"]["cost_known"] is False
    assert query_span["metadata"]["status"] == "completed"
    assert query_span["metadata"]["latency_ms"] > 0
    # The question text is hashed by default; no row value is recorded.
    text = fake_client.all_attribute_text()
    assert "how many artists?" not in text and "Jane Doe" not in text
    assert [record["name"] for record in fake_client.observations][0] == "query"
    assert {record["parent"] for record in fake_client.named("node.executor")} == {"query"}


def test_query_response_works_with_tracing_disabled():
    from api import query_service as qs

    tracing.configure()
    settings = SimpleNamespace(max_result_rows=100)
    result = asyncio.run(qs.run_query(
        _StubGraph(), initial_state={"user_query": "q", "db_type": "sqlite"},
        tenant_id="t1", thread_id="th1", require_approval=False, settings=settings))
    assert result["trace_id"] is None
    assert [entry["node"] for entry in result["timings"]["nodes"]] == ["gatekeeper",
                                                                      "executor"]
