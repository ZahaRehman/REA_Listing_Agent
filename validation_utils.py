import os
import time
import resend
import random
from os import walk
from os.path import join
from listing import Listing
from llm_utils import extract_id_path
from logger_utils import get_logger
import xml.etree.ElementTree as ET

from constants import RESEND_API_KEY
resend.api_key = RESEND_API_KEY
logger, log_file_path = get_logger("pipeline")

DISABLE_EMAILS = os.getenv("DISABLE_EMAILS", "false").lower() == "true"

# Resend API allows 2 requests per second; throttle sends to stay under limit.
_last_resend_send_time = 0.0
_RESEND_MIN_INTERVAL_SEC = 0.51


def _throttle_resend():
    """Sleep if needed so we do not exceed Resend rate limit (2 req/s)."""
    global _last_resend_send_time
    now = time.time()
    elapsed = now - _last_resend_send_time
    if _last_resend_send_time > 0 and elapsed < _RESEND_MIN_INTERVAL_SEC:
        time.sleep(_RESEND_MIN_INTERVAL_SEC - elapsed)


def _record_resend_sent():
    """Record that a Resend send just occurred (for throttling)."""
    global _last_resend_send_time
    _last_resend_send_time = time.time()



_KNOWN_LISTING_TAGS = {'listing', 'land', 'residential', 'commercial', 'rural', 'business'}


def parse_xml_file_to_elements(xml_path: str) -> list:
    """
    Parse an XML file and return a list of top-level listing child elements.

    Resilient to malformed XML: splits the file into individual <listing>...</listing>
    blocks by text so a single corrupt listing never blocks the rest. Each block is
    parsed with ET; if that fails, lxml recover=True is used to salvage what it can.

    Returns a list of xml.etree.ElementTree.Element objects (one per listing).
    """
    import re
    from lxml import etree as lxml_etree

    # Fast path: strict parse works → return children directly.
    try:
        tree = ET.parse(xml_path)
        root = tree.getroot()
        return list(root)
    except ET.ParseError:
        pass

    with open(xml_path, 'r', encoding='utf-8', errors='replace') as f:
        raw = f.read()

    # Detect the top-level listing tag used in this file.
    tag_match = re.search(r'<(listing|land|residential|commercial|rural|business)[\s>]', raw)
    tag = tag_match.group(1) if tag_match else 'listing'

    # Split into individual blocks by finding each <tag ...>...</tag> pair.
    # We walk the string finding opening and closing tags to handle nesting.
    elements = []
    pos = 0
    open_pat = re.compile(rf'<{re.escape(tag)}[\s>]')
    close_tag = f'</{tag}>'

    while pos < len(raw):
        m = open_pat.search(raw, pos)
        if not m:
            break
        start = m.start()
        end = raw.find(close_tag, start)
        if end == -1:
            break
        end += len(close_tag)
        block = raw[start:end]

        # Try strict parse first.
        try:
            elem = ET.fromstring(block)
            elements.append(elem)
        except ET.ParseError:
            # Fall back to lxml recover for this single block.
            try:
                lxml_elem = lxml_etree.fromstring(
                    block.encode('utf-8', errors='replace'),
                    parser=lxml_etree.XMLParser(recover=True)
                )
                # Re-serialise through lxml so ET can parse the healed output.
                healed = lxml_etree.tostring(lxml_elem, encoding='unicode')
                elem = ET.fromstring(healed)
                elements.append(elem)
            except Exception:
                pass  # Skip truly unrecoverable blocks

        pos = end

    return elements


def _detect_listing_tag(xml_path: str) -> str:
    """
    Peek at the first few KB of the XML file to detect which listing tag is used.
    Falls back to 'listing' if none of the known tags are found.
    """
    import re
    peek_size = 8192
    try:
        with open(xml_path, 'r', encoding='utf-8', errors='replace') as f:
            head = f.read(peek_size)
        for tag in ('residential', 'land', 'commercial', 'rural', 'business', 'listing'):
            if re.search(rf'<{tag}[\s>]', head):
                return tag
    except Exception:
        pass
    return 'listing'


