"""
LangGraph-based Planning Agent for real estate listing extraction.

This module provides a LangGraph implementation of the planning agent with
conditional routing between Planner and LoadAgencyProfile nodes.
"""

import json
from typing import TypedDict, List, Optional, Dict, Any
from datetime import datetime
from langgraph.graph import StateGraph, END
from json_utils import load_json_loose
from prompts import PLANNING_AGENT_PROMPT, PLANNER_FINAL_VERDICT_PROMPT
from gcp_session import svc
from logger_utils import get_logger

logger, _ = get_logger("pipeline")


class PlannerState(TypedDict):
    """State structure for the LangGraph planner workflow."""
    # Inputs
    xml_raw: str
    agency_id: str
    agency_metadata: Dict[str, Any]
    constraints: Optional[Dict[str, Any]]
    client: Optional[Any]  # HTTP client for async calls

    # Agency Profile
    agency_profile: Optional[Dict[str, Any]]
    needs_profile: bool

    # Planner Outputs
    plan_text: Optional[str]
    category: Optional[str]
    extraction_hints: Optional[List[str]]
    publish_intent: Optional[str]  # PUBLISH | PUBLISH_WITH_WARNINGS | HARD_FAIL
    strategy: Optional[Dict[str, Any]]  # Full strategy dict for backward compatibility

    # Extraction outputs (set by extraction_node)
    category_response: Optional[Dict[str, Any]]
    listing_basic_response: Optional[Dict[str, Any]]
    property_basic_response: Optional[Dict[str, Any]]
    optional_response: Optional[Dict[str, Any]]
    parse_reason: Optional[str]  # "Success" or failure message

    # Semantic Completion outputs (set by semantic_completion_node)
    semantic_completion_status: Optional[str]  # e.g. "PASS", "FAIL", "COMPLETE"
    semantic_completion_response: Optional[Dict[str, Any]]

    # Build output (set by build_node)
    formatted_content: Optional[str]
    build_error: Optional[str]

    # Validator / Evaluator outputs (set by validator_evaluator_node)
    validator_pass: Optional[bool]
    validator_errors: Optional[List[str]]
    xsd_validation_errors: Optional[List[str]]  # XSD schema errors only (for diagnosis)
    required_field_errors: Optional[List[str]]   # required-fields check only (for diagnosis)
    evaluator_pass: Optional[bool]
    evaluator_reason: Optional[str]

    # History for context
    history: List[Dict[str, Any]]
    # Admin-facing lifecycle events: [{event_type, event_ts, short_message, final_status?}]
    lifecycle_events: Optional[List[Dict[str, Any]]]

    # Control
    loop_count: int
    final_status: Optional[str]
    final_verdict: Optional[str]  # RETRY | ACCEPT | HARD_FAIL (from planner_final_decision_node)
    planner_accepted_despite_feedback: Optional[bool]  # True when Planner chose ACCEPT despite Validator/Evaluator fail

    # Max retries when Validator or Evaluator fails
    max_planner_retries: int


