"""
final_pipeline/runner_utils.py

Production-ready processing utilities for the Final Pipeline.
No reasonableness_agent, no planning_agent, no team_queue writes.
Pre-validates each listing (rental / restricted country) before calling the agentic graph.
"""
from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import re
import time
import uuid
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("pipeline")

# ---------------------------------------------------------------------------
# Constants reused from the validator node
# ---------------------------------------------------------------------------

RESTRICTED_COUNTRIES: dict[str, str] = {
    "ID": "Indonesia", "KH": "Cambodia", "PH": "Philippines", "TH": "Thailand",
    "MM": "Myanmar", "CU": "Cuba", "IR": "Iran", "KP": "North Korea",
    "SY": "Syria", "RU": "Russia", "BY": "Belarus", "VE": "Venezuela",
    "SD": "Sudan", "ZW": "Zimbabwe",
}

RENTAL_CHANNELS: frozenset[str] = frozenset({"rent", "rental", "lease"})
RENTAL_ROOT_TAGS: frozenset[str] = frozenset({"holidayrental", "rental"})

# ---------------------------------------------------------------------------
# Per-file counters
# ---------------------------------------------------------------------------

@dataclass
class FileCounters:
    new_listings: int = 0
    updated_listings: int = 0
    reactivated_listings: int = 0
    inactivated_listings: int = 0
    rejected_listings: int = 0
    failed_to_transform: int = 0

    def as_json(self) -> dict:
        return {
            "new_listings": self.new_listings,
            "updated_listings": self.updated_listings,
            "reactivated_listings": self.reactivated_listings,
            "inactivated_listings": self.inactivated_listings,
            "rejected_listings": self.rejected_listings,
            "failed_to_transform": self.failed_to_transform,
        }

# ---------------------------------------------------------------------------
# Pre-validation gate (Requirements 15.1, 15.2, 15.4)
# ---------------------------------------------------------------------------

def pre_validate_listing(raw_xml: str) -> tuple[bool, str]:
    """
    Inspect a single listing XML element before sending it to the agentic graph.

    Returns (should_reject: bool, reason: str).

    Rejects when:
    - Root tag is a rental/holiday-rental type
    - channel / listingType field resolves to a rental value
    - Address fields contain a restricted country name or ISO code
    """
    if not raw_xml or not raw_xml.strip():
        return True, "Empty listing XML"

    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError as exc:
        return True, f"XML parse error: {exc}"

    # --- Rental check ---
    root_tag = root.tag.lower() if isinstance(root.tag, str) else ""
    if root_tag in RENTAL_ROOT_TAGS:
        return True, f"Rental listing rejected (root tag: <{root.tag}>)"

    # Check for rental child element (VANVAN format: <listing><rental>)
    for child in root:
        if child.tag.lower() in RENTAL_ROOT_TAGS:
            return True, f"Rental listing rejected (child tag: <{child.tag}>)"

    # Check channel / listingType fields
    channel = (
        root.findtext(".//listing-channel")
        or root.findtext(".//channel")
        or root.findtext(".//listingType")
        or root.findtext(".//ListingType")
        or ""
    ).strip().lower()
    if channel in RENTAL_CHANNELS:
        return True, f"Rental listing rejected (channel: {channel})"

    # --- Restricted country check ---
    # Primary: explicit <country> element
    src_country = (
        root.findtext(".//country") or root.findtext(".//Country") or ""
    ).strip().upper()

    if len(src_country) == 2 and src_country in RESTRICTED_COUNTRIES:
        return True, f"Restricted country rejected: {RESTRICTED_COUNTRIES[src_country]} ({src_country})"

    if len(src_country) > 2:
        matched = next(
            (name for iso, name in RESTRICTED_COUNTRIES.items()
             if name.lower() == src_country.lower()),
            None,
        )
        if matched:
            return True, f"Restricted country rejected: {matched}"

    # Secondary: scan address text fields
    addr_text = " ".join(filter(None, [
        root.findtext(".//suburb"), root.findtext(".//Suburb"),
        root.findtext(".//area"), root.findtext(".//Area"),
        root.findtext(".//city"), root.findtext(".//City"),
        root.findtext(".//town"), root.findtext(".//Town"),
        root.findtext(".//state"), root.findtext(".//State"),
        root.findtext(".//municipality"), root.findtext(".//Municipality"),
        root.findtext(".//district"), root.findtext(".//District"),
        root.findtext(".//region"), root.findtext(".//Region"),
        root.findtext(".//locality"), root.findtext(".//Locality"),
        root.findtext(".//streetAddress"), root.findtext(".//displayAddress"),
        root.findtext(".//address"), root.findtext(".//Address"),
    ])).lower()

    if addr_text:
        for iso, name in RESTRICTED_COUNTRIES.items():
            if re.search(r'\b' + re.escape(name.lower()) + r'\b', addr_text):
                return True, f"Restricted country rejected: {name}"

    return False, ""

