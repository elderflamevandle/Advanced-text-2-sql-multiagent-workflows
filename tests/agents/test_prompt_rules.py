"""The answer-shape rules reach the planner and the generator prompts.

Every assertion here targets a measured failure of the 2026-11-20 real-LLM run
(docs/phase5-contracts.md): failure group 1 "extra columns" (11 cases), group 4 "top-N and
ties ignored" (4 cases), group 7 "clarification mis-calibrated" (3 cases) and hc-007, which
answered for the wrong quarter. These tests assert on the rendered prompt, never on a
model's output: a model's answer is not ours to test, the instruction we send is.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.agents.conftest import make_agent_state


def _llm_capturing(content: str):
    """A mock llm returning ``content``; ``prompt_of(mock)`` reads the system prompt sent."""
    response = MagicMock()
    response.content = content
    llm = MagicMock()
    llm.ainvoke = AsyncMock(return_value=response)
    return llm


def _system_prompt(llm) -> str:
    messages = llm.ainvoke.await_args_list[0].args[0]
    return messages[0].content


_PLAN_JSON = ('{"select": ["Name"], "from": "Artist", "joins": [], "where": [], '
              '"group_by": [], "order_by": [], "limit": null, "ctes": [], '
              '"complexity": "simple"}')


def _render_planner_prompt(**state_overrides) -> str:
    import agents.nodes.query_planner as qp

    llm = _llm_capturing(_PLAN_JSON)
    state = make_agent_state(user_query="Which 3 customers have spent the most?")
    state.update(state_overrides)
    with patch("llm.fallback.get_llm", return_value=llm):
        asyncio.run(qp.query_planner_node(state))
    return _system_prompt(llm)


def _render_generator_prompt(**state_overrides) -> str:
    import agents.nodes.sql_generator as sg

    llm = _llm_capturing("SQL:\nSELECT Name FROM Artist\nEXPLANATION:\nNames.")
    state = make_agent_state(user_query="Which 3 customers have spent the most?")
    state["query_plan"] = {"select": ["Name"], "from": "Artist"}
    state.update(state_overrides)
    with patch("llm.fallback.get_llm", return_value=llm):
        asyncio.run(sg.sql_generator_node(state))
    return _system_prompt(llm)


# --- the three rules --------------------------------------------------------

@pytest.fixture(params=["planner", "generator"])
def prompt(request):
    return (_render_planner_prompt() if request.param == "planner"
            else _render_generator_prompt())


def test_column_rule_is_in_the_prompt(prompt):
    """Group 1: chinook-012/013/014/016/025, hc-002/003/004/013/021 returned extra columns."""
    assert "Return exactly the columns the question asks for" in prompt
    assert "no id or key columns" in prompt
    assert "in the order the question names" in prompt


def test_top_n_rule_is_in_the_prompt(prompt):
    """Group 4: hc-008 and hc-023 returned 10 rows where 5 were asked for."""
    assert "Return the number of rows the question gives" in prompt
    assert "without a number, return 5 rows" in prompt


def test_tie_rule_is_in_the_prompt(prompt):
    """Group 4: chinook-025, chinook-026 and hc-011 dropped the rows tied at the cut-off."""
    assert "include ties" in prompt
    assert "DENSE_RANK() OVER (ORDER BY <measure> DESC)" in prompt
    assert "do not use LIMIT" in prompt


def test_relative_period_rule_is_in_the_prompt(prompt):
    """hc-007: "the last full quarter" was read against today, not against the data."""
    assert "the last full quarter" in prompt
    assert "MAX(<date column>)" in prompt


def test_generator_is_told_the_question_outranks_the_plan():
    """A plan that over-selects must not be copied column for column (group 1)."""
    assert "The question, not the plan, decides the columns" in _render_generator_prompt()


# --- clarification gate -----------------------------------------------------

def test_clarification_block_present_when_enabled():
    import agents.nodes.query_planner as qp

    with patch.object(qp, "_clarification_enabled", return_value=True):
        prompt = _render_planner_prompt()
    assert '"needs_clarification"' in prompt
    assert "Answer the question whenever it has one sensible reading" in prompt
    # The two answerable questions that asked instead (chinook-026, chinook-032).
    assert "the invoice's own billing column" in prompt
    assert "a share or percentage is the part over the whole times 100" in prompt
    # The question that should have asked (chinook-052, hc-026).
    assert "nothing in the schema measures popularity" in prompt


def test_clarification_block_absent_when_disabled():
    import agents.nodes.query_planner as qp

    with patch.object(qp, "_clarification_enabled", return_value=False):
        prompt = _render_planner_prompt()
    assert "needs_clarification" not in prompt
    # The answer-shape rules do not depend on the gate.
    assert "Return exactly the columns the question asks for" in prompt


def test_clarification_block_absent_on_a_second_pass():
    """After a reselection the user has already been past the gate: never ask again."""
    assert "needs_clarification" not in _render_planner_prompt(reselect_count=1)
