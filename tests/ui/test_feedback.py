"""Thumbs up/down under an assistant answer (streamlit_app/components/chat.py)."""
from unittest.mock import MagicMock

import pytest
from streamlit.testing.v1 import AppTest

QUERY_ID = "q-123"


@pytest.fixture
def memory():
    """A fake query memory service installed through agents/services.py."""
    from agents.services import reset_services_for_tests, use_memory_service

    service = MagicMock()
    service.record_feedback.return_value = None
    use_memory_service(service)
    yield service
    reset_services_for_tests()


def _script():
    """The app under test: one answer, rendered by the feedback component."""
    import streamlit as st

    from components.chat import render_feedback

    render_feedback(st.session_state["state"], msg_key="msg_0")


def _run(state, **session):
    at = AppTest.from_function(_script, default_timeout=30)
    at.session_state["state"] = state
    at.session_state["tenant_id"] = session.pop("tenant_id", "tenant-1")
    for key, value in session.items():
        at.session_state[key] = value
    return at.run()


def _answer(**overrides):
    state = {"query_id": QUERY_ID, "final_answer": "275 artists.",
             "generated_sql": "SELECT COUNT(*) FROM Artist",
             "relevant_tables": ["Artist"]}
    state.update(overrides)
    return state


# -- when the buttons appear --------------------------------------------------

def test_no_buttons_without_a_query_id(memory):
    at = _run(_answer(query_id=None))
    assert len(at.button) == 0
    at = _run({"final_answer": "no query id at all"})
    assert len(at.button) == 0
    assert memory.record_feedback.call_count == 0


def test_buttons_appear_with_a_query_id(memory):
    at = _run(_answer())
    labels = [button.label for button in at.button]
    assert labels == ["Helpful", "Not helpful"]


# -- up vote ------------------------------------------------------------------

def test_up_vote_calls_the_service_once(memory):
    at = _run(_answer())
    at.button[0].click().run()
    memory.record_feedback.assert_called_once_with(
        "tenant-1", QUERY_ID, rating="up", comment=None, corrected_sql=None)
    assert any("feedback recorded" in element.value for element in at.success)
    assert at.session_state["feedback_given"] == {QUERY_ID: "up"}


def test_one_vote_per_answer(memory):
    at = _run(_answer(), feedback_given={QUERY_ID: "up"})
    assert len(at.button) == 0
    assert "feedback recorded" in at.caption[0].value
    assert "helpful" in at.caption[0].value
    assert memory.record_feedback.call_count == 0


# -- down vote ----------------------------------------------------------------

def test_down_vote_asks_for_a_comment_and_corrected_sql(memory):
    at = _run(_answer())
    at.button[1].click().run()
    assert memory.record_feedback.call_count == 0, "the down vote is not sent yet"
    assert len(at.text_area) == 2
    # The generated SQL is offered as the starting point for the correction.
    assert at.text_area[1].value == "SELECT COUNT(*) FROM Artist"

    at.text_area[0].set_value("it counted albums, not artists").run()
    at.text_area[1].set_value("SELECT COUNT(*) FROM Artist WHERE 1=1").run()
    at.button[2].click().run()
    memory.record_feedback.assert_called_once_with(
        "tenant-1", QUERY_ID, rating="down",
        comment="it counted albums, not artists",
        corrected_sql="SELECT COUNT(*) FROM Artist WHERE 1=1")
    assert at.session_state["feedback_given"] == {QUERY_ID: "down"}


def test_down_vote_without_a_comment_sends_none(memory):
    at = _run(_answer(generated_sql=None))
    at.button[1].click().run()
    at.button[2].click().run()
    memory.record_feedback.assert_called_once_with(
        "tenant-1", QUERY_ID, rating="down", comment=None, corrected_sql=None)


# -- errors -------------------------------------------------------------------

def test_unsafe_correction_is_reported_and_not_recorded(memory):
    memory.record_feedback.side_effect = ValueError("DELETE is not allowed")
    at = _run(_answer())
    at.button[1].click().run()
    at.text_area[1].set_value("DELETE FROM Artist").run()
    at.button[2].click().run()
    assert at.error, "the rejection must be visible in the page"
    message = at.error[0].value
    assert "rejected as unsafe" in message and "DELETE is not allowed" in message
    assert "feedback_given" not in at.session_state or not at.session_state["feedback_given"]
    assert not at.exception


def test_unknown_query_id_is_reported(memory):
    memory.record_feedback.side_effect = LookupError("query not found")
    at = _run(_answer())
    at.button[0].click().run()
    assert "no longer in the query log" in at.error[0].value
    assert not at.exception


def test_a_broken_service_does_not_break_the_page(memory):
    memory.record_feedback.side_effect = RuntimeError("database is gone")
    at = _run(_answer())
    at.button[0].click().run()
    assert "Could not save your feedback" in at.error[0].value
    assert not at.exception
    # The database error itself is not shown to the visitor.
    assert "database is gone" not in at.error[0].value


def test_without_a_memory_service_the_buttons_say_so():
    from agents.services import reset_services_for_tests, use_memory_service

    use_memory_service(None)
    try:
        at = _run(_answer())
        at.button[0].click().run()
        assert "not configured" in at.warning[0].value
        assert not at.exception
    finally:
        reset_services_for_tests()
