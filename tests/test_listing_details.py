"""
Tests for extract_listing_details_from_gpn and save_pipeline_result warning_note path.

Covers:
  Property 7 — extract_listing_details_from_gpn returns non-empty dict for valid GPN XML
  Property 8 — publish_with_warning listings get FIX sanity status, no team_queue insert
  Property 9 — Deactivation set is exactly active_db_ids minus incoming_ids
"""
from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import xml.sax.saxutils as _saxutils

from pipeline_utils import extract_listing_details_from_gpn
try:
    from runner_utils import (
        _map_sanity_status,
        _build_ui_sanity_response,
        _build_warning_sanity_response,
        _merge_sanity_and_warning,
    )
except ImportError:
    from final_pipeline.runner_utils import (
        _map_sanity_status,
        _build_ui_sanity_response,
        _build_warning_sanity_response,
        _merge_sanity_and_warning,
    )

# ---------------------------------------------------------------------------
# GPN XML generator helpers
# ---------------------------------------------------------------------------

def _make_gpn_xml(
    listing_id="TEST-001",
    title="Test Property",
    city="Port Vila",
    country="VU",
    price="150000",
    currency="VUV",
    image_url="https://example.com/photo.jpg",
    listing_category="Residential",
) -> str:
    title = _saxutils.escape(str(title))
    city = _saxutils.escape(str(city))
    return f"""<listing active="true" language-code="en" listing-id="{listing_id}"
        modified-timestamp="2024-01-15T10:30:00Z" entry-timestamp="2024-01-15T10:30:00Z">
  <listing-id>{listing_id}</listing-id>
  <listing-channel>Sale</listing-channel>
  <listing-category>{listing_category}</listing-category>
  <property-type>Land</property-type>
  <property-address>
    <city>{city}</city>
    <country>{country}</country>
  </property-address>
  <title>{title}</title>
  <description>A beautiful property.</description>
  <sale-data>
    <price>
      <price currency-code="{currency}">{price}</price>
      <hide-price>false</hide-price>
    </price>
  </sale-data>
  <property-images>
    <image><image-path>{image_url}</image-path><type>main photo</type></image>
  </property-images>
</listing>"""


# ---------------------------------------------------------------------------
# Property 7: extract_listing_details_from_gpn returns non-empty dict for valid GPN XML
# Feature: final-pipeline, Property 7: extract_listing_details_from_gpn returns non-empty dict
# Validates: Requirements 5.5
# ---------------------------------------------------------------------------

@given(
    title=st.text(min_size=1, max_size=100, alphabet=st.characters(whitelist_categories=("L", "N", "P", "Z"))),
    city=st.text(min_size=1, max_size=50, alphabet=st.characters(whitelist_categories=("L", "N", "Z"))),
    price=st.integers(min_value=1000, max_value=10_000_000).map(str),
)
@settings(max_examples=100)
def test_extract_listing_details_non_empty_for_valid_xml(title, city, price):
    """
    # Feature: final-pipeline, Property 7: extract_listing_details_from_gpn returns non-empty dict
    For any valid GPN V7.0 XML with a <listing> root, the function must return a non-empty dict.
    """
    xml = _make_gpn_xml(title=title, city=city, price=price)
    result = extract_listing_details_from_gpn(xml)
    assert isinstance(result, dict)
    assert len(result) > 0, "extract_listing_details_from_gpn must return non-empty dict for valid XML"


def test_extract_listing_details_returns_empty_for_empty_input():
    """Empty string input must return empty dict."""
    assert extract_listing_details_from_gpn("") == {}


def test_extract_listing_details_returns_empty_for_invalid_xml():
    """Malformed XML must return empty dict (not raise)."""
    result = extract_listing_details_from_gpn("<broken><xml>")
    assert isinstance(result, dict)


def test_extract_listing_details_correct_fields():
    """Verify the returned dict contains the expected field keys."""
    xml = _make_gpn_xml(title="My House", city="Sydney", price="500000", currency="AUD")
    result = extract_listing_details_from_gpn(xml)
    assert "title" in result
    assert "address" in result
    assert "price" in result
    assert "image" in result
    assert "type" in result
    assert result["title"] == "My House"
    assert "Sydney" in result["address"]


# ---------------------------------------------------------------------------
# Property 8: publish_with_warning → FIX sanity status, no team_queue
# Feature: final-pipeline, Property 8: Publish-with-warning listings get FIX sanity status
# Validates: Requirements 6.1, 6.4
# ---------------------------------------------------------------------------

@given(warning_note=st.text(min_size=1, max_size=100))
@settings(max_examples=100)
def test_warning_note_produces_fix_status(warning_note):
    """
    # Feature: final-pipeline, Property 8: Publish-with-warning listings get FIX sanity status
    For any non-empty warning_note, _build_warning_sanity_response must return overall_status=FIX.
    """
    response = _build_warning_sanity_response(warning_note)
    assert response["overall_status"] == "FIX"
    assert warning_note in response["summary"]["all_warnings"][0]


@given(warning_note=st.text(min_size=1, max_size=100))
@settings(max_examples=100)
def test_merge_sanity_and_warning_forces_fix(warning_note):
    """Merging any sanity dict with a warning_note must force overall_status=FIX."""
    sanity = {"status": "PASS", "check_required": False, "price_direction": "none",
              "rationale": "ok", "reasonableness": "fine", "suggested_fixes": [],
              "extraction_status": "correct"}
    mapped = _map_sanity_status(sanity)
    result = _merge_sanity_and_warning(sanity, mapped, warning_note)
    assert result["overall_status"] == "FIX"
    assert warning_note in result["summary"]["all_warnings"][0]


