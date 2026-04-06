"""
Listing transformation utilities.

This module provides helpers for:
1) Size / unit conversions (e.g. square feet -> square meters)
2) LLM parsing of raw listing XML into structured dicts
3) XML file utilities (search, append, remove, combine)
4) Listing & agency XML builders (REA-style XML structures)

The goal is to keep all transformation logic in one place but
visually grouped so future edits are easy to navigate.
"""

import os
import json
import xml.etree.ElementTree as ET
from datetime import timedelta, datetime
import asyncio
import io
from lxml import etree

from json_utils import loads_strict, load_json_loose
from datetime_utils import parse_iso_datetime
from prompts import (
    CATEGORY_PROMPT,
    LISTING_BASIC_PROMPT,
    PROPERTY_BASIC_PROMPT,
    RESIDENTIAL_HOUSE_PROMPT,
    RESIDENTIAL_LAND_PROMPT,
    RURAL_LAND_PROMPT,
    COMMERCIAL_PROPERTY_PROMPT,
    AGENCY_ADDRESS_PROMPT,
)
from llm_utils import call_gcp
from gcp_session import svc
from logger_utils import get_logger

logger, log_file_path = get_logger("pipeline")


# ============================================================
# PLANNING AGENT HELPER FUNCTIONS
# ============================================================

def _build_strategy_context(planning_strategy: dict, field_name: str) -> str:
    """
    Build a strategy context hint for a specific field from the planning strategy.

    Args:
        planning_strategy: Planning agent's strategy dict
        field_name: Name of the field to get strategy for

    Returns:
        Strategy context string to prepend to prompts, or empty string if no strategy
    """
    if not isinstance(planning_strategy, dict):
        return ""

    blueprint = planning_strategy.get("extraction_blueprint", {})
    if not isinstance(blueprint, dict):
        blueprint = {}
    instructions = blueprint.get("strategic_instructions", [])
    if not isinstance(instructions, list):
        instructions = []

    # Map our internal field names to the Planning Agent's components
    field_instruction = None
    search_terms = [field_name.lower()]
    if field_name in ['city', 'street-name', 'property-address-country', 'suburb', 'municipality']:
        search_terms.extend(['location', 'address'])
    if field_name in ['price', 'currency', 'price-view']:
        search_terms.extend(['price', 'normalization'])
    if field_name in ['category', 'listing-type']:
        search_terms.extend(['category', 'type'])

    for instr in instructions:
        if not isinstance(instr, dict):
            continue
        component = instr.get("component", "").lower()
        if any(term in component for term in search_terms):
            field_instruction = instr
            break

    if not field_instruction:
        return ""

    context_parts = []
    if field_instruction.get("strategy"):
        context_parts.append(f"Strategy: {field_instruction['strategy']}")
    if field_instruction.get("source_tags"):
        context_parts.append(f"Source Tags: {', '.join(field_instruction['source_tags'])}")
    if field_instruction.get("evidence_snippet"):
        context_parts.append(f"Evidence: {field_instruction['evidence_snippet']}")
    if field_instruction.get("risk_level"):
        context_parts.append(f"Risk Level: {field_instruction['risk_level']}")

    if context_parts:
        return f"\nPLANNING STRATEGY for {field_name}:\n" + "\n".join(context_parts) + "\n"
    return ""


def _enhance_prompt_with_strategy(base_prompt: str, planning_strategy: dict, relevant_fields: list) -> str:
    """
    Enhance a prompt with planning strategy hints for relevant fields.

    Args:
        base_prompt: Original prompt string
        planning_strategy: Planning agent's strategy dict
        relevant_fields: List of field names to include strategy for

    Returns:
        Enhanced prompt with strategy context prepended
    """
    if not isinstance(planning_strategy, dict):
        return base_prompt

    strategy_contexts = []
    interpretation = planning_strategy.get("interpretation", {})
    if not isinstance(interpretation, dict):
        interpretation = {}

    # Add the "Big Picture" first
    agency_intent = interpretation.get("agency_intent")
    if agency_intent:
        strategy_contexts.append(f"OVERALL INTENT: {agency_intent}")

    # Add relevant observations
    observations = interpretation.get("strategic_observations", [])
    if not isinstance(observations, list):
        observations = []
    for obs in observations:
        if not isinstance(obs, dict):
            continue
        area = obs.get("area", "")
        # If the observation area matches any of our relevant fields (e.g. 'Price')
        if any(f.lower() in area.lower() or area.lower() in f.lower() for f in relevant_fields):
            strategy_contexts.append(f"OBSERVATION [{area}]: {obs.get('observation')} (Risk: {obs.get('risk_assessment')})")

    # Add specific field instructions
    for field in relevant_fields:
        context = _build_strategy_context(planning_strategy, field)
        if context:
            strategy_contexts.append(context)

    if strategy_contexts:
        header = "=== STRATEGIC EXTRACTION BLUEPRINT ===\n"
        footer = "\n=== END BLUEPRINT ===\n"
        return header + "\n".join(strategy_contexts) + footer + "\n" + base_prompt

    return base_prompt


# ============================================================
# 0) COUNTRY NAME TO ISO CODE MAPPING
# ============================================================

# Blocked countries (ISO 3166-1 alpha-2 codes)
# Listings from these countries will be rejected
BLOCKED_COUNTRIES = {
    "ID",  # Indonesia
    "KH",  # Cambodia
    "PH",  # Philippines
    "TH",  # Thailand
    "MM",  # Myanmar
    "CU",  # Cuba
    "IR",  # Iran
    "KP",  # North Korea
    "SY",  # Syria
    "RU",  # Russia
    "BY",  # Belarus
    "VE",  # Venezuela
    "SD",  # Sudan
    "ZW",  # Zimbabwe
}

# Comprehensive mapping of country names to ISO 3166-1 alpha-2 codes
COUNTRY_NAME_TO_ISO = {
    "Australia": "AU",
    "Cambodia": "KH",
    "Indonesia": "ID",
    "New Zealand": "NZ",
    "United States": "US",
    "United States of America": "US",
    "USA": "US",
    "United Kingdom": "GB",
    "UK": "GB",
    "Canada": "CA",
    "China": "CN",
    "Japan": "JP",
    "South Korea": "KR",
    "Singapore": "SG",
    "Malaysia": "MY",
    "Thailand": "TH",
    "Philippines": "PH",
    "Vietnam": "VN",
    "India": "IN",
    "Pakistan": "PK",
    "Bangladesh": "BD",
    "Sri Lanka": "LK",
    "Nepal": "NP",
    "Myanmar": "MM",
    "Laos": "LA",
    "Brunei": "BN",
    "Timor-Leste": "TL",
    "Papua New Guinea": "PG",
    "Fiji": "FJ",
    "Samoa": "WS",
    "Tonga": "TO",
    "Vanuatu": "VU",
    "Solomon Islands": "SB",
    "Palau": "PW",
    "Micronesia": "FM",
    "Marshall Islands": "MH",
    "Kiribati": "KI",
    "Nauru": "NR",
    "Tuvalu": "TV",
    # Add more as needed
}