# ---------------------------------------------------------------------------
# DB column mapping helpers (Tasks 3, Requirements 5.1-5.3, 6.1-6.4)
# ---------------------------------------------------------------------------

def _map_structural_status(passed: bool) -> str:
    """Map validator_result.passed to DB structural_validation_status value."""
    return "pass" if passed else "fail"


def _map_sanity_status(sanity: dict) -> str:
    """
    Map evaluator sanity dict to DB sanity_check_status.
    Returns 'FIX' when check_required=True or status='check_extraction'.
    """
    raw = sanity.get("status", "PASS")
    check_required = sanity.get("check_required", False)
    if check_required or raw == "check_extraction":
        return "FIX"
    if raw == "FAIL":
        return "FAIL"
    return "PASS"


def _build_ui_sanity_response(sanity: dict, mapped_status: str) -> dict:
    """Build the structured JSON shape expected by the admin UI."""
    rationale = sanity.get("rationale") or sanity.get("message", "")
    price_direction = sanity.get("price_direction", "none")
    extraction_status = sanity.get("extraction_status", "unknown")
    raw_status = sanity.get("status", "PASS")
    check_required = sanity.get("check_required", False)

    failures: list = []
    warnings: list = []

    if raw_status == "check_extraction":
        failures.append("Price is significantly above market range — extraction may be incorrect.")
        if extraction_status == "incorrect":
            failures.append("Extracted price does not match source document value.")
    elif raw_status == "FAIL" and price_direction == "low":
        failures.append("Price is suspiciously low for this property type and location.")
    elif check_required and price_direction == "high":
        warnings.append("Price is above typical market range — manual verification recommended.")

    if not failures and not warnings:
        failures = sanity.get("failures", [])

    return {
        "overall_status": mapped_status,
        "suggested_fixes": sanity.get("suggested_fixes", []),
        "pricing_check": {
            "status": mapped_status,
            "reasonableness": sanity.get("reasonableness", ""),
            "rationale": rationale,
            "warnings": warnings,
            "failures": failures,
        },
        "summary": {
            "overall_rationale": rationale,
            "all_warnings": warnings,
            "all_failures": failures,
        },
    }


def _build_warning_sanity_response(note: str) -> dict:
    """
    Build a FIX-status sanity response for publish_with_warning listings.
    No team_queue write — flagging is done via sanity_check_status=FIX only.
    """
    return {
        "overall_status": "FIX",
        "suggested_fixes": [],
        "pricing_check": None,
        "summary": {
            "overall_rationale": (
                f"Listing status is '{note}' — manual admin review required "
                "before this listing remains published on REA."
            ),
            "all_warnings": [f"Listing marked as: {note}"],
            "all_failures": [],
        },
    }


def _merge_sanity_and_warning(sanity: dict, mapped_status: str, note: str) -> dict:
    """Merge price sanity detail with a listing-status warning. Forces FIX overall."""
    base = _build_ui_sanity_response(sanity, mapped_status)
    base["overall_status"] = "FIX"
    if base.get("pricing_check"):
        base["pricing_check"]["status"] = "FIX"
    base["summary"]["all_warnings"].insert(0, f"Listing marked as: {note}")
    base["summary"]["overall_rationale"] = (
        f"Listing status is '{note}'. " + base["summary"]["overall_rationale"]
    )
    return base

# ---------------------------------------------------------------------------
# Worker: single listing job (Requirements 4.1-4.4)
# ---------------------------------------------------------------------------

PROGRESS_EVERY = int(os.getenv("LISTING_PROGRESS_EVERY", "10"))
DEFAULT_WORKERS = min(32, max(4, (os.cpu_count() or 4) * 2))
MAX_WORKERS = int(os.getenv("LISTING_WORKERS", str(DEFAULT_WORKERS)))


