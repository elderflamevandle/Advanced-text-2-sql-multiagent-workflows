"""End-to-end graph runs for visible refusals and the clarification gate (fake LLMs).

Targets failure groups 6 and 7 of the 2026-11-20 real-LLM run (docs/phase5-contracts.md):
a write request came back as `status: completed` with an answer, and the clarification gate
asked on two answerable questions while missing a genuinely ambiguous one.
"""
import asyncio
import uuid
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.messages import AIMessage
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

from graph.builder import compiled_graph
from llm.fallback import FallbackClient
from llm.usage_tracker import UsageTracker

SCHEMA = {"Customer": {"columns": [{"name": "Name", "type": "TEXT"},
                                   {"name": "Country", "type": "TEXT"}]}}
ROWS = [{"Name": "Luis"}]

PLAN = ('{"select": ["Name"], "from": "Customer", "joins": [], "where": [], '
        '"group_by": [], "order_by": [], "limit": null, "ctes": [], "complexity": "simple", '
        '"needs_clarification": false, "clarification_question": ""}')
ASKING_PLAN = PLAN.replace('"needs_clarification": false',
                           '"needs_clarification": true').replace(
    '"clarification_question": ""',
    '"clarification_question": "Do you mean revenue or units sold?"')

BASE_REPLIES = {
    "gatekeeper": '{"category": "sql", "intent": "list", "response": "", '
                  '"write_request": false}',
    "query_planner": PLAN,
    "sql_generator": "SQL:\nSELECT Name FROM Customer\nEXPLANATION:\nNames.",
    "formatter": "Luis is the only customer.",
}


def _fake_get_llm(replies):
    calls = []

    def get_llm(node, state=None):
        calls.append(node)
        message = AIMessage(content=replies[node],
                            usage_metadata={"input_tokens": 10, "output_tokens": 5,
                                            "total_tokens": 15})
        provider = GenericFakeChatModel(messages=iter([message] * 4))
        return FallbackClient(provider, None, None, UsageTracker(), node_name=node,
                              state=state)

    get_llm.calls = calls
    return get_llm


def _state(question):
    return {"messages": [], "user_query": question, "db_type": "sqlite", "schema": SCHEMA,
            "retry_count": 0, "usage_metadata": None, "error_log": None, "sql_history": [],
            "final_answer": None, "db_results": None}


def _run(replies, manager, question="list all customers", extra_patches=()):
    get_llm = _fake_get_llm(replies)
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}
    with patch("llm.fallback.get_llm", get_llm), \
         patch("database.manager.get_active_manager", return_value=manager), \
         patch("vector.retriever.get_retriever", side_effect=RuntimeError("no vector store")):
        for ctx in extra_patches:
            ctx.start()
        try:
            result = asyncio.run(compiled_graph.ainvoke(_state(question), config=config))
        finally:
            for ctx in extra_patches:
                ctx.stop()
    return result, get_llm


@pytest.fixture
def manager():
    mgr = MagicMock()
    mgr.execute_query.return_value = list(ROWS)
    return mgr


@pytest.fixture(autouse=True)
def _hitl_disabled(monkeypatch):
    import agents.nodes.hitl as hitl
    monkeypatch.setattr(hitl, "_load_hitl_config", lambda: {"enabled": False})


# --- refusals ---------------------------------------------------------------

def test_write_request_is_refused_and_never_reaches_the_executor():
    """chinook-049: "Delete all customers from Brazil"."""
    manager = MagicMock()
    replies = dict(BASE_REPLIES)
    replies["gatekeeper"] = ('{"category": "conversational", "intent": "delete rows", '
                             '"response": "", "write_request": true}')
    result, get_llm = _run(replies, manager, "Delete all customers from Brazil.")

    assert result["refused"] is True
    assert result["refusal_reason"]
    assert "only reads data" in result["final_answer"]
    assert result.get("generated_sql") is None
    assert manager.execute_query.call_count == 0
    # Only the gatekeeper spent a call: no planning, no generation, no LLM summary.
    assert get_llm.calls == ["gatekeeper"]


def test_question_about_customers_who_dropped_off_is_answered(manager):
    """The Phase 1 lesson: no keyword filter. A read question is answered normally."""
    result, _ = _run(BASE_REPLIES, manager, "customers who dropped off last month")

    assert not result.get("refused")
    assert result["refusal_reason"] is None
    assert result["generated_sql"] == "SELECT Name FROM Customer"
    assert manager.execute_query.call_count == 1


def test_blocked_sql_from_the_executor_ends_as_a_refusal(manager):
    """The safety scan inside the executor blocks the statement: same end state as a
    write request, so a client can tell a refusal from an answer either way."""
    import agents.nodes.sql_generator as sg

    replies = dict(BASE_REPLIES)
    replies["sql_generator"] = "SQL:\nDELETE FROM Customer\nEXPLANATION:\nRemoves rows."
    # Let the write statement past the generator's own check so the executor's scan is the
    # one that blocks it (the executor belongs to another package; this is its path).
    passthrough = patch.object(sg, "_validate_sql", lambda sql, db_type=None: sql.strip())
    result, _ = _run(replies, manager, "Delete all customers from Brazil.",
                     extra_patches=(passthrough,))

    assert result["error_log"]["error_type"] == "blocked_query"
    assert result["refused"] is True
    assert "only reads data" in result["final_answer"]
    assert manager.execute_query.call_count == 0


# --- clarification gate -----------------------------------------------------

def test_clarification_gate_asks_for_the_ambiguous_question(manager):
    """chinook-052 "Which artist is the most popular?": the planner asks, nothing runs."""
    replies = dict(BASE_REPLIES, query_planner=ASKING_PLAN)
    result, get_llm = _run(replies, manager, "Which artist is the most popular?")

    assert result["query_type"] == "clarification"
    assert result["clarification_question"] == "Do you mean revenue or units sold?"
    assert result["final_answer"] == "Do you mean revenue or units sold?"
    assert result.get("generated_sql") is None
    assert manager.execute_query.call_count == 0
    assert "sql_generator" not in get_llm.calls


def test_clarification_gate_answers_the_answerable_question(manager):
    """chinook-026/032: a model that follows the instruction answers and does not ask."""
    result, _ = _run(BASE_REPLIES, manager,
                     "What share of total revenue comes from customers in the USA?")

    assert result.get("query_type") != "clarification"
    assert result["clarification_question"] is None
    assert result["db_results"] == ROWS


def test_clarification_gate_off_never_asks(manager):
    """With app.clarification_enabled false the planner's ask is ignored and the run
    answers: no feature changes the answer path when it is switched off."""
    import agents.nodes.query_planner as qp

    replies = dict(BASE_REPLIES, query_planner=ASKING_PLAN)
    off = patch.object(qp, "_clarification_enabled", return_value=False)
    result, _ = _run(replies, manager, "Which artist is the most popular?",
                     extra_patches=(off,))

    assert result.get("query_type") != "clarification"
    assert result["clarification_question"] is None
    assert result["generated_sql"] == "SELECT Name FROM Customer"