def country_name_to_iso(country_name: str) -> str | None:
    """
    Convert country name to ISO 3166-1 alpha-2 code.

    Args:
        country_name: Country name (e.g., "Australia", "New Zealand")

    Returns:
        ISO code (e.g., "AU", "NZ") or None if not found
    """
    if not country_name:
        return None

    # Strip whitespace and try direct lookup
    country_name = country_name.strip()
    iso_code = COUNTRY_NAME_TO_ISO.get(country_name)

    if iso_code:
        return iso_code

    # Try case-insensitive lookup
    for name, code in COUNTRY_NAME_TO_ISO.items():
        if name.lower() == country_name.lower():
            return code

    # If still not found, log warning and return None
    logger.warning(f"⚠️ Country name '{country_name}' not found in mapping. Returning None.")
    return None


def is_country_blocked(country_code: str) -> tuple[bool, str]:
    """
    Check if a country code is in the blocklist.

    Args:
        country_code: ISO 3166-1 alpha-2 country code (e.g., "ID", "KH")

    Returns:
        Tuple of (is_blocked: bool, country_name: str)
        - is_blocked: True if country is blocked
        - country_name: Human-readable country name for error messages
    """
    if not country_code:
        return False, ""

    country_code_upper = country_code.strip().upper()

    if country_code_upper not in BLOCKED_COUNTRIES:
        return False, ""

    # Map ISO codes to readable names for error messages
    country_names = {
        "ID": "Indonesia",
        "KH": "Cambodia",
        "PH": "Philippines",
        "TH": "Thailand",
        "MM": "Myanmar",
        "CU": "Cuba",
        "IR": "Iran",
        "KP": "North Korea",
        "SY": "Syria",
        "RU": "Russia",
        "BY": "Belarus",
        "VE": "Venezuela",
        "SD": "Sudan",
        "ZW": "Zimbabwe",
    }

    return True, country_names.get(country_code_upper, country_code_upper)


# ============================================================
# 1) SIZE / UNIT HELPERS
# ============================================================

# Allowed units for land and area sizes in REA XML.
LAND_SIZE_ALLOWED_UNITS = ["square meters"]
AREA_ALLOWED_UNITS = [
    "square meters",
    "square feet",
    "square miles",
    "square yards",
    "squares",
    "acres",
    "hectares",
]

# Base conversion table to square meters.
UNIT_CONVERSIONS = {
    "square meter": 1.0,  # Base unit
    "square metre": 1.0,  # British English spelling
    "square foot": 0.092903,  # Common in the imperial system
    "square yard": 0.836127,
    "square mile": 2589988.11,
    "acre": 4046.86,
    "hectare": 10000.0,
    "centiare": 1.0,  # 1 centiare = 1 square meter
    "square kilometer": 1000000.0,  # Used for large areas
    "square inch": 0.00064516,  # Small-scale measurement
    "are": 100.0,  # Common in agriculture
    "decare": 1000.0,  # Common in Turkey, Greece, and Balkans
    "rood": 1011.7141056,  # 1/4 acre
    "perch": 25.29285264,  # 1 perch = 25.29 square meters
    "pole": 25.29285264,  # Same as perch
    "section": 2589988.11,  # 1 section = 640 acres
    "squares": 9.290304,  # Used in construction (1 square = 100 square feet)
    "hectometer": 10000.0,  # Same as a hectare
}


def convert_value_unit(value, unit, allowed_units):
    """
    Convert a given value + unit to square meters if not already in allowed units.

    Logic:
    - If `unit` (lowercased) is in `allowed_units`, return original value/unit.
    - If `unit` is in UNIT_CONVERSIONS, use that conversion rate.
    - Otherwise, call LLM via `call_gcp` to infer conversion rate + corrected unit.

    Args:
        value (float): The size value to convert.
        unit (str): The unit of the value (e.g. "square foot").
        allowed_units (list[str]): List of allowed units (in lower case).

    Returns:
        dict: {
            "original_size": float,
            "original_units": str,
            "conversion_rate": float (optional),
            "converted_size": float | "unknown",
            "converted_units": str,
            "error": str (optional),
        }
    """
    unit_lower = unit.lower().strip()

    # Check if the unit is already in the allowed list
    if unit_lower in allowed_units:
        return {
            "original_size": round(value, 2),
            "original_units": unit_lower,
            "converted_size": round(value, 2),
            "converted_units": unit_lower,
        }

    # Check if the unit exists in the UNIT_CONVERSIONS dictionary
    if unit_lower in UNIT_CONVERSIONS:
        conversion_rate = UNIT_CONVERSIONS[unit_lower]
        converted_size = value * conversion_rate
        return {
            "original_size": round(value, 2),
            "original_units": unit_lower,
            # Keep conversion rate precise
            "conversion_rate": round(conversion_rate, 6),
            # Round to 2 decimal places
            "converted_size": round(converted_size, 2),
            "converted_units": "square meters",
        }

    # If unit is not in UNIT_CONVERSIONS, use an LLM call for correction or fallback conversion
    try:
        prompt = f"""
        You need to convert this value {value} {unit} to square meters. Please return the result as a JSON object with the following keys:
        -conversion_rate: The conversion rate to convert this {unit} to square meters.
        -converted_size: The converted value in square meters (max 2 decimal places).
        -unit: The original unit full name in lower case.
        -converted_units: The converted unit full name in lower case. Please ensure its always "square meters" instead of "square metres"

        UNIT CONVERSIONS: {UNIT_CONVERSIONS}

        If the original unit is "meters" or "square metres", keep the value same and convert it to "square meters" as in the context of area, meters or square metres is often used for square meters.
        """
        corrected_unit_output = call_gcp(prompt)
        corrected_data = load_json_loose(corrected_unit_output)

        # Extract values from LLM response
        conversion_rate = corrected_data.get("conversion_rate", 1.0)
        corrected_unit = corrected_data.get("unit", unit_lower)
        converted_size = value * conversion_rate

        return {
            "original_size": round(value, 2),
            "original_units": corrected_unit,
            # Keep conversion rate precise
            "conversion_rate": round(conversion_rate, 6),
            # Round to 2 decimal places
            "converted_size": round(converted_size, 2),
            "converted_units": "square meters",
        }
    except Exception as e:
        return {
            "original_size": value,
            "original_units": unit_lower,
            "converted_size": "unknown",
            "converted_units": "unknown",
            "error": f"Failed to process unit. Error: {str(e)}",
        }


