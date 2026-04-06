import os
import json
import uuid
import xml.etree.ElementTree as ET
from constants import logging
from sftp_utils import get_latest_automatic_upload_time, get_latest_manual_upload_time, download_agency_files
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple, Set
from json_utils import load_json_loose
import hashlib


def extract_listing_details_from_gpn(gpn_xml: str) -> dict:
    """
    Extract UI display fields from a GPN V7 formatted_content XML string.

    Returns a dict suitable for inserting/updating the listing_details table:
    {title, address, price, image, type}
    Returns an empty dict if the XML is empty or unparseable.
    """
    if not gpn_xml:
        return {}
    try:
        root = ET.fromstring(gpn_xml)
        title = root.findtext(".//title") or ""

        # Main photo — prefer image with type "main photo", fall back to first image.
        # Handles two GPN structures:
        #   A) <image><image-path>URL</image-path><type>main photo</type></image>
        #   B) <image-path type="main photo">URL</image-path>  (flat, no <image> wrapper)
        main_photo = ""
        prop_images = root.find(".//property-images")
        if prop_images is not None:
            # Structure A: <image> wrappers
            wrapped = prop_images.findall("image")
            if wrapped:
                for img in wrapped:
                    if img.findtext("type", default="") == "main photo":
                        main_photo = img.findtext("image-path") or ""
                        break
                if not main_photo:
                    main_photo = wrapped[0].findtext("image-path") or ""
            else:
                # Structure B: flat <image-path> elements (type stored as XML attribute)
                flat = prop_images.findall("image-path")
                for ip in flat:
                    if (ip.get("type") or "").lower() == "main photo":
                        main_photo = (ip.text or "").strip()
                        break
                if not main_photo and flat:
                    main_photo = (flat[0].text or "").strip()

        listing_type = root.findtext(".//listing-category") or ""

        price_el = root.find(".//sale-data/price/price")
        currency = price_el.get("currency-code", "") if price_el is not None else ""
        price_val = (price_el.text or "").strip() if price_el is not None else ""
        formatted_price = f"{currency} {price_val}".strip() if price_val else ""

        addr_parts = [
            root.findtext(".//property-address/street-number") or "",
            root.findtext(".//property-address/street-name") or "",
            root.findtext(".//property-address/city") or "",
            root.findtext(".//property-address/state") or "",
            root.findtext(".//property-address/country") or "",
        ]
        address = ", ".join(p.strip() for p in addr_parts if p.strip())

        return {
            "title": title,
            "address": address,
            "price": formatted_price,
            "image": main_photo,
            "type": listing_type,
        }
    except Exception:
        return {}

def extract_listing_details_from_rea(rea_xml: str) -> dict:
    """
    Extract UI display fields from a REA source XML string (propertyList format).

    The REA format uses different tag names than GPN V7:
      - title      → <headline>
      - address    → <address><street>
      - price      → <priceView> or <price>
      - image      → <images><img id="m" url="...">  (id="m" is the main photo)
      - type       → <category name="..."> attribute

    Returns a dict suitable for inserting/updating the listing_details table,
    or an empty dict if the XML is empty or unparseable.
    """
    if not rea_xml or not rea_xml.strip():
        return {}
    try:
        root = ET.fromstring(rea_xml)

        # The listing element may be the root itself or a child (e.g. <residential>)
        # Walk down one level if root is <propertyList>
        listing_el = root
        if root.tag.lower() == "propertylist":
            listing_el = next(iter(root), root)

        title = listing_el.findtext("headline") or ""

        # Address: <address><street>
        street = (listing_el.findtext("address/street") or "").strip()
        suburb = (listing_el.findtext("address/suburb") or "").strip()
        city   = (listing_el.findtext("address/city") or "").strip()
        state  = (listing_el.findtext("address/state") or "").strip()
        country = (listing_el.findtext("address/country") or "").strip()
        addr_parts = [p for p in [street, suburb, city, state, country] if p]
        address = ", ".join(addr_parts)

        # Price: prefer <priceView> (human-readable), fall back to <price>
        price_view = (listing_el.findtext("priceView") or "").strip()
        price_raw  = (listing_el.findtext("price") or "").strip()
        formatted_price = price_view or price_raw

        # Main photo: <images><img id="m" url="..."> — id="m" is the main/primary image
        main_photo = ""
        images_el = listing_el.find("images")
        if images_el is not None:
            # Try id="m" first (REA convention for main photo)
            for img in images_el.findall("img"):
                if img.get("id") == "m":
                    main_photo = (img.get("url") or "").strip()
                    break
            # Fall back to first img with a url
            if not main_photo:
                for img in images_el.findall("img"):
                    url = (img.get("url") or "").strip()
                    if url:
                        main_photo = url
                        break

        # Listing type: <category name="...">
        category_el = listing_el.find("category")
        listing_type = (category_el.get("name") or "") if category_el is not None else ""

        result = {
            "title": title,
            "address": address,
            "price": formatted_price,
            "image": main_photo,
            "type": listing_type,
        }
        # Only return if we got at least something useful
        if any(result.values()):
            return result
        return {}
    except Exception:
        return {}


