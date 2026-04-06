from __future__ import annotations

from typing import Optional, TypedDict


class ValidatorResult(TypedDict):
    passed: bool
    errors: list[str]
    warnings: list[str]


class SanityResult(TypedDict):
    status: str                        # "PASS" | "FAIL" | "check_extraction"
    reasonableness: str                # "reasonable" | "unreasonable"
    extraction_status: Optional[str]   # "correct" | "incorrect" | "unknown"
    price_source: Optional[str]        # "priceView" | "price_element" | "none"
    rationale: str
    check_required: bool               # True when price is high but within 3x ceiling (soft-high)
    price_direction: Optional[str]     # "high" | "low" | None


class EvaluatorAssessment(TypedDict):
    intent_summary: str        # plain-English fidelity summary
    passed: bool               # True if conversion faithfully represents the source
    information_loss: bool     # True if meaningful data was lost
    sanity: SanityResult       # price sanity outcome


class StageSnapshot(TypedDict):
    iteration: int
    node: str
    prompt: str
    input: str
    output: str


def make_snapshot(iteration: int, node: str, prompt: str, input_text: str, output_text: str) -> "StageSnapshot":
    """Create a StageSnapshot dict — shared by all node modules."""
    return StageSnapshot(
        iteration=iteration,
        node=node,
        prompt=prompt,
        input=input_text,
        output=output_text,
    )


class GraphState(TypedDict):
    listing_id: str
    original_xml: str
    iteration: int
    max_iterations: int
    planner_output: Optional[str]              # free-text strategy
    planner_decision: Optional[str]            # "proceed" | "publish" | "publish_with_warning" | "retry" | "reject"
    executor_output: Optional[str]             # generated XML
    validator_result: Optional[ValidatorResult]
    evaluator_assessment: Optional[EvaluatorAssessment]  # includes sanity sub-field
    agency_profile: Optional[dict]             # cached by Planner via load_agency_profile tool; reused across retries
    feedback: Optional[str]
    warning_note: Optional[str]                # dynamic note set by Planner on publish_with_warning
    final_status: Optional[str]                # "publish" | "publish_with_warning" | "reject"
    converted_xml: Optional[str]
    stage_history: list[StageSnapshot]
    errors: list[str]
    trace_carrier: Optional[dict]              # OTel W3C trace context for child span propagation