def add_converted(tag, val, allowed_units, unit, element):
    """
    Add an XML subelement with units, optionally converting via `convert_value_unit`.

    Args:
        tag (str): Tag name to create.
        val (Any): Numeric value (or string) to set as text.
        allowed_units (list[str]): Units considered already valid.
        unit (str): Unit name for `val`.
        element (xml.etree.ElementTree.Element): Parent element to attach to.

    Behavior:
        - If `val` is blank/falsy, does nothing.
        - If `unit` not in `allowed_units`, converts using `convert_value_unit`.
        - Else uses original `val` and `unit`.
    """
    if val and str(val).strip():
        if unit not in allowed_units:
            converted = convert_value_unit(float(val), unit, allowed_units=allowed_units)
            print("Converted", val, unit, "to", converted)

            # Check for error before accessing keys
            if "error" in converted or converted.get("converted_units") == "unknown":
                # Handle error case - log warning and skip the field
                logger.warning(f"Failed to convert {tag}: {converted.get('error', 'unknown unit')}")
                return

            new_val, new_unit = converted["converted_size"], converted["converted_units"]
        else:
            new_unit = unit
            new_val = val
        ET.SubElement(element, tag, {"units": new_unit}).text = str(new_val)


def get_current_timestamp():
    """
    Return the current timestamp in REA-style format with timezone.

    Example:
        '2025-09-01T10:12:34.56+02:00'
    """
    now = datetime.now().astimezone()
    return now.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-4] + "+02:00"


def format_agency_address(agency_address):
    """
    Format / normalize a raw agency address via LLM.

    Uses:
      - AGENCY_ADDRESS_PROMPT
      - call_gcp
      - load_json_loose

    Args:
        agency_address (str): Raw address text.

    Returns:
        dict: Parsed structured address from the model.
    """
    prompt = AGENCY_ADDRESS_PROMPT.format(address=agency_address)
    response = call_gcp(prompt)
    agency_address_json = load_json_loose(response)
    return agency_address_json


# ============================================================
# 2) LLM PARSING (raw XML -> structured dicts)
# ============================================================

async def parse_xml_async(child_content: str, *, client, planning_strategy: dict = None) -> tuple:
    """
    Parse a single listing's raw XML snippet using multiple LLM prompts.

    This mirrors your original behavior:
      - First 3 requests concurrently (category, listing_basic, property_basic).
      - Conditional 4th request depending on category/type.
      - Filters out 'Rent' listing-channel.

    Args:
        child_content (str): XML string for a single listing.
        client (httpx.AsyncClient): Shared async HTTP client from gcp_session.

    Returns:
        tuple:
            (
                child_content_or_None,
                category_response_or_None,
                listing_basic_response_or_None,
                optional_response_or_None,
                property_basic_response_or_None,
                "Success" or json.dumps(reason),
            )
    """
    # Enhance prompts with planning strategy if available
    category_prompt = _enhance_prompt_with_strategy(
        CATEGORY_PROMPT,
        planning_strategy,
        ["category", "type"]
    )
    listing_basic_prompt = _enhance_prompt_with_strategy(
        LISTING_BASIC_PROMPT,
        planning_strategy,
        ["listing-id", "listing-channel", "listing-title"]
    )
    property_basic_prompt = _enhance_prompt_with_strategy(
        PROPERTY_BASIC_PROMPT,
        planning_strategy,
        ["city", "street-name", "property-address-country", "description", "price", "currency", "price-view", "suburb", "municipality"]
    )

    p1 = asyncio.create_task(
        svc.call_llm_async(
            prompt=category_prompt + "\n" + child_content,
            response_format="json",
            client=client,
        )
    )
    p2 = asyncio.create_task(
        svc.call_llm_async(
            prompt=listing_basic_prompt + "\n" + child_content,
            response_format="json",
            client=client,
        )
    )
    p3 = asyncio.create_task(
        svc.call_llm_async(
            prompt=property_basic_prompt + "\n" + child_content,
            response_format="json",
            client=client,
        )
    )

    cat_text, _ = await p1
    list_basic_text, _ = await p2
    prop_basic_text, _ = await p3

    logger.info("Completed first 3 LLM calls.")

    category_response = loads_strict("CATEGORY_PROMPT", cat_text)
    listing_basic_response = loads_strict("LISTING BASIC PROMPT", list_basic_text)
    property_basic_response = loads_strict("PROPERTY BASIC PROMPT", prop_basic_text)

    reason = {
        "listing-channel": listing_basic_response["listing-channel"],
        "category": category_response["category"],
        "type": category_response["type"],
    }

    # Rent rejection is planner-owned (publish_verdict HARD_FAIL). Executor extracts channel;
    # downstream applies planner verdict or rejects Rent if planner did not flag it.
    optional_response = {}
    cat = category_response["category"]
    typ = category_response["type"]

    if cat == "Residential" and typ in ["House", "Apartment", "Townhouse", "Retire"]:
        residential_house_prompt = _enhance_prompt_with_strategy(
            RESIDENTIAL_HOUSE_PROMPT,
            planning_strategy,
            ["house-size", "units", "bedrooms", "bathrooms", "car-spaces", "category", "type"],
        )
        r_text, _ = await svc.call_llm_async(
            prompt=residential_house_prompt + "\n" + child_content,
            response_format="json",
            client=client,
        )
        optional_response = loads_strict("RESIDENTIAL HOUSE PROMPT", r_text)

    elif cat == "Residential" and typ == "Land":
        residential_land_prompt = _enhance_prompt_with_strategy(
            RESIDENTIAL_LAND_PROMPT,
            planning_strategy,
            ["land-size", "units", "category", "type"],
        )
        r_text, _ = await svc.call_llm_async(
            prompt=residential_land_prompt + "\n" + child_content,
            response_format="json",
            client=client,
        )
        optional_response = loads_strict("RESIDENTIAL LAND PROMPT", r_text)

    elif cat == "Residential" and typ == "Rural":
        rural_land_prompt = _enhance_prompt_with_strategy(
            RURAL_LAND_PROMPT,
            planning_strategy,
            ["land-size", "units", "category", "type", "rural"],
        )
        r_text, _ = await svc.call_llm_async(
            prompt=rural_land_prompt + "\n" + child_content,
            response_format="json",
            client=client,
        )
        optional_response = loads_strict("RESIDENTIAL RURAL PROMPT", r_text)

    elif cat == "Commercial":
        commercial_prompt = _enhance_prompt_with_strategy(
            COMMERCIAL_PROPERTY_PROMPT,
            planning_strategy,
            ["exclusive", "category", "type", "commercial"],
        )
        r_text, _ = await svc.call_llm_async(
            prompt=commercial_prompt + "\n" + child_content,
            response_format="json",
            client=client,
        )
        optional_response = loads_strict("COMMERCIAL PROPERTY PROMPT", r_text)

    else:
        message = f"Unknown category or type: {cat} - {typ}"
        logger.warning(message)
        return None, None, None, None, None, json.dumps(reason)

    return (
        child_content,
        category_response,
        listing_basic_response,
        optional_response,
        property_basic_response,
        "Success",
    )


def parse_xml(child_content: str):
    """
    Synchronous wrapper around `parse_xml_async`.

    This uses `gcp_client_session` to create/manage the shared async client
    and then runs the async parser via `asyncio.run`.

    Args:
        child_content (str): XML string for a single listing.

    Returns:
        Same tuple as `parse_xml_async`.
    """
    import asyncio
    from gcp_session import gcp_client_session

    async def _runner():
        async with gcp_client_session() as client:
            return await parse_xml_async(child_content, client=client)

    return asyncio.run(_runner())


