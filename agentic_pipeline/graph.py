"""LangGraph conversion graph — assembles all 4 nodes with conditional routing."""
from __future__ import annotations

from langgraph.graph import END, StateGraph

from agentic_pipeline.nodes.evaluator import evaluator_node
from agentic_pipeline.nodes.executor import executor_node
from agentic_pipeline.nodes.planner import planner_node
from agentic_pipeline.nodes.validator import validator_node
from agentic_pipeline.state import GraphState


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

def router(state: GraphState) -> str:
    """
    Conditional edge function — reads planner_decision and routes accordingly.

    Returns:
      "executor"  — when planner_decision is "proceed" (first pass)
      "planner"   — when planner_decision is "retry" and iteration < max_iterations
      END         — for publish, publish_with_warning, reject, or retry at max
    """
    decision = state.get("planner_decision")
    final_status = state.get("final_status")

    # Reject always terminates (covers system errors and business rejections)
    if final_status == "reject":
        return END

    if decision == "proceed":
        return "executor"

    if decision == "retry":
        if state.get("iteration", 1) < state.get("max_iterations", 5):
            return "planner"
        return END  # max iterations reached — Planner already set reject

    # publish, publish_with_warning → terminate
    return END


# ---------------------------------------------------------------------------
# Graph assembly
# ---------------------------------------------------------------------------

def build_conversion_graph():
    """Build and compile the LangGraph conversion graph."""
    g = StateGraph(GraphState)

    # Register nodes
    g.add_node("planner", planner_node)
    g.add_node("executor", executor_node)
    g.add_node("validator", validator_node)
    g.add_node("evaluator", evaluator_node)

    # Entry point
    g.set_entry_point("planner")

    # Fixed edges: executor → validator → evaluator → planner (decision pass)
    g.add_edge("executor", "validator")
    g.add_edge("validator", "evaluator")
    g.add_edge("evaluator", "planner")

    # Conditional edge from planner: proceed → executor, retry → planner, else → END
    g.add_conditional_edges(
        "planner",
        router,
        {
            "executor": "executor",
            "planner": "planner",
            END: END,
        },
    )

    return g.compile()


# Module-level compiled graph (lazy singleton)
_graph = None


def get_graph():
    """Return the compiled conversion graph (singleton)."""
    global _graph
    if _graph is None:
        _graph = build_conversion_graph()
    return _graph