def _process_listing_job(job: dict) -> dict:
    """
    Worker entrypoint for a single listing job.

    Calls the 4-node LangGraph agentic pipeline (Planner -> Executor -> Validator -> Evaluator).
    Does NOT call reasonableness_agent or planning_agent.
    Does NOT write to team_queue.

    Args:
        job: dict with keys job_id, listing_id, agency_id, raw_content,
             session_id, agency, is_new, old_listing_id.

    Returns:
        Normalised result dict for db.save_pipeline_result().
    """
    from logger_utils import get_logger as _get_logger
    
    job_id = job["job_id"]
    listing_id = job["listing_id"]
    agency_id = job["agency_id"]

    # CRITICAL: Configure logging BEFORE importing agentic_pipeline
    # This ensures agentic_pipeline.* loggers inherit the file/console handlers
    _logger, _ = _get_logger("pipeline")
    
    # Now import agentic_pipeline - loggers will be properly configured
    from agentic_pipeline.runner import run_agentic_pipeline

    # Re-init telemetry in worker process (respects PHOENIX_ENABLED env var)
    # Only call setup_telemetry if Phoenix is enabled to avoid unnecessary imports
    if os.environ.get("PHOENIX_ENABLED", "false").lower() == "true":
        from agentic_pipeline.telemetry import setup_telemetry as _setup_telemetry
        _setup_telemetry()

    start = time.perf_counter()
    try:
        _logger.info(f"[worker] ▶️ start job={job_id} agency={agency_id} listing={listing_id}")

        result = run_agentic_pipeline(
            raw_xml=job["raw_content"],
            listing_id=listing_id,
            agency_profile=job["agency"],
            max_iterations=5,
        )

        final_status = result["final_status"]
        status = "success" if final_status in ("publish", "publish_with_warning") else "validation_failed"

        elapsed = time.perf_counter() - start
        _logger.info(
            f"[worker] ✅ done job={job_id} agency={agency_id} listing={listing_id} "
            f"final_status={final_status} status={status} took={elapsed:.2f}s"
        )

        return {
            "job_id": job_id,
            "status": status,
            "listing_id": listing_id,
            "session_id": job["session_id"],
            "raw_content": job["raw_content"],
            "formatted_content": result.get("converted_xml"),
            "transformation_status": result["transformation_status"],
            "feedback_message": "; ".join(result.get("errors", [])) or None,
            "warning_note": result.get("warning_note"),
            "validator_result": result.get("validator_result"),
            "evaluator_assessment": result.get("evaluator_assessment"),
            "listing_details": None,
            "is_new": job["is_new"],
            "old_listing_id": job.get("old_listing_id"),
            "elapsed": elapsed,
        }

    except Exception as exc:
        elapsed = time.perf_counter() - start
        _logger.error(
            f"[worker] ❌ fail job={job_id} agency={agency_id} listing={listing_id} "
            f"error={exc} took={elapsed:.2f}s"
        )
        return {
            "job_id": job_id,
            "status": "worker_exception",
            "listing_id": listing_id,
            "session_id": job["session_id"],
            "raw_content": job["raw_content"],
            "formatted_content": None,
            "transformation_status": None,
            "feedback_message": f"Worker error: {exc}",
            "warning_note": None,
            "validator_result": None,
            "evaluator_assessment": None,
            "listing_details": None,
            "is_new": job["is_new"],
            "old_listing_id": job.get("old_listing_id"),
            "elapsed": elapsed,
        }

# ---------------------------------------------------------------------------
# Agency context helpers (ported from pipeline.ipynb)
# ---------------------------------------------------------------------------