def normalize_agency_metadata(metadata: dict) -> dict:
    """
    Ensures all None values in agency metadata are replaced with safe defaults.
    """
    cleaned = {}
    for key, value in metadata.items():
        if value is None:
            cleaned[key] = " "
        elif isinstance(value, dict):  # For nested address
            cleaned[key] = normalize_agency_metadata(value)
        else:
            cleaned[key] = value
    return cleaned


def compute_file_hash(file_path: str, chunk_size: int = 8192) -> str:
    """
    Returns a SHA-256 hash for the file at file_path.
    Used to de-duplicate uploads.
    """
    hasher = hashlib.sha256()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()

def decide_and_download_files(db, sftp, agency, agencies):
    agency_id = agency["id"]
    agency_name = agency["name"]

    logging.info(f"\n🔍 Evaluating upload sources for [{agency_name}]")

    # ── Feature flags ────────────────────────────────────────────────────────
    try:
        from config import is_manual_uploads_enabled, is_sftp_enabled
    except ImportError:
        from final_pipeline.config import is_manual_uploads_enabled, is_sftp_enabled

    manual_enabled = is_manual_uploads_enabled()
    sftp_enabled = is_sftp_enabled()

    if not manual_enabled:
        logging.info(f"[{agency_name}] ⏭️ Manual uploads disabled (DISABLE_MANUAL_UPLOADS=true).")
    if not sftp_enabled:
        logging.info(f"[{agency_name}] ⏭️ SFTP downloads disabled (DISABLE_SFTP=true).")

    # ── Check SFTP user ──────────────────────────────────────────────────────
    sftp_user = db.get_sftp_user_by_agency_id(agency_id)
    has_sftp_user = sftp_user and sftp_user.get("name")

    # ── Manual upload timestamp (only unprocessed/pending sessions) ──────────
    # get_latest_manual_upload_time already filters out processed/rejected sessions,
    # so this is only non-None when there are genuinely new manual uploads waiting.
    manual_latest_time = None
    if manual_enabled:
        manual_latest_time = get_latest_manual_upload_time(agency_id, db)
        logging.info(f"[{agency_name}] 🕒 Manual Latest Time (pending only): {manual_latest_time}")
        if manual_latest_time:
            manual_latest_time = manual_latest_time.replace(tzinfo=None)

    # ── Automatic (SFTP) upload timestamp ────────────────────────────────────
    # Reads live file mtimes from the SFTP server. Only non-None when files
    # are physically present on the server (not yet deleted after processing).
    automatic_latest_time = None
    if sftp_enabled and has_sftp_user:
        automatic_latest_time = get_latest_automatic_upload_time(sftp, sftp_user["name"])
        logging.info(f"[{agency_name}] 🔄 Automatic Latest Time: {automatic_latest_time}")
    elif not has_sftp_user:
        logging.warning(f"[{agency_name}] ⚠️ No SFTP user found. Skipping SFTP check.")

    # ── Decide source ────────────────────────────────────────────────────────
    # Manual wins only when there are genuinely pending (unprocessed) manual sessions.
    # If manual_latest_time is None it means no pending manual uploads exist,
    # so we fall through to SFTP regardless of old processed sessions.
    has_pending_manual = manual_enabled and manual_latest_time is not None
    has_pending_sftp = sftp_enabled and automatic_latest_time is not None

    if has_pending_manual:
        # If SFTP also has files, pick whichever source is newer.
        # If no SFTP files exist, always use manual.
        if not has_pending_sftp or manual_latest_time >= automatic_latest_time:
            logging.info(f"[{agency_name}] ⬇️ Downloading **manual uploads** (pending session found)...")
            try:
                db.download_recent_manual_uploads(agency_id, agency_name)
                logging.info(f"[{agency_name}] ✅ Manual uploads downloaded successfully.")
            except Exception as e:
                logging.error(f"[{agency_name}] ❌ Failed to download manual uploads: {e}")
            return

    # ── Fall back to SFTP automatic download ─────────────────────────────────
    if has_pending_sftp:
        logging.info(f"[{agency_name}] ⬇️ Downloading **automatic uploads** (SFTP files present)...")
        success = download_agency_files(sftp, [agency], db)
        if success:
            logging.info(f"[{agency_name}] ✅ Automatic uploads downloaded successfully.")
        else:
            logging.warning(f"[{agency_name}] ❌ Error occurred while downloading automatic uploads.")
        return

    logging.warning(f"[{agency_name}] ⚠️ No pending uploads found or all sources disabled. Skipping.")
           

def write_json_to_local(filepath, data):
    """
    Save JSON data to the local filesystem at the specified filepath.
    """
    os.makedirs(os.path.dirname(filepath), exist_ok=True)

    try:
        with open(filepath, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=4)
        logging.info(f"💾 Saved JSON locally: {filepath}")
    except Exception as e:
        logging.error(f"❌ Failed to save JSON to {filepath}: {e}")



def get_or_generate_property_listing_id(listing_id: str) -> str:
    """
    Returns the original listing_id if it's valid (non-empty, at least 4 characters),
    otherwise generates and returns a new UUID.
    """
    if not listing_id or not listing_id.strip() or len(listing_id.strip()) < 4:
        generated_id = str(uuid.uuid4())
        logging.warning(f"⚠️ Invalid or weak property_listing_id. Generated new UUID: {generated_id}")
        return generated_id
    return listing_id.strip()