async def planner_node(state: PlannerState) -> PlannerState:
    """
    Planner node: Analyzes XML and generates extraction strategy.

    Reads: xml_raw, agency_profile, history, client
    Writes: needs_profile, plan_text, category, publish_intent, strategy, history
    """
    agency_id = state.get("agency_id", "")
    try:
        logger.info("[PLANNER] entry agency_id=%s", agency_id)
        client = state.get("client")
        xml_raw = state.get("xml_raw", "")
        agency_profile = state.get("agency_profile")
        history = state.get("history", [])

        # Build prompt with XML and agency profile (if available)
        agency_profile_str = ""
        if agency_profile:
            agency_profile_str = json.dumps(agency_profile, indent=2)

        # Include retry feedback in prompt when re-entering after Validator/Evaluator failure
        retry_feedback_str = ""
        for entry in reversed(history):
            if entry.get("type") == "retry_feedback":
                retry_feedback_str = (
                    "\n\nPREVIOUS RUN FAILED (use this to revise your strategy):\n"
                    + entry.get("content", "")
                )
                break

        prompt = PLANNING_AGENT_PROMPT.format(
            raw_xml=xml_raw,
            agency_profile=agency_profile_str if agency_profile_str else "Not available"
        )
        if retry_feedback_str:
            # Insert feedback before the XML section so the planner sees why the last run failed
            prompt = prompt.replace(
                "XML:\n",
                "PREVIOUS RUN FAILED (revise strategy):" + retry_feedback_str + "\n\nXML:\n",
                1,
            )

        # Call LLM asynchronously - use the current event loop
        if client:
            response_text, _ = await svc.call_llm_async(
                prompt=prompt,
                response_format="json",
                client=client
            )
        else:
            from gcp_session import gcp_client_session
            async with gcp_client_session() as async_client:
                response_text, _ = await svc.call_llm_async(
                    prompt=prompt,
                    response_format="json",
                    client=async_client
                )

        # Parse JSON response
        try:
            strategy = load_json_loose(response_text, context="PLANNING_AGENT_PROMPT")
        except (json.JSONDecodeError, ValueError) as e:
            logger.error("[PLANNER] JSON parse failed agency_id=%s error=%s", agency_id, str(e))
            logger.info("[PLANNER] decision agency_id=%s outcome=FAIL reason=JSON parse error error=%s", agency_id, str(e))
            strategy = None
            history = state.get("history", [])
            return {
                **state,
                "needs_profile": False,
                "strategy": None,
                "final_status": "FAIL",
                "history": history + [{
                    "type": "planner",
                    "content": f"JSON parse failed: {e}",
                    "ts": datetime.now().isoformat()
                }]
            }

        history = state.get("history", [])

        if not strategy:
            logger.warning("[PLANNER] exit empty strategy agency_id=%s", agency_id)
            logger.info("[PLANNER] decision agency_id=%s outcome=FAIL reason=empty strategy", agency_id)
            return {
                **state,
                "needs_profile": False,
                "strategy": None,
                "final_status": "FAIL",
                "history": history + [{
                    "type": "planner",
                    "content": "Empty strategy returned",
                    "ts": datetime.now().isoformat()
                }]
            }

        # Extract fields from strategy
        needs_profile = strategy.get("needs_profile", False)
        plan_text = json.dumps(strategy, indent=2)  # Full strategy as plan text
        cat_rec = strategy.get("category_recommendation") or {}
        category = cat_rec.get("category") or cat_rec.get("type")  # Planner category/type recommendation
        publish_intent = strategy.get("publish_verdict", {}).get("recommendation", "PUBLISH")

        # Append to history
        history_entry = {
            "type": "planner",
            "content": f"Generated strategy. needs_profile={needs_profile}, publish_intent={publish_intent}",
            "ts": datetime.now().isoformat(),
            "strategy_summary": {
                "needs_profile": needs_profile,
                "publish_intent": publish_intent
            }
        }

        price_vis = (strategy.get("price_semantics") or {}).get("visibility", "")
        admin_items = strategy.get("admin_review_items") or []
        country_rec = strategy.get("country_recommendation") or {}
        logger.info(
            "[PLANNER] exit agency_id=%s publish_intent=%s price_visibility=%s admin_review_items=%s",
            agency_id, publish_intent, price_vis, len(admin_items)
        )
        logger.info(
            "[PLANNER] decision agency_id=%s publish_intent=%s category=%s needs_profile=%s price_visibility=%s country=%s",
            agency_id, publish_intent, category, needs_profile, price_vis, country_rec
        )
        logger.debug(
            "[PLANNER] strategy keys agency_id=%s keys=%s",
            agency_id, list(strategy.keys()) if isinstance(strategy, dict) else "n/a"
        )

        return {
            **state,
            "needs_profile": needs_profile,
            "plan_text": plan_text,
            "category": category,
            "publish_intent": publish_intent,
            "strategy": strategy,
            "history": history + [history_entry],
            # category_recommendation and price_semantics live in strategy for executor/downstream
        }

    except Exception as e:
        logger.error("[PLANNER] error agency_id=%s error=%s", agency_id, str(e))
        return {
            **state,
            "needs_profile": False,
            "strategy": None,
            "final_status": "FAIL",
            "history": state.get("history", []) + [{
                "type": "planner_error",
                "content": f"Error: {str(e)}",
                "ts": datetime.now().isoformat()
            }]
        }


def load_agency_profile_node(state: PlannerState) -> PlannerState:
    """
    LoadAgencyProfile node: Loads agency profile data from database.

    Reads: agency_id, agency_metadata
    Writes: agency_profile, history
    """
    agency_id = state.get("agency_id", "")
    try:
        logger.info("[LOAD_PROFILE] entry agency_id=%s", agency_id)
        agency_metadata = state.get("agency_metadata", {})

        if not agency_id:
            logger.warning("⚠️ No agency_id provided for profile loading")
            logger.info("[LOAD_PROFILE] decision agency_id= empty outcome=skip reason=No agency_id provided")
            return {
                **state,
                "agency_profile": None,
                "history": state.get("history", []) + [{
                    "type": "profile_load_error",
                    "content": "No agency_id provided",
                    "ts": datetime.now().isoformat()
                }]
            }

        # Import here to avoid circular imports
        from listingService import ListingService
        db = ListingService()

        # Get selected countries
        selected_countries = db.get_agency_selected_countries(agency_id)

        # Build agency profile dict
        agency_profile = {
            "selected_countries": selected_countries,
            "agency_name": agency_metadata.get("name", ""),
            "formatted_address": agency_metadata.get("formatted_address"),
            "contact_email": agency_metadata.get("contact_email"),
            "website": agency_metadata.get("website"),
        }

        logger.info("[LOAD_PROFILE] exit agency_id=%s countries=%s", agency_id, len(selected_countries))
        logger.info("[LOAD_PROFILE] decision agency_id=%s selected_countries=%s profile_keys=%s", agency_id, selected_countries, list(agency_profile.keys()) if isinstance(agency_profile, dict) else "n/a")

        return {
            **state,
            "agency_profile": agency_profile,
            "history": state.get("history", []) + [{
                "type": "profile_loaded",
                "content": f"Loaded profile with {len(selected_countries)} countries",
                "ts": datetime.now().isoformat(),
                "profile": agency_profile
            }]
        }

    except Exception as e:
        logger.error("[LOAD_PROFILE] error agency_id=%s error=%s", agency_id, str(e))
        logger.info("[LOAD_PROFILE] decision agency_id=%s outcome=FAIL reason=%s", agency_id, str(e))
        return {
            **state,
            "agency_profile": None,
            "history": state.get("history", []) + [{
                "type": "profile_load_error",
                "content": f"Error: {str(e)}",
                "ts": datetime.now().isoformat()
            }]
        }


def should_load_profile(state: PlannerState) -> str:
    """
    Conditional router: Determines if profile should be loaded.

    Returns:
        "load_profile" if needs_profile is True AND agency_profile is None
        "continue" otherwise
    """
    needs_profile = state.get("needs_profile", False)
    agency_profile = state.get("agency_profile")

    if needs_profile and agency_profile is None:
        return "load_profile"
    return "continue"


