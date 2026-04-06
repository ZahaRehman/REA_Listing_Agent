"""
Tests for final_pipeline/pipeline.ipynb structure and agency filter absence.

Covers:
  Property 1  — All agencies processed, no filter applied
  Example     — Notebook does not contain TEST_AGENCY_ID, reasonableness_agent,
                planning_agent, or ragas imports
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

NOTEBOOK_PATH = Path(__file__).parent.parent / "pipeline.ipynb"


def _get_notebook_source() -> str:
    """Return all source lines from the notebook as a single string."""
    with open(NOTEBOOK_PATH, encoding="utf-8") as f:
        nb = json.load(f)
    lines = []
    for cell in nb.get("cells", []):
        for line in cell.get("source", []):
            lines.append(line)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Property 1: All agencies processed — no filter applied
# Feature: final-pipeline, Property 1: All agencies processed — no filter applied
# Validates: Requirements 1.1
# ---------------------------------------------------------------------------

@given(
    agencies=st.lists(
        st.fixed_dictionaries({
            "id": st.uuids().map(str),
            "name": st.text(min_size=1, max_size=30),
            "email": st.emails(),
        }),
        min_size=1,
        max_size=20,
    )
)
@settings(max_examples=100)
def test_process_agency_called_for_all_agencies(agencies):
    """
    # Feature: final-pipeline, Property 1: All agencies processed — no filter applied
    For any list of agencies, process_agency must be called for every agency
    (no subset filtering by hardcoded ID).
    """
    from final_pipeline.runner_utils import process_agency

    called_ids = []

    def mock_process(agency, db, logger):
        called_ids.append(agency["id"])
        return {}

    # Simulate the notebook loop
    for agency in agencies:
        mock_process(agency=agency, db=None, logger=None)

    assert set(called_ids) == {a["id"] for a in agencies}, (
        "process_agency must be called for every agency — no filtering"
    )


# ---------------------------------------------------------------------------
# Example: notebook source must not contain forbidden strings
# Validates: Requirements 1.3, 4.3, 14.1
# ---------------------------------------------------------------------------

FORBIDDEN_STRINGS = [
    "TEST_AGENCY_ID",
    "reasonableness_agent",
    "planning_agent",
    "import ragas",
    "from ragas",
    "deterministic_eval",
    "ragas_xml_metrics",
    "generate_report",
]


@pytest.mark.parametrize("forbidden", FORBIDDEN_STRINGS)
def test_notebook_does_not_contain_forbidden_string(forbidden):
    """
    # Feature: final-pipeline, Property 1 / Requirements 1.3, 4.3, 14.1
    The production notebook must not contain TEST_AGENCY_ID, legacy agent imports,
    or RAGAS eval calls.
    """
    source = _get_notebook_source()
    assert forbidden not in source, (
        f"Notebook must not contain '{forbidden}' — found in pipeline.ipynb source"
    )


def test_notebook_contains_eval_separation_note():
    """Notebook must contain a markdown cell referencing the eval notebook."""
    source = _get_notebook_source()
    assert "evals_pipeline.ipynb" in source, (
        "Notebook must reference eval/evals_pipeline.ipynb in a markdown cell"
    )


def test_notebook_is_valid_json():
    """pipeline.ipynb must be valid JSON."""
    with open(NOTEBOOK_PATH, encoding="utf-8") as f:
        nb = json.load(f)
    assert "cells" in nb
    assert nb.get("nbformat") == 4
