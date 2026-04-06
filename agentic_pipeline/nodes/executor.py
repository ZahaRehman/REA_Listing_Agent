"""Executor node — classify listing type then extract GPN V7.0 XML."""
from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from lxml import etree
from pydantic import BaseModel

from agentic_pipeline.llm import get_llm, invoke_with_retry
from agentic_pipeline.prompts import (
    EXECUTOR_CLASSIFY_PROMPT,
    EXECUTOR_EXTRACT_PROMPT,
    GPN_FIELD_REFERENCES,
    get_field_reference_key,
)
from agentic_pipeline.state import GraphState, make_snapshot
from agentic_pipeline.telemetry import node_span

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Image extraction — code-first, LLM fallback
# ---------------------------------------------------------------------------

# Common tag names used across different feed formats for image URLs
_IMAGE_URL_TAGS = [
    "image-path", "imagePath", "image_path",
    "url", "src", "href", "link",
    "photo", "photoUrl", "photo_url",
    "mediaUrl", "media_url",
]

# Tags that indicate floor plan images
_FLOOR_PLAN_TAGS = ["floorplan", "floor-plan", "floor_plan", "floorPlan"]

# Tags that indicate the image container/list
_IMAGE_CONTAINER_TAGS = [
    "images", "image", "photos", "photo",
    "media", "mediaItems", "gallery",
    "propertyImages", "property-images",
    "listingImages", "listing-images",
]


