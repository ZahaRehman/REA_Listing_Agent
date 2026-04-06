"""Planner node — strategy pass and decision pass."""
from __future__ import annotations

import json
import logging
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool
from agentic_pipeline.llm import get_llm, invoke_with_retry
from agentic_pipeline.prompts import PLANNER_DECISION_PROMPT, PLANNER_STRATEGY_PROMPT
from agentic_pipeline.state import GraphState, make_snapshot
from agentic_pipeline.telemetry import node_span

logger = logging.getLogger(__name__)


def _extract_text(content) -> str:
    """Normalize LLM response content — handles both str and list-of-blocks."""
    if isinstance(content, str):
        return content
    return "\n".join(
        block.get("text", "") if isinstance(block, dict) else str(block)
        for block in content
        if not (isinstance(block, dict) and block.get("type") == "thinking")
    )

# ---------------------------------------------------------------------------
# LLM factory (lazy — avoids import-time credential errors)
# ---------------------------------------------------------------------------

def _get_llm():
    return get_llm(temperature=0.1)



# ---------------------------------------------------------------------------
# Decision parsing helpers
# ---------------------------------------------------------------------------

def _parse_decision(text: str) -> tuple[str, str | None, str | None]:
    """
    Parse the Planner decision response.
    Returns (decision, warning_note, feedback).
    decision is one of: publish, publish_with_warning, retry, reject
    """
    lines = [l.strip() for l in text.strip().splitlines() if l.strip()]
    if not lines:
        return "reject", None, "Empty LLM response"

    first = lines[0].lower()
    valid = {"publish", "publish_with_warning", "retry", "reject"}
    decision = first if first in valid else "reject"

    warning_note: str | None = None
    feedback_lines: list[str] = []

    for line in lines[1:]:
        if line.upper().startswith("WARNING:"):
            warning_note = line[len("WARNING:"):].strip()
        else:
            feedback_lines.append(line)

    feedback = "\n".join(feedback_lines).strip() or None
    return decision, warning_note, feedback


# ---------------------------------------------------------------------------
# Snapshot helper
# ---------------------------------------------------------------------------

def _snapshot(iteration: int, prompt: str, input_text: str, output_text: str):
    return make_snapshot(iteration, "planner", prompt, input_text, output_text)


# ---------------------------------------------------------------------------
# Planner node
# ---------------------------------------------------------------------------