# ============================================================
# 3) XML FILE HELPERS (operate on whole XML files)
# ============================================================

def search_listings(org_listings, listing):
    """
    Search a listings XML file to see if a specific listing XML string exists.

    Args:
        org_listings (str): Path to the listings XML file.
        listing (str): XML string of a <listing> element.

    Returns:
        bool: True if the listing is found, False otherwise.
    """
    file_path = org_listings
    try:
        tree = ET.parse(file_path)
    except Exception:
        return False
    root = tree.getroot()

    for child in root:
        if listing == ET.tostring(child, encoding="unicode"):
            return True
    return False


def search_listings_map(listing_map, listing):
    """
    Check if a listing XML string exists inside a listing_map.

    Args:
        listing_map (dict): Mapping of IDs -> {'listing': <xml_string>, ...}.
        listing (str): XML string to compare.

    Returns:
        bool: True if any entry's 'listing' matches, False otherwise.
    """
    for i in listing_map:
        if listing_map[i]["listing"] == listing:
            return True
    return False


def remove_node_by_listing_id(file_path, target_listing_id):
    """
    Remove a <listing> node with the given listing-id from a file.

    Behavior:
        - If file does not exist, creates a new <listings> root and writes it.
        - If file exists, removes the first matching listing-id (if any) and
          writes the file back.

    Args:
        file_path (str): Path to the XML file.
        target_listing_id (str): Value of 'listing-id' attribute to remove.
    """
    # Check if the file exists
    if not os.path.exists(file_path):
        # Create a new XML structure with a root element
        root = ET.Element("listings")
        tree = ET.ElementTree(root)
        tree.write(file_path, encoding="utf-8", xml_declaration=True)
    else:
        # Parse the existing XML file
        tree = ET.parse(file_path)
        root = tree.getroot()

        # Search for the node with the specified listing-id
        for listing in root.findall("listing"):
            if listing.get("listing-id") == target_listing_id:
                root.remove(listing)
                break

        # Save the modified XML back to the file
        tree.write(file_path, encoding="utf-8", xml_declaration=True)


def replace_node_by_listing_id(file_path, target_listing_id, new_node):
    """
    Replace a <listing> node with the given listing-id with a new node.

    Args:
        file_path (str): Path to the XML file.
        target_listing_id (str): Value of 'listing-id' attribute to replace.
        new_node (xml.etree.ElementTree.Element): New listing element.
    """
    tree = ET.parse(file_path)
    root = tree.getroot()

    for listing in root.findall("listing"):
        if listing.get("listing-id") == target_listing_id:
            root.remove(listing)
            root.append(new_node)
            break

    # Save the modified XML back to the file
    tree.write(file_path, encoding="utf-8", xml_declaration=True)


def append_node(file_path, new_node):
    """
    Append a new <listing> node to the XML file.

    Behavior:
        - Ensures all text and attribute values on `new_node` are strings.
        - If file does not exist, creates a <listings> root.
        - Appends `new_node` and writes file back.

    Args:
        file_path (str): Path to the XML file.
        new_node (xml.etree.ElementTree.Element): Node to append.
    """

    # Ensure all text elements are converted to strings
    def ensure_string_values(element):
        for subelem in element.iter():
            if subelem.text is not None and not isinstance(subelem.text, str):
                # Convert text content to string
                subelem.text = str(subelem.text)
            for key, value in subelem.attrib.items():
                if not isinstance(value, str):
                    # Convert attributes to strings
                    subelem.attrib[key] = str(value)

    ensure_string_values(new_node)  # Apply conversion before appending

    # Check if the file exists
    if not os.path.exists(file_path):
        # Create a new XML structure with a root element
        root = ET.Element("listings")
        tree = ET.ElementTree(root)
    else:
        # Parse the existing XML file
        tree = ET.parse(file_path)
        root = tree.getroot()

    # Append the new node to the root
    root.append(new_node)

    # Save the modified or newly created XML back to the file
    tree.write(file_path, encoding="utf-8", xml_declaration=True)


def get_listing_by_id_and_deactivate(file_path, target_listing_id):
    """
    Find a listing by ID, set active='false', update modified-timestamp, and save.

    Args:
        file_path (str): Path to the XML file.
        target_listing_id (str): Listing ID to mark inactive.

    Returns:
        xml.etree.ElementTree.Element | None:
            The modified listing element if found, else None.
    """
    try:
        # Parse the XML file
        tree = ET.parse(file_path)
        root = tree.getroot()

        # Search for the listing by ID
        for listing in root.findall("listing"):
            if listing.get("listing-id") == target_listing_id:
                # Change the 'active' attribute to 'false'
                listing.set("active", "false")
                listing.set("modified-timestamp", get_current_timestamp())

                tree.write(file_path, encoding="utf-8", xml_declaration=True)
                logger.info(f"Listing ID {target_listing_id} set to inactive and saved.")
                return listing

        logger.warning(f"Listing ID {target_listing_id} not found in file: {file_path}")
        return None

    except Exception as e:
        logger.error(f"Error deactivating listing {target_listing_id}: {e}")
        return None


def combine_xml_files(input_files, output_file):
    """
    Combine multiple XML files into a single <listings> document.

    All input files must share the same <listings> root and <listing> children.

    Args:
        input_files (list[str]): Paths to input XML files.
        output_file (str): Path to save the combined XML file.
    """
    # Parse the first file to create the base tree
    base_tree = ET.parse(input_files[0])
    base_root = base_tree.getroot()

    # Iterate over the remaining files and append their <listing> elements
    for file in input_files[1:]:
        tree = ET.parse(file)
        root = tree.getroot()

        for listing in root.findall("listing"):
            base_root.append(listing)

    # Write the combined XML to the output file
    tree = ET.ElementTree(base_root)
    tree.write(output_file, encoding="utf-8", xml_declaration=True)


def remove_stale_inactive_listings(filepath: str, hours_threshold=10):
    """
    Remove listings where active="false" and modified-timestamp is older than X hours.

    Args:
        filepath (str): Path to the XML file.
        hours_threshold (int): Age threshold in hours for removal.
    """
    try:
        tree = ET.parse(filepath)
        root = tree.getroot()
        now = datetime.now().astimezone()

        removed_count = 0

        for listing in list(root.findall("listing")):  # Make a copy of the list
            active = listing.get("active")
            modified = listing.get("modified-timestamp")

            if active != "false" or not modified:
                continue

            try:
                # Parse timestamp (assume it's always in ISO format; normalize fractional seconds)
                mod_time = parse_iso_datetime(modified)
                age = now - mod_time

                if age > timedelta(hours=hours_threshold):
                    root.remove(listing)
                    removed_count += 1
            except Exception as e:
                logger.warning(
                    f"Could not parse timestamp '{modified}' for listing: {e}"
                )

        if removed_count > 0:
            tree.write(filepath, encoding="utf-8", xml_declaration=True)
            logger.info(
                f"Removed {removed_count} stale inactive listings from {filepath}"
            )
        else:
            logger.info(f"No stale inactive listings found in {filepath}")

    except Exception as e:
        logger.error(f"Error cleaning stale listings in {filepath}: {e}")