def gather_agency_context(*, db, agency: dict, agency_base_dir: str, logger) -> list[dict]:
    """
    Discover XML files for an agency and align them with upload sessions.
    Returns list of file metadata dicts.
    """
    import os
    from os import walk
    from os.path import join
    from pipeline_utils import compute_file_hash

    agency_id = agency["id"]
    agency_name = agency["name"]
    xml_files: list[dict] = []

    if not os.path.exists(agency_base_dir):
        logger.warning(f"[{agency_name}] ⚠️ Directory missing: {agency_base_dir}")
        return []

    for root_dir, _, files in walk(agency_base_dir):
        for file in files:
            if not file.endswith(".xml"):
                continue
            full_path = join(root_dir, file)
            upload_method = "manual" if "manual_uploads" in full_path else "sftp"
            try:
                session = None
                file_hash = None
                if upload_method == "manual":
                    file_hash = compute_file_hash(full_path)
                    session = db.find_upload_session_by_hash(
                        agency_id=agency_id, upload_method="manual", file_hash=file_hash)
                    if session is None:
                        # Fallback for old sessions recorded before hash support
                        session = db.find_upload_session_by_filename(
                            agency_id=agency_id, upload_method="manual", file_name=file)
                else:
                    file_hash = compute_file_hash(full_path)
                    session = db.find_upload_session_by_hash(
                        agency_id=agency_id, upload_method="sftp", file_hash=file_hash)

                session_id = session["id"] if session else None
                session_status = session.get("status") if session else None

                if session_status in ("rejected", "processed"):
                    logger.info(f"[{agency_name}] 🚫 Skipping '{file}' — already '{session_status}'.")
                    continue

                if session_id and session_status not in ("pending", "validated"):
                    db.update_upload_session_metadata(upload_id=session_id, status="pending", action="")
                    logger.info(f"[{agency_name}] 📌 Marked '{file}' as pending.")

                xml_files.append({
                    "path": full_path, "file_name": file,
                    "upload_method": upload_method,
                    "session_id": session_id, "session_status": session_status,
                    "file_hash": file_hash,
                })
            except Exception as exc:
                logger.error(f"[{agency_name}] ❌ Session lookup failed for '{file}': {exc}")
                xml_files.append({
                    "path": full_path, "file_name": file,
                    "upload_method": upload_method,
                    "session_id": None, "session_status": None, "file_hash": None,
                })

    if not xml_files:
        logger.warning(f"[{agency_name}] 📭 No XML files found under {agency_base_dir}.")
    logger.info(f"[{agency_name}] 📦 Found {len(xml_files)} XML files to consider.")
    return xml_files


def gather_agency_maps(db, logger, agency_id: str, agency_name: str) -> dict:
    """Preload active and inactive listing state for an agency."""
    try:
        active_listings = db.get_active_listings_for_agency(agency_id)
        inactive_listings = db.get_inactive_listings_for_agency(agency_id)
    except Exception as exc:
        logger.error(f"[{agency_name}] ❌ Failed to preload listing state: {exc}")
        active_listings, inactive_listings = [], []

    active_map = {l["property_listing_id"]: l["raw_content"] for l in active_listings}
    inactive_map = {l["property_listing_id"]: l["raw_content"] for l in inactive_listings}
    return {
        "active_map": active_map, "inactive_map": inactive_map,
        "active_listings": active_listings, "inactive_listings": inactive_listings,
        "active_ids": set(active_map.keys()), "inactive_ids": set(inactive_map.keys()),
    }

# ---------------------------------------------------------------------------
# Main per-agency file processor (Requirements 4.1-4.4, 15.1-15.4)
# ---------------------------------------------------------------------------

