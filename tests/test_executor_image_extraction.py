"""
Tests for extract_images_from_xml in agentic_pipeline/nodes/executor.py

Covers:
  Property 3 — Extensionless image URL extraction
  Property 4 — Main photo assignment
"""
from __future__ import annotations

import xml.sax.saxutils as _saxutils

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from agentic_pipeline.nodes.executor import extract_images_from_xml

# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------

# Safe URL path segments: letters + digits only (no XML-special chars)
_safe_segment = st.text(
    min_size=1,
    max_size=20,
    alphabet=st.characters(whitelist_categories=("L", "N")),
)

# Extensionless CDN URLs — no file extension at the end
_extensionless_url = st.builds(
    lambda host, path: f"https://{host}.cdn.example.com/images/{path}",
    host=_safe_segment,
    path=_safe_segment,
)

# URLs with recognised image extensions
_extension_url = st.builds(
    lambda host, path, ext: f"https://{host}.example.com/{path}.{ext}",
    host=_safe_segment,
    path=_safe_segment,
    ext=st.sampled_from(["jpg", "jpeg", "png", "gif", "webp"]),
)

# Non-floor-plan image URLs (mix of extension and extensionless)
_image_url = st.one_of(_extensionless_url, _extension_url)

# Known image container tags (pick ones that our extractor checks)
_container_tag = st.sampled_from([
    "property-images",
    "images",
    "gallery",
])

# Known image URL child tags
_url_child_tag = st.sampled_from([
    "image-path",
    "url",
    "src",
])


def _make_container_xml(container_tag: str, url_child_tag: str, url: str) -> str:
    """Build minimal XML with a single extensionless CDN URL inside a known image container."""
    return (
        f"<listing>"
        f"<{container_tag}>"
        f"<image><{url_child_tag}>{url}</{url_child_tag}></image>"
        f"</{container_tag}>"
        f"</listing>"
    )


# ---------------------------------------------------------------------------
# Property 3: Extensionless image URL extraction
# Feature: listing-details-fix, Property 3: Extensionless image URL extraction
# Validates: Requirements 4.1
# ---------------------------------------------------------------------------

@given(
    container_tag=_container_tag,
    url_child_tag=_url_child_tag,
    url=_extensionless_url,
)
@settings(max_examples=100, deadline=None)
def test_extensionless_url_extraction(container_tag, url_child_tag, url):
    """
    # Feature: listing-details-fix, Property 3: Extensionless image URL extraction
    For any raw listing XML that contains http/https URLs (without file extensions)
    as the text content of a known image URL tag inside a known image container element,
    extract_images_from_xml SHALL return a non-empty list containing those URLs.
    Validates: Requirements 4.1
    """
    xml = _make_container_xml(container_tag, url_child_tag, url)
    result = extract_images_from_xml(xml)

    assert result is not None, (
        f"extract_images_from_xml must return non-None for XML with extensionless URL. "
        f"container={container_tag!r} child={url_child_tag!r} url={url!r}"
    )
    extracted_urls = [img["image-path"] for img in result]
    assert url in extracted_urls, (
        f"Extensionless URL {url!r} not found in extracted URLs: {extracted_urls}"
    )


# ---------------------------------------------------------------------------
# Property 4: Main photo assignment
# Feature: listing-details-fix, Property 4: Main photo assignment
# Validates: Requirements 4.2
# ---------------------------------------------------------------------------

@given(urls=st.lists(_image_url, min_size=1, max_size=10))
@settings(max_examples=100, deadline=None)
def test_main_photo_assignment(urls):
    """
    # Feature: listing-details-fix, Property 4: Main photo assignment
    For any list of images returned by extract_images_from_xml where at least one image
    is not a floor plan, the first non-floor-plan image SHALL have image-type == "main photo"
    and all others SHALL have image-type == "photo" or "floor plan".
    Validates: Requirements 4.2
    """
    # Build XML with all images as children of a known container (property-images)
    image_elements = "".join(
        f"<image><image-path>{url}</image-path></image>"
        for url in urls
    )
    xml = f"<listing><property-images>{image_elements}</property-images></listing>"

    result = extract_images_from_xml(xml)

    assert result is not None, "extract_images_from_xml must return non-None when URLs are present"
    assert len(result) > 0, "Result must be non-empty"

    non_floor_plans = [img for img in result if img["image-type"] != "floor plan"]
    if not non_floor_plans:
        # All images somehow detected as floor plans — nothing to assert about "main photo"
        return

    # The first non-floor-plan image in the result must be "main photo"
    assert non_floor_plans[0]["image-type"] == "main photo", (
        f"First non-floor-plan image must have image-type='main photo', "
        f"got {non_floor_plans[0]['image-type']!r}"
    )

    # All remaining non-floor-plan images must be "photo"
    for img in non_floor_plans[1:]:
        assert img["image-type"] == "photo", (
            f"Subsequent non-floor-plan images must have image-type='photo', "
            f"got {img['image-type']!r}"
        )


# ---------------------------------------------------------------------------
# Deterministic edge cases
# ---------------------------------------------------------------------------

def test_extensionless_cloudfront_url_extracted():
    """A CloudFront extensionless URL inside property-images must be extracted."""
    url = "https://d1234.cloudfront.net/properties/abc/main"
    xml = f"<listing><property-images><image><image-path>{url}</image-path></image></property-images></listing>"
    result = extract_images_from_xml(xml)
    assert result is not None
    assert any(img["image-path"] == url for img in result)


def test_first_image_assigned_main_photo():
    """When multiple images exist, the first must be 'main photo'."""
    xml = (
        "<listing><property-images>"
        "<image><image-path>https://a.cdn.example.com/one</image-path></image>"
        "<image><image-path>https://a.cdn.example.com/two</image-path></image>"
        "<image><image-path>https://a.cdn.example.com/three</image-path></image>"
        "</property-images></listing>"
    )
    result = extract_images_from_xml(xml)
    assert result is not None
    types = [img["image-type"] for img in result]
    assert types[0] == "main photo"
    assert all(t in ("photo", "floor plan") for t in types[1:])


def test_empty_xml_returns_none():
    """Empty input must return None."""
    assert extract_images_from_xml("") is None


def test_xml_without_images_returns_none():
    """XML with no image URLs must return None."""
    xml = "<listing><title>Hello</title><description>World</description></listing>"
    assert extract_images_from_xml(xml) is None
