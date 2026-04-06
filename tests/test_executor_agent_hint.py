"""
Tests for _format_agent_hint in agentic_pipeline/nodes/executor.py

Covers:
  Property 1 — Agent hint inclusion: all agent names/emails appear in hint string
  Property 2 — Contact preference routing: OVERRIDE/APPEND word appears correctly
"""
from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from agentic_pipeline.nodes.executor import _format_agent_hint

# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------

_name_text = st.text(min_size=1, max_size=30, alphabet=st.characters(whitelist_categories=("L", "N", "Z")))
_email_text = st.text(min_size=1, max_size=50, alphabet=st.characters(whitelist_categories=("L", "N", "P")))
_phone_text = st.text(min_size=0, max_size=20, alphabet=st.characters(whitelist_categories=("N", "P")))

_agent_strategy = st.fixed_dictionaries({
    "first_name": _name_text,
    "last_name": _name_text,
    "email": _email_text,
    "phone": _phone_text,
})

_agents_list = st.lists(_agent_strategy, min_size=1, max_size=10)


# ---------------------------------------------------------------------------
# Property 1: Agent hint inclusion
# Feature: listing-details-fix, Property 1: Agent hint inclusion
# Validates: Requirements 3.1
# ---------------------------------------------------------------------------

@given(agents=_agents_list)
@settings(max_examples=100, deadline=None)
def test_agent_hint_contains_all_agents(agents):
    """
    # Feature: listing-details-fix, Property 1: Agent hint inclusion
    For any non-empty agents list in agency_profile, the hint string SHALL contain
    the first_name or email of every agent in the list.
    Validates: Requirements 3.1
    """
    agency_profile = {"agents": agents, "contact_preference": "append"}
    hint = _format_agent_hint(agency_profile)

    assert hint, "Hint must be non-empty when agents list is non-empty"
    for agent in agents:
        first = agent.get("first_name", "")
        email = agent.get("email", "")
        # At least one of first_name or email must appear in the hint
        assert first in hint or email in hint, (
            f"Agent first_name='{first}' or email='{email}' not found in hint"
        )


# ---------------------------------------------------------------------------
# Property 2: Contact preference routing
# Feature: listing-details-fix, Property 2: Contact preference routing
# Validates: Requirements 3.3, 3.4
# ---------------------------------------------------------------------------

@given(agents=_agents_list)
@settings(max_examples=100, deadline=None)
def test_contact_preference_override_contains_override_word(agents):
    """
    # Feature: listing-details-fix, Property 2: Contact preference routing
    For any agency_profile with contact_preference="override", the hint SHALL contain "OVERRIDE".
    Validates: Requirements 3.3
    """
    agency_profile = {"agents": agents, "contact_preference": "override"}
    hint = _format_agent_hint(agency_profile)
    assert "OVERRIDE" in hint, f"Expected 'OVERRIDE' in hint for contact_preference='override'"


@given(
    agents=_agents_list,
    contact_pref=st.one_of(st.just("append"), st.just(None), st.just(""), st.just("unknown")),
)
@settings(max_examples=100, deadline=None)
def test_contact_preference_append_or_absent_contains_append_word(agents, contact_pref):
    """
    # Feature: listing-details-fix, Property 2: Contact preference routing
    For any agency_profile with contact_preference="append" or absent, the hint SHALL contain "APPEND".
    Validates: Requirements 3.4
    """
    agency_profile = {"agents": agents}
    if contact_pref is not None:
        agency_profile["contact_preference"] = contact_pref

    hint = _format_agent_hint(agency_profile)
    assert "APPEND" in hint, (
        f"Expected 'APPEND' in hint for contact_preference={contact_pref!r}"
    )


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------

def test_agent_hint_empty_agents_uses_fallback_contact():
    """When agents list is empty, fallback to agency contact details."""
    agency_profile = {
        "agents": [],
        "contact_name": "Jane Doe",
        "email": "jane@agency.com",
        "phone_number": "0400000001",
    }
    hint = _format_agent_hint(agency_profile)
    assert "Jane Doe" in hint
    assert "jane@agency.com" in hint


def test_agent_hint_none_profile_returns_empty():
    """None agency_profile must return empty string without raising."""
    hint = _format_agent_hint(None)
    assert hint == ""


def test_agent_hint_empty_profile_returns_empty():
    """Empty agency_profile with no contact info must return empty string."""
    hint = _format_agent_hint({})
    assert hint == ""
