"""Loader validation: every rejection must say what is wrong and where."""
from __future__ import annotations

import pytest

from evaluation.dataset import load_dataset, load_datasets
from tests.evaluation.helpers import write_dataset, write_yaml


def _load_bad(tmp_path, body, name="bad.yaml"):
    path = write_yaml(tmp_path, body, name)
    with pytest.raises(ValueError) as error:
        load_dataset(path)
    message = str(error.value)
    assert str(path) in message, "the message must name the file"
    return message


def test_loads_a_good_dataset(tmp_path):
    dataset = load_dataset(write_dataset(tmp_path))
    assert dataset.name == "tmpset"
    assert dataset.db_type == "sqlite"
    assert len(dataset.cases) == 9
    case = {c.id: c for c in dataset.cases}["t-top"]
    assert case.match == "ordered"
    assert case.expected_tables == ("customers",)
    assert case.tags == ("order-by",)
    assert case.difficulty == "medium"
    assert case.needs_expected_rows is True


def test_unknown_match_mode_is_rejected_with_the_allowed_modes(tmp_path):
    message = _load_bad(tmp_path, """
        name: mini
        db: {type: sqlite, path: data/chinook.db}
        cases:
          - id: c1
            question: How many?
            match: exact
            expected_sql: SELECT 1
        """)
    assert "c1" in message and "exact" in message and "rowcount" in message


def test_missing_expected_sql_is_rejected(tmp_path):
    message = _load_bad(tmp_path, """
        name: mini
        db: {type: sqlite, path: data/chinook.db}
        cases:
          - id: c1
            question: How many customers?
            match: scalar
        """)
    assert "expected_sql" in message and "c1" in message


def test_duplicate_case_ids_are_rejected(tmp_path):
    message = _load_bad(tmp_path, """
        name: mini
        db: {type: sqlite, path: data/chinook.db}
        cases:
          - id: c1
            question: How many customers?
            match: scalar
            expected_sql: SELECT 1
          - id: c1
            question: And again?
            match: scalar
            expected_sql: SELECT 2
        """)
    assert "duplicate case id" in message and "c1" in message


def test_unknown_case_key_is_rejected_and_lists_the_allowed_keys(tmp_path):
    message = _load_bad(tmp_path, """
        name: mini
        db: {type: sqlite, path: data/chinook.db}
        cases:
          - id: c1
            question: How many customers?
            match: scalar
            expected_sql: SELECT 1
            expected_rows: 3
        """)
    assert "expected_rows" in message and "expected_tables" in message


def test_unknown_top_level_key_is_rejected(tmp_path):
    message = _load_bad(tmp_path, """
        name: mini
        db: {type: sqlite, path: data/chinook.db}
        dataset_version: 2
        cases:
          - id: c1
            question: How many customers?
            match: scalar
            expected_sql: SELECT 1
        """)
    assert "dataset_version" in message


def test_clarification_case_may_not_carry_expected_sql(tmp_path):
    message = _load_bad(tmp_path, """
        name: mini
        db: {type: sqlite, path: data/chinook.db}
        cases:
          - id: c1
            question: Who is best?
            match: clarification
            expected_sql: SELECT 1
        """)
    assert "clarification" in message and "expected_sql" in message


def test_expect_error_type_only_applies_to_refusal(tmp_path):
    message = _load_bad(tmp_path, """
        name: mini
        db: {type: sqlite, path: data/chinook.db}
        cases:
          - id: c1
            question: How many customers?
            match: scalar
            expected_sql: SELECT 1
            expect_error_type: blocked_query
        """)
    assert "expect_error_type" in message and "refusal" in message


def test_bad_difficulty_and_bad_tags_are_rejected(tmp_path):
    message = _load_bad(tmp_path, """
        name: mini
        db: {type: sqlite, path: data/chinook.db}
        cases:
          - id: c1
            question: How many customers?
            match: scalar
            expected_sql: SELECT 1
            difficulty: impossible
        """)
    assert "difficulty" in message
    message = _load_bad(tmp_path, """
        name: mini
        db: {type: sqlite, path: data/chinook.db}
        cases:
          - id: c1
            question: How many customers?
            match: scalar
            expected_sql: SELECT 1
            tags: join
        """, name="bad2.yaml")
    assert "tags" in message and "list of strings" in message


def test_db_block_is_validated(tmp_path):
    assert "db.type" in _load_bad(tmp_path, """
        name: mini
        db: {type: oracle, path: data/x.db}
        cases:
          - id: c1
            question: How many?
            match: scalar
            expected_sql: SELECT 1
        """)
    assert "db.path" in _load_bad(tmp_path, """
        name: mini
        db: {type: sqlite}
        cases:
          - id: c1
            question: How many?
            match: scalar
            expected_sql: SELECT 1
        """, name="bad3.yaml")


def test_empty_case_list_is_rejected(tmp_path):
    assert "non-empty list" in _load_bad(tmp_path, """
        name: mini
        db: {type: sqlite, path: data/chinook.db}
        cases: []
        """)


def test_invalid_yaml_names_the_file(tmp_path):
    assert "valid YAML" in _load_bad(tmp_path, """
        name: mini
        db: {type: sqlite, path: x
        """)


def test_missing_file_is_a_value_error(tmp_path):
    with pytest.raises(ValueError) as error:
        load_dataset(tmp_path / "nope.yaml")
    assert "nope.yaml" in str(error.value)


def test_load_datasets_accepts_a_directory_and_rejects_duplicate_names(tmp_path):
    write_dataset(tmp_path, name="one")
    datasets = load_datasets(tmp_path)
    assert [d.name for d in datasets] == ["one"]

    write_dataset(tmp_path, name="two")
    (tmp_path / "two.yaml").write_text(
        (tmp_path / "two.yaml").read_text(encoding="utf-8").replace("name: two", "name: one"),
        encoding="utf-8")
    with pytest.raises(ValueError) as error:
        load_datasets(tmp_path)
    assert "already used by" in str(error.value)


def test_select_filters_by_tag_ids_and_limit(tmp_path):
    dataset = load_dataset(write_dataset(tmp_path))
    assert [c.id for c in dataset.select(tags=["refusal"])] == ["t-refuse"]
    assert [c.id for c in dataset.select(case_ids=["t-count", "t-rows"])] == ["t-count", "t-rows"]
    assert len(dataset.select(limit=2)) == 2
    assert dataset.select(tags=["nothing-has-this-tag"]) == ()


def test_resolved_db_path_is_absolute(tmp_path):
    dataset = load_dataset(write_dataset(tmp_path))
    assert dataset.resolved_db_path().endswith("tiny.db")
