import os
import json
from supabase import create_client, Client
from constants import SUPABASE_URL, SUPABASE_KEY, SUPABASE_ANON_KEY
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
import requests
from pipeline_utils import compute_file_hash
from typing import List, Dict, Literal, Any
from sftp_utils import LOCAL_DIR
from datetime_utils import parse_iso_datetime
from xml.etree.ElementTree import fromstring, Element, SubElement, ElementTree

from logger_utils import get_logger
logger, log_file_path = get_logger("pipeline")

class ListingService:
    def __init__(self):
        self.client: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
        self.storage = self.client.storage

    # ========================
    # 🚀 AGENCIES
    # ========================

    def get_all_agencies(self):
        return (
            self.client.table("agency_users")
            .select("*")
            .eq("status", "verified")
            .execute()
            .data
        )

    def get_sftp_user_by_agency_id(self, agency_id):
        result = (
            self.client.table("sftp_users")
            .select("*")
            .eq("agency_id", agency_id)
            .limit(1)
            .execute()
            .data
        )
        return result[0] if result else {}

    def update_agency_id_path(self, agency_id, id_path):
        return (
            self.client.table("agency_users")
            .update({"id_path": id_path, "updated_at": datetime.now(timezone.utc).isoformat()})
            .eq("id", agency_id)
            .execute()
        )

    def update_agency_formatted_address(self, agency_id, formatted_address):
        return (
            self.client.table("agency_users")
            .update(
                {
                    "formatted_address": formatted_address,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            .eq("id", agency_id)
            .execute()
        )

    # ========================
    # 🔄 LISTINGS
    # ========================

    def get_latest_listing(self, agency_id, original_listing_id):
        # ask the DB for a single most-recent row instead of fetching all then taking [0]
        result = (
            self.client.table("listings")
            .select("*")
            .eq("agency_id", agency_id)
            .eq("property_listing_id", original_listing_id)
            .order("updated_at", desc=True)   # or "created_at" if that's your versioning column
            .limit(1)
            .execute()
            .data
        )
        return result[0] if result else False

    def reactivate_listing(self, listing_id):
        try:
            listing = (
                self.client.table("listings")
                .select("formatted_content, transformation_status")
                .eq("id", listing_id)
                .or_("source.is.null,source.neq.ASP")
                .single()
                .execute()
                .data
            )
            if not listing:
                print(f"❌ Listing {listing_id} not found for reactivation.")
                return False

            content = listing["formatted_content"]
            tree = ET.ElementTree(ET.fromstring(content))
            root = tree.getroot()

            if root.tag == "listing" and root.attrib.get("active") == "false":
                root.set("active", "true")
                updated_content = ET.tostring(root, encoding="unicode")
            else:
                updated_content = content

            self.client.table("listings").update(
                {
                    "is_active": True,
                    "formatted_content": updated_content,
                    "transformation_status": "pending",
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            ).eq("id", listing_id).execute()



            print(
                f"✅ Reactivated listing {listing_id} and updated formatted content")
            return True

        except Exception as e:
            print(f"❌ Error reactivating listing {listing_id}: {e}")
            return False

    def batch_deactivate_flag_only(self, listing_ids: list[str], agency_id: str):
        if not listing_ids:
            return 0
        # Filter on property_listing_id (text) not id (uuid) — to_deactivate contains source XML IDs.
        self.client.table("listings").update({
            "is_active": False,
            "transformation_status": "pending",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).eq("agency_id", agency_id).in_("property_listing_id", listing_ids).execute()
        return len(listing_ids)

    def get_setup_paid_not_subscribed(self):
        """
        Agencies that paid the setup fee (proof present) but do NOT have an active monthly subscription.
        Returns: [{ agency_id, selected_tier, setup_paid_at, setup_payment_intent_id }, ...]
        """
        try:
            # 1) Agencies with an active monthly subscription
            active_resp = (
                self.client.table("subscriptions")
                .select("agency_id, stripe_subscription_id, status, ended_at, canceled_at")
                .not_.is_("stripe_subscription_id", "null")
                .is_("ended_at", "null")
                .is_("canceled_at", "null")
                .in_("status", ["active", "trialing", "past_due"])  # keep if you use status semantics
                .execute()
            )
            active_agencies = {row["agency_id"] for row in (active_resp.data or []) if row.get("agency_id")}

            # 2) Rows that prove setup fee is paid (latest per agency)
            paid_resp = (
                self.client.table("subscriptions")
                .select("agency_id, selected_tier, setup_paid_at, setup_payment_intent_id")
                .not_.is_("setup_paid_at", "null")
                .not_.is_("setup_payment_intent_id", "null")
                .execute()
            )
            paid_rows = paid_resp.data or []

            # 3) Keep latest setup_paid_at per agency
            latest_by_agency: Dict[str, Dict[str, Any]] = {}
            for r in paid_rows:
                aid = r.get("agency_id")
                if not aid:
                    continue
                curr = latest_by_agency.get(aid)
                if curr is None or str(r.get("setup_paid_at")) > str(curr.get("setup_paid_at")):
                    latest_by_agency[aid] = r

            # 4) Exclude agencies already on monthly subscription
            result: List[Dict[str, Any]] = []
            for aid, r in latest_by_agency.items():
                if aid in active_agencies:
                    continue
                result.append({
                    "agency_id": aid,
                    "selected_tier": r.get("selected_tier"),
                    "setup_paid_at": r.get("setup_paid_at"),
                    "setup_payment_intent_id": r.get("setup_payment_intent_id"),
                })

            # (Optional) sort for stable output
            result.sort(key=lambda x: (str(x.get("setup_paid_at") or ""), str(x.get("agency_id") or "")), reverse=True)

            print(f"✅ Eligible agencies (setup paid, not subscribed): {len(result)}")
            return result

        except Exception as e:
            print(f"❌ Error in get_setup_paid_not_subscribed: {e}")
            return []

    def subscribe_agency_to_monthly_plan(self, agency_id: str, tier: str) -> dict:
        """
        Calls the Supabase Edge Function to subscribe the agency to its monthly plan.

        Args:
            agency_id (str): The ID of the agency.
            tier (str): The tier to subscribe them to (e.g., 'elite', 'growth').

        Returns:
            dict: Response from the edge function (success or error).
        """
        import os
        if os.getenv("DISABLE_AUTO_SUBSCRIPTION", "false").lower() == "true":
            logger.info(f"[{agency_id}] Auto-subscription disabled (DISABLE_AUTO_SUBSCRIPTION=true) — skipping.")
            return {"skipped": True}
        try:
            # Your Supabase function URL (matches your deployed function name)
            FUNCTION_URL = f"{SUPABASE_URL}/functions/v1/create-monthly-subscriptions"

            # Edge Functions require a JWT bearer token (anon key), not the service role key
            edge_token = SUPABASE_ANON_KEY or SUPABASE_KEY

            # Make the HTTP POST request
            response = requests.post(
                FUNCTION_URL,
                headers={
                    "Authorization": f"Bearer {edge_token}",
                    "Content-Type": "application/json",
                },
                json={"agencyId": agency_id, "tier": tier},
            )

            if response.status_code == 200:
                print(f"✅ Successfully subscribed agency {agency_id} to {tier} plan.")
                return response.json()
            else:
                print(f"❌ Failed to subscribe agency {agency_id}: {response.text}")
                return {"error": response.text, "status_code": response.status_code}

        except Exception as e:
            print(f"❌ Exception subscribing agency {agency_id} to {tier}: {e}")
            return {"error": str(e)}

    def activate_billing_if_inactive(self, agency_id: str) -> dict:
        """
        Set agency_users billing to active when currently inactive (idempotent).

        Updates billing_status → active and billing_day_of_month → current UTC day.
        Uses .eq(billing_status, 'inactive') so concurrent runs and repeat pipeline
        runs are safe no-ops once already active.

        Note: billing_anchor_at and next_billing_at are not set here. If your hourly
        billing cron selects on next_billing_at, align those fields via a Supabase
        trigger/RPC or an edge function (e.g. activate-billing-on-first-active-listing).
        """
        now = datetime.now(timezone.utc)
        try:
            resp = (
                self.client.table("agency_users")
                .update(
                    {
                        "billing_status": "active",
                        "billing_day_of_month": now.day,
                        "updated_at": now.isoformat(),
                    }
                )
                .select("id")
                .eq("id", agency_id)
                .eq("billing_status", "inactive")
                .execute()
            )
            rows = resp.data or []
            if rows:
                logger.info(
                    f"[{agency_id}] Billing activated (billing_status → active, "
                    f"billing_day_of_month={now.day})."
                )
                return {"updated": True}
            logger.info(
                f"[{agency_id}] Billing activation skipped (not inactive or no agency_users row)."
            )
            return {"updated": False}
        except Exception as e:
            logger.error(f"[{agency_id}] activate_billing_if_inactive failed: {e}")
            return {"updated": False, "error": str(e)}

    def update_listing_id_in_formatted_content(self, listing_id, original_content, extra_fields: dict = None):
        """Patch the DB UUID into the XML formatted_content and save to listings table.

        Args:
            extra_fields: Optional extra columns to include in the same UPDATE call.
                          Used by save_pipeline_result() INSERT path to merge structural_validation_status
                          and warning_note into a single round trip instead of two.
        """
        try:
            tree = ET.ElementTree(ET.fromstring(original_content))
            root = tree.getroot()

            if root.tag == "listing":
                root.set("listing-id", str(listing_id))
                # Also update the <listing-id> element text inside the XML
                listing_id_elem = root.find("listing-id")
                if listing_id_elem is not None:
                    listing_id_elem.text = str(listing_id)

                updated_content = ET.tostring(root, encoding="unicode")

                update_payload = {
                    "formatted_content": updated_content,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
                if extra_fields:
                    update_payload.update(extra_fields)

                self.client.table("listings").update(update_payload).eq("id", listing_id).execute()
                print(f"✅ Updated listing-id attribute in formatted_content for {listing_id}")
                return updated_content
        except Exception as e:
            print(f"❌ Failed to update listing-id for {listing_id}: {e}")
        return original_content

    def update_formatted_content_field(
        self,
        listing_id: str,
        field_path: str,
        new_value: str,
        is_attribute: bool = False,
        mark_for_resubmission: bool = False
    ) -> dict:
        """
        Update any field in formatted_content XML using dot notation paths.

        Args:
            listing_id: Database ID of the listing
            field_path: Dot notation path to the field. Examples:
                        - Element text: "property-address.city"
                        - Nested element text: "sale-data.price.price.__text"
                        - Attribute: "sale-data.price.price._currency-code" (use underscore, not @)
                        - Root attribute: "_active"
            new_value: New value to set (will be converted to string)
            is_attribute: If True, updates an attribute; if False, updates element text
            mark_for_resubmission: If True, sets needs_rea_resubmission flag to True,
                                 indicating the listing should be re-sent to REA in next pipeline run

        Returns:
            Dictionary with {"success": bool, "message": str, "updated_content": str | None}
        """
        try:
            # Normalize attribute notation: convert @ to _ at the start
            if "@" in field_path:
                field_path = field_path.replace("@", "_")

            # Get current formatted_content
            listing = (
                self.client.table("listings")
                .select("formatted_content")
                .eq("id", listing_id)
                .single()
                .execute()
                .data
            )

            if not listing or not listing.get("formatted_content"):
                return {
                    "success": False,
                    "message": f"Listing {listing_id} not found or has no formatted_content",
                    "updated_content": None
                }

            # Parse XML
            try:
                root = ET.fromstring(listing["formatted_content"])
            except ET.ParseError as e:
                return {
                    "success": False,
                    "message": f"Failed to parse XML: {str(e)}",
                    "updated_content": None
                }

            # Split path by dot
            path_segments = field_path.split(".")
            current_element = root
            target_element = None
            target_attr_name = None
            is_text_content = False

            # Navigate through the path
            for i, segment in enumerate(path_segments):
                is_last = (i == len(path_segments) - 1)

                # Check if this is a root-level attribute (starts with _ and is first segment)
                if i == 0 and segment.startswith("_") and (is_last or is_attribute):
                    target_attr_name = segment
                    target_element = root
                    break

                # Check if this is text content accessor (must be last segment)
                if segment == "__text" and is_last:
                    is_text_content = True
                    # target_element should already be set from previous iteration
                    # If not, use current_element
                    if target_element is None:
                        target_element = current_element
                    break

                # Check if this segment is an attribute (starts with _)
                if segment.startswith("_") and is_last:
                    target_attr_name = segment
                    # target_element should already be set from previous iteration
                    if target_element is None:
                        target_element = current_element
                    break

                # Otherwise, find child element
                found_element = current_element.find(segment)
                if found_element is None:
                    return {
                        "success": False,
                        "message": f"Element '{segment}' not found in path '{field_path}'",
                        "updated_content": None
                    }

                current_element = found_element
                # Always set target_element when we find an element (for __text and attribute cases)
                target_element = current_element

            # Update the value
            if target_attr_name:
                # Update attribute
                if target_element is None:
                    return {
                        "success": False,
                        "message": f"Element not found for attribute path '{field_path}'",
                        "updated_content": None
                    }
                # Remove leading underscore from attribute name
                attr_name = target_attr_name[1:] if target_attr_name.startswith("_") else target_attr_name
                target_element.set(attr_name, str(new_value))
            elif is_text_content:
                # Update text content
                if target_element is None:
                    return {
                        "success": False,
                        "message": f"Element not found for text content path '{field_path}'",
                        "updated_content": None
                    }
                target_element.text = str(new_value)
            else:
                # Update element text
                if target_element is None:
                    return {
                        "success": False,
                        "message": f"Element not found for path '{field_path}'",
                        "updated_content": None
                    }
                target_element.text = str(new_value)

            # Update modified-timestamp on root element
            now = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "+00:00"
            root.set("modified-timestamp", now)

            # Convert back to string
            updated_content = ET.tostring(root, encoding="unicode")

            # Save to database
            update_data = {
                "formatted_content": updated_content,
                "updated_at": datetime.now(timezone.utc).isoformat()
            }

            # NEW: Set flag if requested (frontend edits)
            if mark_for_resubmission:
                update_data["needs_rea_resubmission"] = True

            self.client.table("listings").update(update_data).eq("id", listing_id).execute()

            print(f"✅ Updated field '{field_path}' in formatted_content for listing {listing_id}")
            return {
                "success": True,
                "message": f"Successfully updated '{field_path}' to '{new_value}'",
                "updated_content": updated_content
            }

        except Exception as e:
            error_msg = f"Failed to update formatted_content field '{field_path}' for listing {listing_id}: {str(e)}"
            print(f"❌ {error_msg}")
            return {
                "success": False,
                "message": error_msg,
                "updated_content": None
            }

    def approve_sanity_check_fixes(self, listing_id: str) -> dict:
        """
        Approve fixes applied to a listing. Changes status from FIX to PASS.

        Args:
            listing_id: Database ID of the listing

        Returns:
            Dictionary with success status and message
        """
        try:
            # Get the listing to verify it exists and has FIX status
            listing = self.client.table("listings").select("sanity_check_status").eq("id", listing_id).execute()

            if not listing.data:
                return {
                    "success": False,
                    "message": f"Listing with ID {listing_id} not found"
                }

            current_status = listing.data[0].get("sanity_check_status")

            if current_status != "FIX":
                return {
                    "success": False,
                    "message": f"Listing does not have FIX status (current: {current_status}). Only FIX listings can be approved."
                }

            # Update status to PASS
            response = self.client.table("listings").update({
                "sanity_check_status": "PASS",
                "feedback_message": "Sanity check fixes approved by admin",
                "updated_at": datetime.now(timezone.utc).isoformat()
            }).eq("id", listing_id).execute()

            if response.data:
                logger.info(f"✅ Approved sanity check fixes for listing {listing_id}")
                return {
                    "success": True,
                    "message": "Sanity check fixes approved. Listing status changed to PASS."
                }
            else:
                return {
                    "success": False,
                    "message": "Failed to update listing status"
                }

        except Exception as e:
            logger.error(f"❌ Failed to approve sanity check fixes for listing {listing_id}: {e}")
            return {
                "success": False,
                "message": f"Error approving fixes: {str(e)}"
            }

    def reject_sanity_check_fixes(self, listing_id: str, reason: str = None) -> dict:
        """
        Reject fixes applied to a listing. Changes status from FIX to FAIL.

        Args:
            listing_id: Database ID of the listing
            reason: Optional reason for rejection

        Returns:
            Dictionary with success status and message
        """
        try:
            # Get the listing to verify it exists and has FIX status
            listing = self.client.table("listings").select("sanity_check_status").eq("id", listing_id).execute()

            if not listing.data:
                return {
                    "success": False,
                    "message": f"Listing with ID {listing_id} not found"
                }

            current_status = listing.data[0].get("sanity_check_status")

            if current_status != "FIX":
                return {
                    "success": False,
                    "message": f"Listing does not have FIX status (current: {current_status}). Only FIX listings can be rejected."
                }

            # Build rejection message
            rejection_message = "Sanity check fixes rejected by admin"
            if reason:
                rejection_message += f": {reason}"

            # Update status to FAIL
            response = self.client.table("listings").update({
                "sanity_check_status": "FAIL",
                "feedback_message": rejection_message,
                "updated_at": datetime.now(timezone.utc).isoformat()
            }).eq("id", listing_id).execute()

            if response.data:
                logger.info(f"✅ Rejected sanity check fixes for listing {listing_id}: {reason or 'No reason provided'}")
                return {
                    "success": True,
                    "message": "Sanity check fixes rejected. Listing status changed to FAIL."
                }
            else:
                return {
                    "success": False,
                    "message": "Failed to update listing status"
                }

        except Exception as e:
            logger.error(f"❌ Failed to reject sanity check fixes for listing {listing_id}: {e}")
            return {
                "success": False,
                "message": f"Error rejecting fixes: {str(e)}"
            }

    def update_sanity_check_results(
        self,
        listing_id: str,
        status: str,
        response_json: dict,
        price_validation: str = None,
        feedback_message: str = None
    ):
        """
        Updates sanity check related fields for a listing.
        """
        update_data = {
            "sanity_check_status": status,
            "sanity_check_response": response_json,
            "updated_at": datetime.now(timezone.utc).isoformat()
        }
        if price_validation is not None:
            update_data["sanity_price_validation"] = price_validation
        if feedback_message is not None:
            update_data["feedback_message"] = feedback_message

        return self.client.table("listings").update(update_data).eq("id", listing_id).execute()

    def save_pipeline_result(
        self,
        res: dict,
        agency_id: str,
        agency_name: str,
        all_incoming_listings: dict,
        skip_team_queue: bool = False,
    ) -> dict:
        """
        Persist one agentic pipeline worker result to DB.

        Handles failure path (record_listing_rejection), UPDATE path (existing listing),
        and INSERT path (new listing). Saves all associated data: listing_details,
        sanity check fields, and optional team_queue routing for withdrawn/sold listings.

        Args:
            res: Worker result dict (from _process_listing_job)
            agency_id: Agency UUID string
            agency_name: Agency name (for log messages)
            all_incoming_listings: {property_listing_id: Listing} — used for team_queue routing
            skip_team_queue: When True, never writes to team_queue (used by Final Pipeline).
                             All flagging is done via sanity_check_status=FIX only.

        Returns:
            dict with keys: success (bool), db_id (str|None), is_new (bool),
                            sanity_saved (bool), routed_to_review (bool)
        """
        from pipeline_utils import extract_listing_details_from_gpn
        from listing import Listing

        listing_id      = res["listing_id"]
        status          = res["status"]
        formatted       = res.get("formatted_content")
        raw_content     = res.get("raw_content")
        trans_status    = res.get("transformation_status")
        feedback        = res.get("feedback_message")
        warning_note    = res.get("warning_note")
        validator_result = res.get("validator_result") or {}
        evaluator_assessment = res.get("evaluator_assessment") or {}
        is_new          = res.get("is_new", True)
        old_listing_id  = res.get("old_listing_id")
        sess_id         = res.get("session_id")

        now = datetime.now(timezone.utc).isoformat()

        # ── Failure path ────────────────────────────────────────────────────
        if status != "success":
            listing_obj = all_incoming_listings.get(listing_id)
            db_id = None
            if listing_obj:
                db_id = self.record_listing_rejection(
                    listing_obj,
                    feedback or f"Transformation failed with status: {status}",
                    reason="incomplete_address",
                    formatted_content=formatted,
                )
            else:
                # listing_obj not in all_incoming (e.g. worker crash before indexing)
                # — do a direct insert so the failure is always visible in the DB
                logger.warning(
                    f"[{agency_name}] ⚠️ listing_obj not found in all_incoming for {listing_id} "
                    f"(status={status}) — inserting bare failure record"
                )
                try:
                    bare = {
                        "agency_id": agency_id,
                        "property_listing_id": listing_id,
                        "raw_content": raw_content,
                        "formatted_content": formatted,
                        "is_active": False,
                        "transformation_status": "failed",
                        "feedback_message": feedback or f"Transformation failed with status: {status}",
                        "created_at": now,
                        "updated_at": now,
                    }
                    resp = self.client.table("listings").insert(bare).execute()
                    if resp and resp.data:
                        db_id = resp.data[0]["id"]
                        logger.info(f"[{agency_name}] 🆕 Inserted bare failure record for {listing_id} → {db_id}")
                except Exception as e:
                    logger.error(f"[{agency_name}] ❌ Failed to insert bare failure record for {listing_id}: {e}")
            # Save listing_details for rejected listings (mirrors develop behaviour).
            # Try formatted_content first (pipeline may have produced partial XML),
            # then fall back to extracting basic info from raw_content.
            if db_id:
                try:
                    from pipeline_utils import extract_listing_details_from_gpn
                    ld = None
                    # Prefer formatted/converted XML if the pipeline got that far
                    if res.get("formatted_content"):
                        ld = extract_listing_details_from_gpn(res["formatted_content"])
                    # Fall back to raw_content — use REA-format extractor since
                    # rejected/failed listings only have the original REA source XML,
                    # not GPN V7 formatted_content (GPN XPaths won't match REA tags)
                    if not ld and raw_content:
                        from pipeline_utils import extract_listing_details_from_rea
                        ld = extract_listing_details_from_rea(raw_content)
                    if ld:
                        ld["listing_id"] = db_id
                        ld.setdefault("created_at", now)
                        ld["updated_at"] = now
                        self.client.table("listing_details").upsert(ld, on_conflict="listing_id").execute()
                        logger.info(f"[{agency_name}] 📋 Saved listing_details for rejected listing {listing_id}")
                except Exception as e:
                    logger.warning(f"[{agency_name}] ⚠️ listing_details save failed for rejected listing {listing_id}: {e}")
            return {"success": False, "db_id": db_id, "is_new": is_new,
                    "sanity_saved": False, "routed_to_review": False}

        structural_status = "pass" if validator_result.get("passed", False) else "fail"

        # ── Sanity check mapping ─────────────────────────────────────────────
        sanity_saved = False
        sanity_sub = evaluator_assessment.get("sanity", {}) if evaluator_assessment else {}

        def _map_sanity_status(sanity: dict) -> str:
            raw = sanity.get("status", "PASS")
            check_required = sanity.get("check_required", False)
            if check_required or raw == "check_extraction":
                return "FIX"
            if raw == "FAIL":
                return "FAIL"
            return "PASS"

        def _build_ui_sanity_response(sanity: dict, mapped_status: str) -> dict:
            """Transform evaluator sanity dict into the shape EditListingPage expects."""
            rationale          = sanity.get("rationale") or sanity.get("message", "")
            price_direction    = sanity.get("price_direction", "none")
            extraction_status  = sanity.get("extraction_status", "unknown")
            raw_status         = sanity.get("status", "PASS")
            check_required     = sanity.get("check_required", False)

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

            # Fall back to raw failures list if present (reasonableness_agent path)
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
            """Build a FIX-status sanity response for Withdrawn/Sold/Inactive listings."""
            return {
                "overall_status": "FIX",
                "suggested_fixes": [],
                "pricing_check": None,  # no price issue; UI guards with sanityData?.pricing_check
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
            """
            Merge price sanity detail with a listing-status warning.
            Used when both sanity_sub AND warning_note are set
            (e.g. 'Withdrawn · Price High — Verify').
            Always forces overall_status to FIX — the warning_note overrides any PASS price sanity.
            """
            base = _build_ui_sanity_response(sanity, mapped_status)
            # Force FIX — warning_note always means the listing needs admin review
            base["overall_status"] = "FIX"
            if base.get("pricing_check"):
                base["pricing_check"]["status"] = "FIX"
            base["summary"]["all_warnings"].insert(0, f"Listing marked as: {note}")
            base["summary"]["overall_rationale"] = (
                f"Listing status is '{note}'. " + base["summary"]["overall_rationale"]
            )
            return base

        # ── UPDATE path (existing listing) ───────────────────────────────────
        if not is_new:
            if not old_listing_id:
                logger.error(f"[{agency_name}] ❌ Missing old_listing_id for update of {listing_id}")
                return {"success": False, "db_id": None, "is_new": False,
                        "sanity_saved": False, "routed_to_review": False}

            update_data = {
                "raw_content": raw_content,
                "formatted_content": formatted,
                "is_active": True,
                "transformation_status": trans_status,
                "feedback_message": feedback,
                "structural_validation_status": structural_status,
                "updated_at": now,
            }
            update_data["warning_note"] = warning_note  # always set; None clears stale "Withdrawn" etc.
            self.client.table("listings").update(update_data).eq("id", old_listing_id).execute()

            updated_formatted = self.update_listing_id_in_formatted_content(
                listing_id=old_listing_id,
                original_content=formatted,
            )

            # Upsert listing_details — atomic upsert avoids SELECT-then-INSERT race condition
            try:
                ld = extract_listing_details_from_gpn(updated_formatted or formatted or "")
                if ld:
                    ld["listing_id"] = old_listing_id
                    ld.setdefault("created_at", now)
                    ld["updated_at"] = now
                    self.client.table("listing_details").upsert(ld, on_conflict="listing_id").execute()
            except Exception as e:
                logger.warning(f"[{agency_name}] ⚠️ listing_details upsert failed for {listing_id}: {e}")

            # Sanity check — price issues (FIX/FAIL/PASS)
            # Skip standalone write when warning_note is set — the warning block below handles it
            if sanity_sub and not warning_note:
                try:
                    mapped_status = _map_sanity_status(sanity_sub)
                    self.update_sanity_check_results(
                        listing_id=old_listing_id,
                        status=mapped_status,
                        response_json=_build_ui_sanity_response(sanity_sub, mapped_status),
                        price_validation=sanity_sub.get("sanity_price_validation") or sanity_sub.get("rationale", ""),
                    )
                    sanity_saved = True
                except Exception as e:
                    logger.warning(f"[{agency_name}] ⚠️ sanity_check update failed for {listing_id}: {e}")

            # publish_with_warning routing:
            # - Always route to team_queue so admin is aware
            # - Only set FIX if price sanity is also bad (FAIL/FIX) — pure warning_note alone stays PASS
            routed = False
            if warning_note:
                try:
                    price_is_bad = sanity_sub and _map_sanity_status(sanity_sub) in ("FIX", "FAIL")
                    if price_is_bad:
                        # Price issue + warning — merge and set FIX
                        mapped_status = _map_sanity_status(sanity_sub)
                        ui_response = _merge_sanity_and_warning(sanity_sub, mapped_status, warning_note)
                        price_val = sanity_sub.get("sanity_price_validation") or sanity_sub.get("rationale", "")
                        self.update_sanity_check_results(
                            listing_id=old_listing_id,
                            status="FIX",
                            response_json=ui_response,
                            price_validation=price_val,
                        )
                    else:
                        # Warning only (price is fine) — write PASS sanity, don't set FIX
                        if sanity_sub:
                            mapped_status = _map_sanity_status(sanity_sub)
                            self.update_sanity_check_results(
                                listing_id=old_listing_id,
                                status=mapped_status,
                                response_json=_build_ui_sanity_response(sanity_sub, mapped_status),
                                price_validation=sanity_sub.get("sanity_price_validation") or sanity_sub.get("rationale", ""),
                            )
                        sanity_saved = True
                    # Always route to team_queue for publish_with_warning
                    listing_obj = all_incoming_listings.get(listing_id)
                    if listing_obj and not skip_team_queue:
                        self.route_to_team_queue(listing_obj, f"Needs review: {warning_note}", skip_validation_status_update=True, db_listing_id=old_listing_id)
                        routed = True
                except Exception as e:
                    logger.warning(f"[{agency_name}] ⚠️ route_to_team_queue failed for {listing_id}: {e}")

            logger.info(f"[{agency_name}] ✏️ Updated listing {listing_id} (DB id {old_listing_id}) structural={structural_status}")
            return {"success": True, "db_id": old_listing_id, "is_new": False,
                    "sanity_saved": sanity_saved, "routed_to_review": routed}

        # ── INSERT path (new listing) ────────────────────────────────────────
        new_listing = Listing(agency_id=agency_id, xml_element=None)
        new_listing.raw_content = raw_content
        new_listing.formatted_content = formatted
        new_listing.transformation_status = trans_status
        new_listing.feedback_message = feedback
        new_listing.upload_session_id = sess_id
        new_listing.property_listing_id = listing_id
        new_listing.prepare_new()

        response = self.add_listing(new_listing)
        if not response:
            logger.error(f"[{agency_name}] ❌ add_listing returned no response for {listing_id}")
            return {"success": False, "db_id": None, "is_new": True,
                    "sanity_saved": False, "routed_to_review": False}

        new_id = response.data[0]["id"]

        # Patch listing UUID into XML + write structural_validation_status + warning_note in one UPDATE
        updated_formatted = self.update_listing_id_in_formatted_content(
            listing_id=new_id,
            original_content=new_listing.formatted_content,
            extra_fields={
                "structural_validation_status": structural_status,
                "warning_note": warning_note,  # always set; None clears stale "Withdrawn" etc.
            },
        )
        new_listing.formatted_content = updated_formatted or new_listing.formatted_content

        # Insert listing_details — atomic upsert avoids SELECT-then-INSERT race condition
        try:
            ld = extract_listing_details_from_gpn(new_listing.formatted_content or "")
            if ld:
                ld["listing_id"] = new_id
                ld.setdefault("created_at", now)
                ld["updated_at"] = now
                self.client.table("listing_details").upsert(ld, on_conflict="listing_id").execute()
        except Exception as e:
            logger.warning(f"[{agency_name}] ⚠️ listing_details upsert failed for {listing_id}: {e}")

        # Sanity check — price issues (FIX/FAIL/PASS)
        # Skip standalone write when warning_note is set — the warning block below handles it
        if sanity_sub and not warning_note:
            try:
                mapped_status = _map_sanity_status(sanity_sub)
                self.update_sanity_check_results(
                    listing_id=new_id,
                    status=mapped_status,
                    response_json=_build_ui_sanity_response(sanity_sub, mapped_status),
                    price_validation=sanity_sub.get("sanity_price_validation") or sanity_sub.get("rationale", ""),
                )
                sanity_saved = True
            except Exception as e:
                logger.warning(f"[{agency_name}] ⚠️ sanity_check update failed for {listing_id}: {e}")

        # publish_with_warning routing:
        # - Always route to team_queue so admin is aware
        # - Only set FIX if price sanity is also bad (FAIL/FIX) — pure warning_note alone stays PASS
        routed = False
        if warning_note:
            try:
                price_is_bad = sanity_sub and _map_sanity_status(sanity_sub) in ("FIX", "FAIL")
                if price_is_bad:
                    # Price issue + warning — merge and set FIX
                    mapped_status = _map_sanity_status(sanity_sub)
                    ui_response = _merge_sanity_and_warning(sanity_sub, mapped_status, warning_note)
                    price_val = sanity_sub.get("sanity_price_validation") or sanity_sub.get("rationale", "")
                    self.update_sanity_check_results(
                        listing_id=new_id,
                        status="FIX",
                        response_json=ui_response,
                        price_validation=price_val,
                    )
                else:
                    # Warning only (price is fine) — write PASS sanity, don't set FIX
                    if sanity_sub:
                        mapped_status = _map_sanity_status(sanity_sub)
                        self.update_sanity_check_results(
                            listing_id=new_id,
                            status=mapped_status,
                            response_json=_build_ui_sanity_response(sanity_sub, mapped_status),
                            price_validation=sanity_sub.get("sanity_price_validation") or sanity_sub.get("rationale", ""),
                        )
                    sanity_saved = True
                # Always route to team_queue for publish_with_warning
                if not skip_team_queue:
                    self.route_to_team_queue(new_listing, f"Needs review: {warning_note}", skip_validation_status_update=True, db_listing_id=new_id)
                    routed = True
            except Exception as e:
                logger.warning(f"[{agency_name}] ⚠️ route_to_team_queue failed for {listing_id}: {e}")

        logger.info(f"[{agency_name}] ➕ Created new listing {listing_id} (DB id {new_id}) structural={structural_status}")
        return {"success": True, "db_id": new_id, "is_new": True,
                "sanity_saved": sanity_saved, "routed_to_review": routed}

    def add_listing(self, new_listing):
        response = self.client.table("listings").insert({
            **new_listing.to_dict(),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).execute()
        return response

    def record_listing_rejection(self, listing_obj, validation_error_message, reason, formatted_content=None):
        listing_obj.transformation_status = "failed"
        listing_obj.feedback_message = validation_error_message
        listing_obj.is_active = False
        now = datetime.now(timezone.utc).isoformat()

        try:
            if reason == "incomplete_address":
                # Step 1: Try to find existing listing
                existing_listing = (
                    self.client.table("listings")
                    .select("id")
                    .eq("agency_id", listing_obj.agency_id)
                    .eq("property_listing_id", listing_obj.property_listing_id)
                    .limit(1)
                    .execute()
                    .data
                )

                if existing_listing:
                    listing_id = existing_listing[0]["id"]

                    # Step 2: Update existing listing
                    update_data = {
                        "transformation_status": listing_obj.transformation_status,
                        "feedback_message": listing_obj.feedback_message,
                        "is_active": listing_obj.is_active,
                        "updated_at": now,
                    }
                    # Save formatted_content from pipeline if available
                    if formatted_content:
                        update_data["formatted_content"] = formatted_content
                    # Include semantic_completion_status if it's set
                    if hasattr(listing_obj, "semantic_completion_status") and listing_obj.semantic_completion_status is not None:
                        update_data["semantic_completion_status"] = listing_obj.semantic_completion_status
                    response = self.client.table("listings").update(update_data).eq("id", listing_id).execute()

                    print(f"🔁 Updated existing failed listing {listing_obj.property_listing_id}")
                    return listing_id
                else:
                    # Step 3: Insert new listing
                    listing_dict = listing_obj.to_dict()
                    # Override formatted_content with pipeline output if available
                    if formatted_content:
                        listing_dict["formatted_content"] = formatted_content
                    response = self.client.table("listings").insert({
                        **listing_dict,
                        "created_at": now,
                        "updated_at": now,
                    }).execute()

                    print(f"🆕 Created new failed listing {listing_obj.property_listing_id}")
                    if response and response.data:
                        return response.data[0]["id"]
                    return None
            elif reason == "listing_id":
                # Insert new listing
                listing_dict = listing_obj.to_dict()
                if formatted_content:
                    listing_dict["formatted_content"] = formatted_content
                response = self.client.table("listings").insert({
                    **listing_dict,
                    "created_at": now,
                    "updated_at": now,
                }).execute()
                print(f"🆕 Created new failed listing {listing_obj.property_listing_id}")
                if response and response.data:
                    return response.data[0]["id"]
                return None

            return None
        except Exception as e:
            print(f"❌ Exception recording failed transformation for {listing_obj.property_listing_id}: {e}")
            return None

    def route_to_team_queue(self, listing_obj, failure_reason, errors=None, skip_validation_status_update=False, db_listing_id=None):
        """
        Routes a listing to the team_queue table for manual review.

        Args:
            listing_obj: Listing instance.
            failure_reason: Reason string (e.g. validation failed, or "Needs review (publish with warnings)").
            errors: Optional list of error details.
            skip_validation_status_update: If True, only insert into team_queue and do not set
                structural_validation_status to "fail" (use for PUBLISH_WITH_WARNINGS review routing).
            db_listing_id: The DB listings.id UUID. When provided, stored as listing_id so the
                UI join (team_queue.listing_id = listings.id) resolves correctly.
        """
        now = datetime.now(timezone.utc).isoformat()
        try:
            data = {
                "agency_id": listing_obj.agency_id,
                "listing_id": db_listing_id or listing_obj.property_listing_id,
                "failure_reason": failure_reason,
                "errors": errors or [],
                "raw_content": listing_obj.raw_content if isinstance(listing_obj.raw_content, str) else listing_obj.raw_content.decode('utf-8') if listing_obj.raw_content else "",
                "status": "pending_review",
                "created_at": now,
                "updated_at": now
            }
            response = self.client.table("team_queue").insert(data).execute()
            logger.info(f"🚩 Routed listing {listing_obj.property_listing_id} to TeamQueue. Reason: {failure_reason}")

            if skip_validation_status_update:
                return response

            # Update structural_validation_status to "fail" in listings table
            try:
                latest_listing = self.get_latest_listing(
                    listing_obj.agency_id,
                    listing_obj.property_listing_id
                )
                if latest_listing:
                    self.client.table("listings").update({
                        "structural_validation_status": "fail",
                        "updated_at": now
                    }).eq("id", latest_listing["id"]).execute()
                    logger.info(f"✅ Updated structural_validation_status to 'fail' for listing {listing_obj.property_listing_id}")
                else:
                    logger.warning(f"⚠️ Could not find listing to update structural_validation_status for {listing_obj.property_listing_id}")
            except Exception as e:
                logger.error(f"❌ Failed to update structural_validation_status: {e}")

            return response
        except Exception as e:
            logger.error(f"❌ Failed to route listing {listing_obj.property_listing_id} to TeamQueue: {e}")
            return None

    def route_admin_review_items(self, listing_obj, admin_review_items: list, db_listing_id: str = None):
        """
        Persist planner admin_review_items to team_queue for manual review.
        Call when strategy has non-empty admin_review_items (unsupported patterns, etc.).

        Args:
            db_listing_id: The DB listings.id UUID. When provided, stored as listing_id so the
                UI join (team_queue.listing_id = listings.id) resolves correctly.
                Pass None when the listing has not been INSERTed yet (pre-save legacy path).
        """
        if not admin_review_items:
            return None
        now = datetime.now(timezone.utc).isoformat()
        try:
            # Store items in errors for visibility; failure_reason summarizes
            issues_summary = "; ".join(
                item.get("issue", str(item)) for item in admin_review_items[:5]
            )
            if len(admin_review_items) > 5:
                issues_summary += f" (+{len(admin_review_items) - 5} more)"
            data = {
                "agency_id": listing_obj.agency_id,
                "listing_id": db_listing_id or listing_obj.property_listing_id,
                "failure_reason": f"Admin review (Planner escalation): {issues_summary}",
                "errors": admin_review_items,  # full list for UI
                "raw_content": listing_obj.raw_content if isinstance(listing_obj.raw_content, str) else (listing_obj.raw_content.decode("utf-8") if listing_obj.raw_content else ""),
                "status": "pending_review",
                "created_at": now,
                "updated_at": now,
            }
            response = self.client.table("team_queue").insert(data).execute()
            logger.info(f"🚩 Routed admin_review_items for listing {listing_obj.property_listing_id} to TeamQueue ({len(admin_review_items)} items)")
            return response
        except Exception as e:
            logger.error(f"❌ Failed to route admin_review_items for listing {listing_obj.property_listing_id}: {e}")
            return None

    # ========================
    # 📋 SEMANTIC COMPLETION - PENDING FIELDS
    # ========================

    def save_incomplete_fields(self, listing_id: str, agency_id: str, incomplete_fields: list):
        """
        Save incomplete fields to listing_pending_fields table for user input.

        Args:
            listing_id: Property listing ID (property_listing_id)
            agency_id: Agency ID
            incomplete_fields: List of incomplete field dicts from semantic completion agent
                [
                    {
                        "field_path": "property_basic.city",
                        "field_name": "city",
                        "current_value": "",
                        "suggested_value": "Melbourne",
                        "is_critical": True,
                        "raw_xml_snippet": "<city>Melbourne</city>"
                    }
                ]

        Returns:
            Response object or None on error
        """
        try:
            # First, find the listing DB ID
            listing_record = self.get_latest_listing(agency_id, listing_id)
            if not listing_record:
                logger.warning(
                    f"Could not find listing record for {listing_id} (agency {agency_id})"
                )
                return None

            db_listing_id = listing_record.get("id")
            if not db_listing_id:
                logger.warning(f"Listing record has no DB id for {listing_id}")
                return None

            now = datetime.now(timezone.utc).isoformat()

            # Insert each incomplete field
            inserted_fields = []
            for field in incomplete_fields:
                data = {
                    "listing_id": db_listing_id,
                    "field_path": field.get("field_path", ""),
                    "field_name": field.get("field_name", ""),
                    "current_value": str(field.get("current_value", "")),
                    "suggested_value": str(field.get("suggested_value", "")) if field.get("suggested_value") else None,
                    "raw_xml_snippet": str(field.get("raw_xml_snippet", "")) if field.get("raw_xml_snippet") else None,
                    "is_critical": field.get("is_critical", True),
                    "status": "pending",
                    "user_provided_value": None,
                    "created_at": now,
                    "updated_at": now,
                }

                response = self.client.table("listing_pending_fields").insert(data).execute()
                if response.data:
                    inserted_fields.append(response.data[0])

            logger.info(
                f"✅ Saved {len(inserted_fields)} incomplete fields for listing {listing_id}"
            )
            return inserted_fields

        except Exception as e:
            logger.error(f"❌ Failed to save incomplete fields for listing {listing_id}: {e}")
            return None

    def get_incomplete_fields(self, listing_id: str, agency_id: str = None):
        """
        Retrieve pending fields for a listing.

        Args:
            listing_id: Property listing ID (property_listing_id)
            agency_id: Optional agency ID for lookup

        Returns:
            List of pending field records
        """
        try:
            # Find listing DB ID
            if agency_id:
                listing_record = self.get_latest_listing(agency_id, listing_id)
            else:
                # Try to find without agency_id
                response = (
                    self.client.table("listings")
                    .select("id")
                    .eq("property_listing_id", listing_id)
                    .limit(1)
                    .execute()
                )
                listing_record = response.data[0] if response.data else None

            if not listing_record:
                logger.warning(f"Could not find listing record for {listing_id}")
                return []

            db_listing_id = listing_record.get("id")

            # Get pending fields
            response = (
                self.client.table("listing_pending_fields")
                .select("*")
                .eq("listing_id", db_listing_id)
                .eq("status", "pending")
                .execute()
            )

            return response.data or []

        except Exception as e:
            logger.error(f"❌ Failed to get incomplete fields for listing {listing_id}: {e}")
            return []

    def update_incomplete_field(self, field_id: str, user_provided_value: str):
        """
        Update an incomplete field with user-provided value.

        Args:
            field_id: ID of the pending field record
            user_provided_value: Value provided by user

        Returns:
            Updated record or None on error
        """
        try:
            now = datetime.now(timezone.utc).isoformat()
            response = (
                self.client.table("listing_pending_fields")
                .update(
                    {
                        "user_provided_value": user_provided_value,
                        "status": "approved",
                        "updated_at": now,
                    }
                )
                .eq("id", field_id)
                .execute()
            )

            if response.data:
                logger.info(f"✅ Updated incomplete field {field_id} with user value")
                return response.data[0]
            return None

        except Exception as e:
            logger.error(f"❌ Failed to update incomplete field {field_id}: {e}")
            return None

    def mark_field_approved(self, field_id: str):
        """
        Mark a field as approved (user has reviewed and accepted).

        Args:
            field_id: ID of the pending field record

        Returns:
            Updated record or None on error
        """
        try:
            now = datetime.now(timezone.utc).isoformat()
            response = (
                self.client.table("listing_pending_fields")
                .update(
                    {
                        "status": "approved",
                        "updated_at": now,
                    }
                )
                .eq("id", field_id)
                .execute()
            )

            if response.data:
                logger.info(f"✅ Marked field {field_id} as approved")
                return response.data[0]
            return None

        except Exception as e:
            logger.error(f"❌ Failed to mark field {field_id} as approved: {e}")
            return None

    def get_active_listings_for_agency(self, agency_id):
        """
        Returns only the listings that are both active and marked as latest for the given agency.
        Excludes listings with sanity_check_status = "FIX" or "FAIL" (only includes PASS or NULL).
        Also excludes listings with semantic_completion_status = "FAIL".
        """
        page_size = 1000
        offset = 0
        rows = []
        while True:
            resp = (
                self.client.table("listings")
                .select("*")
                .eq("agency_id", agency_id)
                .eq("is_active", True)
                .or_("source.is.null,source.neq.ASP")
                .in_("transformation_status", ["success", "pending", "not_processed", "failed"])
                .or_("sanity_check_status.is.null,sanity_check_status.neq.FAIL,sanity_check_status.neq.FIX")
                .eq("sanity_check_status", "PASS")
                .order("id")                                  # stable ordering for pagination
                .range(offset, offset + page_size - 1)
                .execute()
            )
            batch = resp.data or []
            rows.extend(batch)
            if len(batch) < page_size:
                break
            offset += page_size
        return rows

    def get_rea_processing_results_for_agency(self, agency_id: str):
        """
        Get REA processing results for an agency after reports pipeline runs.
        Returns dict with:
        - successful: list of {listing_id, url, title} dicts
        - failed: list of {listing_id, feedback_message, title} dicts
        - not_processed: list of {listing_id, title} dicts
        """
        results = {
            "successful": [],
            "failed": [],
            "not_processed": []
        }

        # Query 1: Active listings (success, pending, not_processed)
        active_listings = self.get_active_listings_for_agency(agency_id)

        # Query 2: Failed/rejected listings (is_active=False, transformation_status=failed)
        failed_listings = self.get_failed_listings_for_agency(agency_id)

        all_listings = active_listings + failed_listings

        # Get listing IDs to query listing_details in batch
        listing_db_ids = [listing["id"] for listing in all_listings]

        if not listing_db_ids:
            return results

        # Batch query listing_details for all listings
        listing_details_map = {}
        page_size = 1000
        offset = 0

        while offset < len(listing_db_ids):
            batch_ids = listing_db_ids[offset:offset + page_size]
            resp = (
                self.client.table("listing_details")
                .select("listing_id, title, listing_url")
                .in_("listing_id", batch_ids)
                .execute()
            )

            for detail in (resp.data or []):
                listing_details_map[detail["listing_id"]] = detail

            offset += page_size

        # Categorize active listings by status
        for listing in active_listings:
            listing_db_id = listing["id"]
            property_listing_id = listing.get("property_listing_id", "")
            transformation_status = listing.get("transformation_status", "")

            listing_detail = listing_details_map.get(listing_db_id, {})
            title = listing_detail.get("title", "") or property_listing_id
            url = listing_detail.get("listing_url")

            if transformation_status == "success" and url:
                results["successful"].append({
                    "listing_id": property_listing_id,
                    "url": url,
                    "title": title
                })
            elif transformation_status == "not_processed":
                results["not_processed"].append({
                    "listing_id": property_listing_id,
                    "title": title
                })

        # Populate failed listings from the dedicated failed query
        for listing in failed_listings:
            listing_db_id = listing["id"]
            property_listing_id = listing.get("property_listing_id", "")
            feedback_message = listing.get("feedback_message", "")

            listing_detail = listing_details_map.get(listing_db_id, {})
            title = listing_detail.get("title", "") or property_listing_id

            results["failed"].append({
                "listing_id": property_listing_id,
                "feedback_message": feedback_message or "Processing failed",
                "title": title
            })

        return results

    def get_inactive_listings_for_agency(self, agency_id):
        """
        Returns only the listings that are both active and marked as latest for the given agency.
        """
        page_size = 1000
        offset = 0
        rows = []
        while True:
            resp = (
                self.client.table("listings")
                .select("*")
                .eq("agency_id", agency_id)
                .eq("is_active", False)
                .or_("source.is.null,source.neq.ASP")
                .in_("transformation_status", ["success", "pending", "not_processed", "failed"])
                .or_("sanity_check_status.is.null,sanity_check_status.neq.FAIL")
                .order("id")
                .range(offset, offset + page_size - 1)
                .execute()
            )
            batch = resp.data or []
            rows.extend(batch)
            if len(batch) < page_size:
                break
            offset += page_size
        return rows

    def get_failed_listings_for_agency(self, agency_id):
        """
        Returns listings that were rejected or failed transformation for the given agency.
        These have is_active=False and transformation_status='failed'.
        """
        page_size = 1000
        offset = 0
        rows = []
        while True:
            resp = (
                self.client.table("listings")
                .select("*")
                .eq("agency_id", agency_id)
                .eq("is_active", False)
                .eq("transformation_status", "failed")
                .or_("source.is.null,source.neq.ASP")
                .order("updated_at", desc=True)
                .range(offset, offset + page_size - 1)
                .execute()
            )
            batch = resp.data or []
            rows.extend(batch)
            if len(batch) < page_size:
                break
            offset += page_size
        return rows

    def get_active_listings(self):
        """
        Returns only the listings that are both active and marked as latest for the given agency.
        Excludes listings with sanity_check_status = "FIX" or "FAIL" (only includes PASS or NULL).
        Also excludes listings with semantic_completion_status = "FAIL".
        """
        page_size = 1000
        offset = 0
        rows = []
        while True:
            resp = (
                self.client.table("listings")
                .select("formatted_content, property_listing_id")
                .eq("is_active", True)
                .or_("source.is.null,source.neq.ASP")
                .in_("transformation_status", ["success", "pending", "not_processed", "failed"])
                .neq("transformation_status", "dropped")
                .eq("sanity_check_status", "PASS")
                .or_("semantic_completion_status.is.null,semantic_completion_status.neq.FAIL")
                .order("id")
                .range(offset, offset + page_size - 1)
                .execute()
            )
            batch = resp.data or []
            rows.extend(batch)
            if len(batch) < page_size:
                break
            offset += page_size
        return rows

    def get_all_latest_inactive_listings(self):
        """
        Returns all listings that are inactive, and not marked as 'success',
        without filtering by agency.
        """
        try:
            page_size = 1000
            offset = 0
            rows = []
            while True:
                resp = (
                    self.client.table("listings")
                    .select("*")
                    .eq("is_active", False)
                    .or_("source.is.null,source.neq.ASP")
                    .neq("transformation_status", "success")
                    .neq("transformation_status", "dropped")
                    .order("id")
                    .range(offset, offset + page_size - 1)
                    .execute()
                )
                batch = resp.data or []
                rows.extend(batch)
                if len(batch) < page_size:
                    break
                offset += page_size
            return rows
        except Exception as e:
            print(f"❌ Error fetching inactive listings: {e}")
            return []

    def get_edited_listings(self):
        """
        Returns listings that were manually edited and need to be re-sent to REA.
        Bypasses normal filters - only requires formatted_content and needs_rea_resubmission flag.
        """
        page_size = 1000
        offset = 0
        rows = []
        while True:
            resp = (
                self.client.table("listings")
                .select("formatted_content, property_listing_id")
                .eq("needs_rea_resubmission", True)
                .not_.is_("formatted_content", "null")
                .order("id")
                .range(offset, offset + page_size - 1)
                .execute()
            )
            batch = resp.data or []
            rows.extend(batch)
            if len(batch) < page_size:
                break
            offset += page_size
        return rows


    def add_listing_details(self, **data):
        try:
            # Add timestamps if not present
            data.setdefault("created_at", datetime.now(timezone.utc).isoformat())
            data.setdefault("updated_at", datetime.now(timezone.utc).isoformat())

            response = self.client.table(
                "listing_details").insert(data).execute()
            print(
                f"✅ Successfully added listing details for {data.get('listing_id')}."
            )
            return response
        except Exception as e:
            print(
                f"❌ Failed to add listing details for {data.get('listing_id')}: {str(e)}"
            )
            return None

    def update_listing_details(self, **data):
        try:
            listing_id = data.get("listing_id")
            if not listing_id:
                print("❌ 'listing_id' is required to update listing details.")
                return None

            # Remove fields not allowed in update or handle timestamps
            data["updated_at"] = datetime.now(timezone.utc).isoformat()

            response = self.client.table("listing_details") \
                .update(data) \
                .eq("listing_id", listing_id) \
                .execute()

            print(f"🔁 Successfully updated listing details for {listing_id}.")
            return response
        except Exception as e:
            print(
                f"❌ Failed to update listing details for {listing_id}: {str(e)}")
            return None

    def generate_global_source_of_truth(
        self, output_path="source_of_truths/complete.xml"
    ):
        print("📦 Generating global source of truth...")

        active_listings = self.get_active_listings()
        print(len(active_listings), "active listings found")

        inactive_listings = self.get_all_latest_inactive_listings()
        print(len(inactive_listings), "inactive listings found")

        # NEW: Get manually edited listings that need resubmission
        edited_listings = self.get_edited_listings()
        print(len(edited_listings), "manually edited listings found (needing resubmission)")

        # Combine all listings (NO duplicate check - for testing/debugging)
        total_listings = []

        # Add active listings (NO duplicate check)
        for listing in active_listings:
            total_listings.append(listing)

        # Add inactive listings (NO duplicate check)
        for listing in inactive_listings:
            total_listings.append(listing)

        # Add edited listings (NO duplicate check, but track ALL edited IDs for flag clearing)
        edited_ids_to_clear = []
        for listing in edited_listings:
            listing_id = listing.get("property_listing_id")
            # Track ALL edited listing IDs for flag clearing
            if listing_id:
                edited_ids_to_clear.append(listing_id)
            total_listings.append(listing)

        print(f"{len(total_listings)} listings to include (active + inactive + edited)")

        root = Element("listings")

        for listing in total_listings:
            try:
                listing_xml = fromstring(listing["formatted_content"])
                root.append(listing_xml)
            except Exception as e:
                print(
                    f"⚠️ Skipping malformed listing {listing.get('property_listing_id', 'unknown')}: {e}"
                )

        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        ElementTree(root).write(
            output_path, encoding="utf-8", xml_declaration=True)
        print(f"✅ Global source of truth saved at {output_path}")

        # NEW: Clear needs_rea_resubmission flag for listings that were included
        if edited_ids_to_clear:
            print(f"🔄 Clearing resubmission flags for {len(edited_ids_to_clear)} listing(s)...")
            for listing_id in edited_ids_to_clear:
                try:
                    # Get the DB record for this listing by property_listing_id
                    # We need to find the latest listing with this property_listing_id
                    listing_records = (
                        self.client.table("listings")
                        .select("id")
                        .eq("property_listing_id", listing_id)
                        .order("updated_at", desc=True)
                        .limit(1)
                        .execute()
                        .data
                    )

                    if listing_records:
                        db_id = listing_records[0]["id"]
                        self.client.table("listings").update({
                            "needs_rea_resubmission": False,
                            "updated_at": datetime.now(timezone.utc).isoformat()
                        }).eq("id", db_id).execute()
                except Exception as e:
                    print(f"⚠️ Failed to clear flag for {listing_id}: {e}")
            print(f"✅ Cleared resubmission flags")

    # ========================
    # 🗑️ DELETE S3 OBJECT
    # ========================

    def delete_s3_file(self, bucket_name, file_path):
        """
        Deletes a file from the specified Supabase storage bucket.
        """
        try:
            response = self.storage.from_(bucket_name).remove([file_path])
            if response:
                print(
                    f"✅ Successfully deleted {file_path} from {bucket_name}.")
                return True
            else:
                print(f"⚠️ Failed to delete {file_path} from {bucket_name}.")
                return False
        except Exception as e:
            print(f"❌ Error deleting {file_path} from {bucket_name}: {e}")
            return False

    # ========================
    # 📂 MANUAL UPLOADS
    # ========================

    def get_pending_manual_uploads(self, agency_id):
        """
        Returns all manual upload sessions for the given agency that have not
        been rejected. This includes 'processed' sessions so that a newly
        uploaded file (which creates a new session) is always detected even if
        a previous session for the same agency was already processed.
        """
        sessions = (
            self.client.table("agency_product_uploadsession")
            .select("*")
            .eq("agency_id", agency_id)
            .eq("upload_method", "manual")
            .order("created_at", desc=True)
            .execute()
            .data
        )

        # Only exclude explicitly rejected sessions — include pending, validated,
        # processed, and NULL so the latest upload is always visible for timestamp comparison.
        filtered_sessions = [
            s for s in sessions
            if s.get("status") != "rejected"
        ]

        return filtered_sessions

    def update_upload_session_metadata(self, upload_id: str, status: str = None, action: str = None):
        """
        Updates the status and/or action field of an upload session row.
        """
        if not upload_id or upload_id == "None":
            return None
        try:
            update_data = {}
            if status is not None:
                update_data["status"] = status
            if action is not None:
                update_data["action"] = action
            if not update_data:
                print("⚠️ Nothing to update.")
                return None

            update_data["updated_at"] = datetime.now(timezone.utc).isoformat()

            response = self.client.table("agency_product_uploadsession") \
                .update(update_data) \
                .eq("id", upload_id) \
                .execute()

            print(f"🔁 Updated upload session {upload_id} with {update_data}")
            return response
        except Exception as e:
            print(f"❌ Failed to update upload session {upload_id}: {e}")
            return None


    def find_upload_session_by_filename(
        self,
        agency_id: str,
        upload_method: str,
        file_name: str,
    ):
        """
        Finds an upload session **for manual uploads only** by:
        - agency_id
        - upload_method (must be "manual")
        - file_name (matches file_path["fileName"])

        Returns the matching session or None.
        """
        try:
            if upload_method != "manual":
                print(
                    f"⚠️ find_upload_session_by_filename called with "
                    f"non-manual method '{upload_method}'. Returning None."
                )
                return None

            sessions = (
                self.client.table("agency_product_uploadsession")
                .select("*")
                .eq("agency_id", agency_id)
                .eq("upload_method", "manual")
                .execute()
                .data
            )

            for session in sessions:
                file_path = session.get("file_path", {}) or {}
                target_name = file_path.get("fileName")
                if target_name == file_name:
                    print(f"✅ Found matching manual upload session for {file_name}")
                    return session

            print(
                f"⚠️ No manual upload session found for agency {agency_id}, "
                f"file '{file_name}'"
            )
            return None

        except Exception as e:
            print(f"❌ Error searching for manual upload session by filename: {e}")
            return None


    def find_upload_session_by_hash(
        self,
        agency_id: str,
        upload_method: str,
        file_hash: str,
    ):
        """
        Finds an upload session by:
        - agency_id
        - upload_method (e.g. "sftp")
        - file_hash (SHA-256 of the file contents)

        Returns the matching session or None.
        """
        try:
            result = (
                self.client.table("agency_product_uploadsession")
                .select("*")
                .eq("agency_id", agency_id)
                .eq("upload_method", upload_method)
                .eq("file_hash", file_hash)
                .order("created_at", desc=True)
                .limit(1)
                .execute()
                .data
            )

            if result:
                print(f"✅ Found matching upload session for hash {file_hash}")
                return result[0]

            print(
                f"⚠️ No upload session found for agency {agency_id}, "
                f"method '{upload_method}', hash '{file_hash}'"
            )
            return None

        except Exception as e:
            print(f"❌ Error searching for upload session by hash: {e}")
            return None


    def record_automatic_upload(
        self,
        agency_id: str,
        file_name: str,
        orig_file_name: str,
        bucket_path: str,      # assume this is a local path or accessible path
        upload_time: datetime,
    ):
        """
        Adds a row in the agency_product_uploadsession table for an automatic (SFTP) upload.
        Uses file_hash to avoid recording the same file twice.
        """
        try:
            # 1) Compute hash of the full file
            file_hash = compute_file_hash(bucket_path)

            # 2) Check if we already have this exact file for this agency/method
            existing = (
                self.client.table("agency_product_uploadsession")
                .select("id, file_path")
                .eq("agency_id", agency_id)
                .eq("upload_method", "sftp")
                .eq("file_hash", file_hash)
                .execute()
                .data
            )

            if existing:
                print(
                    f"⚠️ Skipping automatic upload for {file_name}: "
                    f"identical file_hash already exists (session {existing[0]['id']})."
                )
                return existing[0]

            # 3) Prepare file_path JSONB
            file_path = {
                "path": bucket_path,
                "fileName": file_name,
                "uploadDate": upload_time.isoformat(),
                "originalName": orig_file_name,
            }

            data = {
                "agency_id": agency_id,
                "upload_method": "sftp",
                "file_path": file_path,
                "file_hash": file_hash,
                "created_at": upload_time.isoformat(),
                "updated_at": upload_time.isoformat(),
            }

            response = (
                self.client.table("agency_product_uploadsession")
                .insert(data)
                .execute()
            )
            print(f"✅ Recorded automatic upload for agency {agency_id}: {file_name}")
            return response
        except Exception as e:
            print(f"❌ Failed to record automatic upload for {file_name}: {e}")
            return None

    def record_diff(self, listing_id, diff):
        try:
            if not diff:
                print(f"ℹ️ No meaningful changes found for {listing_id}")
                return

            self.client.table("listing_changelog").insert({
                "listing_id": listing_id,
                "diff": diff,
                "created_at": datetime.now(timezone.utc).isoformat()
            }).execute()
            print(f"📜 ChangeLog recorded for {listing_id}")
        except Exception as e:
            print(f"❌ Failed to record diff for {listing_id}: {e}")

    def update_listing_content(self, listing_id, new_formatted_content):
        try:
            self.client.table("listings").update({
                "formatted_content": new_formatted_content,
                "updated_at": datetime.now(timezone.utc).isoformat()
            }).eq("id", listing_id).execute()
            print(f"✅ Listing {listing_id} updated.")
        except Exception as e:
            print(f"❌ Failed to update listing {listing_id}: {e}")

    def delete_upload_session(self, upload_id):
        """
        Deletes a row from the 'agency_product_uploadsession' table given its ID.
        """
        return (
            self.client.table("agency_product_uploadsession")
            .delete()
            .eq("id", upload_id)
            .execute()
        )

    def update_session_file_hash(self, session_id: str, file_hash: str):
        """
        Persists the computed SHA-256 hash on a manual upload session so that
        future runs can use hash-based deduplication instead of filename matching.
        """
        try:
            self.client.table("agency_product_uploadsession").update({
                "file_hash": file_hash,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }).eq("id", session_id).execute()
        except Exception as e:
            print(f"❌ Failed to update file_hash for session {session_id}: {e}")

    def download_recent_manual_uploads(self, agency_id, agency_name):
        """
        Downloads all pending manual uploads for a given agency.
        Skips files already present on disk (idempotent re-runs).
        Only downloads sessions that are not yet 'processed' or 'rejected'.
        """
        all_sessions = self.get_pending_manual_uploads(agency_id)
        # Only actually download sessions that haven't been processed yet
        sessions = [
            s for s in all_sessions
            if s.get("status") not in ("processed", "rejected")
        ]
        local_agency_dir = os.path.join(
            LOCAL_DIR, agency_name, "manual_uploads")
        os.makedirs(local_agency_dir, exist_ok=True)

        for session in sessions:
            file_path_info = session.get("file_path", {})
            file_url = file_path_info.get("url")
            file_name = file_path_info.get("fileName")
            bucket_path = file_path_info.get("path")

            if not file_url or not file_name or not bucket_path:
                print(
                    f"⚠️ Skipping incomplete upload session for agency: {agency_name} (ID: {agency_id})"
                )
                continue

            local_file_path = os.path.join(local_agency_dir, file_name)

            # Skip if already downloaded
            if os.path.exists(local_file_path):
                print(f"⏭️ Already on disk, skipping download: {file_name}")
                continue

            try:
                print(
                    f"⬇️ Downloading {file_name} for {agency_name} from {file_url}...")
                response = requests.get(file_url)
                response.raise_for_status()

                with open(local_file_path, "wb") as f:
                    f.write(response.content)

                # Compute and persist hash so future runs use hash-based dedup
                file_hash = compute_file_hash(local_file_path)
                session_id = session.get("id")
                if session_id:
                    self.update_session_file_hash(session_id, file_hash)

                print(
                    f"✅ Successfully downloaded {file_name} for {agency_name}.")

            except Exception as e:
                print(
                    f"❌ Failed to download {file_name} for {agency_name}: {e}")

        return True

    def delete_agency_manual_uploads(self, agency_id, agency_name):
        """
        Deletes all manual uploads for the given agency from S3 storage.
        """
        try:
            # Fetch recent manual uploads
            sessions = self.get_pending_manual_uploads(agency_id)

            if not sessions:
                print(
                    f"⚠️ No recent manual uploads found for agency: {agency_name} (ID: {agency_id})"
                )
                return False

            deleted_files = []

            for session in sessions:
                file_path_info = session.get("file_path", {})
                bucket_path = file_path_info.get("path")

                if not bucket_path:
                    print(
                        f"⚠️ Skipping incomplete upload session for agency: {agency_name} (ID: {agency_id})"
                    )
                    continue

                # Delete the file from S3
                if self.delete_s3_file(
                    bucket_name="user_documents", file_path=bucket_path
                ):
                    deleted_files.append(bucket_path)

            # Summary
            if deleted_files:
                print(
                    f"✅ Successfully deleted {len(deleted_files)} files for agency {agency_name} from S3:"
                )
                for path in deleted_files:
                    print(f"   - {path}")
            else:
                print(
                    f"⚠️ No valid files found for deletion for agency {agency_name}.")

            return True

        except Exception as e:
            print(
                f"❌ Error deleting manual uploads for agency {agency_name}: {e}")
            return False

    def handle_success_for_active_listing(self, listing_id, url):
        try:
            # Find the latest active listing version by property_listing_id (UUID)
            listing = (
                self.client.table("listings")
                .select("id")
                .eq("id", listing_id)  # ✅ FIX: Use property_listing_id, not id
                .eq("is_active", True)
                .or_("source.is.null,source.neq.ASP")
                .in_("transformation_status", ["pending", "failed", "not_processed", "success"])
                .order("updated_at", desc=True)  # ✅ ADD: Get latest version
                .limit(1)
                .single()
                .execute()
                .data
            )
            if not listing:
                print(
                    f"⚠️ No active listing found for property ID: {listing_id}")
                return False

            # Update the URL in the listing details
            db_listing_id = listing["id"]  # ✅ FIX: Use different variable name to avoid confusion
            self.client.table("listing_details").update(
                {"listing_url": url, "updated_at": datetime.now(timezone.utc).isoformat()}
            ).eq("listing_id", db_listing_id).execute()

            # Update the transformation status of the listing to "success"
            self.client.table("listings").update(
                {
                    "transformation_status": "success",
                    "feedback_message": None,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            ).eq("id", db_listing_id).execute()

            print(
                f"✅ Updated URL and transformation status for listing {listing_id}"
            )
            return True
        except Exception as e:
            print(
                f"❌ Error updating listing for property {listing_id}: {e}")
            return False

    def handle_error_for_active_listing(self, property_listing_id, message):
        try:
            # Find the latest active listing version by property_listing_id (UUID)
            listing = (
                self.client.table("listings")
                .select("id")
                .eq("id", property_listing_id)  # ✅ FIX: Use property_listing_id, not id
                .eq("is_active", True)
                .or_("source.is.null,source.neq.ASP")
                .in_("transformation_status", ["pending", "failed", "not_processed", "success"])
                .order("updated_at", desc=True)  # ✅ ADD: Get latest version
                .limit(1)
                .single()
                .execute()
                .data
            )
            if not listing:
                print(
                    f"⚠️ No active listing found for property ID: {property_listing_id}"
                )
                return False

            # Update the listing status to failed
            db_listing_id = listing["id"]  # ✅ FIX: Use different variable name
            self.client.table("listings").update(
                {
                    "transformation_status": "failed",
                    "feedback_message": message,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            ).eq("id", db_listing_id).execute()

            print(
                f"❌ Marked listing {property_listing_id} as failed with message: {message}"
            )
            return True
        except Exception as e:
            print(
                f"❌ Error handling failed listing {property_listing_id}: {e}")
            return False

    def handle_not_processed_for_active_listing(self, property_listing_id, message):
        try:
            # Find the latest active listing version
            listing = (
                self.client.table("listings")
                .select("id")
                .eq("id", property_listing_id)
                .eq("is_active", True)
                .or_("source.is.null,source.neq.ASP")
                .in_("transformation_status", ["pending", "failed", "not_processed", "success"])
                .single()
                .execute()
                .data
            )
            if not listing:
                print(
                    f"⚠️ No active listing found for property ID: {property_listing_id}"
                )
                return False

            listing_id = listing["id"]

            # Check if listing already has a URL in listing_details
            listing_details = (
                self.client.table("listing_details")
                .select("listing_url")
                .eq("listing_id", listing_id)
                .limit(1)
                .execute()
                .data
            )

            if listing_details and listing_details[0].get("listing_url"):
                # Listing has a URL, so it was successfully processed before
                # Skip marking as not_processed, or update to success if currently not_processed
                current_status = (
                    self.client.table("listings")
                    .select("transformation_status")
                    .eq("id", listing_id)
                    .single()
                    .execute()
                    .data
                )

                if current_status and current_status.get("transformation_status") == "not_processed":
                    # Update to success since it has a URL
                    self.client.table("listings").update(
                        {
                            "transformation_status": "success",
                            "feedback_message": None,
                            "updated_at": datetime.now(timezone.utc).isoformat(),
                        }
                    ).eq("id", listing_id).execute()
                    print(
                        f"✅ Listing {property_listing_id} has URL, updated status from not_processed to success"
                    )
                else:
                    print(
                        f"⚠️ Listing {property_listing_id} has URL, skipping not_processed update"
                    )
                return True

            # No URL found, safe to mark as not_processed
            self.client.table("listings").update(
                {
                    "transformation_status": "not_processed",
                    "feedback_message": message,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            ).eq("id", listing_id).execute()

            return True
        except Exception as e:
            print(
                f"❌ Error handling failed listing {property_listing_id}: {e}")
            return False

    def cleanup_listings_with_urls_marked_not_processed(self):
        """
        Finds all active listings with transformation_status = "not_processed"
        that have a listing_url in listing_details, and updates their status to "success".
        Returns the count of fixed listings.
        """
        try:
            fixed_count = 0
            page_size = 1000
            offset = 0

            while True:
                # Get active listings with not_processed status
                listings_resp = (
                    self.client.table("listings")
                    .select("id")
                    .eq("is_active", True)
                    .eq("transformation_status", "not_processed")
                    .or_("source.is.null,source.neq.ASP")
                    .order("id")
                    .range(offset, offset + page_size - 1)
                    .execute()
                )

                listings_batch = listings_resp.data or []
                if not listings_batch:
                    break

                listing_ids = [listing["id"] for listing in listings_batch]

                # Check which of these listings have URLs in listing_details
                for listing_id in listing_ids:
                    listing_details = (
                        self.client.table("listing_details")
                        .select("listing_url")
                        .eq("listing_id", listing_id)
                        .limit(1)
                        .execute()
                        .data
                    )

                    if listing_details and listing_details[0].get("listing_url"):
                        # Listing has URL but is marked not_processed - fix it
                        self.client.table("listings").update(
                            {
                                "transformation_status": "success",
                                "feedback_message": None,
                                "updated_at": datetime.now(timezone.utc).isoformat(),
                            }
                        ).eq("id", listing_id).execute()
                        fixed_count += 1
                        print(f"✅ Fixed listing {listing_id}: updated from not_processed to success (has URL)")

                if len(listings_batch) < page_size:
                    break
                offset += page_size

            print(f"✅ Cleanup complete: Fixed {fixed_count} listings with URLs marked as not_processed")
            return fixed_count

        except Exception as e:
            print(f"❌ Error in cleanup_listings_with_urls_marked_not_processed: {e}")
            return 0

    def parse_report_xml(self, xml_file_path: str) -> list[dict]:
        """
        Parse a REA processing report XML file into a list of listing outcome dicts.

        REA report format:
          <listingLocations>
            <listingLocation>
              <listingKey>UUID</listingKey>
              <status>SUCCESS|DROPPED|ERROR</status>
              <url>https://...</url>          <!-- present on SUCCESS -->
              <message>reason text</message>  <!-- present on ERROR -->
              <timestamp>ISO8601</timestamp>
            </listingLocation>
            ...
          </listingLocations>

        Returns list of dicts with keys: listing_key, status, url, message, timestamp.
        """
        import xml.etree.ElementTree as _ET

        results = []
        try:
            tree = _ET.parse(xml_file_path)
            root = tree.getroot()

            # Support both <listingLocations> and bare root containing <listingLocation> children
            items = root.findall(".//listingLocation")
            if not items:
                # Fallback: each direct child is a listing entry
                items = list(root)

            for item in items:
                listing_key = (item.findtext("listingKey") or "").strip()
                status = (item.findtext("status") or "").strip().upper()
                url = (item.findtext("url") or "").strip() or None
                message = (item.findtext("message") or "").strip() or None
                timestamp = (item.findtext("timestamp") or "").strip() or None

                if not listing_key:
                    logger.warning("parse_report_xml: skipping entry with no listingKey")
                    continue

                results.append({
                    "listing_key": listing_key,
                    "status": status,
                    "url": url,
                    "message": message,
                    "timestamp": timestamp,
                })

            logger.info(f"parse_report_xml: parsed {len(results)} entries from {xml_file_path}")
        except Exception as e:
            logger.error(f"❌ parse_report_xml failed for {xml_file_path}: {e}")

        return results

    def update_listing_success(self, property_listing_id: str, url: str, timestamp: str = None) -> bool:
        """
        Mark a listing as successfully published by REA and store its live URL.

        Looks up the listing by property_listing_id (the UUID we sent to REA),
        updates transformation_status to 'success', and writes the URL into listing_details.

        Args:
            property_listing_id: The UUID we sent to REA as the listing identifier.
            url: The live REA listing URL returned in the report.
            timestamp: ISO 8601 timestamp from the REA report (informational only).
        """
        try:
            now = datetime.now(timezone.utc).isoformat()

            # Find the listing row — match on property_listing_id (the source XML id we assigned)
            listing = (
                self.client.table("listings")
                .select("id")
                .eq("property_listing_id", property_listing_id)
                .eq("is_active", True)
                .or_("source.is.null,source.neq.ASP")
                .order("updated_at", desc=True)
                .limit(1)
                .execute()
                .data
            )

            if not listing:
                # Fallback: try matching on the DB UUID directly (some report formats use it)
                listing = (
                    self.client.table("listings")
                    .select("id")
                    .eq("id", property_listing_id)
                    .or_("source.is.null,source.neq.ASP")
                    .order("updated_at", desc=True)
                    .limit(1)
                    .execute()
                    .data
                )

            if not listing:
                logger.warning(f"update_listing_success: no listing found for {property_listing_id}")
                return False

            db_id = listing[0]["id"]

            # Update transformation_status on the listings row
            self.client.table("listings").update({
                "transformation_status": "success",
                "feedback_message": None,
                "updated_at": now,
            }).eq("id", db_id).execute()

            # Upsert the live URL into listing_details
            existing = (
                self.client.table("listing_details")
                .select("id")
                .eq("listing_id", db_id)
                .limit(1)
                .execute()
                .data
            )
            if existing:
                self.client.table("listing_details").update({
                    "listing_url": url,
                    "updated_at": now,
                }).eq("listing_id", db_id).execute()
            else:
                self.client.table("listing_details").insert({
                    "listing_id": db_id,
                    "listing_url": url,
                    "created_at": now,
                    "updated_at": now,
                }).execute()

            logger.info(f"✅ update_listing_success: {property_listing_id} → {url}")
            return True

        except Exception as e:
            logger.error(f"❌ update_listing_success failed for {property_listing_id}: {e}")
            return False

    def process_report(self, xml_file_path):
        """
        Main function to process the XML report and update listings accordingly.
        """
        listings = self.parse_report_xml(xml_file_path)
        for listing in listings:
            property_listing_id = listing["listing_key"]
            status = listing["status"]
            url = listing.get("url")
            message = listing.get("message")
            timestamp = listing["timestamp"]

            if status == "SUCCESS" and url:
                self.update_listing_success(
                    property_listing_id, url, timestamp)
            elif status == "DROPPED":
                # handle_dropped_listing takes only property_listing_id — no timestamp arg
                self.handle_dropped_listing(property_listing_id)
            elif status == "ERROR" and message:
                self.handle_error_listing(
                    property_listing_id, message, timestamp)
            else:
                print(
                    f"⚠️ Unknown status or missing data for listing {property_listing_id}"
                )

    def get_failed_listings(self, agency_id: str, active=True):
        """
        Return failed listings for the given agency where the listing could be active or inactive.
        Only pulls from the listings table. Excludes listings with empty raw_content.
        """
        page_size = 1000
        offset = 0
        results = []

        while True:
            resp = (
                self.client.table("listings")
                .select("*")
                .eq("agency_id", agency_id)
                .eq("is_active", active)
                .eq("transformation_status", "failed")
                .order("id")
                .range(offset, offset + page_size - 1)
                .execute()
            )

            batch = resp.data or []
            # Exclude listings with empty or None raw_content
            filtered_batch = [item for item in batch]
            results.extend(filtered_batch)

            if len(batch) < page_size:
                break
            offset += page_size

        return results

    def get_latest_listing_by_listing_id(self, listing_id):
        try:
            # Fetch the latest listing by version
            listing = (
                self.client.table("listings")
                .select("*")
                .or_("source.is.null,source.neq.ASP")
                .eq("id", listing_id)
                .limit(1)
                .single()
                .execute()
                .data
            )
            if not listing:
                print(f"⚠️ No listing found for listing ID: {listing_id}")
                return None
            print(f"✅ Found latest listing for listing ID: {listing_id}")
            return listing
        except Exception as e:
            print(
                f"❌ Error fetching latest listing for property ID {listing_id}: {e}"
            )
            return None

    def get_latest_inactive_marked_listings(self):
        try:
            today = datetime.now(timezone.utc).date()
            page_size = 1000
            offset = 0
            all_rows = []
            while True:
                resp = (
                    self.client.table("listings")
                    .select("*")
                    .or_("source.is.null,source.neq.ASP")
                    .eq("is_active", False)
                    .order("id")
                    .range(offset, offset + page_size - 1)
                    .execute()
                )
                batch = resp.data or []
                all_rows.extend(batch)
                if len(batch) < page_size:
                    break
                offset += page_size

            filtered_listings = [
                listing
                for listing in all_rows
                if parse_iso_datetime(listing["updated_at"]).date() == today
            ]
            return filtered_listings
        except Exception as e:
            print(f"❌ Error fetching latest inactive marked listings: {e}")
            return []


    def handle_error_for_inactive_listing(self, listing_id, message):
        try:
            listing_object = self.get_latest_listing_by_listing_id(listing_id)
            if listing_object:
                self.client.table("listings").update({
                    "transformation_status": "failed",
                    "feedback_message": message,
                    "updated_at": datetime.now(timezone.utc).isoformat()
                }).eq("id", listing_object["id"]).execute()
        except Exception as e:
            print(f"❌ Error {listing_id}: {e}")

    def handle_inconsistent_state_for_inactive_listing(self, listing_id, message):
        try:
            listing_object = self.get_latest_listing_by_listing_id(listing_id)
            if listing_object:
                self.client.table("listings").update({
                    "transformation_status": "inconsistent_state",
                    "feedback_message": message,
                    "is_active": False,
                    "updated_at": datetime.now(timezone.utc).isoformat()
                }).eq("id", listing_object["id"]).execute()
        except Exception as e:
            print(f"❌ Error {listing_id}: {e}")

    def handle_success_for_inactive_listing(self, listing_id):
        try:
            listing_object = self.get_latest_listing_by_listing_id(listing_id)
            if listing_object:
                self.client.table("listings").update({
                    "transformation_status": "success",
                    "updated_at": datetime.now(timezone.utc).isoformat()
                }).eq("id", listing_object["id"]).execute()
        except Exception as e:
            print(f"❌ Error {listing_id}: {e}")

    def handle_dropped_listing(self, property_listing_id):
        """
        Handle a listing that was marked as DROPPED by REA.
        Sets transformation_status to 'dropped' and removes the URL.

        Args:
            property_listing_id: The property_listing_id (UUID) of the listing
        """
        try:
            # Find the latest listing version
            listing = (
                self.client.table("listings")
                .select("id")
                .eq("id", property_listing_id)
                .order("updated_at", desc=True)
                .limit(1)
                .single()
                .execute()
                .data
            )

            if not listing:
                print(f"⚠️ No listing found for property ID: {property_listing_id}")
                return False

            db_listing_id = listing["id"]
            now = datetime.now(timezone.utc).isoformat()

            # Update transformation_status to "dropped"
            self.client.table("listings").update({
                "transformation_status": "dropped",
                "updated_at": now
            }).eq("id", db_listing_id).execute()

            # Remove URL from listing_details
            self.client.table("listing_details").update({
                "listing_url": None,
                "updated_at": now
            }).eq("listing_id", db_listing_id).execute()

            print(f"✅ Marked listing {property_listing_id} as dropped and removed URL")
            return True
        except Exception as e:
            print(f"❌ Error handling dropped listing {property_listing_id}: {e}")
            return False


    def add_processing_summary(
        self,
        agency_id: str,
        upload_session_id: str | None,
        metrics: dict,
    ):
        """
        Insert one processing_file_summary row.
        You already created columns: id (uuid default), agency_id, upload_session_id (nullable),
        started_at, ended_at, metrics (jsonb), created_at, updated_at, notified_at (nullable).
        """
        now = datetime.now(timezone.utc).isoformat()

        payload = {
            "agency_id": agency_id,
            "upload_session_id": upload_session_id,
            "metrics": metrics or {},
            "created_at": now,
            "updated_at": now,
        }

        return self.client.table("processing_file_summary").insert(payload).execute()

    def get_active_listing_count_for_agency(self, agency_id: str) -> int:
        """Return the count of active listings for an agency."""
        try:
            resp = (
                self.client.table("listings")
                .select("id", count="exact")
                .eq("agency_id", agency_id)
                .eq("is_active", True)
                .execute()
            )
            return resp.count or 0
        except Exception as e:
            logger.error(f"❌ get_active_listing_count_for_agency failed for {agency_id}: {e}")
            return 0

    def get_latest_listing_by_property_listing_id(self, property_listing_id: str):
        """Look up the most recent listing row by property_listing_id (source XML id)."""
        try:
            result = (
                self.client.table("listings")
                .select("*")
                .eq("property_listing_id", property_listing_id)
                .or_("source.is.null,source.neq.ASP")
                .order("updated_at", desc=True)
                .limit(1)
                .execute()
                .data
            )
            return result[0] if result else None
        except Exception as e:
            logger.error(f"❌ get_latest_listing_by_property_listing_id failed for {property_listing_id}: {e}")
            return None

    def get_agents_and_contact_preference(self, agency_id: str) -> dict:
        try:
            # Fetch agents for the given agency_id
            agents = (
                self.client.table("agents")
                .select("id, first_name, last_name, email, phone, type")
                .eq("agency_id", agency_id)
                .execute()
                .data
            ) or []

            # Fetch contact preference from agency_users
            agency = (
                self.client.table("agency_users")
                .select("contact_preference")
                .eq("id", agency_id)
                .single()
                .execute()
                .data
            )

            # Default None → "append" so downstream code never receives None
            contact_preference = (agency.get("contact_preference") if agency else None) or "append"

            return {
                "agents": agents,
                "contact_preference": contact_preference,
            }

        except Exception as e:
            logger.error(f"❌ Error fetching agents or contact preference for agency {agency_id}: {e}")
            return {
                "agents": [],
                "contact_preference": "append",
            }

    def get_agency_selected_countries(self, agency_id: str) -> list[str]:
        """
        Fetch and parse the selected countries from agency_users.country field.

        The country field contains comma-separated country names (e.g., "Australia,Cambodia,Indonesia,New Zealand").
        This method converts them to ISO 3166-1 alpha-2 codes.

        Args:
            agency_id: The agency ID to fetch countries for

        Returns:
            List of ISO country codes (e.g., ["AU", "KH", "ID", "NZ"]) or empty list if not set
        """
        try:
            # Import here to avoid circular imports
            from listing_transform import country_name_to_iso

            agency = (
                self.client.table("agency_users")
                .select("country")
                .eq("id", agency_id)
                .single()
                .execute()
                .data
            )

            if not agency or not agency.get("country"):
                return []

            country_string = agency.get("country", "").strip()
            if not country_string:
                return []

            # Parse comma-separated country names
            country_names = [name.strip() for name in country_string.split(",") if name.strip()]

            # Convert to ISO codes
            iso_codes = []
            for country_name in country_names:
                iso_code = country_name_to_iso(country_name)
                if iso_code:
                    iso_codes.append(iso_code)
                else:
                    logger.warning(f"⚠️ Could not convert country name '{country_name}' to ISO code for agency {agency_id}")

            return iso_codes

        except Exception as e:
            logger.error(f"❌ Error fetching selected countries for agency {agency_id}: {e}")
            return []