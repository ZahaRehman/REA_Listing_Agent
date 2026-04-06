"""
Tests for final_pipeline/runner_utils.py

Covers:
  Property 4  — _map_structural_status totality
  Property 5  — _map_sanity_status totality and FIX rule
  Property 6  — _build_ui_sanity_response key completeness
  Property 11 — pre_validate_listing rejects rentals and restricted countries
"""
from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

try:
    from runner_utils import (
        RENTAL_CHANNELS,
        RENTAL_ROOT_TAGS,
        RESTRICTED_COUNTRIES,
        _build_ui_sanity_response,
        _build_warning_sanity_response,
        _map_sanity_status,
        _map_structural_status,
        pre_validate_listing,
    )
except ImportError:
    from final_pipeline.runner_utils import (
        RENTAL_CHANNELS,
        RENTAL_ROOT_TAGS,
        RESTRICTED_COUNTRIES,
        _build_ui_sanity_response,
        _build_warning_sanity_response,
        _map_sanity_status,
        _map_structural_status,
        pre_validate_listing,
    )

# ---------------------------------------------------------------------------
# Property 4: _map_structural_status totality
# Feature: final-pipeline, Property 4: structural_validation_status mapping is total and correct
# Validates: Requirements 5.1
# ---------------------------------------------------------------------------

@given(passed=st.booleans())
@settings(max_examples=100)
def test_map_structural_status_totality(passed):
    """
    # Feature: final-pipeline, Property 4: structural_validation_status mapping is total and correct
    For any bool, _map_structural_status returns exactly 'pass' or 'fail'.
    """
    result = _map_structural_status(passed)
    assert result in ("pass", "fail")
    assert result == "pass" if passed else result == "fail"


# ---------------------------------------------------------------------------
# Property 5: _map_sanity_status totality and FIX rule
# Feature: final-pipeline, Property 5: sanity_check_status mapping is total and correct
# Validates: Requirements 5.2
# ---------------------------------------------------------------------------

_SANITY_STATUSES = st.sampled_from(["PASS", "FAIL", "check_extraction", "UNKNOWN"])
_CHECK_REQUIRED = st.booleans()


@given(status=_SANITY_STATUSES, check_required=_CHECK_REQUIRED)
@settings(max_examples=100)
def test_map_sanity_status_totality_and_fix_rule(status, check_required):
    """
    # Feature: final-pipeline, Property 5: sanity_check_status mapping is total and correct
    For any status/check_required combo, result is in {PASS, FAIL, FIX}.
    Must return FIX when check_required=True or status='check_extraction'.
    """
    sanity = {"status": status, "check_required": check_required}
    result = _map_sanity_status(sanity)
    assert result in ("PASS", "FAIL", "FIX")
    if check_required or status == "check_extraction":
        assert result == "FIX", f"Expected FIX for check_required={check_required} status={status}"


# ---------------------------------------------------------------------------
# Property 6: _build_ui_sanity_response key completeness
# Feature: final-pipeline, Property 6: sanity_check_response always contains required keys
# Validates: Requirements 5.3
# ---------------------------------------------------------------------------

_SANITY_DICT = st.fixed_dictionaries({
    "status": st.sampled_from(["PASS", "FAIL", "check_extraction"]),
    "check_required": st.booleans(),
    "price_direction": st.sampled_from(["high", "low", "none"]),
    "extraction_status": st.sampled_from(["correct", "incorrect", "unknown"]),
    "rationale": st.text(max_size=200),
    "reasonableness": st.text(max_size=100),
    "suggested_fixes": st.lists(st.text(max_size=50), max_size=3),
})


@given(sanity=_SANITY_DICT, mapped_status=st.sampled_from(["PASS", "FAIL", "FIX"]))
@settings(max_examples=100)
def test_build_ui_sanity_response_key_completeness(sanity, mapped_status):
    """
    # Feature: final-pipeline, Property 6: sanity_check_response always contains required keys
    For any sanity dict and mapped_status, the response must contain all required keys.
    """
    result = _build_ui_sanity_response(sanity, mapped_status)
    assert "overall_status" in result
    assert "suggested_fixes" in result
    assert "pricing_check" in result
    assert "summary" in result
    summary = result["summary"]
    assert "overall_rationale" in summary
    assert "all_warnings" in summary
    assert "all_failures" in summary


def test_build_warning_sanity_response_shape():
    """_build_warning_sanity_response must return FIX status with warning in all_warnings."""
    result = _build_warning_sanity_response("Withdrawn")
    assert result["overall_status"] == "FIX"
    assert "Withdrawn" in result["summary"]["all_warnings"][0]
    assert result["pricing_check"] is None


# ---------------------------------------------------------------------------
# Property 11: pre_validate_listing rejects rentals and restricted countries
# Feature: final-pipeline, Property 11: Pre-validation rejects rentals and restricted countries
# Validates: Requirements 15.1, 15.2, 15.4
# ---------------------------------------------------------------------------

def _make_listing_xml(root_tag="listing", channel="", country="AU", city="Sydney") -> str:
    channel_el = f"<listing-channel>{channel}</listing-channel>" if channel else ""
    country_el = f"<country>{country}</country>" if country else ""
    city_el = f"<city>{city}</city>" if city else ""
    return (
        f'<{root_tag}>'
        f'<property-address>{country_el}{city_el}</property-address>'
        f'{channel_el}'
        f'</{root_tag}>'
    )


