"""Pricing honesty: prices come from config.yaml and an unpriced model costs "unknown"."""
import logging

import pytest

from llm import usage_tracker as ut


@pytest.fixture(autouse=True)
def _forget_warnings():
    ut.reset_price_warnings()
    yield
    ut.reset_price_warnings()


# -- the table lives in config/config.yaml ------------------------------------

def test_prices_are_read_from_the_config_file():
    from llm.config import get_section

    configured = get_section("llm")["pricing"]
    assert ut.price_for("gpt-4o-mini") == (configured["gpt-4o-mini"]["input_per_1k"],
                                           configured["gpt-4o-mini"]["output_per_1k"])
    # Today's numbers, unchanged by the move into the config file.
    assert ut.price_for("llama-3.3-70b-versatile") == (0.00059, 0.00079)
    assert ut.price_for("gpt-4o") == (0.00250, 0.01000)
    assert ut.price_for("qwen3:8b") == (0.0, 0.0)


def test_cost_table_attribute_still_works():
    # Backwards compatibility: llm.COST_TABLE used to be a dict literal in this module.
    assert "gpt-4o-mini" in ut.COST_TABLE
    from llm import COST_TABLE
    assert COST_TABLE["gpt-4o"] == (0.00250, 0.01000)


def test_the_configured_groq_model_is_deliberately_unpriced():
    # config.yaml's llm.groq_model has no published price in the table; it must not be
    # invented, so its cost is unknown.
    assert ut.price_for("openai/gpt-oss-120b") is None


def test_malformed_rates_are_ignored(monkeypatch):
    monkeypatch.setattr(ut, "_pricing", lambda: {"m": (0.001, 0.002)})
    assert ut.cost_for("m", 1000, 1000) == pytest.approx(0.003)


# -- known models -------------------------------------------------------------

def test_cost_for_known_model():
    assert ut.cost_for("gpt-4o-mini", 1000, 1000) == pytest.approx(0.00075)
    assert ut.cost_for("llama-3.3-70b-versatile", 1000, 1000) == pytest.approx(0.00138)
    assert ut.cost_for("qwen3:8b", 9999, 9999) == 0.0


def test_dated_model_variant_uses_the_base_price():
    assert ut.cost_for("gpt-4o-mini-2024-07-18", 1000, 1000) == ut.cost_for(
        "gpt-4o-mini", 1000, 1000)
    assert ut.cost_for("gpt-4o-2024-08-06", 1000, 1000) == ut.cost_for("gpt-4o", 1000, 1000)


# -- unknown models -----------------------------------------------------------

def test_unknown_model_costs_none_and_warns_once(caplog):
    with caplog.at_level(logging.WARNING, logger="llm.usage_tracker"):
        assert ut.cost_for("openai/gpt-oss-120b", 100, 100) is None
        assert ut.cost_for("openai/gpt-oss-120b", 500, 500) is None
        assert ut.cost_for("openai/gpt-oss-120b", 1, 1) is None
    warnings = [record for record in caplog.records
                if "openai/gpt-oss-120b" in record.getMessage()]
    assert len(warnings) == 1, [record.getMessage() for record in warnings]
    assert "unknown" in warnings[0].getMessage()


def test_each_unknown_model_warns_separately(caplog):
    with caplog.at_level(logging.WARNING, logger="llm.usage_tracker"):
        ut.cost_for("model-a", 1, 1)
        ut.cost_for("model-b", 1, 1)
        ut.cost_for("model-a", 1, 1)
    assert len(caplog.records) == 2


def test_calculate_cost_stays_backwards_compatible():
    # The old float API: an unpriced model still counts as 0.0 for callers that cannot
    # handle None. New code uses cost_for().
    assert ut.calculate_cost("gpt-4o-mini", 1000, 1000) == pytest.approx(0.00075)
    assert ut.calculate_cost("unknown-model-xyz", 1000, 1000) == 0.0
    assert ut.calculate_cost("qwen3:8b", 9999, 9999) == 0.0
    assert isinstance(ut.calculate_cost("openai/gpt-oss-120b", 10, 10), float)


# -- totals -------------------------------------------------------------------

def test_total_cost_of_an_empty_list_is_zero():
    assert ut.total_cost([]) == 0.0
    assert ut.total_cost(None) == 0.0


def test_total_cost_is_none_when_any_member_is_unknown():
    entries = [{"estimated_cost_usd": 0.001}, {"estimated_cost_usd": None},
               {"estimated_cost_usd": 0.002}]
    assert ut.total_cost(entries) is None
    assert ut.total_cost(entries[:1] + entries[2:]) == pytest.approx(0.003)


def test_format_cost():
    assert ut.format_cost(None) == "unknown"
    assert ut.format_cost(0.0) == "$0.000000"
    assert ut.format_cost(0.0012345678, digits=4) == "$0.0012"


# -- the tracker --------------------------------------------------------------

def test_tracker_records_none_for_an_unpriced_model():
    tracker = ut.UsageTracker()
    state = {"usage_metadata": []}
    entry = tracker.record("groq", "openai/gpt-oss-120b", "sql_generator", 100, 50,
                           state=state)
    assert entry["estimated_cost_usd"] is None
    assert entry["total_tokens"] == 150
    assert state["usage_metadata"] == [entry]
    assert tracker.total_cost_usd is None


def test_tracker_totals_known_costs():
    tracker = ut.UsageTracker()
    tracker.record("openai", "gpt-4o-mini", "planner", 1000, 1000)
    tracker.record("ollama", "qwen3:8b", "formatter", 1000, 1000)
    assert tracker.total_cost_usd == pytest.approx(0.00075)