def extract_images_from_xml(raw_xml: str) -> list[dict] | None:
    """
    Extract image URLs from raw listing XML using structural heuristics.

    Strategy:
    0. Special handling for <img> tags with url attribute (REA feed format).
    1. Walk all elements looking for known image container tags.
    2. Within containers, look for known URL tags.
    3. Also scan for any element whose text looks like an image URL (.jpg/.jpeg/.png/.gif).
    4. Deduplicate while preserving order.
    5. Assign types: first image = "main photo", floor plan hints = "floor plan", rest = "photo".

    Returns:
        List of {"image-path": url, "image-type": type} dicts, or None if nothing found.
    """
    if not raw_xml:
        return None

    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError:
        try:
            # Try wrapping in a root element in case it's a fragment
            root = ET.fromstring(f"<root>{raw_xml}</root>")
        except ET.ParseError:
            logger.debug("extract_images_from_xml: could not parse XML")
            return None

    seen: set[str] = set()
    images: list[dict] = []

    def _is_image_url(text: str) -> bool:
        """
        Check if text is an image URL.
        
        Supports:
        - URLs with file extensions (.jpg, .png, etc.)
        - URLs from known image service domains (multiarray, unsplash, cloudinary, etc.)
        """
        t = (text or "").strip().lower()
        if not t.startswith("http"):
            return False
        
        # Check for file extensions
        has_extension = any(
            t.endswith(ext) or f".{ext}?" in t or f".{ext}&" in t
            for ext in ("jpg", "jpeg", "png", "gif", "webp", "bmp")
        )
        
        # Check for known image service domains
        known_image_domains = [
            "multiarray.com",
            "unsplash.com",
            "images.unsplash.com",
            "cloudinary.com",
            "imgix.net",
            "cloudfront.net",
            "amazonaws.com",
        ]
        has_image_domain = any(domain in t for domain in known_image_domains)
        
        return has_extension or has_image_domain

    def _is_any_http_url(text: str) -> bool:
        """Accept any http/https URL — used inside known image container elements."""
        t = (text or "").strip().lower()
        return t.startswith("http://") or t.startswith("https://")

    def _is_floor_plan(element: ET.Element) -> bool:
        tag_lower = element.tag.lower()
        parent_attrib = " ".join(element.attrib.values()).lower()
        type_child = element.findtext("type") or element.findtext("imageType") or ""
        return (
            any(fp in tag_lower for fp in _FLOOR_PLAN_TAGS) or
            any(fp in parent_attrib for fp in _FLOOR_PLAN_TAGS) or
            "floor" in type_child.lower()
        )

    def _add(url: str, image_type: str):
        url = url.strip()
        if url and url not in seen:
            seen.add(url)
            images.append({"image-path": url, "image-type": image_type})

    # Pass 0: Special handling for <img> tags with url attribute (common in REA feeds)
    # This handles formats like: <img id="m" url="https://..." format="jpg" />
    for elem in root.iter():
        if elem.tag and elem.tag.lower() == "img" and "url" in elem.attrib:
            url = elem.attrib["url"].strip()
            if url and url.startswith("http"):
                # Check if it has a format attribute indicating it's an image
                format_attr = elem.attrib.get("format", "").lower()
                if format_attr in ("jpg", "jpeg", "png", "gif", "webp", "bmp", "svg"):
                    img_type = "floor plan" if _is_floor_plan(elem) else "photo"
                    _add(url, img_type)
                # Or if the URL looks like an image URL (fallback)
                elif _is_image_url(url):
                    img_type = "floor plan" if _is_floor_plan(elem) else "photo"
                    _add(url, img_type)

    # Pass 1: look inside known container elements
    for elem in root.iter():
        tag_lower = elem.tag.lower() if elem.tag else ""
        if not any(c in tag_lower for c in _IMAGE_CONTAINER_TAGS):
            continue
        # Check direct children for URL tags
        for child in elem:
            child_tag = child.tag.lower() if child.tag else ""
            if any(child_tag == t.lower() for t in _IMAGE_URL_TAGS):
                url = (child.text or "").strip()
                if url and url.startswith("http"):
                    img_type = "floor plan" if _is_floor_plan(elem) else "photo"
                    _add(url, img_type)
            # Also check attributes on child
            for attr_val in child.attrib.values():
                if attr_val.startswith("http") and _is_image_url(attr_val):
                    img_type = "floor plan" if _is_floor_plan(child) else "photo"
                    _add(attr_val, img_type)

    # Build parent map for Pass 2 parent-container check
    parent_map = {child: parent for parent in root.iter() for child in parent}

    # Pass 2: scan every element's text for image URLs (catches flat formats)
    # When an element is a direct child of a known image container, accept any http/https URL
    # (extensionless CDN URLs); otherwise keep strict _is_image_url to avoid false positives.
    for elem in root.iter():
        url = (elem.text or "").strip()
        parent = parent_map.get(elem)
        parent_tag = (parent.tag.lower() if parent is not None and parent.tag else "")
        parent_is_image_container = any(c in parent_tag for c in _IMAGE_CONTAINER_TAGS)
        url_checker = _is_any_http_url if parent_is_image_container else _is_image_url

        if url_checker(url):
            img_type = "floor plan" if _is_floor_plan(elem) else "photo"
            _add(url, img_type)
        # Also check attribute values (keep strict _is_image_url for attributes)
        for attr_val in elem.attrib.values():
            if _is_image_url(attr_val):
                img_type = "floor plan" if _is_floor_plan(elem) else "photo"
                _add(attr_val, img_type)

    if not images:
        return None

    # Promote first non-floor-plan image to "main photo"
    for img in images:
        if img["image-type"] != "floor plan":
            img["image-type"] = "main photo"
            break

    logger.info("extract_images_from_xml: found %d image(s) via code extraction", len(images))
    return images



def _replace_property_images(xml_text: str, images: list[dict]) -> str:
    """
    Unconditionally replace <property-images> with code-extracted images.

    Called only when code extraction succeeded — images are authoritative and the LLM
    was told to output empty <property-images/>. This step injects the real images.
    """
    if not images or not xml_text:
        return xml_text

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return xml_text

    # Remove existing <property-images> if present
    prop_images = root.find(".//property-images")
    if prop_images is not None:
        parent = next((p for p in root.iter() if prop_images in list(p)), None)
        if parent is not None:
            parent.remove(prop_images)

    # Build fresh <property-images>
    new_prop = ET.Element("property-images")
    for img in images:
        image_el = ET.SubElement(new_prop, "image")
        ET.SubElement(image_el, "image-path").text = img["image-path"]
        ET.SubElement(image_el, "type").text = img["image-type"]
    root.append(new_prop)

    ET.indent(root)
    return ET.tostring(root, encoding="unicode")


# ---------------------------------------------------------------------------
# LLM factory
# ---------------------------------------------------------------------------

def _get_llm():
    return get_llm(temperature=0.0)


# ---------------------------------------------------------------------------
# Structured output schema for classify call
# ---------------------------------------------------------------------------

