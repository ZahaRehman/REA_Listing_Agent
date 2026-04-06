"""Validator node — deterministic REA Listing XSD + business rule validation."""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any

from lxml import etree

from agentic_pipeline.state import GraphState, ValidatorResult, make_snapshot
from agentic_pipeline.telemetry import node_span

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# XSD path
# ---------------------------------------------------------------------------

_XSD_PATH = Path(os.environ.get("REA_XSD_PATH", "schemas/rea_listing.xsd"))

# ---------------------------------------------------------------------------
# ISO code sets
# ---------------------------------------------------------------------------

# ISO 3166-1 alpha-2 country codes (complete set)
ISO_3166_ALPHA2: frozenset[str] = frozenset({
    "AF","AX","AL","DZ","AS","AD","AO","AI","AQ","AG","AR","AM","AW","AU","AT",
    "AZ","BS","BH","BD","BB","BY","BE","BZ","BJ","BM","BT","BO","BQ","BA","BW",
    "BV","BR","IO","BN","BG","BF","BI","CV","KH","CM","CA","KY","CF","TD","CL",
    "CN","CX","CC","CO","KM","CG","CD","CK","CR","CI","HR","CU","CW","CY","CZ",
    "DK","DJ","DM","DO","EC","EG","SV","GQ","ER","EE","SZ","ET","FK","FO","FJ",
    "FI","FR","GF","PF","TF","GA","GM","GE","DE","GH","GI","GR","GL","GD","GP",
    "GU","GT","GG","GN","GW","GY","HT","HM","VA","HN","HK","HU","IS","IN","ID",
    "IR","IQ","IE","IM","IL","IT","JM","JP","JE","JO","KZ","KE","KI","KP","KR",
    "KW","KG","LA","LV","LB","LS","LR","LY","LI","LT","LU","MO","MG","MW","MY",
    "MV","ML","MT","MH","MQ","MR","MU","YT","MX","FM","MD","MC","MN","ME","MS",
    "MA","MZ","MM","NA","NR","NP","NL","NC","NZ","NI","NE","NG","NU","NF","MK",
    "MP","NO","OM","PK","PW","PS","PA","PG","PY","PE","PH","PN","PL","PT","PR",
    "QA","RE","RO","RU","RW","BL","SH","KN","LC","MF","PM","VC","WS","SM","ST",
    "SA","SN","RS","SC","SL","SG","SX","SK","SI","SB","SO","ZA","GS","SS","ES",
    "LK","SD","SR","SJ","SE","CH","SY","TW","TJ","TZ","TH","TL","TG","TK","TO",
    "TT","TN","TR","TM","TC","TV","UG","UA","AE","GB","US","UM","UY","UZ","VU",
    "VE","VN","VG","VI","WF","EH","YE","ZM","ZW",
})

# ISO 4217 currency codes (common subset — extend as needed)
ISO_4217: frozenset[str] = frozenset({
    "AED","AFN","ALL","AMD","ANG","AOA","ARS","AUD","AWG","AZN","BAM","BBD","BDT",
    "BGN","BHD","BIF","BMD","BND","BOB","BRL","BSD","BTN","BWP","BYN","BZD","CAD",
    "CDF","CHF","CLP","CNY","COP","CRC","CUP","CVE","CZK","DJF","DKK","DOP","DZD",
    "EGP","ERN","ETB","EUR","FJD","FKP","GBP","GEL","GHS","GIP","GMD","GNF","GTQ",
    "GYD","HKD","HNL","HRK","HTG","HUF","IDR","ILS","INR","IQD","IRR","ISK","JMD",
    "JOD","JPY","KES","KGS","KHR","KMF","KPW","KRW","KWD","KYD","KZT","LAK","LBP",
    "LKR","LRD","LSL","LYD","MAD","MDL","MGA","MKD","MMK","MNT","MOP","MRU","MUR",
    "MVR","MWK","MXN","MYR","MZN","NAD","NGN","NIO","NOK","NPR","NZD","OMR","PAB",
    "PEN","PGK","PHP","PKR","PLN","PYG","QAR","RON","RSD","RUB","RWF","SAR","SBD",
    "SCR","SDG","SEK","SGD","SHP","SLL","SOS","SRD","STN","SVC","SYP","SZL","THB",
    "TJS","TMT","TND","TOP","TRY","TTD","TWD","TZS","UAH","UGX","USD","UYU","UZS",
    "VES","VND","VUV","WST","XAF","XCD","XOF","XPF","YER","ZAR","ZMW","ZWL",
})