def process_agency(agency: dict, db, logger) -> dict:
    """
    Full per-agency processing loop.

    Steps:
      1. Gather XML files + preload DB listing state
      2. Validate each XML file (sample-based)
      3. Parse validated XML into Listing objects
      4. Pre-validate each listing (rental / restricted country gate)
      5. Build job list (new / changed / failed listings only)
      6. Run agentic pipeline in parallel via ProcessPoolExecutor
      7. Persist results via db.save_pipeline_result()
      8. Deactivate listings absent from current feed
      9. Finalise upload sessions + send confirmation emails

    Returns summary_metrics dict aggregated across all files.
    """
    from listing import Listing
    from validation_utils import (
        validate_xml_file, send_rejection_email,
        send_processing_confirmation_email, parse_xml_file_to_elements,
    )
    from llm_utils import extract_id_path
    # config is co-located in final_pipeline/ — import directly
    try:
        from config import is_emails_enabled
    except ImportError:
        from final_pipeline.config import is_emails_enabled
    from deepdiff import DeepDiff

    agency_id = agency["id"]
    agency_name = agency["name"]
    agency_id_path = agency.get("id_path")
    # Use absolute path so it always resolves to final_pipeline/sftp_download/
    # regardless of where the notebook kernel was launched from.
    _base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sftp_download")
    agency_base_dir = os.path.join(_base, agency_name)

    logger.info("\n" + "=" * 80)
    logger.info(f"🏢 Processing AGENCY: {agency_name} (ID: {agency_id}) | MAX_WORKERS={MAX_WORKERS}")
    logger.info("=" * 80 + "\n")

    # 1) Gather XML files + preload state
    xml_files = gather_agency_context(db=db, agency=agency, agency_base_dir=agency_base_dir, logger=logger)
    agency_maps = gather_agency_maps(db, logger, agency_id, agency_name)
    active_map = agency_maps["active_map"]
    inactive_map = agency_maps["inactive_map"]
    active_ids = agency_maps["active_ids"]

    counters: dict = defaultdict(FileCounters)
    last_validated_session_id: str | None = None
    parsed_listings: list = []

    if not xml_files:
        logger.info(f"[{agency_name}] 📭 No XML files to process. Skipping agency.")
        return _aggregate_counters(counters)

    # 2) Validate XML files
    for xml_file in xml_files:
        xml_file_path = xml_file["path"]
        file_name = xml_file["file_name"]
        session_id = xml_file["session_id"]
        session_status = xml_file["session_status"]

        if session_status == "validated":
            logger.info(f"[{agency_name}] 📌 Skipping validation for '{file_name}' — already validated.")
            xml_file["validated"] = True
            continue

        verdict = validate_xml_file(xml_path=xml_file_path, agency=agency, db=db, sample_n=10)
        agency_id_path = verdict.get("agency_id_path") or agency_id_path

        if not verdict["ok"]:
            xml_file["validated"] = False
            logger.error(f"[{agency_name}] ❌ Validation failed for '{file_name}': {verdict['message']}")
            if session_id:
                db.update_upload_session_metadata(upload_id=session_id, status="rejected", action=verdict["message"])
            if is_emails_enabled():
                try:
                    send_rejection_email(agency.get("email"), agency_name, reason="validation_failed", summary=verdict["message"])
                except Exception as exc:
                    logger.warning(f"[{agency_name}] ⚠️ Rejection email failed: {exc}")
            continue

        xml_file["validated"] = True
        last_validated_session_id = session_id or last_validated_session_id
        if session_id:
            db.update_upload_session_metadata(upload_id=session_id, status="validated", action=verdict["message"])
        logger.info(f"[{agency_name}] ✅ Validation successful for '{file_name}'.")

    # 3) Parse validated XML -> Listing objects
    _agents_and_contact = db.get_agents_and_contact_preference(agency_id)
    _seen_ids: set = set()

    for xml_file in xml_files:
        if not xml_file.get("validated"):
            continue
        xml_file_path = xml_file["path"]
        elements = parse_xml_file_to_elements(xml_file_path)
        logger.info(f"[{agency_name}] 🌿 Loaded {len(elements)} element(s) from '{xml_file_path}'")

        file_count = 0
        for child in elements:
            listing_obj = Listing(agency_id=agency_id, xml_element=child)
            listing_obj.agents_and_contact_preference = _agents_and_contact
            listing_obj.upload_session_id = xml_file["session_id"]
            raw_content = listing_obj.raw_content

            # Learn id_path if missing
            if not agency_id_path:
                try:
                    agency_id_path = extract_id_path(raw_content)
                    db.update_agency_id_path(agency_id, agency_id_path)
                except Exception:
                    pass

            prop_id = listing_obj.extract_unique_id(agency_id_path) if agency_id_path else None
            if not prop_id or not str(prop_id).strip():
                try:
                    agency_id_path = extract_id_path(raw_content)
                    db.update_agency_id_path(agency_id, agency_id_path)
                    prop_id = listing_obj.extract_unique_id(agency_id_path)
                except Exception:
                    pass

            if not prop_id or not str(prop_id).strip():
                logger.error(f"[{agency_name}] 🚫 Missing listing ID — rejecting.")
                # Assign a fallback ID so the DB row is queryable
                import uuid as _uuid
                listing_obj.property_listing_id = f"unknown-{_uuid.uuid4().hex[:12]}"
                db.record_listing_rejection(listing_obj, "Listing did not include a unique Listing ID.", reason="listing_id")
                counters[xml_file["session_id"]].rejected_listings += 1
                continue

            # Deduplicate across files
            if prop_id in _seen_ids:
                parsed_listings = [l for l in parsed_listings if l.property_listing_id != prop_id]
            _seen_ids.add(prop_id)
            listing_obj.property_listing_id = prop_id
            parsed_listings.append(listing_obj)
            file_count += 1

        logger.info(f"[{agency_name}] 📄 Parsed {file_count} listing(s) from '{xml_file_path}'")

    if not parsed_listings:
        logger.info(f"[{agency_name}] 🚫 No valid listings found post-parse. Skipping.")
        return _aggregate_counters(counters)

    logger.info(f"[{agency_name}] 📦 Parsed total {len(parsed_listings)} listing(s)")

    # 4) Index + 5) Build job list
    all_incoming: dict[str, Any] = {}
    jobs: list[dict] = []
    skipped_unchanged = 0

    for listing_obj in parsed_listings:
        listing_id = listing_obj.property_listing_id
        raw_content = listing_obj.raw_content
        sess_id = listing_obj.upload_session_id

        # Pre-validation gate — reject rentals and restricted countries before LLM
        should_reject, reason = pre_validate_listing(raw_content)
        if should_reject:
            logger.warning(f"[{agency_name}] 🚫 Pre-validation rejected {listing_id}: {reason}")
            listing_obj.transformation_status = "rejected"
            listing_obj.feedback_message = reason
            listing_obj.is_active = False
            # Add to all_incoming BEFORE rejecting so save_pipeline_result can find it
            all_incoming[listing_id] = listing_obj
            db.record_listing_rejection(listing_obj, reason, reason="incomplete_address")
            counters[sess_id].rejected_listings += 1
            continue

        # Fetch DB match
        try:
            matched = db.get_latest_listing(agency_id, listing_id)
        except Exception as exc:
            logger.error(f"[{agency_name}] ❌ DB lookup error for {listing_id}: {exc}")
            matched = None

        if matched:
            listing_obj.transformation_status = matched["transformation_status"]
            listing_obj._matched_db_row = matched

        all_incoming[listing_id] = listing_obj

        is_active = listing_id in active_map
        is_inactive = listing_id in inactive_map
        existing_content = active_map.get(listing_id) or inactive_map.get(listing_id)

        if is_active and is_inactive:
            logger.warning(f"[{agency_name}] ⚠️ {listing_id} in both maps — skipping.")
            continue

        # Unchanged content
        if (is_active or is_inactive) and existing_content == raw_content:
            if is_inactive and listing_obj.transformation_status != "failed":
                old = db.get_latest_listing(agency_id, listing_id)
                if old:
                    db.reactivate_listing(old["id"])
                    counters[sess_id].reactivated_listings += 1
            elif is_inactive and listing_obj.transformation_status == "failed":
                _matched = getattr(listing_obj, "_matched_db_row", None)
                jobs.append(_build_job(agency_id, agency, listing_id, sess_id, raw_content,
                                       listing_obj, is_new=False, matched=_matched))
            else:
                skipped_unchanged += 1
            continue

        # Changed or new
        _matched = getattr(listing_obj, "_matched_db_row", None)
        is_new = not (is_active or is_inactive)
        if not is_new and _matched:
            try:
                diff = DeepDiff(_matched["raw_content"], raw_content, ignore_order=True).to_dict()
                diff_text = diff.get("values_changed", {}).get("root", {}).get("diff", json.dumps(diff))
                db.record_diff(listing_id=_matched["id"], diff=diff_text)
            except Exception:
                pass
        jobs.append(_build_job(agency_id, agency, listing_id, sess_id, raw_content,
                               listing_obj, is_new=is_new, matched=_matched))

    logger.info(f"[{agency_name}] 🧾 Job summary: jobs={len(jobs)} skipped_unchanged={skipped_unchanged}")

    # 6) Run parallel agentic pipeline
    results: list[dict] = []
    worker_exceptions: list[dict] = []  # Track worker crashes separately
    if jobs:
        logger.info(f"[{agency_name}] 🧵 Starting pool: workers={MAX_WORKERS} | enqueue={len(jobs)}")
        pool_start = time.perf_counter()
        with concurrent.futures.ProcessPoolExecutor(max_workers=MAX_WORKERS) as ex:
            futs = [ex.submit(_process_listing_job, job) for job in jobs]
            done = success = errors = 0
            for f in concurrent.futures.as_completed(futs):
                try:
                    res = f.result()
                    results.append(res)
                    done += 1
                    if res.get("status") == "success":
                        success += 1
                    else:
                        errors += 1
                    if done % PROGRESS_EVERY == 0 or done == len(futs):
                        logger.info(f"[{agency_name}] ⏱️ {done}/{len(futs)} (ok={success} err={errors})")
                except Exception as exc:
                    done += 1
                    errors += 1
                    logger.error(f"[{agency_name}] ❌ Worker exception: {exc}")
                    # Track which job failed for session status tracking
                    worker_exceptions.append({"error": str(exc), "type": type(exc).__name__})
        logger.info(f"[{agency_name}] ✅ Pool done in {time.perf_counter()-pool_start:.2f}s")
        
        # Log summary of worker failures
        if worker_exceptions:
            logger.warning(
                f"[{agency_name}] ⚠️ {len(worker_exceptions)} worker(s) crashed. "
                f"Successful: {success}/{len(jobs)}, Failed: {errors}/{len(jobs)}"
            )
    else:
        logger.info(f"[{agency_name}] 💤 No jobs to run.")

    # 7) Persist results
    for res in results:
        sess_id = res["session_id"]
        listing_id = res["listing_id"]
        status = res["status"]
        logger.info(f"[{agency_name}] 📥 Persisting {listing_id} status={status}")
        save_result = db.save_pipeline_result(
            res=res, agency_id=agency_id, agency_name=agency_name,
            all_incoming_listings=all_incoming,
            skip_team_queue=True,  # Final Pipeline never writes to team_queue
        )
        if save_result["success"]:
            if save_result["is_new"]:
                counters[sess_id].new_listings += 1
            else:
                counters[sess_id].updated_listings += 1
        elif status == "validation_failed":
            counters[sess_id].rejected_listings += 1
        else:
            counters[sess_id].failed_to_transform += 1

    # # 8) Deactivate removed listings
    # incoming_ids = set(all_incoming.keys())
    # if xml_files and parsed_listings:
    #     to_deactivate = active_ids - incoming_ids
    #     if to_deactivate:
    #         logger.info(f"[{agency_name}] 🧹 Deactivating {len(to_deactivate)} listing(s).")
    #         count = db.batch_deactivate_flag_only(list(to_deactivate), agency_id=agency_id)
    #         counters[last_validated_session_id].inactivated_listings += count
    #         logger.info(f"[{agency_name}] ✅ Deactivated {count} listing(s).")
    #     else:
    #         logger.info(f"[{agency_name}] 🧹 No deactivations needed.")

    # 9) Finalise sessions + emails
    # Track session-level success/failure for proper status marking.
    # "rejected" = LLM decided validation_failed (normal outcome, not a crash)
    # "crashed"  = worker_exception (actual process failure)
    session_job_counts: dict = defaultdict(lambda: {"total": 0, "success": 0, "rejected": 0, "crashed": 0})
    for job in jobs:
        sess_id = job["session_id"]
        session_job_counts[sess_id]["total"] += 1
    
    for res in results:
        sess_id = res["session_id"]
        status = res.get("status")
        if status == "success":
            session_job_counts[sess_id]["success"] += 1
        elif status == "validation_failed":
            # LLM rejected the listing — this is a normal, expected outcome
            session_job_counts[sess_id]["rejected"] += 1
        else:
            # worker_exception or unknown — actual crash
            session_job_counts[sess_id]["crashed"] += 1
    
    for xml_file in xml_files:
        file_name = xml_file["file_name"]
        session_id = xml_file["session_id"]
        if not session_id:
            continue
        
        if xml_file.get("validated"):
            # Determine session status based on worker results
            job_stats = session_job_counts.get(session_id, {"total": 0, "success": 0, "rejected": 0, "crashed": 0})
            processed = job_stats["success"] + job_stats["rejected"]
            
            if job_stats["total"] == 0:
                # No jobs were created — either all listings unchanged or all pre-rejected
                pre_rejected = counters.get(session_id, FileCounters()).rejected_listings
                session_status = "processed"
                if pre_rejected > 0:
                    status_action = f"All {pre_rejected} listing(s) rejected in pre-validation (rental or restricted country)"
                else:
                    status_action = "No changes detected - all listings unchanged"
            elif job_stats["crashed"] > 0 and job_stats["success"] == 0 and job_stats["rejected"] == 0:
                # All workers crashed — mark as processed so UI shows final state, not stale "validated"
                session_status = "processed"
                status_action = f"Processing error: all {job_stats['crashed']} worker(s) crashed. No listings were published."
                logger.error(f"[{agency_name}] ❌ Session '{file_name}' — all {job_stats['crashed']} worker(s) crashed, marked as processed")
            elif processed > 0 and job_stats["crashed"] > 0:
                # Some processed, some crashed
                session_status = "processed"
                status_action = f"Partial: {processed}/{job_stats['total']} listings processed ({job_stats['crashed']} worker crash(es))"
                logger.warning(f"[{agency_name}] ⚠️ Session '{file_name}' partially processed with {job_stats['crashed']} crash(es)")
            elif job_stats["success"] > 0 and job_stats["rejected"] > 0:
                # Mix of published and LLM-rejected — normal partial outcome
                session_status = "processed"
                status_action = f"Partial success: {job_stats['success']}/{job_stats['total']} listings published, {job_stats['rejected']} rejected by validation"
                logger.warning(f"[{agency_name}] ⚠️ Session '{file_name}' partially processed: {job_stats['success']}/{job_stats['total']} succeeded")
            elif job_stats["success"] == 0 and job_stats["rejected"] > 0:
                # All listings were rejected by LLM (withdrawn, rental, etc.) — still processed normally
                session_status = "processed"
                status_action = f"All {job_stats['rejected']} listing(s) rejected by validation"
                logger.info(f"[{agency_name}] ℹ️ Session '{file_name}' processed — all listings rejected by validation")
            else:
                # All succeeded
                session_status = "processed"
                status_action = f"All {job_stats['success']} listing(s) processed successfully"
            
            db.update_upload_session_metadata(upload_id=session_id, status=session_status, action=status_action)
            logger.info(f"[{agency_name}] ✅ Marked '{file_name}' as {session_status}.")
        
        try:
            db.add_processing_summary(
                agency_id=agency_id, upload_session_id=session_id,
                metrics=counters[session_id].as_json(),
            )
        except Exception as exc:
            logger.error(f"[{agency_name}] ❌ Failed to store processing summary: {exc}")

        # Only send confirmation email if session was successfully processed
        if xml_file.get("validated") and session_status == "processed" and agency.get("email") and is_emails_enabled():
            try:
                send_processing_confirmation_email(
                    agency_email=agency.get("email"), agency_name=agency_name,
                    file_name=file_name, summary_metrics=counters[session_id].as_json(),
                )
                logger.info(f"[{agency_name}] ✅ Sent processing confirmation email for '{file_name}' to {agency.get('email')}")
            except Exception as exc:
                logger.error(f"[{agency_name}] ❌ Confirmation email failed: {exc}")

    return _aggregate_counters(counters)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _build_job(agency_id, agency, listing_id, sess_id, raw_content, listing_obj, *, is_new, matched) -> dict:
    entry_ts = (matched.get("entry_timestamp") or matched.get("created_at")) if matched else None
    agents_pref = getattr(listing_obj, "agents_and_contact_preference", None) or {}

    # Merge agent data into a copy of the agency dict so it flows into agency_profile
    agency_with_agents = {
        **agency,
        "agents": agents_pref.get("agents", []),
        "contact_preference": agents_pref.get("contact_preference", "append"),
    }

    return {
        "job_id": f"J-{uuid.uuid4().hex[:8]}",
        "agency_id": agency_id,
        "agency": agency_with_agents,
        "listing_id": listing_id,
        "session_id": sess_id,
        "raw_content": raw_content,
        "agents_and_contact_preference": agents_pref,
        "edit": not is_new,
        "entry_timestamp": entry_ts,
        "is_new": is_new,
        "old_listing_id": matched["id"] if matched else None,
    }


def _aggregate_counters(counters: dict) -> dict:
    """Sum all FileCounters into a single summary_metrics dict."""
    total = FileCounters()
    for fc in counters.values():
        total.new_listings += fc.new_listings
        total.updated_listings += fc.updated_listings
        total.reactivated_listings += fc.reactivated_listings
        total.inactivated_listings += fc.inactivated_listings
        total.rejected_listings += fc.rejected_listings
        total.failed_to_transform += fc.failed_to_transform
    return total.as_json()