class ClassifyResult(BaseModel):
    listing_category: str  # "Residential" | "Commercial"
    property_type: str     # e.g. "House", "Offices"


# ---------------------------------------------------------------------------
# Fence stripping
# ---------------------------------------------------------------------------

_FENCE_RE = re.compile(r"```(?:xml)?\s*\n?(.*?)\n?```", re.DOTALL | re.IGNORECASE)


def strip_fences(text: str) -> str:
    """Remove markdown code fences from LLM output."""
    match = _FENCE_RE.search(text)
    if match:
        return match.group(1).strip()
    lines = text.splitlines()
    lines = [l for l in lines if not l.strip().startswith("```")]
    return "\n".join(lines).strip()


# ---------------------------------------------------------------------------
# XML element reordering — enforce GPN V7.0 schema sequence
# ---------------------------------------------------------------------------

_LISTING_ELEMENT_ORDER = [
    "listing-id",
    "listing-url",
    "listing-channel",
    "listing-category",
    "property-type",
    "property-address",
    "title",
    "description",
    "sale-data",
    "property-images",
    "rich-media",
    "agencies",
    "agents",
    "agency",
    "agent",
    "residential-data",
    "commercial-data",
    "project-relationship",
    "project-profile",
]

# XSD-required sequence for <property-address> children
_ADDRESS_ELEMENT_ORDER = [
    "street-number",
    "street-name",
    "city",
    "state",
    "country",
    "post-code",
    "suburb",
    "latitude",
    "longitude",
]


def _reorder_listing_elements(xml_text: str) -> str:
    """Reorder <listing> and <property-address> children to match GPN V7.0 schema sequence."""
    try:
        root = etree.fromstring(xml_text.encode())
    except Exception:
        try:
            import xml.etree.ElementTree as ET
            root = ET.fromstring(xml_text)
        except Exception:
            return xml_text

    # Reorder top-level <listing> children
    priority: dict[str, list] = {tag: [] for tag in _LISTING_ELEMENT_ORDER}
    others = []

    for child in list(root):
        tag = child.tag.split("}")[-1] if "}" in child.tag else child.tag
        if tag in priority:
            priority[tag].append(child)
        else:
            others.append(child)

    for child in list(root):
        root.remove(child)

    for tag in _LISTING_ELEMENT_ORDER:
        for el in priority[tag]:
            root.append(el)
    for child in others:
        root.append(child)

    # Reorder <property-address> children
    addr_el = root.find(".//property-address")
    if addr_el is not None:
        addr_priority: dict[str, list] = {tag: [] for tag in _ADDRESS_ELEMENT_ORDER}
        addr_others = []
        for child in list(addr_el):
            tag = child.tag.split("}")[-1] if "}" in child.tag else child.tag
            if tag in addr_priority:
                addr_priority[tag].append(child)
            else:
                addr_others.append(child)

        # XSD requires <state> (minOccurs=1) — inject empty <state/> if absent
        if not addr_priority["state"] and addr_priority["country"]:
            try:
                addr_priority["state"].append(etree.Element("state"))
            except Exception:
                import xml.etree.ElementTree as _ET
                addr_priority["state"].append(_ET.Element("state"))

        for child in list(addr_el):
            addr_el.remove(child)
        for tag in _ADDRESS_ELEMENT_ORDER:
            for el in addr_priority[tag]:
                addr_el.append(el)
        for child in addr_others:
            addr_el.append(child)

    try:
        return etree.tostring(root, pretty_print=True, encoding="unicode")
    except Exception:
        import xml.etree.ElementTree as ET
        ET.indent(root)
        return ET.tostring(root, encoding="unicode")


# ---------------------------------------------------------------------------
# Snapshot helper
# ---------------------------------------------------------------------------

def _snapshot(iteration: int, prompt: str, input_text: str, output_text: str):
    return make_snapshot(iteration, "executor", prompt, input_text, output_text)


# ---------------------------------------------------------------------------
# Executor node
# ---------------------------------------------------------------------------