async def extraction_node(state: PlannerState) -> PlannerState:
    """
    Extraction node: Runs parse_xml_async (3 concurrent + 1 conditional LLM calls).
    Writes parsed data and parse_reason to state.
    """
    from listing_transform import parse_xml_async

    agency_id = state.get("agency_id", "")
    xml_raw = state.get("xml_raw", "")
    client = state.get("client")
    strategy = state.get("strategy")
    history = state.get("history", [])

    logger.info("[EXTRACT] entry agency_id=%s", agency_id)

    if not client:
        logger.warning("[EXTRACT] exit no client agency_id=%s", agency_id)
        logger.info("[EXTRACT] decision agency_id=%s parse_reason=No client provided listing_id=n/a", agency_id)
        return {
            **state,
            "parse_reason": "No client provided",
            "final_status": "parse_failed",
            "category_response": None,
            "listing_basic_response": None,
            "property_basic_response": None,
            "optional_response": None,
            "history": history + [{
                "type": "extraction_error",
                "content": "No client provided",
                "ts": datetime.now().isoformat()
            }]
        }

    try:
        listing_data = await parse_xml_async(
            xml_raw,
            client=client,
            planning_strategy=strategy
        )
    except Exception as e:
        logger.error("[EXTRACT] error agency_id=%s error=%s", agency_id, str(e))
        logger.info("[EXTRACT] decision agency_id=%s parse_reason=%s listing_id=n/a", agency_id, str(e))
        return {
            **state,
            "parse_reason": str(e),
            "final_status": "parse_failed",
            "category_response": None,
            "listing_basic_response": None,
            "property_basic_response": None,
            "optional_response": None,
            "history": history + [{
                "type": "extraction_error",
                "content": str(e),
                "ts": datetime.now().isoformat()
            }]
        }

    if not listing_data or listing_data[0] is None:
        reason = listing_data[-1] if listing_data else "parse returned None"
        logger.warning("[EXTRACT] exit parse_failed agency_id=%s reason=%s", agency_id, reason)
        logger.info("[EXTRACT] decision agency_id=%s parse_reason=%s listing_id=n/a", agency_id, reason)
        return {
            **state,
            "parse_reason": reason,
            "final_status": "parse_failed",
            "category_response": None,
            "listing_basic_response": None,
            "property_basic_response": None,
            "optional_response": None,
            "history": history + [{
                "type": "extraction",
                "content": f"Parse failed: {reason}",
                "ts": datetime.now().isoformat()
            }]
        }

    _listing, category_response, listing_basic_response, optional_response, property_basic_response, reason = listing_data

    if reason != "Success":
        logger.warning("[EXTRACT] exit parse_failed agency_id=%s reason=%s", agency_id, reason)
        logger.info("[EXTRACT] decision agency_id=%s parse_reason=%s listing_id=%s", agency_id, reason, (listing_basic_response or {}).get("listing-id", "n/a"))
        return {
            **state,
            "parse_reason": reason,
            "final_status": "parse_failed",
            "category_response": None,
            "listing_basic_response": None,
            "property_basic_response": None,
            "optional_response": None,
            "history": history + [{
                "type": "extraction",
                "content": f"Parse reason: {reason}",
                "ts": datetime.now().isoformat()
            }]
        }

    listing_id_val = listing_basic_response.get("listing-id", "")
    cat_val = category_response.get("category", "") or category_response.get("type", "")
    logger.info(
        "[EXTRACT] exit success agency_id=%s listing_id=%s category=%s type=%s",
        agency_id, listing_id_val, cat_val, category_response.get("type", ""),
    )
    logger.info(
        "[EXTRACT] decision agency_id=%s parse_reason=Success listing_id=%s category=%s listing_basic_keys=%s property_basic_keys=%s",
        agency_id, listing_id_val, cat_val,
        list(listing_basic_response.keys()) if isinstance(listing_basic_response, dict) else "n/a",
        list(property_basic_response.keys()) if isinstance(property_basic_response, dict) else "n/a",
    )
    return {
        **state,
        "category_response": category_response,
        "listing_basic_response": listing_basic_response,
        "property_basic_response": property_basic_response,
        "optional_response": optional_response or {},
        "parse_reason": "Success",
        "history": history + [{
            "type": "extraction",
            "content": "Parse success",
            "ts": datetime.now().isoformat()
        }]
    }