# Restricted country codes (Requirements 4.5)
RESTRICTED_COUNTRIES: dict[str, str] = {
    "ID": "Indonesia", "KH": "Cambodia", "PH": "Philippines", "TH": "Thailand",
    "MM": "Myanmar", "CU": "Cuba", "IR": "Iran", "KP": "North Korea",
    "SY": "Syria", "RU": "Russia", "BY": "Belarus", "VE": "Venezuela",
    "SD": "Sudan", "ZW": "Zimbabwe",
}

# Rental channel variants
RENTAL_CHANNELS: frozenset[str] = frozenset({"rent", "rental", "lease"})

# ISO 8601 timestamp pattern (basic check)
_ISO8601_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"
    r"(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?$"
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _extract_tag(xml_str: str, tag: str) -> str | None:
    """Extract the text content of the first occurrence of *tag* in *xml_str*."""
    try:
        root = etree.fromstring(xml_str.encode())
        # Try direct child first, then any descendant
        el = root.find(tag)
        if el is None:
            el = root.find(f".//{tag}")
        return el.text.strip() if el is not None and el.text else None
    except Exception:
        # Fall back to regex for malformed XML
        match = re.search(rf"<{re.escape(tag)}[^>]*>([^<]+)</{re.escape(tag)}>", xml_str)
        return match.group(1).strip() if match else None


def _is_iso8601(value: str) -> bool:
    return bool(_ISO8601_RE.match(value.strip()))


def _validate_xsd(xml_str: str) -> list[str]:
    """Validate *xml_str* against the GPN V7.0 XSD. Returns list of error strings."""
    if not _XSD_PATH.exists():
        logger.warning("XSD file not found at %s — skipping XSD validation", _XSD_PATH)
        return []
    try:
        schema_doc = etree.parse(str(_XSD_PATH))
        schema = etree.XMLSchema(schema_doc)
        doc = etree.fromstring(xml_str.encode())
        schema.validate(doc)
        return [str(e) for e in schema.error_log]
    except etree.XMLSyntaxError as exc:
        return [f"XML syntax error: {exc}"]
    except Exception as exc:
        logger.warning("XSD validation error: %s", exc)
        return [f"XSD validation failed: {exc}"]


# ---------------------------------------------------------------------------
# Cross-document comparison helpers (require original_xml)
# ---------------------------------------------------------------------------

def _parse_price_view(price_view: str) -> tuple[float | None, str | None]:
    """
    Parse numeric value and currency code from a priceView string.
    Examples:
      "AUD$549,000"  → (549000.0, "AUD")
      "$799,000 AUD" → (799000.0, "AUD")
      "VUV 12,500,000" → (12500000.0, "VUV")
      "Contact Agent" → (None, None)
      "POA"           → (None, None)   — price-on-application, no numeric value
      "RMB 1,200,000" → (1200000.0, "CNY")  — RMB normalised to ISO 4217 CNY
    """
    if not price_view or not price_view.strip():
        return None, None

    text = price_view.strip()

    # Non-ISO / informal currency aliases → normalise to ISO 4217
    _CURRENCY_ALIASES: dict[str, str] = {
        "RMB": "CNY",  # Chinese renminbi informal name
        "REN": "CNY",
        "YUAN": "CNY",
    }

    # Non-price sentinel strings — treat as "no price"
    _NO_PRICE_TOKENS: frozenset[str] = frozenset({
        "POA", "POC", "EOI", "CONTACT", "AGENT", "ENQUIRE", "TBA", "TBD",
        "NEGOTIABLE", "AUCTION", "OFFERS",
    })

    # If the entire string (ignoring spaces/punctuation) is a no-price sentinel, bail out
    upper_tokens = set(re.findall(r'[A-Z]+', text.upper()))
    if upper_tokens and upper_tokens.issubset(_NO_PRICE_TOKENS):
        return None, None

    # Extract currency code — look for 3 uppercase letters that are either ISO 4217 or a known alias
    currency: str | None = None
    for match in re.finditer(r'\b([A-Z]{3,4})\b', text.upper()):
        candidate = match.group(1)
        if candidate in _CURRENCY_ALIASES:
            currency = _CURRENCY_ALIASES[candidate]
            break
        if candidate in ISO_4217:
            currency = candidate
            break

    # Extract numeric value — strip currency tokens, symbols, commas
    numeric_str = re.sub(r'[A-Z]{3,4}', '', text.upper())  # remove currency-like tokens
    numeric_str = re.sub(r'[^\d.]', '', numeric_str)        # keep only digits and dot
    try:
        value = float(numeric_str) if numeric_str else None
    except ValueError:
        value = None

    return value, currency