# ============================================================
# 4) LISTING & AGENCY XML BUILDERS
# ============================================================

def add_agency_to_listing(
    listing_elem,
    agency_id,
    agency_name,
    agency_ph,
    agency_email,
    agency_website,
    agency_address,
):
    """
    Attach <agencies><agency>...</agency></agencies> to a listing element.

    `agency_address` is expected to be a dict with keys like:
        { "street": {"value": "123 Example St"}, ... }

    Args:
        listing_elem (Element): Target <listing> element.
        agency_id (str): Agency ID.
        agency_name (str): Agency name.
        agency_ph (str): Agency phone.
        agency_email (str): Agency email.
        agency_website (str): Agency website.
        agency_address (dict): Parsed address structure with .["value"] fields.
    """
    agencies = ET.SubElement(listing_elem, "agencies")
    agency_tag = ET.SubElement(
        agencies,
        "agency",
        {"modified-timestamp": get_current_timestamp()},
    )

    ET.SubElement(agency_tag, "agency-id").text = agency_id
    ET.SubElement(agency_tag, "name").text = agency_name
    ET.SubElement(agency_tag, "phone").text = agency_ph
    ET.SubElement(agency_tag, "email").text = agency_email
    ET.SubElement(agency_tag, "website").text = agency_website

    address_tag = ET.SubElement(agency_tag, "address")
    for key, details in agency_address.items():
        ET.SubElement(address_tag, key).text = str(details["value"])


def validate_and_resolve_country(
    country: str,
    agency: dict,
    raw_content: str,
    db,
    listing_id: str = None,
) -> tuple[str, bool, str]:
    """
    Validate and resolve country using three-tier fallback strategy.

    Args:
        country: Country from LLM response (may be empty or space)
        agency: Agency dict containing agency_id and other metadata
        raw_content: Original XML content of the listing
        db: ListingService instance
        listing_id: Optional listing ID for logging

    Returns:
        Tuple of (resolved_country: str, should_reject: bool, rejection_reason: str)
        - resolved_country: ISO country code or empty string
        - should_reject: True if listing should be rejected
        - rejection_reason: Reason for rejection if should_reject is True
    """
    agency_id = agency.get("id")
    agency_name = agency.get("name", "Unknown")
    listing_ref = f"listing {listing_id}" if listing_id else "listing"

    # Step 1: Check if country is valid (non-empty after strip)
    country_stripped = country.strip() if country else ""
    if country_stripped:
        # Check if country from LLM is blocked
        is_blocked, country_name = is_country_blocked(country_stripped)
        if is_blocked:
            reason = f"Country from listing ({country_name} - {country_stripped.upper()}) is not supported"
            logger.error(f"[{agency_name}] ❌ Rejecting {listing_ref}: {reason}")
            return "", True, reason

        logger.debug(f"[{agency_name}] ✅ Country from LLM is valid: {country_stripped} for {listing_ref}")
        return country_stripped, False, ""

    # Step 2: Check if country exists in raw_content (parse XML to verify)
    try:
        root = ET.fromstring(raw_content)
        # Try to find country in various common locations
        country_in_xml = None

        # Common XPath patterns for country
        xpath_patterns = [
            ".//country",
            ".//property-address/country",
            ".//address/country",
            ".//location/country",
        ]

        for pattern in xpath_patterns:
            elem = root.find(pattern)
            if elem is not None and elem.text:
                country_in_xml = elem.text.strip()
                if country_in_xml:
                    # Check if country from XML is blocked
                    is_blocked, country_name = is_country_blocked(country_in_xml)
                    if is_blocked:
                        reason = f"Country found in source XML ({country_name} - {country_in_xml.upper()}) is not supported"
                        logger.error(f"[{agency_name}] ❌ Rejecting {listing_ref}: {reason}")
                        return "", True, reason

                    logger.info(f"[{agency_name}] ✅ Found country in source XML: {country_in_xml} for {listing_ref}")
                    return country_in_xml, False, ""

        # If we get here, country is not in the source file
        logger.warning(f"[{agency_name}] ⚠️ Country missing in source file for {listing_ref}")

    except Exception as e:
        logger.warning(f"[{agency_name}] ⚠️ Could not parse raw_content to check for country: {e} for {listing_ref}")
        # Continue with fallback logic

    # Step 3: Apply fallback logic using agency's selected countries
    try:
        selected_countries = db.get_agency_selected_countries(agency_id)

        if not selected_countries:
            # No countries selected
            reason = "Country is missing in listing and no countries were selected during signup. Please add country information to your listings or contact support."
            logger.error(f"[{agency_name}] ❌ Rejecting {listing_ref}: {reason}")
            return "", True, reason

        if len(selected_countries) == 1:
            # Single country selected - use it as fallback
            fallback_country = selected_countries[0]

            # Check if fallback country is blocked
            is_blocked, country_name = is_country_blocked(fallback_country)
            if is_blocked:
                reason = f"Country fallback resolved to {country_name} ({fallback_country}), which is not supported"
                logger.error(f"[{agency_name}] ❌ Rejecting {listing_ref}: {reason}")
                return "", True, reason

            logger.warning(
                f"[{agency_name}] ⚠️ Using fallback country '{fallback_country}' (from signup) for {listing_ref} "
                f"because country was missing in listing"
            )
            return fallback_country, False, ""

        # Multiple countries selected - cannot determine which one to use
        reason = (
            f"Country is missing in listing and you have selected multiple countries during signup "
            f"({', '.join(selected_countries)}). Please add country information to your listings or contact support."
        )
        logger.error(f"[{agency_name}] ❌ Rejecting {listing_ref}: {reason}")
        return "", True, reason

    except Exception as e:
        logger.error(f"[{agency_name}] ❌ Error fetching selected countries for {listing_ref}: {e}")
        reason = f"Country is missing in listing and error occurred while checking selected countries: {str(e)}"
        return "", True, reason