async def semantic_completion_node(state: PlannerState) -> PlannerState:
    """
    Semantic Completion node: check_completeness (no LLM); if incomplete, complete_fields (1 LLM).
    Writes updated extracted data and completion status to state.
    """
    from listingService import ListingService
    from semantic_completion_agent import SemanticCompletionAgent

    category_response = state.get("category_response") or {}
    listing_basic_response = state.get("listing_basic_response") or {}
    property_basic_response = state.get("property_basic_response") or {}
    optional_response = state.get("optional_response") or {}
    xml_raw = state.get("xml_raw", "")
    client = state.get("client")
    history = state.get("history", [])

    extracted_data = {
        "category": category_response,
        "listing_basic": listing_basic_response,
        "property_basic": property_basic_response,
        "optional": optional_response,
    }

    agency_id = state.get("agency_id", "")
    listing_id = (listing_basic_response or {}).get("listing-id", "")
    logger.info("[SEMANTIC] entry agency_id=%s listing_id=%s", agency_id, listing_id)

    db = ListingService()
    completion_agent = SemanticCompletionAgent(db=db)

    is_complete = completion_agent.check_completeness(extracted_data)

    if is_complete:
        logger.info("[SEMANTIC] exit complete agency_id=%s listing_id=%s", agency_id, listing_id)
        logger.info("[SEMANTIC] decision agency_id=%s listing_id=%s status=PASS completion_needed=False", agency_id, listing_id)
        return {
            **state,
            "semantic_completion_status": "PASS",
            "semantic_completion_response": {
                "status": "COMPLETE",
                "completion_needed": False
            },
            "history": history + [{
                "type": "semantic_completion",
                "content": "COMPLETE (no completion needed)",
                "ts": datetime.now().isoformat()
            }]
        }

    if not client:
        logger.warning("[SEMANTIC] exit no client agency_id=%s listing_id=%s", agency_id, listing_id)
        logger.info("[SEMANTIC] decision agency_id=%s listing_id=%s status=FAIL reason=No client provided", agency_id, listing_id)
        return {
            **state,
            "semantic_completion_status": "FAIL",
            "semantic_completion_response": {"status": "FAIL", "reason": "No client provided"},
            "final_status": "semantic_completion_failed",
            "history": history + [{
                "type": "semantic_completion_error",
                "content": "No client for complete_fields",
                "ts": datetime.now().isoformat()
            }]
        }

    planning_strategy = state.get("strategy")

    try:
        result = await completion_agent.complete_fields(
            extracted_data,
            raw_xml=xml_raw,
            client=client,
            planning_strategy=planning_strategy,
        )
    except Exception as e:
        logger.error("[SEMANTIC] error agency_id=%s listing_id=%s error=%s", agency_id, listing_id, str(e))
        logger.info("[SEMANTIC] decision agency_id=%s listing_id=%s status=FAIL reason=%s", agency_id, listing_id, str(e))
        return {
            **state,
            "semantic_completion_status": "FAIL",
            "semantic_completion_response": {"status": "FAIL", "reason": str(e)},
            "final_status": "semantic_completion_failed",
            "history": history + [{
                "type": "semantic_completion_error",
                "content": str(e),
                "ts": datetime.now().isoformat()
            }]
        }

    status = result.get("status", "FAIL")
    fixed_data = result.get("fixed_data", extracted_data)

    update = {
        **state,
        "semantic_completion_status": "PASS" if status == "AUTO_FIX" else "FAIL",
        "semantic_completion_response": {
            "status": status,
            "reason": result.get("reason", ""),
            "fixed_data": fixed_data,
        },
        "history": history + [{
            "type": "semantic_completion",
            "content": f"complete_fields status={status}",
            "ts": datetime.now().isoformat()
        }]
    }

    if status == "AUTO_FIX" and fixed_data:
        update["category_response"] = fixed_data.get("category", category_response)
        update["listing_basic_response"] = fixed_data.get("listing_basic", listing_basic_response)
        update["property_basic_response"] = fixed_data.get("property_basic", property_basic_response)
        update["optional_response"] = fixed_data.get("optional", optional_response)
    elif status == "FAIL":
        update["final_status"] = "semantic_completion_failed"

    logger.info("[SEMANTIC] exit status=%s agency_id=%s listing_id=%s", status, agency_id, listing_id)
    logger.info(
        "[SEMANTIC] decision agency_id=%s listing_id=%s status=%s completion_reason=%s",
        agency_id, listing_id, status, result.get("reason", ""),
    )
    return update


def should_continue_after_extraction(state: PlannerState) -> str:
    """
    Conditional router after Extraction: go to END on parse failure, else Semantic Completion.
    """
    if state.get("parse_reason") != "Success":
        return "end"
    return "semantic_completion"


def build_node(state: PlannerState) -> PlannerState:
    """
    Build REA-compliant XML from extracted data (Executor build step).
    Writes formatted_content or build_error to state.
    """
    from listingService import ListingService
    from listing_transform import build_listing_xml_from_state

    agency_id = state.get("agency_id", "")
    listing_id = (state.get("listing_basic_response") or {}).get("listing-id", "")
    logger.info("[BUILD] entry agency_id=%s listing_id=%s", agency_id, listing_id)

    if state.get("final_status") == "semantic_completion_failed":
        logger.info("[BUILD] skip semantic_failed agency_id=%s", agency_id)
        return state

    db = ListingService()
    xml_str, err = build_listing_xml_from_state(dict(state), db)
    history = state.get("history", [])

    if err:
        logger.warning("[BUILD] exit error agency_id=%s listing_id=%s error=%s", agency_id, listing_id, err)
        logger.info("[BUILD] decision agency_id=%s listing_id=%s success=False build_error=%s", agency_id, listing_id, err)
        return {
            **state,
            "formatted_content": None,
            "build_error": err,
            "final_status": "build_failed",
            "history": history + [{
                "type": "build_error",
                "content": err,
                "ts": datetime.now().isoformat(),
            }],
        }

    logger.info("[BUILD] exit success agency_id=%s listing_id=%s", agency_id, listing_id)
    logger.info("[BUILD] decision agency_id=%s listing_id=%s success=True content_length=%s", agency_id, listing_id, len(xml_str) if xml_str else 0)
    return {
        **state,
        "formatted_content": xml_str,
        "build_error": None,
        "history": history + [{
            "type": "build",
            "content": "Built REA XML",
            "ts": datetime.now().isoformat(),
        }],
    }


def _check_required_fields_xml(xml_string: str) -> list[str]:
    """
    Check that REA listing XML contains required fields with non-empty text.
    Returns list of error messages; empty list if all present.
    """
    import xml.etree.ElementTree as ET
    errors = []
    if not (xml_string or "").strip():
        return ["Empty XML"]
    try:
        root = ET.fromstring(xml_string)
    except ET.ParseError as e:
        return [f"Required-fields check failed (parse error): {e}"]
    # Required: listing-id and property-address with some non-empty content (generic; no specific child tags)
    lid = root.find(".//listing-id")
    if lid is None or not (lid.text or "").strip():
        errors.append("Missing or empty listing-id")
    pa = root.find(".//property-address")
    if pa is None:
        errors.append("Missing property-address")
    else:
        has_text = ("".join(pa.itertext()).strip() != "")
        if not has_text:
            errors.append("Missing or empty property-address content")
    # Regression safeguard: at most one error about property-address (avoids character-iteration bug).
    pa_errors = [e for e in errors if "property-address" in e]
    assert len(pa_errors) <= 1, f"required-fields check must emit at most one property-address error, got {len(pa_errors)}: {pa_errors}"
    return errors