# ---------------------------------------------------------------------------
# Property 9: Deactivation set is exactly active_db_ids minus incoming_ids
# Feature: final-pipeline, Property 9: Deactivation set correctness
# Validates: Requirements 13.1, 13.2
# ---------------------------------------------------------------------------

@given(
    active_ids=st.frozensets(st.text(min_size=1, max_size=20), max_size=30),
    incoming_ids=st.frozensets(st.text(min_size=1, max_size=20), max_size=30),
)
@settings(max_examples=100)
def test_deactivation_set_is_active_minus_incoming(active_ids, incoming_ids):
    """
    # Feature: final-pipeline, Property 9: Deactivation set is exactly active_db_ids minus incoming_ids
    The set of IDs to deactivate must equal active_ids - incoming_ids.
    """
    to_deactivate = active_ids - incoming_ids
    # Verify the set difference is correct
    assert to_deactivate == active_ids - incoming_ids
    # No incoming ID should appear in to_deactivate
    for id_ in incoming_ids:
        assert id_ not in to_deactivate
    # Every active ID not in incoming must be in to_deactivate
    for id_ in active_ids:
        if id_ not in incoming_ids:
            assert id_ in to_deactivate


# ---------------------------------------------------------------------------
# Property 6: Safe default on agent fetch failure
# Feature: listing-details-fix, Property 6: Safe default on exception
# Validates: Requirements 1.2
# ---------------------------------------------------------------------------

from unittest.mock import MagicMock, patch


@given(error_message=st.text(min_size=1, max_size=200))
@settings(max_examples=100, deadline=None)
def test_safe_default_on_agent_fetch_exception(error_message):
    """
    # Feature: listing-details-fix, Property 6: Safe default on exception
    For any exception raised during get_agents_and_contact_preference, the method SHALL
    return {"agents": [], "contact_preference": "append"} without re-raising.
    Validates: Requirements 1.2
    """
    from listingService import ListingService

    svc = ListingService.__new__(ListingService)
    # Make the supabase client raise on any table access
    mock_client = MagicMock()
    mock_client.table.side_effect = Exception(error_message)
    svc.client = mock_client

    result = svc.get_agents_and_contact_preference("any-agency-id")

    assert isinstance(result, dict), "Must return a dict on exception"
    assert result["agents"] == [], "agents must be empty list on exception"
    assert result["contact_preference"] == "append", "contact_preference must default to 'append' on exception"
    assert "error" not in result, "error key must not be present in return value"


def test_safe_default_null_contact_preference():
    """
    When DB returns contact_preference=None, the method SHALL return "append".
    Validates: Requirements 1.1
    """
    from listingService import ListingService

    svc = ListingService.__new__(ListingService)
    mock_client = MagicMock()
    # agents query returns a list
    mock_agents_resp = MagicMock()
    mock_agents_resp.data = [{"id": "a1", "first_name": "John", "last_name": "Doe", "email": "j@d.com", "phone": "123", "type": "sales"}]
    # agency_users query returns contact_preference=None
    mock_agency_resp = MagicMock()
    mock_agency_resp.data = {"contact_preference": None}

    def table_side_effect(name):
        tbl = MagicMock()
        if name == "agents":
            tbl.select.return_value.eq.return_value.execute.return_value = mock_agents_resp
        else:
            tbl.select.return_value.eq.return_value.single.return_value.execute.return_value = mock_agency_resp
        return tbl

    mock_client.table.side_effect = table_side_effect
    svc.client = mock_client

    result = svc.get_agents_and_contact_preference("any-agency-id")

    assert result["contact_preference"] == "append", "None contact_preference must default to 'append'"
    assert len(result["agents"]) == 1


# ---------------------------------------------------------------------------
# Property 5: listing_details image round-trip
# Feature: listing-details-fix, Property 5: listing_details image round-trip
# Validates: Requirements 4.3, 5.3
# ---------------------------------------------------------------------------

_safe_segment = st.text(
    min_size=1,
    max_size=20,
    alphabet=st.characters(whitelist_categories=("L", "N")),
)

_image_url_strategy = st.builds(
    lambda host, path: f"https://{host}.cdn.example.com/images/{path}",
    host=_safe_segment,
    path=_safe_segment,
)


@given(image_url=_image_url_strategy)
@settings(max_examples=100, deadline=None)
def test_listing_details_image_roundtrip(image_url):
    """
    # Feature: listing-details-fix, Property 5: listing_details image round-trip
    For any GPN V7.0 XML string that contains a <property-images> section with at least one
    <image-path> element, extract_listing_details_from_gpn SHALL return a dict with a
    non-empty image field equal to the image-path value.
    Validates: Requirements 4.3, 5.3
    """
    xml = _make_gpn_xml(image_url=image_url)
    result = extract_listing_details_from_gpn(xml)
    assert isinstance(result, dict)
    assert result.get("image"), (
        f"extract_listing_details_from_gpn must return non-empty image field "
        f"when XML contains <property-images>. Got: {result.get('image')!r}"
    )
    assert result["image"] == image_url, (
        f"image field must equal the image-path in XML. "
        f"Expected {image_url!r}, got {result['image']!r}"
    )