def _reservoir_sample_listings(xml_path: str, sample_n: int, listing_tag: str | None = None) -> tuple[list[str], int]:
    """
    Stream the XML and keep a uniform random sample (reservoir) of up to sample_n listing XML strings.
    Returns: (sampled_raw_xml_strings, total_listings_count)

    Handles two common feed formats:
    - Standard: single root wrapper with <listing> (or other tag) children
    - Bare: multiple top-level listing elements with no root wrapper (e.g. concatenated <land> elements)
    Auto-detects the listing tag (residential, land, commercial, etc.) when not provided.
    """
    tag_filter = listing_tag or _detect_listing_tag(xml_path)
    sample: list[str] = []
    total = 0

    try:
        # iterparse: event='end' fires for every element including nested ones.
        # We must NOT call elem.clear() on child elements before the parent listing
        # element is serialized — doing so wipes child text (e.g. <uniqueID>).
        # Strategy: only clear non-listing elements that are NOT inside a listing block.
        # We track depth: inside_listing=True means we're inside a <residential>/etc. element.
        inside_listing = False
        for event, elem in ET.iterparse(xml_path, events=('start', 'end')):
            if event == 'start' and elem.tag == tag_filter:
                inside_listing = True
                continue
            if event == 'end' and elem.tag == tag_filter:
                inside_listing = False
                total += 1
                xml_str = ET.tostring(elem, encoding="unicode")
                if len(sample) < sample_n:
                    sample.append(xml_str)
                else:
                    j = random.randint(0, total - 1)
                    if j < sample_n:
                        sample[j] = xml_str
                elem.clear()
                continue
            # Only clear elements that are outside a listing block (e.g. root wrapper)
            if event == 'end' and not inside_listing:
                elem.clear()
    except ET.ParseError:
        # Fallback: split file into individual listing blocks and recover each separately.
        sample = []
        total = 0
        for elem in parse_xml_file_to_elements(xml_path):
            if elem.tag != tag_filter:
                continue
            total += 1
            xml_str = ET.tostring(elem, encoding="unicode")
            if len(sample) < sample_n:
                sample.append(xml_str)
            else:
                j = random.randint(0, total - 1)
                if j < sample_n:
                    sample[j] = xml_str

    return sample, total