async def validator_evaluator_node(state: PlannerState) -> PlannerState:
    """
    Run Validator (function-based: XSD + required fields) and
    Evaluator (LLM-based: intent match, business sense, acceptability) on formatted_content.
    Both must PASS for success.
    """
    from listing_transform import validate_rea_compliance
    from prompts import EVALUATOR_PROMPT
    from json_utils import load_json_loose

    agency_id = state.get("agency_id", "")
    listing_id = (state.get("listing_basic_response") or {}).get("listing-id", "")
    formatted_content = state.get("formatted_content") or ""
    xml_raw = state.get("xml_raw", "")
    client = state.get("client")
    history = state.get("history", [])

    logger.info("[VALIDATOR] entry agency_id=%s listing_id=%s loop_count=%s", agency_id, listing_id, state.get("loop_count", 0))

    if state.get("build_error"):
        build_err = state.get("build_error", "Build failed")
        logger.warning("[VALIDATOR] skip build_failed agency_id=%s listing_id=%s", agency_id, listing_id)
        logger.info("[VALIDATOR] decision agency_id=%s listing_id=%s skipped=True reason=build_failed build_error=%s", agency_id, listing_id, build_err)
        life = list(state.get("lifecycle_events") or [])
        life.append({
            "event_type": "build_failed",
            "event_ts": datetime.now().isoformat(),
            "short_message": build_err[:80] if len(build_err) > 80 else build_err,
            "final_status": "build_failed",
        })
        return {
            **state,
            "validator_pass": False,
            "validator_errors": [build_err],
            "evaluator_pass": False,
            "evaluator_reason": "Build failed; no formatted content to evaluate",
            "final_status": "build_failed",
            "lifecycle_events": life,
            "history": history + [{
                "type": "validator_evaluator",
                "content": "Skipped (build failed)",
                "ts": datetime.now().isoformat(),
            }],
        }

    # Validator: XSD first, then required-fields check (expose separately for diagnosis)
    is_valid, validation_errors = validate_rea_compliance(formatted_content)
    required_errors = _check_required_fields_xml(formatted_content)
    xsd_errors = list(validation_errors) if validation_errors else []
    required_field_errors_list = list(required_errors) if required_errors else []
    all_errors = xsd_errors + required_field_errors_list
    validator_pass = is_valid and len(xsd_errors) == 0 and len(required_field_errors_list) == 0
    validator_errors = all_errors if not validator_pass else []

    logger.info(
        "[VALIDATOR] result pass=%s agency_id=%s listing_id=%s xsd_errors=%s required_errors=%s total=%s",
        validator_pass, agency_id, listing_id, len(xsd_errors), len(required_field_errors_list), len(validator_errors),
    )
    logger.info(
        "[VALIDATOR] decision agency_id=%s listing_id=%s validator_pass=%s xsd_errors=%s required_field_errors=%s",
        agency_id, listing_id, validator_pass, xsd_errors, required_field_errors_list,
    )
    if xsd_errors:
        logger.warning("[VALIDATOR] XSD validation failed: %s", xsd_errors)
    if required_field_errors_list:
        logger.warning("[VALIDATOR] required-fields check failed: %s", required_field_errors_list)
    if not validator_pass and all_errors:
        logger.debug("[VALIDATOR] full validator_errors agency_id=%s listing_id=%s errors=%s", agency_id, listing_id, all_errors)

    # Evaluator: run only when Validator passes; if Validator fails, do not invoke Evaluator LLM
    evaluator_pass = False
    evaluator_reason = ""
    if not validator_pass:
        evaluator_reason = "Validator failed; Evaluator not run"
        logger.info("[EVALUATOR] skipped validator_failed agency_id=%s listing_id=%s", agency_id, listing_id)
    elif client and formatted_content and xml_raw:
        try:
            # Build transformation context so Evaluator knows planner decisions (price hide, underOffer, etc.)
            strategy = state.get("strategy") or {}
            price_semantics = strategy.get("price_semantics") if isinstance(strategy, dict) else None
            publish_intent = state.get("publish_intent", "")
            vis = ""
            suggestion = ""
            if isinstance(price_semantics, dict):
                vis = (price_semantics.get("visibility") or "").strip().lower()
                suggestion = (price_semantics.get("suggestion") or "").strip()
            context_parts = [f"publish_intent={publish_intent}"]
            if vis:
                context_parts.append(f"price_visibility={vis}")
            if suggestion:
                context_parts.append(f"price_suggestion={suggestion[:80]}")
            transformation_context = "; ".join(context_parts) if context_parts else "none"

            prompt = EVALUATOR_PROMPT.format(
                original_xml=xml_raw[:8000] if len(xml_raw) > 8000 else xml_raw,
                final_xml=formatted_content[:8000] if len(formatted_content) > 8000 else formatted_content,
                transformation_context=transformation_context,
            )
            response_text, _ = await svc.call_llm_async(
                prompt=prompt,
                response_format="json",
                client=client,
            )
            ev = load_json_loose(response_text, context="EVALUATOR_PROMPT")
            evaluator_pass = ev.get("pass", False)
            evaluator_reason = ev.get("explanation", "") or str(ev.get("issues", []))
            logger.info("[EVALUATOR] pass=%s agency_id=%s listing_id=%s reason=%s", evaluator_pass, agency_id, listing_id, (evaluator_reason or ""))
            logger.debug("[EVALUATOR] full reason length=%s agency_id=%s listing_id=%s", len(evaluator_reason), agency_id, listing_id)
            if not evaluator_pass and evaluator_reason:
                logger.debug("[EVALUATOR] full reason agency_id=%s listing_id=%s reason=%s", agency_id, listing_id, evaluator_reason)
        except Exception as e:
            logger.warning(f"Evaluator LLM error: {e}")
            evaluator_reason = f"Evaluator error: {e}"
    else:
        evaluator_reason = "No client or content for evaluator"

    # Only set final_status when both pass. When either fails, route to planner_final_decision_node;
    # do not set final_status here (Planner owns the final decision).
    if validator_pass and evaluator_pass:
        final_status = "success"
    else:
        final_status = None  # Route to planner_final_decision; do not terminate here

    # Admin lifecycle events
    life = list(state.get("lifecycle_events") or [])
    life.append({
        "event_type": "validator_pass" if validator_pass else "validator_fail",
        "event_ts": datetime.now().isoformat(),
        "short_message": "Validator passed" if validator_pass else ("Validator: " + "; ".join(validator_errors[:2]) if validator_errors else "Validator failed"),
    })
    life.append({
        "event_type": "evaluator_pass" if evaluator_pass else "evaluator_fail",
        "event_ts": datetime.now().isoformat(),
        "short_message": "Evaluator passed" if evaluator_pass else (evaluator_reason[:80] if evaluator_reason else "Evaluator failed"),
    })

    logger.info("[VALIDATOR] exit final_status=%s agency_id=%s listing_id=%s validator_pass=%s evaluator_pass=%s", final_status, agency_id, listing_id, validator_pass, evaluator_pass)
    logger.info(
        "[EVALUATOR] decision agency_id=%s listing_id=%s evaluator_pass=%s evaluator_reason=%s",
        agency_id, listing_id, evaluator_pass, evaluator_reason,
    )
    return {
        **state,
        "validator_pass": validator_pass,
        "validator_errors": validator_errors,
        "xsd_validation_errors": xsd_errors,
        "required_field_errors": required_field_errors_list,
        "evaluator_pass": evaluator_pass,
        "evaluator_reason": evaluator_reason,
        "final_status": final_status,
        "lifecycle_events": life,
        "history": history + [{
            "type": "validator_evaluator",
            "content": f"validator_pass={validator_pass} evaluator_pass={evaluator_pass}",
            "ts": datetime.now().isoformat(),
        }],
    }


