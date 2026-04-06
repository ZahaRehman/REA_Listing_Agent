"""
Planning Agent for real estate listing extraction.

This module provides planning functionality to analyze raw XML listings
and generate extraction strategies before the actual extraction process.
"""

import json
from typing import Dict, Optional
from json_utils import loads_strict, load_json_loose
from prompts import PLANNING_AGENT_PROMPT
from gcp_session import svc
from logger_utils import get_logger

logger, _ = get_logger("pipeline")


class PlanningAgent:
    """
    Handles planning and strategy generation for listing extraction.
    Analyzes raw XML and produces a strategy document to guide extraction agents.
    """

    def __init__(self, db=None):
        self.db = db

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
            # Load agency profile (optional, returns empty dict for now)
            agency_profile = self._load_agency_profile(agency_id)

            # Build prompt with XML
            prompt = PLANNING_AGENT_PROMPT.format(raw_xml=raw_xml)

            # Call LLM with prompt
            if client:
                response_text, _ = await svc.call_llm_async(
                    prompt=prompt,
                    response_format="json",
                    client=client
                )
            else:
                # Fallback to sync call if no client provided
                from gcp_session import gcp_client_session
                async with gcp_client_session() as async_client:
                    response_text, _ = await svc.call_llm_async(
                        prompt=prompt,
                        response_format="json",
                        client=async_client
                    )

            # Parse JSON response
            strategy = load_json_loose(response_text, context="PLANNING_AGENT_PROMPT")

            if not strategy:
                logger.warning("⚠️ Planning Agent returned empty strategy")
                return None

            logger.info("✅ Planning Agent generated strategy successfully")
            return strategy

        except Exception as e:
            logger.warning(f"⚠️ Planning Agent failed (graceful fallback): {e}")
            return None

    def _load_agency_profile(self, agency_id: str) -> dict:
        """
        Load agency profile summary from database.

        Args:
            agency_id: Agency ID

        Returns:
            Agency profile dict or empty dict if not available
        """
        # For now, return empty dict
        # Future enhancement: load from database
        return {}