def validate_xml_file(
    xml_path: str,
    agency: dict,
    db,                      # your ListingService instance
    sample_n: int = 10
) -> dict:
    agency_name = agency['name']
    agency_id = agency['id']
    agency_id_path = agency.get("id_path", None)

    logger.info(f"[{agency_name}] 📄 Parsing XML (validation, streaming): {xml_path}")

    # Prefetch once — do NOT call this per child.
    try:
        pref_agents_and_contact = db.get_agents_and_contact_preference(agency_id)
    except Exception as e:
        logger.warning(f"[{agency_name}] ⚠️ Failed to prefetch agents/contact preference: {e}")
        pref_agents_and_contact = []

    try:
        # Stream + reservoir sample
        sampled_raw_xml, total = _reservoir_sample_listings(xml_path, sample_n)
        if total == 0:
            msg = f"📭 No listings found in {xml_path}. Skipping."
            logger.warning(f"[{agency_name}] {msg}")
            return {
                "ok": True,
                "message": msg,
                "counts": {"missing_id": 0, "listings_failed": 0},
                "sample_size": 0,
                "total_listings": 0,
                "agency_id_path": agency_id_path,
            }
    except ET.ParseError as e:
        msg = f"❌ Failed to parse XML {xml_path}: {e}"
        logger.error(f"[{agency_name}] {msg}")
        return {
            "ok": False,
            "message": msg,
            "counts": {"missing_id": 0, "listings_failed": 1},
            "sample_size": 0,
            "total_listings": 0,
            "agency_id_path": agency_id_path,
        }

    sample_size = len(sampled_raw_xml)
    logger.info(f"[{agency_name}] 🎯 Sampling {sample_size}/{total} listings for validation (streamed).")

    # Build lightweight Listing objects ONLY for the sampled items
    sampled_listings: list[tuple[Listing, str]] = []
    for raw_xml in sampled_raw_xml:
        try:
            listing_obj = Listing(agency_id=agency_id, xml_element=ET.fromstring(raw_xml))
            listing_obj.agents_and_contact_preference = pref_agents_and_contact
            sampled_listings.append((listing_obj, raw_xml))
        except Exception as e:
            logger.warning(f"[{agency_name}] ⚠️ Skipping one sample due to XML parse error: {e}")

    # If all samples failed to parse, reject
    if not sampled_listings:
        msg = "❌ All sampled listings failed to parse."
        logger.error(f"[{agency_name}] {msg}")
        return {
            "ok": False,
            "message": msg,
            "counts": {"missing_id": 0, "listings_failed": sample_size},
            "sample_size": sample_size,
            "total_listings": total,
            "agency_id_path": agency_id_path,
        }

    # ---------- Validation of samples ----------
    missing_id = 0
    listings_failed = 0

    _agency_id_path = agency_id_path

    for listing_obj, raw_listing_content in sampled_listings:
        # Learn/ensure id_path from first available content if missing
        if not _agency_id_path:
            try:
                _agency_id_path = extract_id_path(raw_listing_content)
                if _agency_id_path:
                    db.update_agency_id_path(agency_id, _agency_id_path)
                    logger.info(f"[{agency_name}] 🧭 Learned ID Path (validation): {_agency_id_path}")
            except Exception as e:
                logger.warning(f"[{agency_name}] ⚠️ Failed to extract ID path in sample: {e}")

        prop_id = listing_obj.extract_unique_id(_agency_id_path) if _agency_id_path else None
        if not prop_id or not str(prop_id).strip():
            # try re-learn per sample
            try:
                _agency_id_path = extract_id_path(raw_listing_content)
                if _agency_id_path:
                    db.update_agency_id_path(agency_id, _agency_id_path)
                    prop_id = listing_obj.extract_unique_id(_agency_id_path)
            except Exception:
                pass

        id_missing = (not prop_id) or (not str(prop_id).strip())
        if id_missing:
            missing_id += 1
            listings_failed += 1

    failure_rate = (listings_failed / sample_size) * 100.0
    logger.info(f"[{agency_name}] 📊 Sample results — missing_id={missing_id}, "
                f"listings_failed={listings_failed}/{sample_size} ({failure_rate:.1f}%).")

    reject = listings_failed > (sample_size / 2.0)
    parts = []
    if missing_id:
        parts.append(f"{missing_id} listing(s) missing a unique ID")
    if not parts:
        parts.append("A Sample of listings passed validation")

    decision_text = "Rejected" if reject else "Validation Successful"
    file_path = os.path.basename(xml_path)
    summary = (f"{decision_text}: {file_path}\n"
               f"Findings: {', '.join(parts)}.")

    return {
        "ok": not reject,
        "message": summary,
        "counts": {"missing_id": missing_id, "listings_failed": listings_failed},
        "sample_size": sample_size,
        "total_listings": total,
        "agency_id_path": _agency_id_path,
    }