def should_retry_planner(state: PlannerState) -> str:
    """
    After Validator/Evaluator: if both pass -> end; else if loop_count < max -> prepare_retry (then planner); else end (hard fail).
    """
    validator_pass = state.get("validator_pass", False)
    evaluator_pass = state.get("evaluator_pass", False)
    loop_count = state.get("loop_count", 0)
    max_retries = state.get("max_planner_retries", 2)

    if validator_pass and evaluator_pass:
        return "end"
    if loop_count < max_retries:
        return "prepare_retry"
    return "end"


def prepare_retry_node(state: PlannerState) -> PlannerState:
    """
    Before re-entering Planner: increment loop_count and append failure reason to history.
    """
    history = state.get("history", [])
    validator_pass = state.get("validator_pass", False)
    evaluator_pass = state.get("evaluator_pass", False)
    validator_errors = state.get("validator_errors") or []
    xsd_errors = state.get("xsd_validation_errors") or []
    required_errors = state.get("required_field_errors") or []
    evaluator_reason = state.get("evaluator_reason") or ""

    failure_parts = []
    if not validator_pass:
        parts = []
        if xsd_errors:
            parts.append(f"XSD validation: {xsd_errors}")
        if required_errors:
            parts.append(f"Required fields: {required_errors}")
        failure_parts.append(f"Validator failed: {'; '.join(parts) if parts else validator_errors}")
    if not evaluator_pass:
        failure_parts.append(f"Evaluator: {evaluator_reason}")

    new_loop = state.get("loop_count", 0) + 1
    logger.info(
        "[RETRY] prepare_retry agency_id=%s listing_id=%s loop_count=%s reason=%s",
        state.get("agency_id", ""),
        (state.get("listing_basic_response") or {}).get("listing-id", ""),
        new_loop,
        " | ".join(failure_parts),
    )
    logger.info(
        "[RETRY] decision agency_id=%s listing_id=%s new_loop_count=%s validator_pass=%s evaluator_pass=%s failure_summary=%s",
        state.get("agency_id", ""),
        (state.get("listing_basic_response") or {}).get("listing-id", ""),
        new_loop,
        validator_pass,
        evaluator_pass,
        " | ".join(failure_parts),
    )
    history = history + [{
        "type": "retry_feedback",
        "content": " | ".join(failure_parts),
        "ts": datetime.now().isoformat(),
    }]
    life = list(state.get("lifecycle_events") or [])
    life.append({
        "event_type": "retry",
        "event_ts": datetime.now().isoformat(),
        "short_message": " | ".join(failure_parts)[:120],
    })

    return {
        **state,
        "loop_count": state.get("loop_count", 0) + 1,
        "history": history,
        "lifecycle_events": life,
    }