def add_agents_to_listing(
    listing_elem,
    agents_data,
    agency_id,
    agency_email,
    agency_contact_name,
    agency_ph,
    agents_and_contact_preference,
):
    """
    Attach <agents><agent>...</agent></agents> to a listing element.

    Behavior:
        - Reads DB agents + contact_preference from `agents_and_contact_preference`.
        - If no DB agents, falls back to a single agent record using agency info.
        - If contact_preference == "override": use DB agents only.
        - If contact_preference == "append": agents_data + DB agents.
        - Else: default to append (agents_data + DB agents).

    Args:
        listing_elem (Element): Target <listing> element.
        agents_data (list[dict]): Existing agents from source/LLM.
        agency_id (str): Agency ID.
        agency_email (str): Fallback email if no agents.
        agency_contact_name (str): Fallback contact name.
        agency_ph (str): Fallback phone.
        agents_and_contact_preference (dict): {
            "agents": [...],
            "contact_preference": "override" | "append" | ...
        }
    """
    agents_tag = ET.SubElement(listing_elem, "agents")

    # Step 1: Fetch from DB
    db_agents = agents_and_contact_preference.get("agents", [])
    contact_pref = agents_and_contact_preference.get("contact_preference", "append")

    # Step 2: Normalize DB agents into the same structure as agents_data
    normalized_db_agents = [
        {
            "agent-id": agent["id"],
            "agent-name": f"{agent.get('first_name', '')} {agent.get('last_name', '')}".strip(),
            "agent-email": agent.get("email", ""),
            "agent-primary-phone": agent.get("phone", ""),
        }
        for agent in db_agents
    ]

    # Step 3: Decide which agents to use
    final_agents = []

    if not db_agents:
        # Use current behavior: fallback to agency info
        agent_tag = ET.SubElement(agents_tag, "agent")
        ET.SubElement(agent_tag, "agency-id").text = agency_id
        ET.SubElement(agent_tag, "agent-id").text = "1"
        ET.SubElement(agent_tag, "email").text = agency_email
        ET.SubElement(agent_tag, "first-name").text = agency_contact_name
        ET.SubElement(agent_tag, "primary-phone").text = agency_ph
        return  # exit early

    if contact_pref == "override":
        final_agents = normalized_db_agents
    elif contact_pref == "append":
        final_agents = agents_data + normalized_db_agents
    else:
        print(
            f"⚠️ Unknown contact preference '{contact_pref}', defaulting to append."
        )
        final_agents = agents_data + normalized_db_agents

    # Step 4: Add all agents to XML
    for agent in final_agents:
        agent_tag = ET.SubElement(agents_tag, "agent")
        # kept for structure, or could be agent['agent-id']
        ET.SubElement(agent_tag, "agency-id").text = agency_id
        ET.SubElement(agent_tag, "agent-id").text = agent.get("agent-id", "")
        ET.SubElement(agent_tag, "email").text = agent.get("agent-email", "")
        ET.SubElement(agent_tag, "first-name").text = agent.get("agent-name", "")
        ET.SubElement(agent_tag, "primary-phone").text = agent.get(
            "agent-primary-phone", ""
        )


def add_basic_listing_info(
    listing,
    listing_id,
    category_response,
    listing_basic_response,
    property_basic_response,
    agency=None,
    raw_content=None,
    db=None,
    price_semantics=None,
):
    """
    Add core listing metadata to the <listing> element.

    This includes:
        - listing-id, listing-url, channel, category, property-type
        - address (street-number, street-name, city, state, country)
        - title, description
        - sale-data / price (with currency)
        - property-images

    Args:
        listing (Element): <listing> element to populate.
        listing_id (str): Listing ID.
        category_response (dict): LLM category/type result.
        listing_basic_response (dict): LLM listing basics (url, title, channel).
        property_basic_response (dict): LLM property-level info (address, price, images).
        agency (dict, optional): Agency dict for country validation fallback.
        raw_content (str, optional): Original XML content for country validation.
        db (ListingService, optional): Database instance for country validation.
        price_semantics (dict, optional): Planner price_semantics with keys visibility ("show"|"hide"),
            classification, suggestion. When present, visibility drives hide-price; else raw XML is used.

    Returns:
        (bool, str): (True, "Success") on success, or (False, error_message).
    """
    logger.info(f"Adding basic listing information for listing ID: {listing_id}")

    try:
        country_from_llm = property_basic_response.get("property-address-country", "")
        city = property_basic_response.get("city", "").strip()
        state = property_basic_response.get("state", "").strip()
        street_number = property_basic_response.get("street-number", "").strip()
        street_name = property_basic_response.get("street-name", "").strip()

        # Validate and resolve country using fallback logic
        if agency and raw_content and db:
            country, should_reject, rejection_reason = validate_and_resolve_country(
                country_from_llm, agency, raw_content, db, listing_id
            )
            if should_reject:
                logger.error(f"❌ Country validation failed for listing {listing_id}: {rejection_reason}")
                return False, f"Country validation failed: {rejection_reason}"
        else:
            # Fallback to simple strip if validation params not provided (backward compatibility)
            country = country_from_llm.strip() if country_from_llm else ""
            if not country:
                logger.warning(f"⚠️ Country is empty for listing {listing_id} and validation params not provided")
                return False, "Country is required but was empty"

        ET.SubElement(listing, "listing-id").text = listing_id
        ET.SubElement(listing, "listing-url").text = (
            listing_basic_response["listing-url"]
            if listing_basic_response["listing-url"]
            else " "
        )
        ET.SubElement(listing, "listing-channel").text = "Sale"
        ET.SubElement(listing, "listing-category").text = category_response["category"]
        ET.SubElement(listing, "property-type").text = category_response["type"]

        prop_addr = ET.SubElement(listing, "property-address")
        ET.SubElement(prop_addr, "street-number").text = street_number
        ET.SubElement(prop_addr, "street-name").text = street_name
        ET.SubElement(prop_addr, "city").text = city
        ET.SubElement(prop_addr, "state").text = state if state else " "
        ET.SubElement(prop_addr, "country").text = country

        ET.SubElement(listing, "title").text = listing_basic_response["listing-title"]
        ET.SubElement(listing, "description").text = property_basic_response[
            "description"
        ].replace("\n", "&amp;lt;br /&amp;gt;")

        sale_data = ET.SubElement(listing, "sale-data")
        price_elem = ET.SubElement(sale_data, "price")
        ET.SubElement(
            price_elem,
            "price",
            {"currency-code": property_basic_response["currency"]},
        ).text = str(property_basic_response["price"])
        # Determine hide-price: planner price_semantics.visibility overrides; else raw XML display attribute
        hide_price = "false"  # Default value
        if price_semantics and isinstance(price_semantics, dict):
            vis = (price_semantics.get("visibility") or "").strip().lower()
            if vis == "hide":
                hide_price = "true"
            elif vis == "show":
                hide_price = "false"
        if hide_price == "false" and raw_content:
            try:
                raw_root = ET.fromstring(raw_content)
                price_element = raw_root.find(".//price")
                if price_element is not None:
                    display_attr = price_element.get("display", "").lower()
                    if display_attr == "no":
                        hide_price = "true"
            except Exception as e:
                logger.debug(f"Could not parse raw_content to extract price display attribute: {e}")

        ET.SubElement(price_elem, "hide-price").text = hide_price

        property_images = ET.SubElement(listing, "property-images")

        image_paths = property_basic_response["image-paths"]
        if not isinstance(image_paths, list):
            first_key = next(iter(image_paths))
            image_paths = image_paths[first_key]
            logger.info("Normalized image-paths to a list from nested dict.")

        for image_path in image_paths:
            if "image-path" in image_path and image_path["image-path"].strip():
                image = ET.SubElement(property_images, "image")
                ET.SubElement(image, "image-path").text = image_path["image-path"]
                ET.SubElement(image, "type").text = image_path.get(
                    "image-type", "photo"
                )
            else:
                logger.debug("Skipped image with empty path.")
        return True, "Success"

    except Exception as e:
        logger.error(
            f"❌ Failed to add basic listing info for listing ID {listing_id}: {e}"
        )
        return False, "[Add Basic Listing]" + str(e)


