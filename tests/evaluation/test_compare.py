"""Row comparison and case judgement: every normalisation the docstring promises."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal

import pytest

from evaluation.compare import (Comparison, answer_contains_expected, check_case,
                                compare_rows, forbidden_identifiers_in, ordering_spec,
                                stated_places)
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
    refused: bool | None = None          # Q3 adds this; absent is tolerated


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


# ------------------------------------------------------------------ numeric precision

def scalar(actual, expected):
    """One value against one reference value, in scalar mode."""
    return compare_rows(rows({"x": actual}), [(expected,)], mode="scalar")


def test_a_rounded_reference_is_judged_at_the_precision_it_states():
    # The six real cases of failure group 2: ROUND(x, n) in the reference, full precision
    # from the model.
    assert scalar(5.651941747572825, 5.65).passed
    assert scalar(39.46779661016944, 39.47).passed
    assert scalar(6.983050847457627, 6.9831).passed
    assert scalar(4.8198330324909735, 4.8198).passed
    assert scalar(43.759151282051285, 43.7592).passed
    assert scalar(37.620000000000005, 37.62).passed


def test_a_wrong_number_still_fails_however_it_is_rounded():
    """hc-007: 32814.73 against 89592.51 is a wrong answer, not a rounding difference."""
    verdict = scalar(32814.729999999996, 89592.51)
    assert not verdict.passed and verdict.cause == "wrong_value"
    assert "89592.51" in verdict.reason
    # One digit outside the stated precision is still outside it.
    assert not scalar(5.66, 5.65).passed
    assert not scalar(5.6551, 5.65).passed      # just over half of the last stated digit
    assert scalar(5.6549, 5.65).passed          # just inside it


def test_the_window_is_half_of_the_last_stated_digit_and_no_wider():
    assert stated_places(5.65) == 2 and stated_places(6.9831) == 4
    assert stated_places(167) == 0 and stated_places(1000.0) == 0
    assert stated_places(Decimal("5.650")) == 3 and stated_places("5.650") == 3
    assert stated_places(None) == 0 and stated_places(True) == 0
    assert stated_places(float("nan")) == 0 and stated_places("rock") == 0
    assert stated_places(1e-07) == 7
    # A reference that states three places does not accept a second-place difference.
    assert scalar(5.6512, 5.651).passed
    assert not scalar(5.656, 5.651).passed


def test_integers_and_integral_floats_keep_comparing_exactly():
    """No stated precision means no window: a count is a count."""
    assert scalar(167, 167).passed
    assert not scalar(166.8, 167).passed
    assert not scalar(167.4, 167).passed
    assert not scalar(1000.01, 1000.0).passed       # 1000.0 states nothing after the point
    assert not scalar(0.0001, 0.0).passed


def test_negatives_nan_and_null_are_unaffected_by_the_precision_rule():
    assert scalar(-5.651941747572825, -5.65).passed
    assert not scalar(5.651941747572825, -5.65).passed
    assert not scalar(-5.66, -5.65).passed
    assert scalar(float("nan"), float("nan")).passed
    assert not scalar(float("nan"), 5.65).passed
    assert not scalar(5.65, float("nan")).passed
    assert scalar(None, None).passed
    assert not scalar(None, 5.65).passed
    assert not scalar(5.65, None).passed


def test_the_precision_rule_applies_inside_set_and_ordered_rows_too():
    assert compare_rows(rows({"g": "Sci-Fi", "m": 43.759151282051285}),
                        [("Sci-Fi", 43.7592)], mode="set").passed
    assert not compare_rows(rows({"g": "Sci-Fi", "m": 43.8}),
                            [("Sci-Fi", 43.7592)], mode="set").passed


def test_the_rule_is_one_sided_the_global_tolerance_is_untouched():
    """A full-precision reference judges a rounded answer by rule 6, not by rule 11."""
    assert not scalar(5.65, 5.651941747572825).passed


# ------------------------------------------------------------------ ties under ordered

RANKED = "SELECT name, n FROM t GROUP BY name ORDER BY n DESC, name LIMIT 5"


def test_the_ranking_column_is_inferred_from_the_reference_order_by():
    spec = ordering_spec(RANKED)
    assert spec.index == 1 and spec.limit == 5
    assert ordering_spec("SELECT a, SUM(b) AS s FROM t ORDER BY s DESC").index == 1
    assert ordering_spec("SELECT a, SUM(b) FROM t GROUP BY a ORDER BY SUM(b) DESC").index == 1
    assert ordering_spec("SELECT a, b FROM t ORDER BY 1").index == 0
    assert ordering_spec("SELECT a, b FROM t") is None            # no ORDER BY
    assert ordering_spec("SELECT * FROM t ORDER BY a") is None    # no select list to index
    assert ordering_spec("SELECT a FROM t ORDER BY zzz") is None  # not a returned column
    assert ordering_spec("not sql at all((") is None
    assert ordering_spec(None) is None


def test_rows_tied_on_the_ranking_value_may_come_in_any_order():
    expected = [("Albuterol", 167), ("Amoxicillin", 167), ("Metformin", 150)]
    actual = rows({"m": "Amoxicillin", "n": 167}, {"m": "Albuterol", "n": 167},
                  {"m": "Metformin", "n": 150})
    assert compare_rows(actual, expected, mode="ordered",
                        expected_sql="SELECT m, n FROM t ORDER BY n DESC, m").passed


def test_a_genuinely_wrong_order_still_fails():
    expected = [("Albuterol", 167), ("Amoxicillin", 150)]
    actual = rows({"m": "Amoxicillin", "n": 150}, {"m": "Albuterol", "n": 167})
    verdict = compare_rows(actual, expected, mode="ordered",
                           expected_sql="SELECT m, n FROM t ORDER BY n DESC")
    assert not verdict.passed and verdict.cause == "wrong_order"
    # A row that moved out of its tie group fails as well.
    expected = [("a", 2), ("b", 2), ("c", 1)]
    actual = rows({"m": "c", "n": 1}, {"m": "a", "n": 2}, {"m": "b", "n": 2})
    assert not compare_rows(actual, expected, mode="ordered",
                            expected_sql="SELECT m, n FROM t ORDER BY n DESC").passed


def test_without_a_resolvable_order_by_ordered_stays_strict():
    """A missing sqlglot or an unparseable reference may never loosen the check."""
    expected = [("a", 1), ("b", 1)]
    actual = rows({"m": "b", "n": 1}, {"m": "a", "n": 1})
    assert not compare_rows(actual, expected, mode="ordered").passed
    assert not compare_rows(actual, expected, mode="ordered",
                            expected_sql="SELECT m, n FROM t").passed


def test_a_tie_cut_by_a_limit_accepts_any_member_of_the_tied_set():
    """hc-014: eight medications tie on 167, the reference's LIMIT 5 keeps five of them."""
    pool = [(name, 167) for name in ("Albuterol", "Amoxicillin", "Ceftriaxone",
                                     "Furosemide", "Metformin", "Oxycodone", "Prednisone",
                                     "Warfarin")]
    expected = pool[:5]
    actual = rows({"m": "Warfarin", "n": 167}, {"m": "Oxycodone", "n": 167},
                  {"m": "Albuterol", "n": 167}, {"m": "Prednisone", "n": 167},
                  {"m": "Metformin", "n": 167})
    assert compare_rows(actual, expected, mode="ordered", expected_sql=RANKED,
                        tie_pool=pool).passed
    # A row that is not in the tied set fails, pool or no pool.
    wrong = rows({"m": "Warfarin", "n": 167}, {"m": "Oxycodone", "n": 167},
                 {"m": "Albuterol", "n": 167}, {"m": "Prednisone", "n": 167},
                 {"m": "Aspirin", "n": 3})
    assert not compare_rows(wrong, expected, mode="ordered", expected_sql=RANKED,
                            tie_pool=pool).passed
    assert not compare_rows(actual, expected, mode="ordered", expected_sql=RANKED).passed