async def planner_final_decision_node(state: PlannerState) -> PlannerState:
    """
    When Validator or Evaluator failed: ask Planner (LLM) for final_verdict: RETRY | ACCEPT | HARD_FAIL.
    Planner owns the final publish/reject decision; Evaluator outcome is advisory.
    If loop_count >= max_planner_retries, RETRY is not allowed (enforced in prompt and in code).
    """
    from prompts import PLANNER_FINAL_VERDICT_PROMPT

    agency_id = state.get("agency_id", "")
    listing_id = (state.get("listing_basic_response") or {}).get("listing-id", "")
    client = state.get("client")
    validator_pass = state.get("validator_pass", False)
    evaluator_pass = state.get("evaluator_pass", False)
    validator_errors = state.get("validator_errors") or []
    evaluator_reason = (state.get("evaluator_reason") or "")[:500]
    loop_count = state.get("loop_count", 0)
    max_retries = state.get("max_planner_retries", 2)
    history = state.get("history", [])

    logger.info(
        "[FINAL_DECISION] entry agency_id=%s listing_id=%s validator_pass=%s evaluator_pass=%s loop_count=%s max=%s",
        agency_id, listing_id, validator_pass, evaluator_pass, loop_count, max_retries,
    )

    verdict = "HARD_FAIL"
    reasoning = "No LLM response"
    at_cap = loop_count >= max_retries

    if client:
        validator_errors_str = "; ".join(validator_errors) if validator_errors else "none"
        prompt = PLANNER_FINAL_VERDICT_PROMPT.format(
            validator_pass=validator_pass,
            evaluator_pass=evaluator_pass,
            validator_errors=validator_errors_str,
            evaluator_reason=evaluator_reason,
            loop_count=loop_count,
            max_planner_retries=max_retries,
        )
        try:
            response_text, _ = await svc.call_llm_async(
                prompt=prompt,
                response_format="json",
                client=client,
            )
            ev = load_json_loose(response_text, context="PLANNER_FINAL_VERDICT")
            verdict = (ev.get("final_verdict") or "HARD_FAIL").strip().upper()
            if verdict not in ("RETRY", "ACCEPT", "HARD_FAIL"):
                verdict = "HARD_FAIL"
            reasoning = ev.get("reasoning", "") or ""
            # Enforce max retries: if at cap and LLM returned RETRY, treat as HARD_FAIL
            if at_cap and verdict == "RETRY":
                logger.warning("[FINAL_DECISION] RETRY at cap; treating as HARD_FAIL agency_id=%s listing_id=%s", agency_id, listing_id)
                verdict = "HARD_FAIL"
        except Exception as e:
            logger.warning("[FINAL_DECISION] LLM error: %s; defaulting to HARD_FAIL agency_id=%s listing_id=%s", e, agency_id, listing_id)

    final_status = "validation_failed" if not validator_pass else "evaluator_failed"
    planner_accepted_despite_feedback = False
    if verdict == "ACCEPT":
        final_status = "success"
        planner_accepted_despite_feedback = True
    elif verdict == "RETRY":
        # Do not set final_status; prepare_retry -> planner will run
        final_status = state.get("final_status")

    life = list(state.get("lifecycle_events") or [])
    life.append({
        "event_type": "planner_accept" if verdict == "ACCEPT" else "planner_hard_fail",
        "event_ts": datetime.now().isoformat(),
        "short_message": (reasoning[:80] if reasoning else verdict),
        "final_status": final_status,
    })

    logger.info(
        "[FINAL_DECISION] exit final_verdict=%s final_status=%s agency_id=%s listing_id=%s reasoning=%s",
        verdict, final_status, agency_id, listing_id, (reasoning or ""),
    )
    logger.info(
        "[FINAL_DECISION] decision agency_id=%s listing_id=%s final_verdict=%s final_status=%s planner_accepted_despite_feedback=%s reasoning=%s",
        agency_id, listing_id, verdict, final_status, planner_accepted_despite_feedback, reasoning,
    )
    return {
        **state,
        "final_verdict": verdict,
        "planner_accepted_despite_feedback": planner_accepted_despite_feedback,
        "final_status": final_status,
        "lifecycle_events": life,
        "history": history + [{
            "type": "planner_final_decision",
            "content": f"final_verdict={verdict} reasoning={reasoning[:100]}",
            "ts": datetime.now().isoformat(),
        }],
    }


def should_route_to_planner_final_decision(state: PlannerState) -> str:
    """
    After validator_evaluator_node: if both pass -> end; else -> planner_final_decision_node.
    """
    if state.get("validator_pass") and state.get("evaluator_pass"):
        return "end"
    return "planner_final_decision"


def should_continue_after_final_decision(state: PlannerState) -> str:
    """
    After planner_final_decision_node: if final_verdict == RETRY and loop_count < max -> prepare_retry; else end.
    """
    verdict = state.get("final_verdict", "HARD_FAIL")
    loop_count = state.get("loop_count", 0)
    max_retries = state.get("max_planner_retries", 2)
    if verdict == "RETRY" and loop_count < max_retries:
        return "prepare_retry"
    return "end"


def create_planner_graph():
    """Create and compile the LangGraph workflow."""
    workflow = StateGraph(PlannerState)

    # Add nodes
    workflow.add_node("planner", planner_node)
    workflow.add_node("load_profile", load_agency_profile_node)

    # Set entry point
    workflow.set_entry_point("planner")

    # Add conditional edges
    workflow.add_conditional_edges(
        "planner",
        should_load_profile,
        {
            "load_profile": "load_profile",
            "continue": END
        }
    )

    # Route back to planner after loading profile
    workflow.add_edge("load_profile", "planner")

    return workflow.compile()