def add_commercial_data(listing, optional):
    """
    Add <commercial-data> subtree using commercial-specific fields.

    Expects `optional` to include keys:
        - 'floor-area', 'land-area', 'units'
        - 'exclusive', 'car-spaces', 'occupancy-title', 'tenancy-type',
          'parking-comments', 'zoning'

    Args:
        listing (Element): Target <listing> element.
        optional (dict): Commercial-specific LLM response fields.
    """
    commercial = ET.SubElement(listing, "commercial-data")
    unit = optional.get("units", "").lower().strip()

    add_converted("floor_area", optional["floor-area"], AREA_ALLOWED_UNITS, unit, commercial)
    add_converted(
        "land_area",
        optional["land-area"],
        LAND_SIZE_ALLOWED_UNITS,
        unit,
        commercial,
    )

    default_values = {
        "exclusive": "Open",
    }
    for key in [
        "exclusive",
        "car-spaces",
        "occupancy-title",
        "tenancy-type",
        "parking-comments",
        "zoning",
    ]:
        if key in default_values:
            if str(optional[key].strip()):
                value = str(optional[key])
            else:
                value = default_values[key]
        else:
            value = str(optional[key])
        ET.SubElement(commercial, key).text = value


def add_residential_data(listing, type_, optional):
    """
    Add <residential-data> subtree using residential-specific fields.

    Behavior:
        - For type_ == 'House':
            - house-size (area), land_size (land), new-construction, bedroom,
              bathroom, car-spaces.
        - For type_ == 'Land':
            - land_size and various dimension/fencing fields.
        - For type_ == 'Rural':
            - land_size and rural-specific meta fields.

    Args:
        listing (Element): Target <listing> element.
        type_ (str): Residential subtype ('House', 'Land', 'Rural', ...).
        optional (dict): Residential-specific LLM response fields.
    """
    residential = ET.SubElement(listing, "residential-data")
    unit = optional.get("units", "").lower().strip()

    if type_ == "House":
        add_converted(
            "house-size",
            optional["house-size"],
            AREA_ALLOWED_UNITS,
            unit,
            residential,
        )
        add_converted(
            "land_size",
            optional["land-size"],
            LAND_SIZE_ALLOWED_UNITS,
            unit,
            residential,
        )
        if optional.get("new-construction"):
            ET.SubElement(residential, "new-construction").text = optional[
                "new-construction"
            ].lower()
        for key in ["bedroom", "bathroom", "car-spaces"]:
            ET.SubElement(residential, key).text = optional[key]

    elif type_ == "Land":
        add_converted(
            "land_size",
            optional["land-size"],
            LAND_SIZE_ALLOWED_UNITS,
            unit,
            residential,
        )
        for key in [
            "cross-over",
            "frontage",
            "rear-depth",
            "right-depth",
            "left-depth",
            "fully-fenced",
        ]:
            ET.SubElement(residential, key).text = str(optional[key])

    elif type_ == "Rural":
        add_converted(
            "land_size",
            optional["land-size"],
            LAND_SIZE_ALLOWED_UNITS,
            unit,
            residential,
        )
        for key in [
            "rural-type",
            "fencing",
            "annual-rainfall",
            "soil-type",
            "improvements",
            "council-rates",
            "irrigation",
            "carrying-capacity",
        ]:
            ET.SubElement(residential, key).text = str(optional[key])


def add_category_specific_data(listing, category, type_, optional_response):
    """
    Route to the correct category-specific builder based on category and type.

    Args:
        listing (Element): Target <listing> element.
        category (str): 'Residential' or 'Commercial'.
        type_ (str): Property type within category.
        optional_response (dict): Category-specific fields from LLM.
    """
    if category == "Residential":
        add_residential_data(listing, type_, optional_response)
    elif category == "Commercial":
        add_commercial_data(listing, optional_response)


# ============================================================
# 4.5) BUILD LISTING XML FROM STATE (for LangGraph Validator/Evaluator)
# ============================================================


def build_listing_xml_from_state(state: dict, db) -> tuple[str | None, str | None]:
    """
    Build REA-compliant listing XML from graph state (extracted data + agency_metadata).
    Used by LangGraph build node so Validator and Evaluator can run on formatted_content.

    Args:
        state: PlannerState-like dict with category_response, listing_basic_response,
               property_basic_response, optional_response, agency_metadata, agency_id, xml_raw.
        db: ListingService instance (for add_basic_listing_info country validation).

    Returns:
        (xml_string, None) on success, or (None, error_message) on failure.
    """
    from datetime import datetime

    try:
        category_response = state.get("category_response") or {}
        listing_basic_response = state.get("listing_basic_response") or {}
        property_basic_response = state.get("property_basic_response") or {}
        optional_response = state.get("optional_response") or {}
        agency_metadata = state.get("agency_metadata") or {}
        agency_id = state.get("agency_id", "")
        xml_raw = state.get("xml_raw", "")

        listing_id = listing_basic_response.get("listing-id", "").strip() or "unknown"
        city = (property_basic_response.get("city") or "").strip()
        if not city:
            return None, "Missing city in property data"

        agency_dict = {"id": agency_id, "name": agency_metadata.get("name", "Unknown")}
        now = datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-4] + "+02:00"
        attributes = {
            "xmlns:xsd": "http://www.w3.org/2001/XMLSchema",
            "xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance",
            "active": "true",
            "language-code": "en",
            "listing-id": listing_id,
            "modified-timestamp": now,
            "entry-timestamp": now,
        }
        root = ET.Element("listing", attributes)

        strategy = state.get("strategy") or {}
        price_semantics = strategy.get("price_semantics") if isinstance(strategy, dict) else None
        success, message = add_basic_listing_info(
            root,
            listing_id,
            category_response,
            listing_basic_response,
            property_basic_response,
            agency=agency_dict,
            raw_content=xml_raw,
            db=db,
            price_semantics=price_semantics,
        )
        if not success:
            return None, message

        agents_data = property_basic_response.get("agents") or []
        add_agents_to_listing(
            listing_elem=root,
            agents_data=agents_data,
            agency_id=agency_id,
            agency_email=agency_metadata.get("contact_email", ""),
            agency_contact_name=agency_metadata.get("contact_name", ""),
            agency_ph=agency_metadata.get("phone_number", ""),
            agents_and_contact_preference={"agents": [], "contact_preference": "append"},
        )
        agency_address = agency_metadata.get("formatted_address")
        if isinstance(agency_address, str):
            agency_address = {"street": {"value": agency_address}}
        if not agency_address:
            agency_address = {"street": {"value": " "}}
        add_agency_to_listing(
            listing_elem=root,
            agency_id=agency_id,
            agency_name=agency_metadata.get("name", ""),
            agency_ph=agency_metadata.get("phone_number", ""),
            agency_email=agency_metadata.get("contact_email", ""),
            agency_website=agency_metadata.get("website", ""),
            agency_address=agency_address,
        )
        add_category_specific_data(
            root, category_response.get("category", ""), category_response.get("type", ""), optional_response
        )

        for subelem in root.iter():
            if subelem.text is not None and not isinstance(subelem.text, str):
                subelem.text = str(subelem.text)
            for key, value in list(subelem.attrib.items()):
                if not isinstance(value, str):
                    subelem.attrib[key] = str(value)

        return ET.tostring(root, encoding="unicode"), None
    except Exception as e:
        logger.error(f"build_listing_xml_from_state error: {e}")
        return None, str(e)


