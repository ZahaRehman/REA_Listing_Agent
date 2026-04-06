
import traceback
from listing_transform import (
    parse_xml,
    parse_xml_async,
    add_basic_listing_info,
    add_agents_to_listing,
    add_agency_to_listing,
    add_category_specific_data,
    validate_rea_compliance
)
from datetime import datetime, timezone
from typing import Optional, Union
import xml.etree.ElementTree as ET
try:
    from constants import logging as logger
    from logger_utils import get_logger
except ImportError:
    from final_pipeline.constants import logging as logger
    from final_pipeline.logger_utils import get_logger


def _ensure_list_of_strings(value):
    """Normalize value to a list of strings for safe joining (e.g. with '; '.join)."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(x) for x in value]
    return [str(value)]


def ensure_string_values(element):
    for subelem in element.iter():
        if subelem.text is not None and not isinstance(subelem.text, str):
            subelem.text = str(subelem.text)  # Convert text content to string
        for key, value in subelem.attrib.items():
            if not isinstance(value, str):
                # Convert attributes to strings
                subelem.attrib[key] = str(value)


class Listing:
    def __init__(self, agency_id,  raw_content: Optional[Union[str, bytes]] = None,
                 xml_element: Optional[ET.Element] = None):

        # Validate: exactly one of raw_content / xml_element
        # if (raw_content is None) == (xml_element is None):
        #     raise ValueError("Provide exactly one of raw_content or xml_element")

        if raw_content is not None:
            self.raw_content = raw_content
        elif xml_element is not None:
            # xml_element provided
            self.xml_element = xml_element
            # Derive a canonical string form (note: may differ from original source text)
            self.raw_content = ET.tostring(xml_element, encoding="unicode")
        else:
            self.raw_content = None

        self.agency_id = agency_id
        self.xml_element = xml_element  # Raw ElementTree element
        self.property_listing_id = None
        self.formatted_content = None
        self.is_active = None
        self.transformation_status = None
        self.feedback_message = None
        self.sanity_check_response = None
        self.sanity_price_validation = None
        self.semantic_completion_response = None
        self.semantic_completion_status = None
        self.planning_strategy_response = None
        self.planning_strategy_status = None
        self.publish_intent = None  # PUBLISH | PUBLISH_WITH_WARNINGS | HARD_FAIL (from planner)
        self.property_basic_response = {}
        self.agents_and_contact_preference = None
        self.upload_session_id = None

    @classmethod
    def from_raw(cls, agency_id: str, raw_content: Union[str, bytes]):
        return cls(agency_id, raw_content=raw_content)

    @classmethod
    def from_element(cls, agency_id: str, xml_element: ET.Element):
        return cls(agency_id, xml_element=xml_element)

    @property
    def _get_db(self):
        """Lazy singleton DB client — reuses one ListingService per Listing object.
        Avoids creating a new Supabase client on every internal method call.
        """
        if not hasattr(self, '_db_instance') or self._db_instance is None:
            try:
                from listingService import ListingService
            except ImportError:
                from final_pipeline.listingService import ListingService
            self._db_instance = ListingService()
        return self._db_instance

    # Well-known ID fields tried in priority order before falling back to the
    # LLM-learned id_path.  Each entry is (xpath, attribute_or_None).
    _KNOWN_ID_CANDIDATES = [
        (".//uniqueID", None),
        (".//UniqueID", None),
        (".//unique_id", None),
        (".//listingId", None),
        (".//listing-id", None),
        (".//propertyId", None),
        (".//property-id", None),
        (".//id", None),
        (".", "id"),          # <listing id="..."> wrapper
        (".", "listing-id"),
    ]

    def _resolve_element(self, xpath: str, attribute: str | None, namespaces: dict | None):
        """
        Try to find an element by xpath and return (element, value) or (None, None).
        Handles the self-reference edge case where xpath points to the root element itself.
        """
        try:
            element = (
                self.xml_element.find(xpath, namespaces=namespaces)
                if namespaces else self.xml_element.find(xpath)
            )
            # Self-reference fallback: './/listing' won't find the <listing> element itself
            if element is None:
                normalized = xpath.lstrip('.').lstrip('/')
                if normalized and self.xml_element.tag == normalized:
                    element = self.xml_element
        except Exception:
            return None, None

        if element is None:
            return None, None

        value = element.get(attribute) if attribute else element.text
        if value and str(value).strip():
            return element, str(value).strip()
        return None, None

    def extract_unique_id(self, id_path: dict):
        """
        Extracts the listing ID with a two-phase strategy:

        Phase 1 — Well-known fields: try a priority list of common ID element
        names/attributes directly on the XML.  This is format-agnostic and
        survives feed format changes without any LLM involvement.

        Phase 2 — Cached id_path: if Phase 1 finds nothing, fall back to the
        agency-specific path learned by the LLM.  If that also fails, the
        caller should trigger re-learning.
        """
        namespaces = (id_path or {}).get("namespaces", {}) or None

        # ── Phase 1: try well-known ID fields ────────────────────────────
        for xpath, attr in self._KNOWN_ID_CANDIDATES:
            _, value = self._resolve_element(xpath, attr, namespaces)
            if value:
                logger.debug(
                    f"[{self.agency_id}] ID resolved via well-known path "
                    f"'{xpath}' attr={attr!r}: {value[:60]}"
                )
                self.property_listing_id = value
                return value

        # ── Phase 2: fall back to cached LLM-learned id_path ─────────────
        xpath = (id_path or {}).get("path")
        attribute = (id_path or {}).get("attribute")

        if not xpath:
            logger.warning(f"[{self.agency_id}] No XPath in id_path and no well-known ID found.")
            return None

        _, value = self._resolve_element(xpath, attribute, namespaces)
        if value:
            logger.debug(
                f"[{self.agency_id}] ID resolved via cached id_path '{xpath}': {value[:60]}"
            )
            self.property_listing_id = value
            return value

        logger.warning(
            f"[{self.agency_id}] Could not find ID via well-known fields "
            f"or cached path '{xpath}'. Feed format may have changed."
        )
        return None

    def extract_details(self, root):
        """
        Extracts essential details from the formatted XML content.
        """
        try:
            # Extract title
            title = root.findtext(".//title", default="")

            # Extract main photo
            main_photo = ""
            images = root.findall(".//property-images/image")
            for image in images:
                image_type = image.findtext("type", default="")
                image_path = image.findtext("image-path", default="")
                if image_type == "main photo":
                    main_photo = image_path
                    break
            if not main_photo and images:
                main_photo = images[0].findtext("image-path", default="")

            # Extract listing type
            listing_type = root.findtext(".//listing-category", default="")

            # Extract price and currency
            price_element = root.find(".//sale-data/price/price")
            currency = price_element.get(
                "currency-code", "") if price_element is not None else ""
            price = price_element.text if price_element is not None else ""
            formatted_price = f"{currency} {price}" if price else ""

            # Extract address
            all_address_elements = [
                root.findtext(".//property-address/street-number", default=""),
                root.findtext(".//property-address/street-name", default=""),
                root.findtext(".//property-address/city", default=""),
                root.findtext(".//property-address/state", default=""),
                root.findtext(".//property-address/country", default="")
            ]
            # Strip and keep non-empty parts
            cleaned_parts = [part.strip()
                             for part in all_address_elements if part.strip()]
            address = ", ".join(cleaned_parts)

            return title, main_photo, listing_type, formatted_price, address

        except Exception as e:
            logger.error(f"Error extracting listing details: {e}")
            return None, None, None, None, None

    def _construct_listing_details_from_llm_data(self, listing_basic, property_basic, category_resp):
        """
        Construct listing_details dict from already-extracted LLM data.
        Used for rejected listings to populate listing_details table.

        Args:
            listing_basic: LLM-extracted listing basics (title, url, etc.)
            property_basic: LLM-extracted property data (address, price, images, etc.)
            category_resp: LLM-extracted category/type data

        Returns:
            dict: listing_details with keys: listing_id, title, address, price, image, type
        """
        title = listing_basic.get("listing-title", "").strip()

        # Extract main photo from image-paths
        main_photo = ""
        image_paths = property_basic.get("image-paths", [])
        if isinstance(image_paths, list):
            for img in image_paths:
                if isinstance(img, dict):
                    img_type = img.get("image-type", "")
                    img_path = img.get("image-path", "")
                    if img_type == "main photo" and img_path:
                        main_photo = img_path
                        break
            # If no main photo found, use first image
            if not main_photo and image_paths:
                first_img = image_paths[0]
                if isinstance(first_img, dict):
                    main_photo = first_img.get("image-path", "")

        # Get listing type from category
        listing_type = category_resp.get("category", "").strip()

        # Format price
        price = property_basic.get("price", "")
        currency = property_basic.get("currency", "")
        formatted_price = f"{currency} {price}".strip() if price and currency else ""

        # Construct address from property_basic
        address_parts = []
        street_num = property_basic.get("street-number", "").strip()
        street_name = property_basic.get("street-name", "").strip()
        city = property_basic.get("city", "").strip()
        state = property_basic.get("state", "").strip()
        country = property_basic.get("property-address-country", "").strip()

        if street_num:
            address_parts.append(street_num)
        if street_name:
            address_parts.append(street_name)
        if city:
            address_parts.append(city)
        if state:
            address_parts.append(state)
        if country:
            address_parts.append(country)

        address = ", ".join(address_parts)

        return {
            "listing_id": "",
            "title": title,
            "address": address,
            "price": formatted_price,
            "image": main_photo,
            "type": listing_type,
        }

    def prepare_new(self):
        """
        Prepares a brand new listing (active).
        """
        self.is_active = True

    def prepare_updated_version(self, new_raw_content=None, new_formatted_content=None):
        """
        Used when content has changed. Increments version and reactivates.
        """
        if new_raw_content:
            self.raw_content = new_raw_content
        if new_formatted_content:
            self.formatted_content = new_formatted_content
        self.is_active = True

    def mark_as_deactivated(self):
        """
        Marks listing as inactive and no longer the latest.
        """
        self.is_active = False

    # Map any non-DB-enum values to valid transformation_status enum values
    _STATUS_REMAP = {
        "publish":              "success",
        "publish_with_warning": "success",
        "reject":               "failed",
        "rejected":             "failed",
        "pending":              "pending",
        "success":              "success",
        "failed":               "failed",
        "not_processed":        "not_processed",
        "dropped":              "dropped",
        "inconsistent_state":   "inconsistent_state",
    }

    def to_dict(self):
        """
        Converts the listing into a dictionary for database insertion.
        """
        raw_status = self.transformation_status
        db_status = self._STATUS_REMAP.get(raw_status, "failed") if raw_status else raw_status
        return {
            "agency_id": self.agency_id,
            "property_listing_id": self.property_listing_id,
            "raw_content": self.raw_content,
            "formatted_content": self.formatted_content,
            "is_active": self.is_active,
            "transformation_status": db_status,
            "feedback_message": self.feedback_message,
            "sanity_check_response": self.sanity_check_response,
            "sanity_price_validation": self.sanity_price_validation,
            "semantic_completion_response": self.semantic_completion_response,
            "semantic_completion_status": self.semantic_completion_status,
            "planning_strategy_response": self.planning_strategy_response,
            "planning_strategy_status": self.planning_strategy_status,
            "publish_intent": self.publish_intent,
        }

    async def _build_formatted_from_parsed_async(self, listing, category_resp, listing_basic, optional, property_basic, *, edit=False, entry_timestamp=None, agency_metadata=None, client=None):
        # Common code that used to live in generate_formatted_content after `parse_xml(...)`
        # Returns ("status", listing_details)
        # Now includes Gate 3: Semantic Completion
        try:
            if not listing or not category_resp or not listing_basic or not property_basic:
                self.transformation_status = "failed"
                self.feedback_message = "Failed to parse essential listing data."
                return "parse_error", "Failed to parse essential listing data."


            # Country validation will be done in add_basic_listing_info
            city = property_basic.get("city", "").strip()
            if not city:
                self.transformation_status = "failed"
                self.feedback_message = "Missing city information in property data."

                # Construct listing_details from already-extracted LLM data for rejected listing
                listing_details = self._construct_listing_details_from_llm_data(listing_basic, property_basic, category_resp)
                return "validation_failed", listing_details


            # COUNTRY BLOCKLIST CHECK - Early rejection for restricted countries
            # ============================================================
            try:
                from listing_transform import is_country_blocked
            except ImportError:
                from final_pipeline.listing_transform import is_country_blocked
            country_from_llm = property_basic.get("property-address-country", "").strip()

            # Only check blocklist if country is present (empty country handled by validate_and_resolve_country later)
            if country_from_llm:
                is_blocked, country_name = is_country_blocked(country_from_llm)
                if is_blocked:
                    rejection_reason = f"Listings from {country_name} ({country_from_llm.upper()}) are not supported"
                    logger.error(f"❌ Rejecting listing {self.property_listing_id}: {rejection_reason}")
                    self.transformation_status = "failed"
                    self.feedback_message = rejection_reason

                    # Construct listing_details from already-extracted LLM data (more efficient than parsing raw XML)
                    listing_details = self._construct_listing_details_from_llm_data(listing_basic, property_basic, category_resp)
                    return "validation_failed", listing_details

            db = self._get_db

            # NEW: Gate 3 - Semantic Completion
            logger.info(f"🎯 Listing._build_formatted_from_parsed_async: Starting Gate 3 - Semantic Completion")
            logger.info(f"  - Listing ID: {self.property_listing_id}")
            logger.info(f"  - Agency ID: {self.agency_id}")

            try:
                from semantic_completion_agent import SemanticCompletionAgent
            except ImportError:
                from final_pipeline.semantic_completion_agent import SemanticCompletionAgent
            logger.info("📦 Listing._build_formatted_from_parsed_async: Creating SemanticCompletionAgent instance")
            completion_agent = SemanticCompletionAgent(db=db)

            # Quick completeness check
            logger.info("🔍 Listing._build_formatted_from_parsed_async: Calling check_completeness")
            is_complete = completion_agent.check_completeness({
                "category": category_resp,
                "listing_basic": listing_basic,
                "property_basic": property_basic,
                "optional": optional
            })
            logger.info(f"🔍 Listing._build_formatted_from_parsed_async: check_completeness returned: {is_complete}")

            if not is_complete:
                logger.info("⚠️  Listing._build_formatted_from_parsed_async: Data is INCOMPLETE - calling complete_fields")
                # Call semantic completion agent
                completion_result = await completion_agent.complete_fields(
                    extracted_data={
                        "category": category_resp,
                        "listing_basic": listing_basic,
                        "property_basic": property_basic,
                        "optional": optional
                    },
                    raw_xml=self.raw_content,
                    client=client
                )

                logger.info(f"📊 Listing._build_formatted_from_parsed_async: complete_fields returned status: {completion_result.get('status')}")

                # Store the completion result in the listing object
                self.semantic_completion_response = completion_result
                logger.info(f"💾 Listing._build_formatted_from_parsed_async: Stored semantic_completion_response: {completion_result.get('status')}")

                if completion_result["status"] == "AUTO_FIX":
                    logger.info("🔧 Listing._build_formatted_from_parsed_async: Status is AUTO_FIX - applying fixes to data")
                    # Apply auto-fixes to data dicts
                    self.semantic_completion_status = "PASS"
                    fixed_data = completion_result.get("fixed_data", {})
                    property_basic = fixed_data.get("property_basic", property_basic)
                    listing_basic = fixed_data.get("listing_basic", listing_basic)
                    optional = fixed_data.get("optional", optional)
                    category_resp = fixed_data.get("category", category_resp)
                    logger.info("✅ Listing._build_formatted_from_parsed_async: Auto-fixes applied, continuing to XML building")
                    # Continue to XML building with fixed data...

                elif completion_result["status"] == "FAIL":
                    logger.error(f"❌ Listing._build_formatted_from_parsed_async: Status is FAIL - {completion_result.get('reason', 'Unknown reason')}")
                    self.transformation_status = "failed"
                    self.semantic_completion_status = "FAIL"
                    self.feedback_message = completion_result.get("reason", "Semantic completion failed")

                    # Construct listing_details from already-extracted LLM data for rejected listing
                    listing_details = self._construct_listing_details_from_llm_data(listing_basic, property_basic, category_resp)
                    return "validation_failed", listing_details
            else:
                logger.info("✅ Listing._build_formatted_from_parsed_async: Data is COMPLETE - skipping semantic completion")
                # Store indicator that completion was not needed
                self.semantic_completion_response = {
                    "status": "COMPLETE",
                    "completion_needed": False
                }
                self.semantic_completion_status = "PASS"
                logger.info(f"💾 Listing._build_formatted_from_parsed_async: Stored semantic_completion_response: COMPLETE (no completion needed)")

            now = datetime.now().astimezone().strftime(
                "%Y-%m-%dT%H:%M:%S.%f")[:-4] + "+02:00"

            attributes = {
                "xmlns:xsd": "http://www.w3.org/2001/XMLSchema",
                "xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance",
                "active": "true",
                "language-code": "en",
                "listing-id": self.property_listing_id,
                "modified-timestamp": now,
                "entry-timestamp": entry_timestamp or now if edit else now,
            }
            root = ET.Element("listing", attributes)

            # db already imported above for Gate 3

            # Prepare agency dict for validation
            agency_dict = {
                "id": self.agency_id,
                "name": agency_metadata.get("name", "Unknown"),
            }

            success, message = add_basic_listing_info(
                root, self.property_listing_id, category_resp, listing_basic, property_basic,
                agency=agency_dict,
                raw_content=self.raw_content,
                db=db
            )
            if not success:
                self.transformation_status = "failed"
                self.feedback_message = f"Failed validation in basic listing info. {message}"
                return "transform_error", message

            # Agents + agency
            add_agents_to_listing(
                listing_elem=root,
                agents_data=property_basic["agents"],
                agency_id=self.agency_id,
                agency_email=agency_metadata["contact_email"],
                agency_contact_name=agency_metadata["contact_name"],
                agency_ph=agency_metadata["phone_number"],
                agents_and_contact_preference=self.agents_and_contact_preference
            )
            add_agency_to_listing(
                listing_elem=root,
                agency_id=self.agency_id,
                agency_name=agency_metadata["name"],
                agency_ph=agency_metadata["phone_number"],
                agency_email=agency_metadata["contact_email"],
                agency_website=agency_metadata["website"],
                agency_address=agency_metadata["formatted_address"]
            )

            # Category-specific
            add_category_specific_data(
                root, category_resp["category"], category_resp["type"], optional)

            ensure_string_values(root)
            self.formatted_content = ET.tostring(root, encoding="unicode")
            self.transformation_status = "pending"
            self.feedback_message = ""

            # Details
            title, main_photo, listing_type, price, address = self.extract_details(
                root)
            listing_details = {
                "listing_id": "",
                "title": title or "",
                "address": address or "",
                "price": price or "",
                "image": main_photo or "",
                "type": listing_type or "",
            }
            return "success", listing_details

        except Exception as e:
            logger.error(f"❌ Unexpected error during transformation: {e}")
            self.transformation_status = "failed"
            self.feedback_message = f"Unexpected error: {e}"
            return "exception_error", f"[Unexpected Error]{e}"

    def _build_formatted_from_parsed(self, listing, category_resp, listing_basic, optional, property_basic, *, edit=False, entry_timestamp=None, agency_metadata=None):
        """
        Synchronous wrapper for _build_formatted_from_parsed_async.
        Uses asyncio.run to execute the async version.
        """
        import asyncio
        return asyncio.run(
            self._build_formatted_from_parsed_async(
                listing, category_resp, listing_basic, optional, property_basic,
                edit=edit, entry_timestamp=entry_timestamp, agency_metadata=agency_metadata
            )
        )

    async def _build_formatted_from_extracted_async(
        self,
        category_resp,
        listing_basic,
        property_basic,
        optional,
        *,
        edit=False,
        entry_timestamp=None,
        agency_metadata=None,
    ):
        """
        Build XML from already-extracted (and optionally semantic-completed) data.
        Skips parse and Gate 3; runs country blocklist then add_basic_listing_info,
        add_agents_to_listing, add_agency_to_listing, add_category_specific_data.
        Returns (status, listing_details).
        """
        try:
            if not category_resp or not listing_basic or not property_basic:
                self.transformation_status = "failed"
                self.feedback_message = "Failed: missing essential listing data."
                return "parse_error", "Failed: missing essential listing data."

            city = property_basic.get("city", "").strip()
            if not city:
                self.transformation_status = "failed"
                self.feedback_message = "Missing city information in property data."
                listing_details = self._construct_listing_details_from_llm_data(
                    listing_basic, property_basic, category_resp
                )
                return "validation_failed", listing_details

            try:
                from listing_transform import is_country_blocked
            except ImportError:
                from final_pipeline.listing_transform import is_country_blocked
            country_from_llm = property_basic.get("property-address-country", "").strip()
            if country_from_llm:
                is_blocked, country_name = is_country_blocked(country_from_llm)
                if is_blocked:
                    rejection_reason = (
                        f"Listings from {country_name} ({country_from_llm.upper()}) are not supported"
                    )
                    logger.error(f"Rejecting listing {self.property_listing_id}: {rejection_reason}")
                    self.transformation_status = "failed"
                    self.feedback_message = rejection_reason
                    listing_details = self._construct_listing_details_from_llm_data(
                        listing_basic, property_basic, category_resp
                    )
                    return "validation_failed", listing_details

            db = self._get_db

            now = datetime.now().astimezone().strftime(
                "%Y-%m-%dT%H:%M:%S.%f"
            )[:-4] + "+02:00"
            attributes = {
                "xmlns:xsd": "http://www.w3.org/2001/XMLSchema",
                "xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance",
                "active": "true",
                "language-code": "en",
                "listing-id": self.property_listing_id,
                "modified-timestamp": now,
                "entry-timestamp": entry_timestamp or now if edit else now,
            }
            root = ET.Element("listing", attributes)

            agency_dict = {
                "id": self.agency_id,
                "name": agency_metadata.get("name", "Unknown"),
            }

            success, message = add_basic_listing_info(
                root,
                self.property_listing_id,
                category_resp,
                listing_basic,
                property_basic,
                agency=agency_dict,
                raw_content=self.raw_content,
                db=db,
            )
            if not success:
                self.transformation_status = "failed"
                self.feedback_message = f"Failed validation in basic listing info. {message}"
                return "transform_error", message

            add_agents_to_listing(
                listing_elem=root,
                agents_data=property_basic["agents"],
                agency_id=self.agency_id,
                agency_email=agency_metadata["contact_email"],
                agency_contact_name=agency_metadata["contact_name"],
                agency_ph=agency_metadata["phone_number"],
                agents_and_contact_preference=self.agents_and_contact_preference,
            )
            add_agency_to_listing(
                listing_elem=root,
                agency_id=self.agency_id,
                agency_name=agency_metadata["name"],
                agency_ph=agency_metadata["phone_number"],
                agency_email=agency_metadata["contact_email"],
                agency_website=agency_metadata["website"],
                agency_address=agency_metadata["formatted_address"],
            )
            add_category_specific_data(
                root, category_resp["category"], category_resp["type"], optional
            )
            ensure_string_values(root)
            self.formatted_content = ET.tostring(root, encoding="unicode")
            self.transformation_status = "pending"
            self.feedback_message = ""

            title, main_photo, listing_type, price, address = self.extract_details(root)
            listing_details = {
                "listing_id": "",
                "title": title or "",
                "address": address or "",
                "price": price or "",
                "image": main_photo or "",
                "type": listing_type or "",
            }
            return "success", listing_details

        except Exception as e:
            logger.error(f"Unexpected error during build from extracted: {e}")
            self.transformation_status = "failed"
            self.feedback_message = f"Unexpected error: {e}"
            return "exception_error", f"[Unexpected Error]{e}"

    def generate_formatted_content(self, agency_metadata, edit=False, entry_timestamp=None):
        try:
            listing_data = parse_xml(self.raw_content)
            if not listing_data or listing_data[0] is None:
                self.transformation_status = "failed"
                self.feedback_message = listing_data[-1] if listing_data else "parse returned None"
                return "no_content_error", self.feedback_message
            listing, category_resp, listing_basic, optional, property_basic, reason = listing_data
            if reason != "Success":
                self.transformation_status = "failed"
                self.feedback_message = f"Failed due to {reason}"
                return "parse_error", self.feedback_message
            status, listing_details = self._build_formatted_from_parsed(listing, category_resp, listing_basic, optional, property_basic,
                                                     edit=edit, entry_timestamp=entry_timestamp, agency_metadata=agency_metadata)

            # XSD Validation Check (check-only, no state changes)
            if status == "success" and self.formatted_content:
                is_valid, validation_errors = validate_rea_compliance(self.formatted_content)
                if not is_valid:
                    # Route to team_queue for manual review (check-only, no state changes)
                    db = self._get_db
                    db.route_to_team_queue(
                        listing_obj=self,
                        failure_reason="REA Compliance (XSD) validation failed",
                        errors=validation_errors
                    )
                    logger.warning(f"🚩 XSD validation failed for listing {self.property_listing_id}. Routed to team_queue. Errors: {validation_errors}")
                else:
                    # Update structural_validation_status to "pass"
                    db = self._get_db
                    try:
                        latest_listing = db.get_latest_listing(
                            self.agency_id,
                            self.property_listing_id
                        )
                        if latest_listing:
                            db.client.table("listings").update({
                                "structural_validation_status": "pass",
                                "updated_at": datetime.now(timezone.utc).isoformat()
                            }).eq("id", latest_listing["id"]).execute()
                            logger.debug(f"✅ Updated structural_validation_status to 'pass' for listing {self.property_listing_id}")
                    except Exception as e:
                        logger.warning(f"⚠️ Failed to update structural_validation_status to 'pass': {e}")

            return status, listing_details
        except Exception as e:
            logger.error(
                f"❌ Unexpected error during transformation: {e}\n{traceback.format_exc()}")
            self.transformation_status = "failed"
            self.feedback_message = f"Unexpected error: {e}"
            return "exception_error", f"[Unexpected Error]{e}"

    async def generate_formatted_content_async(
        self, agency_metadata, edit=False, entry_timestamp=None, use_extended_graph=True
    ):
        # use_extended_graph=True: run Planner + Extraction + Semantic Completion in LangGraph, then build from state
        # use_extended_graph=False: legacy flow (planner only -> parse_xml_async -> _build_formatted_from_parsed_async)
        from gcp_session import gcp_client_session
        try:
            from listingService import ListingService
        except ImportError:
            from final_pipeline.listingService import ListingService

        async with gcp_client_session() as client:
            if use_extended_graph:
                return await self._generate_formatted_via_extended_graph(
                    agency_metadata, edit=edit, entry_timestamp=entry_timestamp, client=client
                )

            # Legacy flow: planner only then parse then build (with Gate 3 inside build)
            planning_strategy = None
            try:
                db = self._get_db
                try:
                    from langgraph_planner import LangGraphPlanningAgent
                except ImportError:
                    from final_pipeline.langgraph_planner import LangGraphPlanningAgent

                planning_agent = LangGraphPlanningAgent(db=db)
                planning_strategy = await planning_agent.analyze_listing(
                    raw_xml=self.raw_content,
                    agency_id=self.agency_id,
                    agency_metadata=agency_metadata,
                    client=client
                )

                if planning_strategy:
                    self.planning_strategy_response = planning_strategy
                    self.planning_strategy_status = "SUCCESS"
                    logger.info(f"LangGraph Planning strategy generated for {self.property_listing_id}")
                    # Consume planner publish intent: HARD_FAIL = do not publish
                    publish_verdict = planning_strategy.get("publish_verdict") or {}
                    self.publish_intent = publish_verdict.get("recommendation", "PUBLISH")
                    if self.publish_intent == "HARD_FAIL":
                        self.transformation_status = "failed"
                        parts = _ensure_list_of_strings(
                            publish_verdict.get("critical_missing_data", [])
                            or publish_verdict.get("warnings", ["Planner recommended HARD_FAIL"])
                        )
                        self.feedback_message = "; ".join(parts) if parts else "Planner recommended HARD_FAIL"
                        listing_details = {
                            "listing_id": self.property_listing_id or "",
                            "title": "",
                            "address": "",
                            "price": "",
                            "image": "",
                            "type": "",
                        }
                        return "validation_failed", listing_details
                    if self.publish_intent == "PUBLISH_WITH_WARNINGS":
                        pass  # Flag for pipeline; continue to parse and build
                    # Wire admin_review_items: persist to team queue for manual review
                    admin_review_items = planning_strategy.get("admin_review_items") or []
                    if admin_review_items:
                        db = self._get_db
                        db.route_admin_review_items(self, admin_review_items, db_listing_id=None)  # listing not INSERTed yet; no DB UUID available
                else:
                    self.planning_strategy_status = "SKIPPED"
                    self.publish_intent = "PUBLISH"
                    logger.debug("No planning strategy returned (using standard extraction)")

            except Exception as e:
                logger.warning(f"LangGraph Planning agent failed: {e}")
                self.planning_strategy_status = "FAILED"

            listing_data = await parse_xml_async(
                self.raw_content, client=client, planning_strategy=planning_strategy
            )
            if not listing_data or listing_data[0] is None:
                self.transformation_status = "failed"
                self.feedback_message = listing_data[-1] if listing_data else "parse returned None"
                return "no_content_error", self.feedback_message
            listing, category_resp, listing_basic, optional, property_basic, reason = listing_data
            if reason != "Success":
                self.transformation_status = "failed"
                self.feedback_message = f"Failed due to {reason}"
                return "parse_error", self.feedback_message
            status, listing_details = await self._build_formatted_from_parsed_async(
                listing, category_resp, listing_basic, optional, property_basic,
                edit=edit, entry_timestamp=entry_timestamp, agency_metadata=agency_metadata, client=client
            )

            return await self._apply_xsd_and_return(
                status, listing_details, agency_metadata
            )

    async def _generate_formatted_via_extended_graph(
        self, agency_metadata, *, edit=False, entry_timestamp=None, client
    ):
        """Run extended LangGraph (Planner + Extraction + Semantic Completion) then build from state."""
        try:
            from langgraph_planner import LangGraphPlanningAgent
        except ImportError:
            from final_pipeline.langgraph_planner import LangGraphPlanningAgent

        db = self._get_db
        planning_agent = LangGraphPlanningAgent(db=db)
        try:
            final_state = await planning_agent.run_extended(
                raw_xml=self.raw_content,
                agency_id=self.agency_id,
                agency_metadata=agency_metadata,
                client=client,
            )
        except Exception as e:
            logger.warning(f"Extended LangGraph failed: {e}")
            self.transformation_status = "failed"
            self.feedback_message = str(e)
            self.planning_strategy_status = "FAILED"
            return "parse_error", self.feedback_message

        self.planning_strategy_response = final_state.get("strategy")
        self.planning_strategy_status = (
            "SUCCESS" if final_state.get("strategy") else "SKIPPED"
        )
        self.semantic_completion_response = final_state.get(
            "semantic_completion_response"
        )
        self.semantic_completion_status = final_state.get(
            "semantic_completion_status"
        )
        # Consume planner publish intent: gate HARD_FAIL, set PUBLISH_WITH_WARNINGS for downstream
        strategy = final_state.get("strategy") or {}
        publish_verdict = strategy.get("publish_verdict") or {}
        self.publish_intent = final_state.get("publish_intent") or publish_verdict.get("recommendation", "PUBLISH")
        # Rent: planner should set HARD_FAIL; if not, reject at listing level
        listing_basic = final_state.get("listing_basic_response") or {}
        if listing_basic.get("listing-channel") == "Rent":
            self.transformation_status = "failed"
            self.feedback_message = "Rent is not currently supported."
            listing_details = self._construct_listing_details_from_llm_data(
                listing_basic,
                final_state.get("property_basic_response") or {},
                final_state.get("category_response") or {},
            )
            return "validation_failed", listing_details
        if self.publish_intent == "HARD_FAIL":
            self.transformation_status = "failed"
            parts = _ensure_list_of_strings(
                publish_verdict.get("critical_missing_data", [])
                or publish_verdict.get("warnings", ["Planner recommended HARD_FAIL"])
            )
            self.feedback_message = "; ".join(parts) if parts else "Planner recommended HARD_FAIL"
            category_resp = final_state.get("category_response") or {}
            listing_basic = final_state.get("listing_basic_response") or {}
            property_basic = final_state.get("property_basic_response") or {}
            listing_details = self._construct_listing_details_from_llm_data(
                listing_basic, property_basic, category_resp
            )
            return "validation_failed", listing_details
        if self.publish_intent == "PUBLISH_WITH_WARNINGS":
            # Flag for pipeline to route to review queue or set warning; continue to build
            pass

        # Wire admin_review_items: persist to team queue for manual review
        admin_review_items = strategy.get("admin_review_items") or []
        if admin_review_items:
            db.route_admin_review_items(self, admin_review_items, db_listing_id=None)  # listing not INSERTed yet; no DB UUID available

        # Success path: graph produced formatted_content; Validator passed; Evaluator passed OR Planner accepted despite Evaluator fail
        final_status = final_state.get("final_status")
        evaluator_pass = final_state.get("evaluator_pass")
        planner_accepted = final_state.get("planner_accepted_despite_feedback") is True
        if (
            final_status == "success"
            and final_state.get("formatted_content")
            and final_state.get("validator_pass")
            and (evaluator_pass or planner_accepted)
        ):
            self.formatted_content = final_state["formatted_content"]
            self.transformation_status = "pending"
            category_resp = final_state.get("category_response") or {}
            listing_basic = final_state.get("listing_basic_response") or {}
            property_basic = final_state.get("property_basic_response") or {}
            listing_details = self._construct_listing_details_from_llm_data(
                listing_basic, property_basic, category_resp
            )
            return await self._apply_xsd_and_return(
                "success", listing_details, agency_metadata
            )

        # Failure paths: semantic_completion_failed, build_failed, validation_failed, evaluator_failed
        category_resp = final_state.get("category_response") or {}
        listing_basic = final_state.get("listing_basic_response") or {}
        property_basic = final_state.get("property_basic_response") or {}
        listing_details = self._construct_listing_details_from_llm_data(
            listing_basic, property_basic, category_resp
        )

        if final_status == "semantic_completion_failed":
            self.transformation_status = "failed"
            self.feedback_message = (
                final_state.get("semantic_completion_response") or {}
            ).get("reason", "Semantic completion failed")
            return "validation_failed", listing_details

        if final_status == "build_failed":
            self.transformation_status = "failed"
            self.feedback_message = final_state.get("build_error", "Build failed")
            return "validation_failed", listing_details

        if final_status in ("validation_failed", "evaluator_failed"):
            self.transformation_status = "failed"
            validator_errors = _ensure_list_of_strings(final_state.get("validator_errors") or [])
            evaluator_reason = final_state.get("evaluator_reason") or ""
            parts = []
            if validator_errors:
                parts.append("Validator: " + "; ".join(validator_errors))
            if evaluator_reason:
                parts.append("Evaluator: " + evaluator_reason)
            self.feedback_message = " | ".join(parts) or "Validation or evaluation failed"
            if final_state.get("formatted_content"):
                self.formatted_content = final_state["formatted_content"]
            return "validation_failed", listing_details

        parse_reason = final_state.get("parse_reason")
        if parse_reason != "Success":
            self.transformation_status = "failed"
            self.feedback_message = parse_reason or "Parse failed"
            return "parse_error", self.feedback_message

        # Fallback: build from extracted data (e.g. if graph did not run build)
        optional = final_state.get("optional_response") or {}
        if not category_resp or not listing_basic or not property_basic:
            self.transformation_status = "failed"
            self.feedback_message = "Missing extracted data from graph"
            return "parse_error", self.feedback_message

        status, listing_details = await self._build_formatted_from_extracted_async(
            category_resp,
            listing_basic,
            property_basic,
            optional,
            edit=edit,
            entry_timestamp=entry_timestamp,
            agency_metadata=agency_metadata,
        )
        return await self._apply_xsd_and_return(
            status, listing_details, agency_metadata
        )

    async def _apply_xsd_and_return(self, status, listing_details, agency_metadata):
        """Apply XSD validation and DB updates, then return (status, listing_details)."""
        # XSD Validation Check (check-only, no state changes)
        if status == "success" and self.formatted_content:
            is_valid, validation_errors = validate_rea_compliance(self.formatted_content)
            if not is_valid:
                db = self._get_db
                db.route_to_team_queue(
                    listing_obj=self,
                    failure_reason="REA Compliance (XSD) validation failed",
                    errors=validation_errors
                )
                logger.warning(
                    f"XSD validation failed for listing {self.property_listing_id}. "
                    f"Routed to team_queue. Errors: {validation_errors}"
                )
            else:
                db = self._get_db
                try:
                    latest_listing = db.get_latest_listing(
                        self.agency_id,
                        self.property_listing_id
                    )
                    if latest_listing:
                        db.client.table("listings").update({
                            "structural_validation_status": "pass",
                            "updated_at": datetime.now(timezone.utc).isoformat()
                        }).eq("id", latest_listing["id"]).execute()
                        logger.debug(
                            f"Updated structural_validation_status to 'pass' "
                            f"for listing {self.property_listing_id}"
                        )
                except Exception as e:
                    logger.warning(f"Failed to update structural_validation_status to 'pass': {e}")
        return status, listing_details