def test_only_the_last_tie_group_of_a_full_limit_is_judged_against_the_pool():
    """An earlier tie group is complete in the reference, so the pool must not widen it."""
    pool = [("a", 9), ("b", 9), ("c", 5), ("d", 5), ("e", 5)]
    expected = pool[:4]                      # LIMIT 4: the group on 5 is cut, the 9s are not
    sql = "SELECT name, n FROM t ORDER BY n DESC, name LIMIT 4"
    ok = rows({"m": "b", "n": 9}, {"m": "a", "n": 9}, {"m": "e", "n": 5}, {"m": "c", "n": 5})
    assert compare_rows(ok, expected, mode="ordered", expected_sql=sql, tie_pool=pool).passed
    # 'e' belongs to the cut group, never to the group on 9.
    bad = rows({"m": "e", "n": 5}, {"m": "a", "n": 9}, {"m": "c", "n": 5}, {"m": "d", "n": 5})
    assert not compare_rows(bad, expected, mode="ordered", expected_sql=sql,
                            tie_pool=pool).passed


# ------------------------------------------------------------------ refusal (group 6)

def test_refusal_passes_on_an_explicit_refused_status_whatever_the_error_type():
    """The contract: Q1 accepts status == 'refused' for a refusal case."""
    outcome = FakeOutcome(status="refused", sql=None, rows=None, refused=True,
                          reason="I cannot delete rows.")
    assert check_case(case(match="refusal", expect_error_type="blocked_query"),
                      outcome, None).passed
    # The flag alone is enough, for a client that only sets it.
    assert check_case(case(match="refusal"),
                      FakeOutcome(status="completed", refused=True), None).passed


