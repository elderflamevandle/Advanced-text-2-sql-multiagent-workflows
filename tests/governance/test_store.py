"""PolicyStore: round trip, updates, assignments and tenant isolation."""
from __future__ import annotations

import pytest

from governance import DEFAULT_ROLE_NAME, make_role
from governance.store import RoleNotFound


def test_role_round_trip(policy_store):
    created = policy_store.set_role("t1", "analyst", can_query=True,
                                    allowed_tables=["Patients", "visits"],
                                    denied_columns=["Patients.SSN", "dob"])
    loaded = policy_store.get_role("t1", "analyst")
    assert loaded == created
    assert loaded.allowed_tables == ("patients", "visits")
    assert loaded.denied_columns == ("dob", "patients.ssn")
    assert loaded.can_query is True


def test_set_role_replaces_an_existing_role(policy_store):
    policy_store.set_role("t1", "analyst", allowed_tables=["patients"])
    policy_store.set_role("t1", "analyst", can_query=False, allowed_tables=["visits"])
    role = policy_store.get_role("t1", "analyst")
    assert role.can_query is False
    assert role.allowed_tables == ("visits",)
    assert [r.name for r in policy_store.list_roles("t1")] == ["analyst"]


def test_unknown_role_is_none(policy_store):
    assert policy_store.get_role("t1", "nobody") is None


def test_assignment_and_role_for(policy_store):
    policy_store.set_role("t1", "analyst", denied_columns=["patients.ssn"])
    policy_store.assign("t1", "key:abc", "analyst")
    role = policy_store.role_for("t1", "key:abc")
    assert role is not None and role.name == "analyst"
    assert policy_store.list_assignments("t1") == [("key:abc", "analyst")]


def test_assignment_is_replaced_not_duplicated(policy_store):
    policy_store.set_role("t1", "a")
    policy_store.set_role("t1", "b")
    policy_store.assign("t1", "key:abc", "a")
    policy_store.assign("t1", "key:abc", "b")
    assert policy_store.list_assignments("t1") == [("key:abc", "b")]


def test_assign_to_an_unknown_role_is_refused(policy_store):
    with pytest.raises(RoleNotFound):
        policy_store.assign("t1", "key:abc", "ghost")


def test_effective_role_falls_back_to_the_permissive_default(policy_store):
    role = policy_store.effective_role("t1", "key:unknown")
    assert role.name == DEFAULT_ROLE_NAME
    assert role.can_query is True
    assert role.allowed_tables == () and role.denied_columns == ()


def test_delete_role_removes_its_assignments(policy_store):
    policy_store.set_role("t1", "analyst")
    policy_store.assign("t1", "key:abc", "analyst")
    assert policy_store.delete_role("t1", "analyst") is True
    assert policy_store.get_role("t1", "analyst") is None
    assert policy_store.list_assignments("t1") == []
    assert policy_store.delete_role("t1", "analyst") is False


def test_unassign(policy_store):
    policy_store.set_role("t1", "analyst")
    policy_store.assign("t1", "key:abc", "analyst")
    assert policy_store.unassign("t1", "key:abc") is True
    assert policy_store.unassign("t1", "key:abc") is False
    assert policy_store.role_for("t1", "key:abc") is None


def test_tenant_isolation_of_roles_and_assignments(policy_store):
    policy_store.set_role("t1", "analyst", denied_columns=["patients.ssn"])
    policy_store.set_role("t2", "analyst", denied_columns=["staff.salary"])
    policy_store.assign("t1", "key:shared", "analyst")

    assert policy_store.get_role("t1", "analyst").denied_columns == ("patients.ssn",)
    assert policy_store.get_role("t2", "analyst").denied_columns == ("staff.salary",)
    # The same subject name in another tenant has no role at all.
    assert policy_store.role_for("t2", "key:shared") is None
    assert policy_store.list_assignments("t2") == []
    assert policy_store.get_role("t3", "analyst") is None
    assert policy_store.list_roles("t3") == []


def test_deleting_one_tenant_role_leaves_the_other(policy_store):
    policy_store.set_role("t1", "analyst")
    policy_store.set_role("t2", "analyst")
    policy_store.assign("t2", "key:x", "analyst")
    policy_store.delete_role("t1", "analyst")
    assert policy_store.get_role("t2", "analyst") is not None
    assert policy_store.list_assignments("t2") == [("key:x", "analyst")]


def test_find_subject_returns_the_first_match_in_order(policy_store):
    policy_store.set_role("t1", "analyst")
    policy_store.set_role("t2", "readers")
    policy_store.assign("t2", "group:data", "readers")
    assert policy_store.find_subject(["sub:nobody", "group:data"]) == ("t2", "readers")
    assert policy_store.find_subject(["sub:nobody"]) is None


def test_role_names_and_tables_are_normalised(policy_store):
    role = policy_store.set_role("t1", "analyst",
                                 allowed_tables=["  SALES.Patients ", "patients", ""],
                                 denied_columns=["Main.Patients.SSN", "  "])
    assert role.allowed_tables == ("patients",)
    assert role.denied_columns == ("patients.ssn",)


def test_make_role_is_frozen():
    role = make_role("r")
    with pytest.raises(Exception):
        role.name = "other"