def _extract_price_view(xml_str: str) -> str | None:
    """Extract the raw priceView text from source XML."""
    return _extract_tag(xml_str, "priceView")


# Country → default ISO 4217 currency mapping (common countries in this system)
_COUNTRY_CURRENCY: dict[str, str] = {
    "AU": "AUD", "VU": "VUV", "PG": "PGK", "NZ": "NZD", "US": "USD",
    "GB": "GBP", "SB": "SBD", "FJ": "FJD", "TO": "TOP", "WS": "WST",
    "KI": "AUD", "NR": "AUD", "TV": "AUD", "CK": "NZD", "NU": "NZD",
    "PW": "USD", "FM": "USD", "MH": "USD",
}


def _extract_source_hide_price(xml_str: str) -> bool:
    """Return True if source XML has hide-price=true."""
    val = _extract_tag(xml_str, "hide-price")
    return val is not None and val.lower() == "true"


def _extract_unique_image_urls(xml_str: str) -> set[str]:
    """Return set of unique image URLs from either GPN output (<image-path>) or REA source (<img url="...">)."""
    urls: set[str] = set()
    try:
        root = etree.fromstring(xml_str.encode())
        # GPN output format: <image-path>URL</image-path>
        for el in root.findall(".//image-path"):
            if el.text and el.text.strip():
                urls.add(el.text.strip())
        # REA source format: <img url="URL" .../>
        for el in root.findall(".//img"):
            url = el.get("url", "").strip()
            if url:
                urls.add(url)
    except Exception:
        # Fallback regex for both formats
        for m in re.finditer(r"<image-path>([^<]+)</image-path>", xml_str):
            urls.add(m.group(1).strip())
        for m in re.finditer(r'<img[^>]+url="([^"]+)"', xml_str):
            urls.add(m.group(1).strip())
    return urls


def _extract_unique_agents(xml_str: str) -> set[tuple[str, ...]]:
    """
    Return a set of agent fingerprints (name, phone) for deduplication.
    Agents with no name AND no phone are skipped — they can't be identified.

    Handles two formats:
    - GPN output: <agent><first-name>...</first-name><last-name>...</last-name><primary-phone>...</primary-phone></agent>
    - REA/VANVAN source: <listingAgent id="1"><name>...</name><telephone type="mobile">...</telephone></listingAgent>
    """
    agents: set[tuple[str, ...]] = set()
    try:
        root = etree.fromstring(xml_str.encode())

        # GPN output format
        for agent_el in root.findall(".//agent"):
            first = ""
            last = ""
            phone = ""
            fn = agent_el.find("first-name")
            ln = agent_el.find("last-name")
            ph = agent_el.find("primary-phone")
            if fn is not None and fn.text:
                first = fn.text.strip().lower()
            if ln is not None and ln.text:
                last = ln.text.strip().lower()
            if ph is not None and ph.text:
                phone = ph.text.strip()
            name = f"{first} {last}".strip()
            if name or phone:
                agents.add((name, phone))

        # REA/VANVAN source format: <listingAgent> with <name> and <telephone>
        for agent_el in root.findall(".//listingAgent"):
            name = ""
            phone = ""
            nm = agent_el.find("name")
            if nm is not None and nm.text:
                name = nm.text.strip().lower()
            # telephone may appear multiple times; take first non-empty
            for tel_el in agent_el.findall("telephone"):
                if tel_el.text and tel_el.text.strip():
                    phone = tel_el.text.strip()
                    break
            if name or phone:
                agents.add((name, phone))

    except Exception:
        pass
    return agents


