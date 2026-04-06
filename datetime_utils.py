"""
Shared datetime parsing utilities.

Normalizes ISO 8601 timestamp strings so datetime.fromisoformat() accepts them
(e.g. fractional seconds to 6 digits; Python accepts only 3 or 6).
"""

import re
from datetime import datetime


def parse_iso_datetime(iso_string: str) -> datetime:
    """
    Parse an ISO 8601 timestamp string, normalizing fractional seconds to 6 digits.
    Python's datetime.fromisoformat() accepts only 3 or 6 fractional digits;
    DB/API may return other lengths (e.g. 5), which would raise ValueError.
    """
    s = (iso_string or "").strip().replace("Z", "+00:00")
    match = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(.*)$", s)
    if match:
        prefix, frac, suffix = match.groups()
        if frac:
            frac_digits = frac[1:]
            if len(frac_digits) > 6:
                frac_digits = frac_digits[:6]
            else:
                frac_digits = frac_digits.ljust(6, "0")
            s = prefix + "." + frac_digits + (suffix or "")
    return datetime.fromisoformat(s)
