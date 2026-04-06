import json
from pathlib import Path
from datetime import datetime
from constants import logging as logger

def log_json_error(listing_id: str, raw_json: str, err: json.JSONDecodeError, *, dir_="bad_json"):
    Path(dir_).mkdir(parents=True, exist_ok=True)
    # save the whole payload
    fname = Path(dir_) / f"{listing_id}_{datetime.utcnow().isoformat().replace(':','-')}.json.txt"
    fname.write_text(raw_json, encoding="utf-8")
    # print a small window around the error position to logs
    i = err.pos
    window = 120
    start = max(0, i - window)
    end = min(len(raw_json), i + window)
    snippet = raw_json[start:end].replace("\n", "\\n")
    print(f"[debug] JSON error for listing={listing_id}: {err} at char={i}. Context: …{snippet}… -> saved {fname}")

def loads_strict(listing_id: str, raw_json: str):
    try:
        return load_json_loose(raw_json)
    except json.JSONDecodeError as e:
        log_json_error(listing_id, raw_json, e)
        raise

def load_json_loose(json_text: str, *, context: str = ""):
    """
    Best-effort JSON parsing for LLM output.

    Strategy:
    1) Try json.loads(raw)
    2) If fail, strip ```json / ``` fences and retry
    3) If still fail, slice from first '{' to last '}' and retry
    """
    if isinstance(json_text, (dict, list)):
        return json_text

    if json_text is None:
        raise ValueError(f"[{context}] Expected JSON string, got None")

    text = str(json_text).strip()

    # 1. Direct attempt
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    # 2. Remove ```json and ``` wrappers and retry
    cleaned = text.replace("```json", "").replace("```", "").strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    # 3. Slice from first '{' to last '}' and retry
    start = cleaned.find("{")
    end = cleaned.rfind("}")

    if start != -1 and end != -1 and end > start:
        sliced = cleaned[start : end + 1].strip()
        try:
            return json.loads(sliced)
        except json.JSONDecodeError as e:
            logger.error(
                f"[{context}] JSON decode failed after slicing: {e}; "
                f"snippet={sliced[:500]!r}"
            )
            raise

    logger.error(
        f"[{context}] Could not parse JSON from text; "
        f"snippet={cleaned[:500]!r}"
    )
    raise ValueError(f"[{context}] Could not parse JSON from LLM output")

