import os
import json
import xml.etree.ElementTree as ET
from json_utils import load_json_loose, loads_strict
from prompts import (
    SANITY_STEP_1_PROMPT,
    SANITY_STEP_2_PROMPT,
    SANITY_STEP_3_PROMPT
)
from llm_utils import call_gcp
from logger_utils import get_logger

logger, log_file_path = get_logger("pipeline")


def check_reasonableness(
    formatted_content: str,
    listing_id: str,
    agency: dict,
    db=None,
    raw_content: str = None,
) -> dict:
    """
    Perform a 3-step sanity check on a transformed listing's price.
    
    Step 1: Is the price reasonable for the location/type?
    Step 2: If unreasonable, was it extracted correctly from raw source?
    Step 3: If incorrect extraction, re-extract the correct price.
    """
    agency_name = agency.get("name", "Unknown")
    
    logger.info(f"[{agency_name}] 🔍 Starting 3-step sanity check for listing {listing_id}")

    try:
        # --- STEP 1: PRICE REASONABLENESS ---
        logger.info(f"[{agency_name}] Step 1: Evaluating price reasonableness...")
        # Step 1 only evaluates the formatted XML content
        step1_prompt = SANITY_STEP_1_PROMPT.format(formatted_xml=formatted_content)
        step1_response_text = call_gcp(step1_prompt, response_format="json_object")
        
        try:
            step1_result = loads_strict("SANITY_STEP_1_PROMPT", step1_response_text)
        except Exception:
            step1_result = load_json_loose(step1_response_text, context="SANITY_STEP_1")

        status_1 = step1_result.get("status", "FAIL")
        reasonableness = step1_result.get("reasonableness", "reasonable").lower()
        step1_rationale = step1_result.get("rationale", "")
        
        # If Step 1 says PASS, return immediately
        if status_1 == "PASS" or reasonableness == "reasonable":
            logger.info(f"[{agency_name}] ✅ Step 1 PASSED: Price is reasonable.")
            return {
                "ok": True,
                "status": "PASS",
                "reasonableness": "reasonable",
                "rationale": step1_rationale,
                "sanity_price_validation": step1_rationale,
                "message": "Price is reasonable.",
                "suggested_fixes": [],
                "full_response": step1_result
            }

        # Price is unreasonable - Proceed to Step 2
        logger.info(f"[{agency_name}] ⚠️ Step 1: Price flagged as unreasonable. Rationale: {step1_rationale}")
        
        if not raw_content:
            logger.warning(f"[{agency_name}] Raw content missing for Step 2. Cannot verify extraction.")
            return {
                "ok": False,
                "status": "check_extraction",
                "reasonableness": "unreasonable",
                "rationale": step1_rationale,
                "sanity_price_validation": step1_rationale,
                "message": "Price flagged as unreasonable but raw content missing for verification.",
                "suggested_fixes": [],
                "full_response": step1_result
            }

        # --- STEP 2: EXTRACTION VERIFICATION ---
        logger.info(f"[{agency_name}] Step 2: Verifying extraction correctness from raw source...")
        step2_prompt = SANITY_STEP_2_PROMPT.format(
            formatted_xml=formatted_content,
            raw_xml=raw_content,
            step_1_rationale=step1_rationale
        )
        step2_response_text = call_gcp(step2_prompt, response_format="json_object")
        
        try:
            step2_result = loads_strict("SANITY_STEP_2_PROMPT", step2_response_text)
        except Exception:
            step2_result = load_json_loose(step2_response_text, context="SANITY_STEP_2")

        extraction_status = step2_result.get("extraction_status", "correct").lower()
        step2_reason = step2_result.get("reason", "")

        if extraction_status == "correct":
            logger.info(f"[{agency_name}] ❌ Step 2: Extraction is CORRECT but price is unreasonable. Failing listing.")
            return {
                "ok": False,
                "status": "FAIL",
                "reasonableness": "unreasonable",
                "extraction_status": "correct",
                "rationale": f"Step 1: {step1_rationale} | Step 2: {step2_reason}",
                "sanity_price_validation": step1_rationale,
                "message": "Price is genuinely unreasonable in source data.",
                "suggested_fixes": [],
                "full_response": step2_result
            }

        # Extraction is incorrect - Proceed to Step 3
        logger.info(f"[{agency_name}] 🔧 Step 2: Extraction is INCORRECT. Moving to Step 3 for correction.")

        # --- STEP 3: PRICE RE-EXTRACTION ---
        try:
            root = ET.fromstring(formatted_content)
            price_elem = root.find(".//sale-data/price/price")
            current_price = price_elem.text if price_elem is not None else "0"
            current_currency = price_elem.get("currency-code", "USD") if price_elem is not None else "USD"
        except Exception:
            current_price = "0"
            current_currency = "USD"

        step3_prompt = SANITY_STEP_3_PROMPT.format(
            formatted_xml=formatted_content,
            raw_xml=raw_content,
            current_price=current_price,
            current_currency=current_currency
        )
        step3_response_text = call_gcp(step3_prompt, response_format="json_object")
        
        try:
            step3_result = loads_strict("SANITY_STEP_3_PROMPT", step3_response_text)
        except Exception:
            step3_result = load_json_loose(step3_response_text, context="SANITY_STEP_3")

        suggested_fixes = step3_result.get("suggested_fixes", [])
        
        logger.info(f"[{agency_name}] ✅ Step 3 complete. Found {len(suggested_fixes)} fixes.")
        
        return {
            "ok": False, # FIX status still requires approval or is part of a fix loop
            "status": "FIX",
            "reasonableness": "unreasonable",
            "extraction_status": "incorrect",
            "rationale": f"Step 1: {step1_rationale} | Step 2: {step2_reason}",
            "sanity_price_validation": step1_rationale,
            "message": "Incorrect extraction detected and corrected.",
            "suggested_fixes": suggested_fixes,
            "full_response": step3_result
        }

    except Exception as e:
        logger.error(f"[{agency_name}] ❌ Error during 3-step sanity check flow: {e}")
        return {
            "ok": False,
            "status": "FAIL",
            "message": f"Sanity check error: {str(e)}",
            "failures": [str(e)]
        }