@given(root_tag=st.sampled_from(list(RENTAL_ROOT_TAGS)))
@settings(max_examples=100)
def test_pre_validate_rejects_rental_root_tags(root_tag):
    """
    # Feature: final-pipeline, Property 11: Pre-validation rejects rentals and restricted countries
    Any listing with a rental root tag must be rejected.
    """
    xml = f"<{root_tag}><city>Sydney</city></{root_tag}>"
    should_reject, reason = pre_validate_listing(xml)
    assert should_reject is True
    assert reason != ""


@given(channel=st.sampled_from(list(RENTAL_CHANNELS)))
@settings(max_examples=100)
def test_pre_validate_rejects_rental_channels(channel):
    """Listings with rental channel values must be rejected."""
    xml = _make_listing_xml(channel=channel, country="AU")
    should_reject, reason = pre_validate_listing(xml)
    assert should_reject is True


@given(iso=st.sampled_from(list(RESTRICTED_COUNTRIES.keys())))
@settings(max_examples=100)
def test_pre_validate_rejects_restricted_country_iso(iso):
    """Listings with restricted country ISO codes must be rejected."""
    xml = _make_listing_xml(country=iso, city="SomeCity")
    should_reject, reason = pre_validate_listing(xml)
    assert should_reject is True
    assert reason != ""


@given(name=st.sampled_from(list(RESTRICTED_COUNTRIES.values())))
@settings(max_examples=100)
def test_pre_validate_rejects_restricted_country_full_name(name):
    """Listings with restricted country full names in address fields must be rejected."""
    xml = _make_listing_xml(country=name, city="SomeCity")
    should_reject, reason = pre_validate_listing(xml)
    assert should_reject is True


def test_pre_validate_passes_valid_listing():
    """A normal listing from a non-restricted country must pass pre-validation."""
    xml = _make_listing_xml(root_tag="listing", channel="Sale", country="AU", city="Sydney")
    should_reject, reason = pre_validate_listing(xml)
    assert should_reject is False
    assert reason == ""


def test_pre_validate_rejects_empty_xml():
    """Empty XML must be rejected."""
    should_reject, reason = pre_validate_listing("")
    assert should_reject is True


def test_pre_validate_rejects_malformed_xml():
    """Malformed XML must be rejected."""
    should_reject, reason = pre_validate_listing("<listing><unclosed>")
    assert should_reject is True


# ---------------------------------------------------------------------------
# Task 2.1: Unit test for _build_job agent merging
# Feature: listing-details-fix
# Validates: Requirements 2.1
# ---------------------------------------------------------------------------

try:
    from runner_utils import _build_job
except ImportError:
    from final_pipeline.runner_utils import _build_job


class _MockListing:
    """Minimal stub for a Listing object used in _build_job."""
    def __init__(self, agents_and_contact_preference=None):
        self.agents_and_contact_preference = agents_and_contact_preference


def test_build_job_merges_agents_into_agency():
    """
    _build_job must merge agents and contact_preference from listing_obj into the agency dict copy.
    The original agency dict must not be mutated.
    Validates: Requirements 2.1
    """
    agency = {"id": "agency-uuid", "name": "Test Agency", "email": "test@agency.com"}
    agents = [{"first_name": "Alice", "last_name": "Smith", "email": "alice@agency.com", "phone": "0400000001"}]
    listing_obj = _MockListing(agents_and_contact_preference={"agents": agents, "contact_preference": "append"})

    job = _build_job(
        agency_id="agency-uuid",
        agency=agency,
        listing_id="PROP-001",
        sess_id="sess-001",
        raw_content="<listing/>",
        listing_obj=listing_obj,
        is_new=True,
        matched=None,
    )

    # agency_profile in job must contain agents and contact_preference
    assert "agents" in job["agency"], "agency dict in job must contain 'agents' key"
    assert "contact_preference" in job["agency"], "agency dict in job must contain 'contact_preference' key"
    assert job["agency"]["agents"] == agents
    assert job["agency"]["contact_preference"] == "append"

    # Original agency dict must not be mutated
    assert "agents" not in agency
    assert "contact_preference" not in agency

    # Other agency fields must be preserved
    assert job["agency"]["id"] == "agency-uuid"
    assert job["agency"]["name"] == "Test Agency"


def test_build_job_defaults_when_no_agents():
    """
    When listing_obj has no agents_and_contact_preference, _build_job must default to
    agents=[] and contact_preference="append".
    Validates: Requirements 2.1
    """
    agency = {"id": "agency-uuid", "name": "Test Agency"}
    listing_obj = _MockListing(agents_and_contact_preference=None)

    job = _build_job(
        agency_id="agency-uuid",
        agency=agency,
        listing_id="PROP-002",
        sess_id="sess-002",
        raw_content="<listing/>",
        listing_obj=listing_obj,
        is_new=True,
        matched=None,
    )

    assert job["agency"]["agents"] == []
    assert job["agency"]["contact_preference"] == "append"


def test_build_job_override_contact_preference():
    """
    When contact_preference is "override", it must flow through to agency_profile.
    Validates: Requirements 2.1
    """
    agency = {"id": "agency-uuid", "name": "Test Agency"}
    agents = [{"first_name": "Bob", "last_name": "Jones", "email": "bob@agency.com", "phone": "0400000002"}]
    listing_obj = _MockListing(agents_and_contact_preference={"agents": agents, "contact_preference": "override"})

    job = _build_job(
        agency_id="agency-uuid",
        agency=agency,
        listing_id="PROP-003",
        sess_id="sess-003",
        raw_content="<listing/>",
        listing_obj=listing_obj,
        is_new=False,
        matched={"id": "db-uuid", "entry_timestamp": "2024-01-01T00:00:00Z"},
    )

    assert job["agency"]["contact_preference"] == "override"
    assert job["agency"]["agents"] == agents