def send_rejection_email(agency_email, agency_name, reason="validation_failed", summary: str = ""):
    if DISABLE_EMAILS:
        logger.info(f"[{agency_name}] 📧 Email disabled (DISABLE_EMAILS=true) — skipping rejection email.")
        return
    if reason == "listing_id":
        explanation = """
        One or more listings in your upload did not include a unique Listing ID.
        Please ensure each listing has a unique ID to enable correct matching and versioning.
        """
    elif reason == "address":
        explanation = """
        One or more listings in your upload had missing or incomplete address information.
        Please ensure each listing includes a proper address with at least a city and country.
        """
    else:
        explanation = """
        Your upload was rejected because the validation failed.
        Please ensure each listing includes a unique ID and a complete address (city and country at minimum).
        """

    details_html = f"""
        <div style="background:#fafafa;border:1px solid #eee;border-radius:6px;padding:12px;margin-top:12px;">
            <strong>Validation summary</strong>
            <pre style="white-space:pre-wrap;font-family:inherit;margin:8px 0 0 0;">{summary.strip() if summary else 'No additional details provided.'}</pre>
        </div>
    """

    email_html = f"""\
    <!DOCTYPE html>
<html>
<head>
    <style>
        body {{
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
            background-color: #f8f9fa;
            margin: 0;
            padding: 0;
        }}
        .container {{
            max-width: 600px;
            margin: 0 auto;
            background-color: #ffffff;
            padding: 30px;
            border-radius: 8px;
            border: 1px solid #e0e0e0;
        }}
        .header {{ text-align: center; margin-bottom: 30px; }}
        .header img {{ max-width: 140px; }}
        .content h1 {{ color: #d32f2f; font-size: 24px; margin-bottom: 20px; }}
        .content p {{ font-size: 16px; color: #333; line-height: 1.5; }}
        .footer {{
            margin-top: 40px; font-size: 14px; color: #777; text-align: center;
            border-top: 1px solid #e0e0e0; padding-top: 20px;
        }}
        .footer a {{ color: #d32f2f; text-decoration: none; }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <img src="https://sahgcaxuhpcuxnnjkdjm.supabase.co/storage/v1/object/public/imagespublic//Screenshot%20from%202025-05-15%2011-26-08.png" alt="REA GPN Logo">
        </div>
        <div class="content">
            <h1>Your Listing Upload Was Rejected</h1>
            <p>Hi {agency_name},</p>
            <p>Your recent listing upload was rejected:</p>
            <blockquote style="color: #b71c1c;">{explanation.strip()}</blockquote>
            {details_html}
            <p>No listings were processed from this upload. Please correct the issues and try again.</p>
            <p>If you have questions, feel free to contact us at <a href="mailto:george@ayla-app.com">george@ayla-app.com</a>.</p>
            <p>Thank you,<br>The GPN Team</p>
        </div>
        <div class="footer">
            © 2025 GPN. All rights reserved. |
            <a href="https://gpn.ayla.app">Visit our website</a><br>
            For assistance, contact
            <a href="mailto:george@ayla-app.com">george@ayla-app.com</a>
        </div>
    </div>
</body>
</html>
"""
    _throttle_resend()
    try:
        resend.Emails.send({
            "from": "no-reply@ayla-app.com",
            "to": agency_email,
            "subject": "Listing Upload Rejected",
            "html": email_html
        })
    finally:
        _record_resend_sent()


