"""
Semantic Completion Agent for Gate 3.

This module provides semantic completion functionality to check extracted data
completeness and infer missing fields using LLM analysis of both extracted
data and raw XML.
"""

import json
from typing import Dict, List, Optional, Tuple
from json_utils import loads_strict, load_json_loose
from prompts import SEMANTIC_COMPLETION_PROMPT
from gcp_session import svc
from logger_utils import get_logger

logger, _ = get_logger("pipeline")


class SemanticCompletionAgent:
    """
    Handles semantic completion and default value application for listings.
    Makes decisions: AUTO_FIX, NEED_USER, or FAIL for incomplete fields.
    """

    def __init__(self, db=None):
        self.db = db
        self.field_rules = self._load_field_rules()

    def _load_field_rules(self) -> Dict:
        """
        Define required and optional fields per category/type.
        Returns a nested dict structure for field validation.
        """
        return {
            "required": {
                "listing_basic": ["listing-id", "listing-channel", "listing-title"],
                "category": ["category", "type"],
                "property_basic": [
                    "city",
                    "street-name",
                    "property-address-country",
                    "description",
                    "price",
                    "currency",
                ],
            },
            "category_specific": {
                "Commercial": {
                    "optional": ["exclusive"],  # Mandatory for Commercial but has default
                },
                "Residential": {
                    "optional": [],  # No mandatory optional fields
                },
            },
        }

    def check_completeness(self, extracted_data: Dict) -> bool:
        """
        Quick check if extracted data is complete (no LLM call).
        Checks if all required fields are present and non-empty.

        Args:
            extracted_data: {
                "category": {...},
                "listing_basic": {...},
                "property_basic": {...},
                "optional": {...}
            }

        Returns:
            bool: True if complete, False if missing required fields
        """
        try:
            category = extracted_data.get("category", {})
            listing_basic = extracted_data.get("listing_basic", {})
            property_basic = extracted_data.get("property_basic", {})
            optional = extracted_data.get("optional", {})

            # Check required fields in each section
            required_fields = self.field_rules["required"]

            # Check listing_basic required fields
            for field in required_fields["listing_basic"]:
                value = listing_basic.get(field, "")
                if not value or str(value).strip() == "" or str(value).strip() == " ":
                    logger.debug(f"Missing required field: listing_basic.{field}")
                    return False

            # Check category required fields
            for field in required_fields["category"]:
                value = category.get(field, "")
                if not value or str(value).strip() == "" or str(value).strip() == " ":
                    logger.debug(f"Missing required field: category.{field}")
                    return False

            # Check property_basic required fields
            for field in required_fields["property_basic"]:
                value = property_basic.get(field, "")
                if not value or str(value).strip() == "" or str(value).strip() == " ":
                    logger.debug(f"Missing required field: property_basic.{field}")
                    return False

            # Check category-specific required fields
            cat = category.get("category", "")
            if cat == "Commercial":
                # exclusive is mandatory but has default "Open"
                exclusive = optional.get("exclusive", "")
                if not exclusive or str(exclusive).strip() == "" or str(exclusive).strip() == " ":
                    logger.debug("Missing required field: optional.exclusive (Commercial)")
                    return False

            return True

        except Exception as e:
            logger.error(f"Error in check_completeness: {e}")
            return False  # On error, assume incomplete to trigger completion

    async def complete_fields(
        self,
        extracted_data: Dict,
        raw_xml: str,
        *,
        client=None,
        planning_strategy: Dict = None,
    ) -> Dict:
        """
        Use LLM to complete missing fields from extracted data and raw XML.

        Args:
            extracted_data: Extracted data dicts (category, listing_basic, property_basic, optional)
            raw_xml: Original raw XML string
            client: Optional async HTTP client (if None, creates new one)

        Returns:
            {
                "status": "AUTO_FIX" | "NEED_USER" | "FAIL",
                "incomplete_fields": [
                    {
                        "field_path": "property_basic.city",
                        "field_name": "city",
                        "current_value": "",
                        "suggested_value": "Melbourne",
                        "is_critical": True,
                        "raw_xml_snippet": "<city>Melbourne</city>"
                    }
                ],
                "fixed_data": {
                    "property_basic": {...},  # Updated with fixes
                    "listing_basic": {...},
                    "optional": {...}
                },
                "reason": "Explanation string"
            }
        """
        try:
            # Planner-driven semantic completion strategy (optional)
            semantic_strategy = ""
            if planning_strategy:
                sc = planning_strategy.get("semantic_completion_strategy") or {}
                if sc:
                    semantic_strategy = (
                        f"Fields to consider completing: {sc.get('fields_to_complete', [])}. "
                        f"Allow infer: {sc.get('allow_infer', True)}. "
                        f"When to FAIL: {sc.get('when_to_fail', 'Too many critical fields missing')}."
                    )
            if not semantic_strategy:
                semantic_strategy = "None; use default completion rules above."

            # Build prompt with extracted data, raw XML, and planner strategy
            prompt = SEMANTIC_COMPLETION_PROMPT.format(
                extracted_data=json.dumps(extracted_data, indent=2),
                raw_xml=raw_xml[:5000] if len(raw_xml) > 5000 else raw_xml,  # Limit XML size
                semantic_completion_strategy=semantic_strategy,
            )

            # Make LLM call
            if client:
                response_text, _ = await svc.call_llm_async(
                    prompt=prompt,
                    response_format="json",
                    client=client,
                )
            else:
                from gcp_session import gcp_client_session

                async with gcp_client_session() as new_client:
                    response_text, _ = await svc.call_llm_async(
                        prompt=prompt,
                        response_format="json",
                        client=new_client,
                    )

            # Parse LLM response
            logger.info("📊 SemanticCompletionAgent.complete_fields: Parsing LLM response")
            try:
                completion_result = loads_strict("SEMANTIC_COMPLETION_PROMPT", response_text)
            except Exception as e:
                logger.warning(
                    f"Failed to parse strict JSON from semantic completion, trying loose parse: {e}"
                )
                completion_result = load_json_loose(
                    response_text, context="SEMANTIC_COMPLETION"
                )

            # Validate response structure
            status = completion_result.get("status", "FAIL")
            if status not in ["AUTO_FIX", "FAIL"]:
                logger.warning(f"Invalid status from LLM: {status}, defaulting to FAIL")
                status = "FAIL"

            # Apply auto-fixes if status is AUTO_FIX
            fixed_data = extracted_data.copy()
            if status == "AUTO_FIX":
                fixed_data = self.apply_auto_fixes(
                    extracted_data, completion_result.get("suggested_values", {})
                )

            return {
                "status": status,
                "incomplete_fields": completion_result.get("incomplete_fields", []),
                "suggested_values": completion_result.get("suggested_values", {}),
                "fixed_data": fixed_data,
                "reason": completion_result.get("reason", ""),
            }

        except Exception as e:
            error_msg = str(e)
            logger.error(f"❌ Semantic completion error: {error_msg}")
            # Log traceback for debugging
            import traceback
            logger.debug(f"Traceback: {traceback.format_exc()}")

            # Return FAIL status with detailed error message
            return {
                "status": "FAIL",
                "incomplete_fields": [],
                "suggested_values": {},
                "fixed_data": extracted_data,
                "reason": f"Semantic completion error: {error_msg}",
            }

    def apply_auto_fixes(self, extracted_data: Dict, suggested_values: Dict) -> Dict:
        """
        Apply auto-fixes to extracted data based on suggested values.

        Args:
            extracted_data: Original extracted data
            suggested_values: {
                "property_basic.city": "Melbourne",
                "property_basic.street-name": "Main St",
                ...
            }

        Returns:
            Updated extracted_data with fixes applied
        """
        fixed_data = {
            "category": extracted_data.get("category", {}).copy(),
            "listing_basic": extracted_data.get("listing_basic", {}).copy(),
            "property_basic": extracted_data.get("property_basic", {}).copy(),
            "optional": extracted_data.get("optional", {}).copy(),
        }

        for field_path, suggested_value in suggested_values.items():
            if not suggested_value or str(suggested_value).strip() == "":
                continue

            # Parse field_path: "property_basic.city" -> section="property_basic", field="city"
            parts = field_path.split(".", 1)
            if len(parts) != 2:
                logger.warning(f"Invalid field_path format: {field_path}")
                continue

            section, field = parts
            if section not in fixed_data:
                logger.warning(f"Unknown section in field_path: {section}")
                continue

            # Apply the fix
            fixed_data[section][field] = suggested_value
            logger.info(f"Auto-fixed {field_path}: {suggested_value}")

        return fixed_data