def create_extended_planner_graph():
    """Create and compile the extended LangGraph workflow: Planner -> Executor (Extraction + Semantic Completion) -> Build -> Validator + Evaluator; on failure, retry Planner (with cap)."""
    workflow = StateGraph(PlannerState)

    workflow.add_node("planner", planner_node)
    workflow.add_node("load_profile", load_agency_profile_node)
    workflow.add_node("extraction", extraction_node)
    workflow.add_node("semantic_completion", semantic_completion_node)
    workflow.add_node("build", build_node)
    workflow.add_node("validator_evaluator", validator_evaluator_node)
    workflow.add_node("planner_final_decision", planner_final_decision_node)
    workflow.add_node("prepare_retry", prepare_retry_node)

    workflow.set_entry_point("planner")

    workflow.add_conditional_edges(
        "planner",
        should_load_profile,
        {
            "load_profile": "load_profile",
            "continue": "extraction"
        }
    )
    workflow.add_edge("load_profile", "planner")

    workflow.add_conditional_edges(
        "extraction",
        should_continue_after_extraction,
        {
            "end": END,
            "semantic_completion": "semantic_completion"
        }
    )
    workflow.add_edge("semantic_completion", "build")
    workflow.add_edge("build", "validator_evaluator")
    # When both pass -> end; when either fails -> planner_final_decision (Planner owns final decision)
    workflow.add_conditional_edges(
        "validator_evaluator",
        should_route_to_planner_final_decision,
        {
            "end": END,
            "planner_final_decision": "planner_final_decision"
        }
    )
    # From planner_final_decision: RETRY and under cap -> prepare_retry -> planner; else -> end
    workflow.add_conditional_edges(
        "planner_final_decision",
        should_continue_after_final_decision,
        {
            "end": END,
            "prepare_retry": "prepare_retry"
        }
    )
    workflow.add_edge("prepare_retry", "planner")

    return workflow.compile()


class LangGraphPlanningAgent:
    """
    LangGraph-based Planning Agent.

    Maintains the same interface as PlanningAgent for backward compatibility.
    Exposes both the planner-only graph (analyze_listing) and the extended graph (run_extended).
    """

    def __init__(self, db=None):
        self.db = db
        self.graph = create_planner_graph()
        self.extended_graph = create_extended_planner_graph()

    async def analyze_listing(
        self,
        raw_xml: str,
        agency_id: str,
        agency_metadata: dict,
        client=None
    ) -> Optional[Dict]:
        """
        Analyze a listing and generate an extraction strategy.

        Args:
            raw_xml: Raw XML string of the listing
            agency_id: Agency ID
            agency_metadata: Agency metadata dictionary
            client: Optional HTTP client for async calls

        Returns:
            Strategy document dict or None if planning fails (graceful fallback)
        """
        try:
            # Initialize state
            initial_state: PlannerState = {
                "xml_raw": raw_xml,
                "agency_id": agency_id,
                "agency_metadata": agency_metadata,
                "constraints": None,
                "client": client,
                "agency_profile": None,
                "needs_profile": False,
                "plan_text": None,
                "category": None,
                "extraction_hints": None,
                "publish_intent": None,
                "strategy": None,
                "history": [],
                "loop_count": 0,
                "final_status": None
            }

            # Run the graph asynchronously using ainvoke
            # This allows proper async execution without blocking
            final_state = await self.graph.ainvoke(initial_state)

            # Extract strategy from final state
            strategy = final_state.get("strategy")

            if not strategy:
                logger.warning("⚠️ LangGraph Planning Agent returned empty strategy")
                return None

            logger.info("✅ LangGraph Planning Agent generated strategy successfully")
            return strategy

        except Exception as e:
            logger.warning(f"⚠️ LangGraph Planning Agent failed (graceful fallback): {e}")
            import traceback
            logger.debug(f"Traceback: {traceback.format_exc()}")
            return None

    async def run_extended(
        self,
        raw_xml: str,
        agency_id: str,
        agency_metadata: dict,
        client=None
    ) -> PlannerState:
        """
        Run the extended graph (Planner + Extraction + Semantic Completion).
        Uses the shared client for all async LLM calls.
        Returns the final state (including category_response, listing_basic_response, etc.).

        Callers should pass full agency_metadata so the build can populate agency and
        contact in the REA XML when the source has no agent block. Recommended keys:
        name, contact_email, contact_name, phone_number, website, formatted_address.
        """
        initial_state: PlannerState = {
            "xml_raw": raw_xml,
            "agency_id": agency_id,
            "agency_metadata": agency_metadata,
            "constraints": None,
            "client": client,
            "agency_profile": None,
            "needs_profile": False,
            "plan_text": None,
            "category": None,
            "extraction_hints": None,
            "publish_intent": None,
            "strategy": None,
            "category_response": None,
            "listing_basic_response": None,
            "property_basic_response": None,
            "optional_response": None,
            "parse_reason": None,
            "semantic_completion_status": None,
            "semantic_completion_response": None,
            "formatted_content": None,
            "build_error": None,
            "validator_pass": None,
            "validator_errors": None,
            "xsd_validation_errors": None,
            "required_field_errors": None,
            "evaluator_pass": None,
            "evaluator_reason": None,
            "history": [],
            "lifecycle_events": [],
            "loop_count": 0,
            "final_status": None,
            "final_verdict": None,
            "planner_accepted_despite_feedback": None,
            "max_planner_retries": 2,
        }
        logger.info("[RUN_EXTENDED] entry agency_id=%s", agency_id)
        final_state = await self.extended_graph.ainvoke(initial_state)
        listing_id = (final_state.get("listing_basic_response") or {}).get("listing-id", "")
        final_status = final_state.get("final_status")
        logger.info("[RUN_EXTENDED] exit agency_id=%s listing_id=%s final_status=%s", agency_id, listing_id, final_status)
        return final_state
