"""
LLM utility helpers.

This module centralizes:
1) Low-level Gemini model calls via the official python SDK (call_gcp)
2) REA-specific helpers built on top of call_gcp:
   - format_agency_address
   - ensure_formatted_agency_addresses
   - extract_id_path

It intentionally keeps the same behavior as your original implementation.
"""

import json

from constants import GCP_API_KEY
from prompts import AGENCY_ADDRESS_PROMPT, TAG_PROMPT
from constants import logging as logger
from json_utils import load_json_loose

from google import genai
from google.genai import types

# Configure Gemini client using API key from constants.
_client = genai.Client(api_key=GCP_API_KEY)

_MODEL = "gemini-2.5-flash-lite"


def call_gcp(prompt, response_format="json_object"):
    """
    Call the Gemini model via the google.genai SDK.

    Args:
        prompt (str): Text prompt to send to the model.
        response_format (str): "json_object" returns JSON mime type,
            any other value returns plain text.

    Returns:
        str: The text content of the model response.
    """
    if response_format == "json_object":
        config = types.GenerateContentConfig(
            response_mime_type="application/json"
        )
    else:
        config = types.GenerateContentConfig()

    response = _client.models.generate_content(
        model=_MODEL,
        contents=prompt,
        config=config,
    )
    return response.text


# ============================================================
# REA-SPECIFIC HELPERS
# ============================================================

def format_agency_address(agency_address):
    """
    Extract and normalize agency address information using LLM.

    Uses:
      - AGENCY_ADDRESS_PROMPT
      - call_gcp
      - load_json_loose

    Args:
        agency_address (str): Raw address text.

    Returns:
        dict: Parsed address JSON as returned by the model.
    """
    prompt = AGENCY_ADDRESS_PROMPT.format(address=agency_address)
    response = call_gcp(prompt)
    agency_address_json = load_json_loose(response)
    return agency_address_json


def ensure_formatted_agency_addresses(agencies, db):
    """
    Ensure each agency in `agencies` has a 'formatted_address' field.

    If missing, calls `format_agency_address` and updates both:
      - the DB via `db.update_agency_formatted_address(...)`
      - the in-memory `agency["formatted_address"]`

    Args:
        agencies (list[dict]): Agencies returned from DB or other source.
        db: Database handle with `update_agency_formatted_address(...)`.
    """
    for agency in agencies:
        if not agency.get("formatted_address"):
            print(f"Missing formatted address for agency: {agency['name']}")
            raw_address = agency.get("full_address")
            if raw_address:
                try:
                    formatted = format_agency_address(raw_address)
                    db.update_agency_formatted_address(
                        agency_id=agency["id"],
                        formatted_address=formatted,
                    )
                    # Keep in memory too
                    agency["formatted_address"] = formatted
                    logger.info(
                        f"✅ Formatted address updated for agency: {agency['name']}"
                    )
                except Exception as e:
                    logger.error(
                        f"❌ Failed to format address for {agency['name']}: {e}"
                    )


def extract_id_path(xml_listing_content):
    """
    Extract ID path information from an XML listing via LLM.

    Uses TAG_PROMPT + call_gcp + load_json_loose and returns only
    the 'path' and 'attribute' keys.

    Args:
        xml_listing_content (str): Raw XML content of a listing.

    Returns:
        dict: {
            'path': str,
            'attribute': str,
        }
    """
    response = load_json_loose(call_gcp(TAG_PROMPT + "\n" + xml_listing_content))
    return {
        "path": response.get("path", ""),
        "attribute": response.get("attribute", ""),
    }