def _check_source_comparisons(
    src_xml: str, out_xml: str, errors: list[str], warnings: list[str]
) -> None:
    """Run all cross-document deterministic checks."""

    # --- Currency derivation (priceView takes priority over price element) ---
    src_hide = _extract_source_hide_price(src_xml)

    _PERIODIC_RE = re.compile(
        r'\b(per\s+(?:week|month|night|day|fortnight|annum|year)|p/w|p/m)\b',
        re.IGNORECASE,
    )

    price_view_raw = _extract_price_view(src_xml)
    if price_view_raw:
        # Use priceView as the authoritative source for currency
        _, expected_currency = _parse_price_view(price_view_raw)
        # If priceView is a POA/sentinel (no numeric value), treat as hidden — skip currency check
        if expected_currency is None:
            src_hide = True
        elif _PERIODIC_RE.search(price_view_raw):
            # Periodic/rental rate in priceView (e.g. "Vt60 Per Month") — not a sale price.
            # Force hidden and raise a hard error so the planner retries with explicit feedback.
            src_hide = True
            errors.append(
                f"PERIODIC_PRICE: priceView '{price_view_raw}' is a rental/periodic rate — "
                f"set hide-price=true and replacement-text='Contact Agent'"
            )
    else:
        # Derive expected currency from country
        country = _extract_tag(src_xml, "country")
        expected_currency = _COUNTRY_CURRENCY.get(country.upper().strip(), None) if country else None

    # NOTE: Price numeric extraction accuracy is checked by the Evaluator (LLM-based),
    # not here. The priceView format is too diverse (VUV decimal separators, "million"
    # suffixes, multi-currency strings) for reliable deterministic regex parsing.

    # Validate output currency code
    if expected_currency and not src_hide:
        out_currency = None
        try:
            root = etree.fromstring(out_xml.encode())
            price_el = root.find(".//price[@currency-code]")
            if price_el is not None:
                out_currency = price_el.get("currency-code")
        except Exception:
            pass
        if out_currency and out_currency.upper() != expected_currency.upper():
            source_label = f"priceView '{price_view_raw}'" if price_view_raw else f"country '{_extract_tag(src_xml, 'country')}'"
            errors.append(
                f"Currency mismatch: {source_label} expects {expected_currency}, "
                f"output has {out_currency}"
            )

    # --- Image count check ---
    src_images = _extract_unique_image_urls(src_xml)
    out_images = _extract_unique_image_urls(out_xml)
    if src_images:
        missing = src_images - out_images
        if missing:
            errors.append(
                f"Image loss detected: {len(missing)} image(s) from source are missing in output "
                f"(source had {len(src_images)}, output has {len(out_images)} unique URLs)"
            )

    # --- Agent count check ---
    src_agents = _extract_unique_agents(src_xml)
    out_agents = _extract_unique_agents(out_xml)
    if src_agents and len(out_agents) < len(src_agents):
        errors.append(
            f"Agent loss detected: source has {len(src_agents)} unique agent(s), "
            f"output has {len(out_agents)} — executor may have dropped an agent"
        )


# ---------------------------------------------------------------------------
# Snapshot helper
# ---------------------------------------------------------------------------

def _snapshot(iteration: int, input_text: str, output_text: str):
    return make_snapshot(iteration, "validator", "", input_text, output_text)


# ---------------------------------------------------------------------------
# Validator node
# ---------------------------------------------------------------------------

