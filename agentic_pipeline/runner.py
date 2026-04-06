"""Bridge module — runs the new 4-node agentic pipeline from the old Databricks notebook."""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Optional

from opentelemetry import trace
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from agentic_pipeline.graph import get_graph
from agentic_pipeline.state import GraphState
from agentic_pipeline.telemetry import setup_telemetry, get_tracer

logger = logging.getLogger(__name__)

# Register telemetry once when module is first imported
setup_telemetry()


def run_agentic_pipeline(
    raw_xml: str,
    listing_id: str,
    agency_profile: Optional[dict] = None,
    max_iterations: int = 5,
) -> dict[str, Any]:
    """
    Run the new 4-node LangGraph pipeline synchronously.

    Args:
        raw_xml: Original XML content of the listing
        listing_id: Unique listing identifier
        agency_profile: Pre-loaded agency profile dict (from old ListingService)
        max_iterations: Max retry iterations

    Returns:
        dict with keys: final_status, converted_xml, errors, warnings,
                        warning_note, iteration, stage_history,
                        evaluator_assessment, validator_result
    """
    # Inject W3C trace context so child node spans attach as children of this root span
    carrier: dict = {}
    with get_tracer().start_as_current_span(
        "listing.conversion",
        kind=trace.SpanKind.INTERNAL,
        attributes={"listing_id": listing_id},
    ) as root_span:
        TraceContextTextMapPropagator().inject(carrier)

        initial_state = GraphState(
            listing_id=listing_id,
            original_xml=raw_xml,
            iteration=1,
            max_iterations=max_iterations,
            planner_output=None,
            planner_decision=None,
            executor_output=None,
            validator_result=None,
            evaluator_assessment=None,
            agency_profile=agency_profile,
            feedback=None,
            warning_note=None,
            final_status=None,
            converted_xml=None,
            stage_history=[],
            errors=[],
            trace_carrier=carrier,
        )

        graph = get_graph()
        result: dict = graph.invoke(initial_state)

        final_status = result.get("final_status") or "reject"
        root_span.set_attribute("final_status", final_status)
        root_span.set_attribute("iterations", result.get("iteration", 1))
        root_span.set_attribute("warning_note", result.get("warning_note") or "")

    # Map internal graph statuses to DB-safe transformation_status enum values
    _STATUS_MAP = {
        "publish":              "success",
        "publish_with_warning": "success",
        "reject":               "failed",
    }
    transformation_status = _STATUS_MAP.get(final_status, "failed")

    return {
        "final_status": final_status,            # original: "publish" | "publish_with_warning" | "reject"
        "transformation_status": transformation_status,  # DB-safe: "success" | "failed"
        "converted_xml": result.get("converted_xml"),
        "errors": result.get("errors", []),
        "warnings": (result.get("validator_result") or {}).get("warnings", []),
        "warning_note": result.get("warning_note"),
        "iteration": result.get("iteration", 1),
        "stage_history": result.get("stage_history", []),
        "evaluator_assessment": result.get("evaluator_assessment"),
        "validator_result": result.get("validator_result"),
    }


async def run_agentic_pipeline_async(
    raw_xml: str,
    listing_id: str,
    agency_profile: Optional[dict] = None,
    max_iterations: int = 5,
) -> dict[str, Any]:
    """Async version — runs graph.invoke in a thread to not block the event loop."""
    return await asyncio.to_thread(
        run_agentic_pipeline,
        raw_xml=raw_xml,
        listing_id=listing_id,
        agency_profile=agency_profile,
        max_iterations=max_iterations,
    )