# ============================================================
# 5) TRANSFORMATION AGENT & REA COMPLIANCE
# ============================================================

def validate_rea_compliance(xml_string: str) -> tuple[bool, list[str]]:
    """
    Validate the generated XML against the REA XSD schema.
    """
    xsd_path = os.path.join(os.path.dirname(__file__), "rea_listing.xsd")
    if not os.path.exists(xsd_path):
        logger.warning(f"⚠️ XSD schema not found at {xsd_path}. Skipping validation.")
        return True, []

    try:
        xml_doc = etree.fromstring(xml_string.encode("utf-8"))
        with open(xsd_path, "rb") as f:
            schema_root = etree.XML(f.read())
            schema = etree.XMLSchema(schema_root)

        if schema.validate(xml_doc):
            return True, []
        else:
            errors = [str(error) for error in schema.error_log]
            return False, errors
    except Exception as e:
        logger.error(f"❌ Error during XSD validation: {e}")
        return False, [str(e)]


class TransformationAgent:
    """
    Encapsulates the transformation process from raw XML to REA-compliant XML.
    """

    def __init__(self, client=None):
        self.client = client

    async def transform(
        self,
        raw_content: str,
        agency_id: str,
        property_listing_id: str,
        agency_metadata: dict,
        agents_and_contact_preference: dict,
        edit: bool = False,
        entry_timestamp: str = None
    ) -> dict:
        """
        Orchestrate the transformation pipeline.
        Returns: {
            "status": "PASS" | "FAIL",
            "xml": str | None,
            "errors": list[str],
            "details": dict | None,
            "decision_reason": str
        }
        """
        try:
            from gcp_session import gcp_client_session

            client = self.client
            if client is None:
                async with gcp_client_session() as new_client:
                    listing_data = await parse_xml_async(raw_content, client=new_client)
            else:
                listing_data = await parse_xml_async(raw_content, client=client)

            if not listing_data or listing_data[0] is None:
                reason = listing_data[-1] if listing_data else "parse returned None"
                return {
                    "status": "FAIL",
                    "xml": None,
                    "errors": [reason],
                    "details": None,
                    "decision_reason": f"LLM Parsing failed: {reason}"
                }

            listing, category_resp, listing_basic, optional, property_basic, reason = listing_data
            if reason != "Success":
                return {
                    "status": "FAIL",
                    "xml": None,
                    "errors": [f"LLM Parsing reason: {reason}"],
                    "details": None,
                    "decision_reason": f"LLM Parsing failed: {reason}"
                }

            # Explicit validation for mandatory fields that often cause issues
            city = property_basic.get("city", "").strip()
            if not city:
                return {
                    "status": "FAIL",
                    "xml": None,
                    "errors": ["Missing city information in property data."],
                    "details": None,
                    "decision_reason": "Validation failed: City is a mandatory field and was missing or empty."
                }

            # Build XML
            now = get_current_timestamp()
            attributes = {
                "xmlns:xsd": "http://www.w3.org/2001/XMLSchema",
                "xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance",
                "active": "true",
                "language-code": "en",
                "listing-id": property_listing_id,
                "modified-timestamp": now,
                "entry-timestamp": entry_timestamp or now if edit else now,
            }
            root = ET.Element("listing", attributes)

            # db is passed in as a parameter — no need to create a new client

            agency_dict = {
                "id": agency_id,
                "name": agency_metadata.get("name", "Unknown"),
            }

            success, message = add_basic_listing_info(
                root, property_listing_id, category_resp, listing_basic, property_basic,
                agency=agency_dict,
                raw_content=raw_content,
                db=db
            )
            if not success:
                return {
                    "status": "FAIL",
                    "xml": None,
                    "errors": [message],
                    "details": None,
                    "decision_reason": f"Basic Info Building failed: {message}"
                }

            add_agents_to_listing(
                listing_elem=root,
                agents_data=property_basic["agents"],
                agency_id=agency_id,
                agency_email=agency_metadata["contact_email"],
                agency_contact_name=agency_metadata["contact_name"],
                agency_ph=agency_metadata["phone_number"],
                agents_and_contact_preference=agents_and_contact_preference
            )
            add_agency_to_listing(
                listing_elem=root,
                agency_id=agency_id,
                agency_name=agency_metadata["name"],
                agency_ph=agency_metadata["phone_number"],
                agency_email=agency_metadata["contact_email"],
                agency_website=agency_metadata["website"],
                agency_address=agency_metadata["formatted_address"]
            )

            add_category_specific_data(
                root, category_resp["category"], category_resp["type"], optional)

            def ensure_string_values(element):
                for subelem in element.iter():
                    if subelem.text is not None and not isinstance(subelem.text, str):
                        subelem.text = str(subelem.text)
                    for key, value in subelem.attrib.items():
                        if not isinstance(value, str):
                            subelem.attrib[key] = str(value)

            ensure_string_values(root)
            formatted_xml = ET.tostring(root, encoding="unicode")

            # XSD Validation
            is_valid, validation_errors = validate_rea_compliance(formatted_xml)
            if not is_valid:
                return {
                    "status": "FAIL",
                    "xml": formatted_xml,
                    "errors": validation_errors,
                    "details": None,
                    "decision_reason": f"REA Compliance (XSD) failed: {', '.join(validation_errors)}"
                }

            # Success extraction (mimicking Listing method)
            # This part is a bit coupled, but we can extract title, address etc.
            # For now, let's just return the XML and the parsed data

            # We can use a simplified version of extract_details or just return the dicts
            return {
                "status": "PASS",
                "xml": formatted_xml,
                "errors": [],
                "details": {
                    "category": category_resp,
                    "listing_basic": listing_basic,
                    "property_basic": property_basic,
                    "optional": optional
                },
                "decision_reason": "Transformation and REA compliance validation successful."
            }

        except Exception as e:
            logger.error(f"❌ Unexpected error during transformation: {e}")
            return {
                "status": "FAIL",
                "xml": None,
                "errors": [str(e)],
                "details": None,
                "decision_reason": f"Unexpected exception: {str(e)}"
            }