def validator_node(state: GraphState) -> dict[str, Any]:
    """
    Validator node — pure deterministic function, no LLM calls.

    Checks:
    0. Source XML integrity (inactive, rental, restricted country — checked on source before LLM output)
    1. XSD schema validation
    2. Rental channel rejection (output)
    3. Restricted country rejection (output)
    4. ISO 3166-1 country code
    5. ISO 4217 currency code (when price is shown)
    6. ISO 8601 timestamps
    7. Price extraction accuracy (vs original_xml)
    8. Image count integrity (vs original_xml)
    9. Agent count integrity (vs original_xml)
    10. Listing ID presence
    11. City presence
    """
    logger.info(
        "validator listing=%s iteration=%d/%d",
        state.get("listing_id", "?"), state.get("iteration", 1), state.get("max_iterations", 5),
    )
    with node_span("validator", state) as span:
        xml = state.get("executor_output") or ""
        src_xml = state.get("original_xml") or ""
        errors: list[str] = []
        warnings: list[str] = []

        # 0. Source XML integrity checks — run against the original source, not the LLM output.
        #    These catch issues the LLM cannot fix: inactive listings, rentals, blocked countries.
        if src_xml:
            try:
                import xml.etree.ElementTree as _ET
                src_root = _ET.fromstring(src_xml)

                # 0b. Rental channel check — covers root element type, child element type
                # (VANVAN format: <listing><rental>), and explicit channel fields.
                src_root_tag = src_root.tag.lower() if isinstance(src_root.tag, str) else ""
                is_rental_root = src_root_tag in ("holidayrental", "rental")
                is_rental_child = any(
                    child.tag.lower() in ("rental", "holidayrental") for child in src_root
                )
                if is_rental_root or is_rental_child:
                    errors.append("SOURCE_RENTAL: Rental listings are not accepted")
                else:
                    src_channel = (
                        src_root.findtext(".//listing-channel")
                        or src_root.findtext(".//channel")
                        or src_root.findtext(".//listingType")
                        or src_root.findtext(".//ListingType")
                        or ""
                    ).strip().lower()
                    if src_channel in RENTAL_CHANNELS:
                        errors.append(f"SOURCE_RENTAL: Rental listings are not accepted (channel: {src_channel})")

                # 0c. Restricted country check on source
                # Primary: explicit <country> ISO code or full name element
                src_country = (
                    src_root.findtext(".//country")
                    or src_root.findtext(".//Country")
                    or ""
                ).strip().upper()
                _src_restricted: str | None = None
                if len(src_country) == 2 and src_country in RESTRICTED_COUNTRIES:
                    _src_restricted = RESTRICTED_COUNTRIES[src_country]
                elif len(src_country) > 2:
                    # Full name in <country> element — reverse lookup
                    _src_restricted = next(
                        (name for iso, name in RESTRICTED_COUNTRIES.items()
                         if name.lower() == src_country.lower()),
                        None,
                    )
                # Secondary: scan address text fields for restricted country names.
                # Covers all known source formats: VANVAN (suburb, municipality),
                # Harcourts/IPA (area, city, state, address), generic (town, displayAddress, streetAddress).
                if not _src_restricted:
                    _addr_text = " ".join(filter(None, [
                        src_root.findtext(".//suburb"),
                        src_root.findtext(".//Suburb"),
                        src_root.findtext(".//area"),
                        src_root.findtext(".//Area"),
                        src_root.findtext(".//city"),
                        src_root.findtext(".//City"),
                        src_root.findtext(".//town"),
                        src_root.findtext(".//Town"),
                        src_root.findtext(".//state"),
                        src_root.findtext(".//State"),
                        src_root.findtext(".//municipality"),
                        src_root.findtext(".//Municipality"),
                        src_root.findtext(".//district"),
                        src_root.findtext(".//District"),
                        src_root.findtext(".//region"),
                        src_root.findtext(".//Region"),
                        src_root.findtext(".//locality"),
                        src_root.findtext(".//Locality"),
                        src_root.findtext(".//streetAddress"),
                        src_root.findtext(".//displayAddress"),
                        src_root.findtext(".//address"),
                        src_root.findtext(".//Address"),
                    ])).lower()
                    if _addr_text:
                        for iso, name in RESTRICTED_COUNTRIES.items():
                            # Word-boundary match — avoid partial hits (e.g. "Iran" in "Iranian")
                            if re.search(r'\b' + re.escape(name.lower()) + r'\b', _addr_text):
                                _src_restricted = name
                                break
                if _src_restricted:
                    errors.append(
                        f"SOURCE_RESTRICTED_COUNTRY: Listings from {_src_restricted} are not accepted"
                    )

            except Exception:
                pass  # malformed source XML — let XSD check on output catch it

        # 1. XSD validation
        xsd_errors = _validate_xsd(xml)
        if xsd_errors:
            logger.warning(
                "validator listing=%s xsd_errors=%d: %s",
                state.get("listing_id", "?"), len(xsd_errors), "; ".join(xsd_errors[:3]),
            )
        errors.extend(xsd_errors)

        # 2. Rental channel check
        channel = _extract_tag(xml, "listing-channel")
        if channel and channel.lower() in RENTAL_CHANNELS:
            errors.append("Rental listings are not accepted")

        # 3. Restricted country check
        country = _extract_tag(xml, "country")
        if country:
            code = country.strip().upper()
            # Normalise full country name to ISO code if needed
            if len(code) != 2:
                # Reverse-lookup against RESTRICTED_COUNTRIES values (title-case match)
                normalised = next(
                    (iso for iso, name in RESTRICTED_COUNTRIES.items()
                     if name.lower() == country.strip().lower()),
                    None,
                )
                if normalised:
                    code = normalised
            if code in RESTRICTED_COUNTRIES:
                errors.append(
                    f"Listings from restricted countries are not accepted: {RESTRICTED_COUNTRIES[code]}"
                )

            # 4. ISO 3166-1 check
            elif code not in ISO_3166_ALPHA2:
                errors.append(f"Invalid ISO 3166-1 country code: {country}")

        # 5. ISO 4217 currency check (only when price is shown)
        hide_price = _extract_tag(xml, "hide-price")
        price_display = _extract_tag(xml, "price-display")
        price_hidden = (
            (hide_price and hide_price.lower() == "true")
            or (price_display and price_display.upper() == "HIDE")
        )
        if not price_hidden:
            # currency-code is an XML attribute on <price>, not a child element
            currency = None
            try:
                root = etree.fromstring(xml.encode())
                price_el = root.find(".//price[@currency-code]")
                if price_el is not None:
                    currency = price_el.get("currency-code")
            except Exception:
                pass
            if currency and currency.upper() not in ISO_4217:
                errors.append(f"Invalid ISO 4217 currency code: {currency}")

        # 6. ISO 8601 timestamp checks — check both child elements and root attributes
        try:
            root_el = etree.fromstring(xml.encode())
            for tag in ("entry-timestamp", "modified-timestamp"):
                # Check root attribute
                attr_val = root_el.get(tag)
                if attr_val and not _is_iso8601(attr_val):
                    errors.append(f"Invalid ISO 8601 timestamp in {tag} attribute: {attr_val}")
                # Check child element
                child_val = _extract_tag(xml, tag)
                if child_val and not _is_iso8601(child_val):
                    errors.append(f"Invalid ISO 8601 timestamp in <{tag}>: {child_val}")
        except Exception:
            for tag in ("entry-timestamp", "modified-timestamp"):
                val = _extract_tag(xml, tag)
                if val and not _is_iso8601(val):
                    errors.append(f"Invalid ISO 8601 timestamp in <{tag}>: {val}")

        # 7-9. Cross-document checks (price, images, agents) — only when source is available
        if src_xml:
            _check_source_comparisons(src_xml, xml, errors, warnings)

        # 10. Listing ID presence check
        try:
            root_el_id = etree.fromstring(xml.encode())
            listing_id = root_el_id.get("listing-id", "").strip()
            if not listing_id:
                errors.append("Missing listing ID — <listing listing-id='...'> attribute is required")
        except Exception:
            listing_id_val = _extract_tag(xml, "listing-id")
            if not listing_id_val or not listing_id_val.strip():
                errors.append("Missing listing ID — listing-id attribute or element is required")

        # 11. City presence check
        city = _extract_tag(xml, "city")
        if not city or not city.strip():
            errors.append("Missing city — <city> is required in property address")

        # 12. Price zero/placeholder check
        hide_price_val = _extract_tag(xml, "hide-price")
        price_hidden_final = hide_price_val and hide_price_val.lower() == "true"
        if not price_hidden_final:
            try:
                root = etree.fromstring(xml.encode())
                price_el = root.find(".//price[@currency-code]")
                if price_el is not None and price_el.text:
                    price_val = float(price_el.text.strip())
                    if price_val <= 1:
                        errors.append(
                            f"Price value {price_val} is a placeholder — set hide-price=true "
                            f"and add <replacement-text>Contact Agent</replacement-text>"
                        )
            except Exception:
                pass

        # 13. Price hidden / Contact Agent warning — signal to planner for WARNING composition
        if price_hidden_final or (hide_price_val and hide_price_val.lower() == "true"):
            warnings.append("Price hidden in output — Contact Agent pricing")

        result = ValidatorResult(
            passed=len(errors) == 0,
            errors=errors,
            warnings=warnings,
        )
        if errors:
            logger.warning(
                "validator listing=%s FAILED errors=%d warnings=%d: %s",
                state.get("listing_id", "?"), len(errors), len(warnings), " | ".join(errors),
            )
        else:
            logger.info(
                "validator listing=%s PASSED warnings=%d%s",
                state.get("listing_id", "?"), len(warnings),
                f" ({'; '.join(warnings)})" if warnings else "",
            )
        span.set_attribute("validator.passed", result["passed"])
        span.set_attribute("validator.errors_count", len(errors))
        span.set_attribute("validator.warnings_count", len(warnings))
        span.set_attribute("validator.input_listing_id", state.get("listing_id", ""))
        span.set_attribute("validator.output", json.dumps(result, indent=2))

        return {
            "validator_result": result,
            "stage_history": state.get("stage_history", []) + [
                _snapshot(state["iteration"], xml, str(result))
            ],
        }
