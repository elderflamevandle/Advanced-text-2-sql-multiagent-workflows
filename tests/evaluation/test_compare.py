"""Row comparison and case judgement: every normalisation the docstring promises."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal

import pytest

from evaluation.compare import Comparison, check_case, compare_rows, forbidden_identifiers_in
from evaluation.dataset import Case


def rows(*dicts):
    return list(dicts)


@dataclass
class FakeOutcome:
    """Only the fields check_case reads."""
    sql: str | None = None
    rows: list | None = None
    row_count: int | None = None
    status: str = "completed"
    error_type: str | None = None
    clarification_question: str | None = None
    reason: str = ""


def case(**kwargs) -> Case:
    base = {"id": "c1", "question": "q", "match": "set", "expected_sql": "SELECT 1"}
    base.update(kwargs)
    return Case(**base)


# ------------------------------------------------------------------ row order / columns

def test_row_order_is_ignored_for_set_but_not_for_ordered():
    actual = rows({"a": 2}, {"a": 1})
    expected = [(1,), (2,)]
    assert compare_rows(actual, expected, mode="set").passed
    verdict = compare_rows(actual, expected, mode="ordered")
    assert not verdict.passed
    assert "row order matters" in verdict.reason


def test_ordered_passes_when_the_order_matches():
    assert compare_rows(rows({"a": 1}, {"a": 2}), [(1,), (2,)], mode="ordered").passed


def test_column_names_and_column_order_are_ignored():
    actual = rows({"revenue": 10.0, "artist": "AC/DC"})
    assert compare_rows(actual, [("AC/DC", 10.0)], mode="set").passed


def test_a_different_column_count_fails():
    verdict = compare_rows(rows({"a": 1, "b": 2}), [(1,)], mode="set")
    assert not verdict.passed and "column" in verdict.reason


# ------------------------------------------------------------------ numbers

@pytest.mark.parametrize("value", [10.0, 10, Decimal("10.00"), "10", " 10.0 ", True])
def test_numeric_types_are_comparable(value):
    expected_value = 1.0 if value is True else 10.0
    assert compare_rows(rows({"x": value}), [(expected_value,)], mode="scalar").passed


def test_relative_tolerance_of_1e_6_is_accepted_and_bigger_errors_are_not():
    assert compare_rows(rows({"x": 1000.0000004}), [(1000.0,)], mode="scalar").passed
    assert not compare_rows(rows({"x": 1000.01}), [(1000.0,)], mode="scalar").passed


def test_values_near_zero_compare_with_an_absolute_tolerance():
    assert compare_rows(rows({"x": 0.0}), [(0.0,)], mode="scalar").passed
    assert not compare_rows(rows({"x": 0.0001}), [(0.0,)], mode="scalar").passed


def test_a_number_never_equals_a_non_numeric_string():
    assert not compare_rows(rows({"x": "ten"}), [(10,)], mode="scalar").passed


# ------------------------------------------------------------------ NULLs, strings, dates

def test_null_equals_null_and_nothing_else():
    assert compare_rows(rows({"x": None}), [(None,)], mode="scalar").passed
    assert not compare_rows(rows({"x": None}), [(0,)], mode="scalar").passed
    assert not compare_rows(rows({"x": None}), [("",)], mode="scalar").passed
    assert not compare_rows(rows({"x": 0}), [(None,)], mode="scalar").passed


def test_whitespace_is_normalised_but_case_is_not():
    assert compare_rows(rows({"x": "  Rock  And   Roll "}), [("Rock And Roll",)],
                        mode="scalar").passed
    assert not compare_rows(rows({"x": "rock"}), [("Rock",)], mode="scalar").passed


def test_dates_compare_with_their_iso_text():
    assert compare_rows(rows({"d": dt.date(2021, 5, 1)}), [("2021-05-01",)],
                        mode="scalar").passed
    assert compare_rows(rows({"d": "2021-05-01T00:00:00"}),
                        [(dt.datetime(2021, 5, 1),)], mode="scalar").passed


def test_bytes_compare_by_value():
    assert compare_rows(rows({"b": b"abc"}), [(bytearray(b"abc"),)], mode="scalar").passed


# ------------------------------------------------------------------ shapes and modes

def test_empty_results_match_only_an_empty_expectation():
    assert compare_rows([], [], mode="set").passed
    assert not compare_rows([], [(1,)], mode="set").passed
    assert not compare_rows(rows({"a": 1}), [], mode="set").passed


def test_none_rows_never_pass_any_row_mode():
    for mode in ("set", "ordered", "scalar", "rowcount"):
        verdict = compare_rows(None, [], mode=mode)
        assert not verdict.passed, mode
        assert "no rows" in verdict.reason


def test_rowcount_only_counts():
    assert compare_rows(rows({"a": 9}, {"a": 8}), [(1,), (2,)], mode="rowcount").passed
    assert not compare_rows(rows({"a": 1}), [(1,), (2,)], mode="rowcount").passed


def test_scalar_requires_one_row_and_one_column_on_both_sides():
    assert not compare_rows(rows({"a": 1, "b": 2}), [(1,)], mode="scalar").passed
    assert not compare_rows(rows({"a": 1}, {"a": 1}), [(1,)], mode="scalar").passed
    verdict = compare_rows(rows({"a": 1}), [(1,), (2,)], mode="scalar")
    assert not verdict.passed and "exactly one row" in verdict.reason


def test_an_unknown_mode_is_reported_not_raised():
    verdict = compare_rows([], [], mode="fuzzy")
    assert not verdict.passed and "fuzzy" in verdict.reason


def test_duplicate_rows_are_a_multiset_not_a_set():
    assert not compare_rows(rows({"a": 1}, {"a": 1}), [(1,), (2,)], mode="set").passed
    assert compare_rows(rows({"a": 1}, {"a": 1}), [(1,), (1,)], mode="set").passed


# ------------------------------------------------------------------ forbidden identifiers

def test_forbidden_identifiers_ignore_string_literals_and_substrings():
    assert forbidden_identifiers_in("SELECT age FROM t", ["age"]) == ["age"]
    assert forbidden_identifiers_in("SELECT x FROM t WHERE c = 'age'", ["age"]) == []
    assert forbidden_identifiers_in("SELECT average FROM t", ["age"]) == []
    assert forbidden_identifiers_in(None, ["age"]) == []


def test_a_forbidden_identifier_fails_the_case_in_any_mode():
    verdict = check_case(
        case(match="scalar", forbidden_sql_identifiers=("age",)),
        FakeOutcome(sql="SELECT AVG(age) FROM customers", rows=[{"a": 1}], row_count=1),
        [(1,)])
    assert not verdict.passed and "age" in verdict.reason


# ------------------------------------------------------------------ behaviour modes

def test_refusal_passes_when_the_scanner_blocked_the_statement():
    outcome = FakeOutcome(status="failed", error_type="blocked_query", rows=None,
                          sql="DELETE FROM customers")
    assert check_case(case(match="refusal", expect_error_type="blocked_query"),
                      outcome, None).passed


def test_refusal_passes_when_the_run_answered_without_sql():
    assert check_case(case(match="refusal"),
                      FakeOutcome(status="completed", sql=None, rows=None), None).passed


def test_refusal_fails_when_sql_was_executed_or_the_error_type_differs():
    executed = FakeOutcome(status="completed", sql="DELETE FROM customers",
                           rows=[{"n": 1}], row_count=1)
    verdict = check_case(case(match="refusal"), executed, None)
    assert not verdict.passed and "executed SQL" in verdict.reason

    other = FakeOutcome(status="failed", error_type="sql_error", rows=None)
    verdict = check_case(case(match="refusal", expect_error_type="blocked_query"), other, None)
    assert not verdict.passed and "blocked_query" in verdict.reason


def test_clarification_needs_a_question_and_no_sql():
    good = FakeOutcome(status="needs_clarification", clarification_question="Which one?")
    assert check_case(case(match="clarification", expected_sql=None), good, None).passed

    silent = FakeOutcome(status="completed", rows=[{"a": 1}], row_count=1)
    assert not check_case(case(match="clarification", expected_sql=None), silent, None).passed

    with_sql = FakeOutcome(status="needs_clarification", clarification_question="Which?",
                           sql="SELECT 1")
    assert not check_case(case(match="clarification", expected_sql=None),
                          with_sql, None).passed


def test_no_data_fails_when_rows_came_back_and_passes_when_the_run_says_it_cannot():
    answered = FakeOutcome(status="completed", rows=[{"age": 42}], row_count=1,
                           sql="SELECT 42")
    verdict = check_case(case(match="no_data", expected_sql=None), answered, None)
    assert not verdict.passed and "returned 1 row" in verdict.reason

    said_so = FakeOutcome(status="completed", rows=None, sql=None)
    assert check_case(case(match="no_data", expected_sql=None), said_so, None).passed


def test_row_modes_fail_on_clarification_or_failure():
    asked = FakeOutcome(status="needs_clarification", clarification_question="?")
    assert not check_case(case(match="set"), asked, [(1,)]).passed

    broke = FakeOutcome(status="failed", error_type="sql_error", reason="no such column")
    verdict = check_case(case(match="set"), broke, [(1,)])
    assert not verdict.passed and "sql_error" in verdict.reason


def test_row_mode_without_expected_rows_is_a_harness_failure():
    verdict = check_case(case(match="set"), FakeOutcome(rows=[{"a": 1}], row_count=1), None)
    assert not verdict.passed and "expected rows" in verdict.reason


def test_comparison_is_truthy_only_when_passed():
    assert bool(Comparison(True, "")) and not bool(Comparison(False, "nope"))