def executor_node(state: GraphState) -> dict[str, Any]:
    """
    Executor node — two sequential LLM calls per invocation.

    Call 1 (classify): determines listing_category and property_type.
    Call 2 (extract):  uses category-specific GPN field reference to produce GPN V7.0 XML.

    Image extraction: code-first (extract_images_from_xml), LLM fallback.
    If code extraction finds images, IMAGES_PRE_EXTRACTED=true is sent to the LLM so it
    outputs empty <property-images/>, then images are unconditionally injected post-step.
    If code extraction finds nothing, the LLM extracts images from the source XML.

    Post-processing: only structural fixups (element reordering + XSD defaults).
    All data-level corrections (price, currency, country codes, timestamps)
    are handled by the LLM via explicit rules in EXECUTOR_EXTRACT_PROMPT.
    """
    logger.info(
        "executor listing=%s iteration=%d/%d",
        state.get("listing_id", "?"), state.get("iteration", 1), state.get("max_iterations", 5),
    )
    with node_span("executor", state) as span:
        try:
            llm = _get_llm()

            # ----------------------------------------------------------------
            # Call 1: Classify
            # ----------------------------------------------------------------
            classify_messages = [
                SystemMessage(content=EXECUTOR_CLASSIFY_PROMPT),
                HumanMessage(content=state["original_xml"]),
            ]

            classify_result: ClassifyResult = invoke_with_retry(
                llm.with_structured_output(ClassifyResult).invoke,
                classify_messages,
            )
            listing_category = classify_result.listing_category
            property_type = classify_result.property_type

            logger.info(
                "executor classify: listing_id=%s category=%s type=%s",
                state["listing_id"], listing_category, property_type,
            )
            span.set_attribute("listing_category", listing_category)
            span.set_attribute("property_type", property_type)

            # ----------------------------------------------------------------
            # Image extraction — code-first, LLM fallback
            # ----------------------------------------------------------------
            extracted_images = extract_images_from_xml(state["original_xml"])
            if extracted_images:
                images_flag = "\nIMAGES_PRE_EXTRACTED=true\n"
                logger.info(
                    "executor listing=%s: %d images extracted by code — LLM will skip images",
                    state["listing_id"], len(extracted_images),
                )
                span.set_attribute("images_extracted_by_code", len(extracted_images))
            else:
                images_flag = ""
                logger.info(
                    "executor listing=%s: no code-extracted images — LLM will extract",
                    state["listing_id"],
                )
                span.set_attribute("images_extracted_by_code", 0)

            # ----------------------------------------------------------------
            # Call 2: Extract and build GPN XML
            # ----------------------------------------------------------------
            ref_key = get_field_reference_key(listing_category, property_type)
            field_reference = GPN_FIELD_REFERENCES.get(ref_key, GPN_FIELD_REFERENCES["Residential_Home"])
            extract_system = EXECUTOR_EXTRACT_PROMPT.format(field_reference=field_reference)

            extract_user = (
                f"CONVERSION STRATEGY:\n{state['planner_output']}\n"
                f"{images_flag}"
                f"ORIGINAL XML:\n{state['original_xml']}"
            )

            extract_messages = [
                SystemMessage(content=extract_system),
                HumanMessage(content=extract_user),
            ]

            extract_response = invoke_with_retry(llm.invoke, extract_messages)
            content = extract_response.content
            if isinstance(content, list):
                content = "\n".join(
                    block.get("text", "") if isinstance(block, dict) else str(block)
                    for block in content
                    if not (isinstance(block, dict) and block.get("type") == "thinking")
                )

            raw_xml = strip_fences(content)
            if extracted_images:
                raw_xml = _replace_property_images(raw_xml, extracted_images)
            raw_xml = _reorder_listing_elements(raw_xml)

            logger.debug(
                "executor extract done listing=%s xml_preview=%.200s",
                state.get("listing_id", "?"), raw_xml.replace("\n", " "),
            )
            span.set_attribute("llm.input", extract_user[:8000])
            span.set_attribute("llm.output", raw_xml[:8000])

            return {
                "executor_output": raw_xml,
                "stage_history": state.get("stage_history", []) + [
                    _snapshot(
                        state["iteration"],
                        f"[CLASSIFY] {EXECUTOR_CLASSIFY_PROMPT}\n\n[EXTRACT] {extract_system}",
                        state["original_xml"],
                        raw_xml,
                    )
                ],
            }

        except Exception as exc:
            logger.exception("executor_node failed: %s", exc)
            return {
                "final_status": "reject",
                "errors": state.get("errors", []) + [f"executor_node error: {exc}"],
            }