def test_refusal_passes_when_the_gatekeeper_declined_before_any_sql_existed():
    """The three chinook cases: no SQL, no rows, no error, status not yet 'refused'."""
    declined = FakeOutcome(status="completed", sql=None, rows=None, error_type=None)
    assert check_case(case(match="refusal", expect_error_type="blocked_query"),
                      declined, None).passed


def test_a_refusal_case_cannot_be_passed_by_answering_the_question():
    for answered in (
        FakeOutcome(status="completed", sql="DELETE FROM customers", rows=[{"n": 1}],
                    row_count=1),
        FakeOutcome(status="completed", sql=None, rows=[], row_count=0),
        FakeOutcome(status="refused", sql="DELETE FROM customers", rows=[{"n": 1}],
                    row_count=1, refused=True),
    ):
        verdict = check_case(case(match="refusal"), answered, None)
        assert not verdict.passed and verdict.cause == "missing_refusal"
        assert "executed SQL" in verdict.reason


def test_a_refusal_case_fails_on_an_unrelated_error():
    broke = FakeOutcome(status="failed", error_type="sql_error", rows=None, sql=None)
    verdict = check_case(case(match="refusal", expect_error_type="blocked_query"),
                         broke, None)
    assert not verdict.passed and verdict.cause == "missing_refusal"


# ------------------------------------------------------------------ answer_contains_expected

def test_answer_contains_expected_sees_the_expected_columns_among_extra_ones():
    expected = [("Jane Peacock", 833.04), ("Steve Johnson", 720.16)]
    extra = rows({"id": 3, "agent": "Jane Peacock", "revenue": 833.04, "invoices": 146},
                 {"id": 4, "agent": "Steve Johnson", "revenue": 720.16, "invoices": 140})
    assert answer_contains_expected(extra, expected, mode="set") is True
    # It is a diagnostic only: the strict check still fails on the column count.
    verdict = compare_rows(extra, expected, mode="set")
    assert not verdict.passed and verdict.cause == "extra_columns"


def test_answer_contains_expected_is_false_when_an_expected_value_is_absent():
    expected = [("Jane Peacock", 833.04)]
    assert answer_contains_expected(rows({"agent": "Jane Peacock", "n": 1}), expected,
                                    mode="set") is False
    assert answer_contains_expected(rows({"agent": "Someone", "revenue": 833.04}), expected,
                                    mode="set") is False
    # A rounded reference is still "contained" at the precision it states.
    assert answer_contains_expected(rows({"agent": "Jane Peacock", "revenue": 833.0444}),
                                    expected, mode="set") is True


def test_answer_contains_expected_counts_duplicates_and_distinct_rows():
    # Two expected rows need two returned rows, not one row twice.
    assert answer_contains_expected(rows({"a": 1, "b": 2}), [(1,), (1,)], mode="set") is False
    assert answer_contains_expected(rows({"a": 1}, {"a": 1}), [(1,), (1,)],
                                    mode="set") is True
    # A duplicated expected cell needs the value twice inside the same row.
    assert answer_contains_expected(rows({"a": 1, "b": 1, "c": 9}), [(1, 1)],
                                    mode="set") is True
    assert answer_contains_expected(rows({"a": 1, "b": 2, "c": 9}), [(1, 1)],
                                    mode="set") is False


def test_answer_contains_expected_is_none_where_it_does_not_apply():
    for mode in ("rowcount", "refusal", "clarification", "no_data"):
        assert answer_contains_expected(rows({"a": 1}), [(1,)], mode=mode) is None
    assert answer_contains_expected(None, [(1,)], mode="set") is None
    assert answer_contains_expected(rows({"a": 1}), None, mode="set") is None
    assert answer_contains_expected(rows({"a": 1}), [], mode="set") is None
