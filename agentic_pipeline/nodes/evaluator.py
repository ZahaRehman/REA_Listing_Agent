"""Evaluator node — intent check, price sanity, and acceptability assessment."""
from __future__ import annotations

import json
import logging
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from agentic_pipeline.llm import get_llm, invoke_with_retry
from agentic_pipeline.prompts import EVALUATOR_SYSTEM_PROMPT
from agentic_pipeline.state import GraphState, make_snapshot
from agentic_pipeline.telemetry import node_span

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# LLM factory
# ---------------------------------------------------------------------------

def _get_llm():
    return get_llm(temperature=0.0)


# ---------------------------------------------------------------------------
# Structured output schema
# ---------------------------------------------------------------------------

class SanityResultSchema(BaseModel):
    price_source: str = Field(
        description=(
            "Where the price came from in the source XML. "
            "'priceView' if a non-empty <priceView> element was present, "
            "'price_element' if only the <price> element had a value, "
            "'none' if price is 0, missing, hidden, or Contact Agent."
        )
    )
    extraction_status: str = Field(
        description=(
            "Did the converted XML capture the same number as the source? "
            "'correct' if the numeric values match within 1%. "
            "'incorrect' if they differ clearly (e.g. source 549000, converted 549 — unit error). "
            "'unknown' if price is hidden, 0, or Contact Agent and no comparison is possible."
        )
    )
    status: str = Field(
        description=(
            "Your price credibility verdict. "
            "'PASS' — price looks credible for this property and location, or price is hidden/Contact Agent. "
            "'FAIL' — price is clearly too low to be real (e.g. $500 for a house). "
            "'check_extraction' — price is so far above any plausible range that the extracted "
            "number is likely wrong (e.g. a unit error)."
        )
    )
    check_required: bool = Field(
        description=(
            "Should a human verify this price before the listing goes live? "
            "True when the price is real and extractable but notably high — plausible but worth a second look. "
            "False in all other cases including hidden prices and clearly wrong prices."
        )
    )
    price_direction: str = Field(
        description=(
            "'high' if the price is above what you would expect for this property and location. "
            "'low' if the price is suspiciously below what you would expect. "
            "'none' if the price is within a normal range, or is hidden/Contact Agent."
        )
    )
    reasonableness: str = Field(
        description=(
            "A brief plain-English verdict on the price — e.g. "
            "'Reasonable for beachfront land in Vanuatu at this size' or "
            "'Suspiciously low — 40,000 VUV is under USD 350 for a 1,500 sqm block'. "
            "Be specific about the property and location. Do not write 'seems reasonable'."
        )
    )
    rationale: str = Field(
        description=(
            "Your full reasoning: cite the property type, size, location, the price value and "
            "currency, and the evidence or market knowledge you used. "
            "If you are uncertain about local market rates, say so explicitly."
        )
    )


class EvaluatorAssessmentSchema(BaseModel):
    intent_summary: str = Field(
        description=(
            "Plain-English paragraph describing what you observed about the conversion quality. "
            "Cover address, description, features, price, agents, and images. "
            "For inactive listings, explicitly note whether each of these is present and substantive."
        )
    )
    passed: bool = Field(
        description=(
            "True if the conversion is trustworthy and complete enough for a reader. "
            "False if meaningful content was lost or misrepresented in a way that would "
            "mislead or shortchange the reader."
        )
    )
    information_loss: bool = Field(
        description=(
            "True if something material from the source did not make it into the converted output "
            "(missing images, dropped agent, truncated description, lost features). "
            "False for empty source fields, whitespace, or cosmetic formatting differences."
        )
    )
    sanity: SanityResultSchema = Field(
        description="Price credibility assessment"
    )


# ---------------------------------------------------------------------------
# Snapshot helper
# ---------------------------------------------------------------------------

def _snapshot(iteration: int, prompt: str, input_text: str, output_text: str):
    return make_snapshot(iteration, "evaluator", prompt, input_text, output_text)


# ---------------------------------------------------------------------------
# Evaluator node
# ---------------------------------------------------------------------------

def evaluator_node(state: GraphState) -> dict[str, Any]:
    """
    Evaluator node — exactly one LLM call per invocation.

    Receives only the original XML and converted XML (no validator output).
    Assesses: intent fidelity, price sanity, and overall acceptability.
    Does NOT set final_status — that is the Planner's responsibility.
    """
    logger.info(
        "evaluator listing=%s iteration=%d/%d",
        state.get("listing_id", "?"), state.get("iteration", 1), state.get("max_iterations", 5),
    )
    with node_span("evaluator", state) as span:
        try:
            llm = _get_llm()

            # Evaluator sees only source and converted XML — not validator output
            user_content = (
                f"ORIGINAL XML:\n{state['original_xml']}\n\n"
                f"CONVERTED GPN V7.0 XML:\n{state.get('executor_output') or ''}"
            )

            messages = [
                SystemMessage(content=EVALUATOR_SYSTEM_PROMPT),
                HumanMessage(content=user_content),
            ]

            response: EvaluatorAssessmentSchema = (
                invoke_with_retry(
                    llm.with_structured_output(EvaluatorAssessmentSchema).invoke,
                    messages,
                )
            )

            assessment = {
                "intent_summary": response.intent_summary,
                "passed": response.passed,
                "information_loss": response.information_loss,
                "sanity": {
                    "status": response.sanity.status,
                    "reasonableness": response.sanity.reasonableness,
                    "rationale": response.sanity.rationale,
                    "price_source": response.sanity.price_source,
                    "extraction_status": response.sanity.extraction_status,
                    "check_required": response.sanity.check_required,
                    "price_direction": response.sanity.price_direction,
                },
            }

            logger.info(
                "evaluator listing=%s passed=%s sanity=%s check_required=%s price_direction=%s",
                state.get("listing_id", "?"),
                response.passed,
                response.sanity.status,
                response.sanity.check_required,
                response.sanity.price_direction,
            )
            logger.info(
                "evaluator listing=%s intent_summary: %s",
                state.get("listing_id", "?"), response.intent_summary,
            )
            logger.info(
                "evaluator listing=%s sanity_rationale: %s",
                state.get("listing_id", "?"), response.sanity.rationale,
            )
            if response.information_loss:
                logger.warning(
                    "evaluator listing=%s information_loss: %s",
                    state.get("listing_id", "?"), response.information_loss,
                )
            span.set_attribute("passed", response.passed)
            span.set_attribute("sanity_status", response.sanity.status)
            span.set_attribute("sanity_check_required", response.sanity.check_required)
            span.set_attribute("sanity_price_direction", response.sanity.price_direction)
            span.set_attribute("llm.input", user_content[:8000])
            span.set_attribute("llm.output", json.dumps(assessment, indent=2))

            return {
                "evaluator_assessment": assessment,
                "stage_history": state.get("stage_history", []) + [
                    _snapshot(
                        state["iteration"],
                        EVALUATOR_SYSTEM_PROMPT,
                        user_content,
                        json.dumps(assessment, indent=2),
                    )
                ],
            }

        except Exception as exc:
            logger.exception("evaluator_node failed: %s", exc)
            return {
                "final_status": "reject",
                "errors": state.get("errors", []) + [f"evaluator_node error: {exc}"],
            }