def send_processing_confirmation_email(agency_email, agency_name, file_name, summary_metrics):
    """
    Send confirmation email after XML file is successfully processed.

    Args:
        agency_email: Agency email address
        agency_name: Agency name
        file_name: Name of the processed XML file
        summary_metrics: Dictionary with processing metrics (new_listings, updated_listings, etc.)
    """
    if DISABLE_EMAILS:
        logger.info(f"[{agency_name}] 📧 Email disabled (DISABLE_EMAILS=true) — skipping confirmation email.")
        return
    if not agency_email:
        logger.warning(f"[{agency_name}] No email address provided, skipping confirmation email")
        return

    # Extract metrics from summary
    new_listings = summary_metrics.get("new_listings", 0)
    updated_listings = summary_metrics.get("updated_listings", 0)
    reactivated_listings = summary_metrics.get("reactivated_listings", 0)
    inactivated_listings = summary_metrics.get("inactivated_listings", 0)
    rejected_listings = summary_metrics.get("rejected_listings", 0)
    failed_to_transform = summary_metrics.get("failed_to_transform", 0)

    # Calculate totals
    total_listings_received = (
        new_listings + updated_listings + reactivated_listings +
        inactivated_listings + rejected_listings + failed_to_transform
    )
    successful_listings = new_listings + updated_listings + reactivated_listings
    failed_listings = rejected_listings + failed_to_transform

    # Build simplified metrics HTML
    metrics_html = ""
    if total_listings_received > 0:
        metrics_html += f"<li><strong style='color: #333;'>{total_listings_received}</strong> listing(s) received</li>"
        if successful_listings > 0:
            metrics_html += f"<li><strong style='color: #E11D48;'>{successful_listings}</strong> listing(s) successfully added</li>"
        if failed_listings > 0:
            metrics_html += f"<li><strong style='color: #d32f2f;'>{failed_listings}</strong> listing(s) failed and will be retried automatically</li>"
    else:
        metrics_html = "<li>No listings were processed</li>"

    email_html = f"""\
    <!DOCTYPE html>
<html>
<head>
    <style>
        body {{
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
            background-color: #f8f9fa;
            margin: 0;
            padding: 0;
        }}
        .container {{
            max-width: 600px;
            margin: 0 auto;
            background-color: #ffffff;
            padding: 30px;
            border-radius: 8px;
            border: 1px solid #e0e0e0;
        }}
        .header {{ text-align: center; margin-bottom: 30px; }}
        .header img {{ max-width: 140px; }}
        .content h1 {{ color: #E11D48; font-size: 24px; margin-bottom: 20px; }}
        .content p {{ font-size: 16px; color: #333; line-height: 1.5; }}
        .metrics {{
            background: #f8f9fa;
            border: 1px solid #e0e0e0;
            border-radius: 6px;
            padding: 20px;
            margin: 20px 0;
        }}
        .metrics ul {{
            list-style: none;
            padding-left: 0;
            margin: 0;
        }}
        .metrics li {{
            padding: 8px 0;
            font-size: 15px;
            border-bottom: 1px solid #e0e0e0;
        }}
        .metrics li:last-child {{
            border-bottom: none;
        }}
        .footer {{
            margin-top: 40px; font-size: 14px; color: #777; text-align: center;
            border-top: 1px solid #e0e0e0; padding-top: 20px;
        }}
        .footer a {{ color: #E11D48; text-decoration: none; }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <img src="https://sahgcaxuhpcuxnnjkdjm.supabase.co/storage/v1/object/public/imagespublic/20251213-020859.jpg" alt="REA GPN Logo">
        </div>
        <div class="content">
            <h1>Your Listing Upload Has Been Processed</h1>
            <p>Hi {agency_name},</p>
            <p>Your listing upload <strong>{file_name}</strong> has been successfully processed.</p>

            <div class="metrics">
                <h2 style="color:#6d6d6d; font-size: 18px; margin-top: 0;">Processing Summary</h2>
                <ul>
                    {metrics_html}
                </ul>
            </div>

            <p>Your listings are now available in the system and will be included in the next upload cycle to the REA portal.</p>
            <p>If you have any questions, feel free to contact us at <a href="mailto:george@ayla-app.com">george@ayla-app.com</a>.</p>
            <p>Thank you,<br>The GPN Team</p>
        </div>
        <div class="footer">
            © 2025 GPN. All rights reserved. |
            <a href="https://gpn.ayla.app">Visit our website</a><br>
            For assistance, contact
            <a href="mailto:george@ayla-app.com">george@ayla-app.com</a>
        </div>
    </div>
</body>
</html>
"""

    try:
        _throttle_resend()
        resend.Emails.send({
            "from": "no-reply@ayla-app.com",
            "to": agency_email,
            "subject": f"Listing Upload Processed: {file_name}",
            "html": email_html
        })
        _record_resend_sent()
        logger.info(f"[{agency_name}] ✅ Sent processing confirmation email for '{file_name}' to {agency_email}")
    except Exception as e:
        _record_resend_sent()
        logger.error(f"[{agency_name}] ❌ Failed to send confirmation email: {e}")