def planner_node(state: GraphState) -> dict[str, Any]:
    """
    Planner node — executes once per graph invocation.

    Mode 1 (strategy pass): evaluator_assessment is None
      - Optionally calls load_agency_profile tool
      - Produces free-text conversion strategy
      - Sets planner_decision = "proceed"

    Mode 2 (decision pass): evaluator_assessment is set
      - Reviews evaluator assessment and validator result
      - Sets planner_decision to publish/publish_with_warning/retry/reject
      - Sets final_status and converted_xml accordingly
    """
    is_first_pass = state.get("evaluator_assessment") is None
    _pass_label = "strategy" if is_first_pass else "decision"
    logger.info(
        "planner [%s] listing=%s iteration=%d/%d",
        _pass_label, state.get("listing_id", "?"), state.get("iteration", 1), state.get("max_iterations", 5),
    )

    with node_span("planner", state) as span:
        span.set_attribute("pass", _pass_label)
        try:
            llm = _get_llm()

            if is_first_pass:
                # ----------------------------------------------------------------
                # Strategy pass
                # ----------------------------------------------------------------

                # Build the tool — returns pre-injected agency profile from state
                class _AgencyProfileTool(BaseTool):
                    name: str = "load_agency_profile"
                    description: str = (
                        "Load the agency profile for this listing from the database. "
                        "Call this when the listing XML is missing or has ambiguous agency name, "
                        "country, currency, address, or agent contact details."
                    )

                    def _run(self, input: str = "", **kwargs) -> str:  # type: ignore[override]
                        # Agency profile is pre-injected into state by runner.py
                        if resolved_profile is not None:
                            logger.info(
                                "load_agency_profile: returning pre-injected profile for listing %s",
                                state.get("listing_id", ""),
                            )
                            return json.dumps(resolved_profile, default=str)
                        logger.warning(
                            "load_agency_profile: no agency profile available for listing %s",
                            state.get("listing_id", ""),
                        )
                        return "No agency profile available for this listing."

                    async def _arun(self, input: str = "", **kwargs) -> str:  # type: ignore[override]
                        return self._run()

                agency_tool = _AgencyProfileTool()
                llm_with_tools = llm.bind_tools([agency_tool])

                feedback_note = ""
                if state.get("feedback"):
                    feedback_note = (
                        f"\n\nPRIOR ATTEMPT FEEDBACK (iteration {state['iteration'] - 1} failed — fix these issues):\n"
                        f"{state['feedback']}"
                    )

                user_content = state["original_xml"] + feedback_note

                messages: list = [
                    SystemMessage(content=PLANNER_STRATEGY_PROMPT),
                    HumanMessage(content=user_content),
                ]

                # ReAct loop — resolve tool calls until LLM produces final text response
                resolved_profile: dict | None = state.get("agency_profile")
                for _ in range(3):
                    response: AIMessage = invoke_with_retry(llm_with_tools.invoke, messages)
                    if not getattr(response, "tool_calls", None):
                        break
                    tool_messages = []
                    for tc in response.tool_calls:
                        if tc["name"] == "load_agency_profile":
                            # Use cached profile if already resolved in a prior iteration
                            if resolved_profile is not None:
                                result = json.dumps(resolved_profile, default=str)
                            else:
                                result = "No agency profile available for this listing."
                        else:
                            result = f"Unknown tool: {tc['name']}"
                        tool_messages.append(
                            ToolMessage(content=result, tool_call_id=tc["id"])
                        )
                    messages = messages + [response] + tool_messages

                strategy = _extract_text(response.content)
                logger.info(
                    "planner [strategy] listing=%s profile_loaded=%s",
                    state.get("listing_id", "?"), resolved_profile is not None,
                )
                logger.info(
                    "planner [strategy] listing=%s strategy:\n%s",
                    state.get("listing_id", "?"), strategy.strip(),
                )
                span.set_attribute("llm.input", user_content[:8000])
                span.set_attribute("llm.output", strategy)

                return {
                    "planner_output": strategy,
                    "planner_decision": "proceed",
                    **({"agency_profile": resolved_profile} if resolved_profile else {}),
                    "stage_history": state.get("stage_history", []) + [
                        _snapshot(state["iteration"], PLANNER_STRATEGY_PROMPT, user_content, strategy)
                    ],
                }
            else:
                # ----------------------------------------------------------------
                # Decision pass
                # ----------------------------------------------------------------
                assessment = state["evaluator_assessment"]
                validator = state.get("validator_result") or {}

                user_content = (
                    f"ORIGINAL XML:\n{state['original_xml']}\n\n"
                    f"EVALUATOR ASSESSMENT:\n{json.dumps(assessment, indent=2)}\n\n"
                    f"VALIDATOR RESULT:\n{json.dumps(validator, indent=2)}\n\n"
                    f"CURRENT ITERATION: {state['iteration']} / {state['max_iterations']}"
                )

                messages = [
                    SystemMessage(content=PLANNER_DECISION_PROMPT),
                    HumanMessage(content=user_content),
                ]

                response = invoke_with_retry(llm.invoke, messages)
                decision_text = _extract_text(response.content)
                decision, warning_note, feedback = _parse_decision(decision_text)
                logger.info(
                    "planner [decision] listing=%s iteration=%d → decision=%s warning_note=%s",
                    state.get("listing_id", "?"), state.get("iteration", 1), decision, warning_note or "",
                )
                logger.info(
                    "planner [decision] listing=%s LLM reasoning:\n%s",
                    state.get("listing_id", "?"), decision_text.strip(),
                )
                if feedback:
                    logger.info(
                        "planner [decision] listing=%s feedback/retry_reason: %s",
                        state.get("listing_id", "?"), feedback,
                    )
                span.set_attribute("decision", decision)
                span.set_attribute("llm.input", user_content[:8000])
                span.set_attribute("llm.output", decision_text)

                updates: dict[str, Any] = {
                    "planner_decision": decision,
                    "stage_history": state.get("stage_history", []) + [
                        _snapshot(state["iteration"], PLANNER_DECISION_PROMPT, user_content, decision_text)
                    ],
                }

                if decision == "publish":
                    updates["final_status"] = "publish"
                    updates["converted_xml"] = state.get("executor_output")

                elif decision == "publish_with_warning":
                    updates["final_status"] = "publish_with_warning"
                    updates["converted_xml"] = state.get("executor_output")
                    updates["warning_note"] = warning_note or state.get("warning_note")

                elif decision == "retry":
                    if state["iteration"] >= state["max_iterations"]:
                        updates["final_status"] = "reject"
                        # Preserve executor_output as converted_xml so listing_details
                        # can be extracted for display even though the listing is rejected
                        updates["converted_xml"] = state.get("executor_output")
                        updates["errors"] = state.get("errors", []) + [
                            feedback or f"Max iterations ({state['max_iterations']}) reached — listing could not be corrected"
                        ]
                    else:
                        updates["iteration"] = state["iteration"] + 1
                        updates["feedback"] = feedback
                        updates["evaluator_assessment"] = None
                        updates["executor_output"] = None
                        updates["validator_result"] = None

                elif decision == "reject":
                    updates["final_status"] = "reject"
                    # Preserve executor_output as converted_xml so listing_details
                    # can be extracted for display even though the listing is rejected
                    updates["converted_xml"] = state.get("executor_output")
                    updates["errors"] = state.get("errors", []) + [
                        feedback or "Listing rejected — does not meet publication criteria"
                    ]

                return updates

        except Exception as exc:
            logger.exception("planner_node failed: %s", exc)
            return {
                "final_status": "reject",
                "errors": state.get("errors", []) + [f"planner_node error: {exc}"],
            }
