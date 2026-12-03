"""NPI Registry confirmation (Look up & fill / search picker): the customer must answer
Yes or No to "Is this information correct?" before continuing. Yes fills the form from the
LOCATION record. No keeps the registry snapshot and stores their correction + optional note
for the team."""
from __future__ import annotations

import json
import re
from typing import Any

MSG_LOOKUP = "Look up this NPI and confirm whether the registry information is correct."
MSG_CONFIRM = "Is this information correct? Please choose Yes or No."
MSG_GROUP_ENTERED = "Please enter the correct practice name and address."
MSG_PROV_ENTERED = "Please enter the correct name."


def digits(v: Any) -> str:
    return re.sub(r"\D", "", str(v or ""))


def as_dict(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


def group_review(answers: dict) -> dict:
    return as_dict(as_dict(answers.get("npi_review")).get("group"))


def provider_review(answers: dict, index: int) -> dict:
    raw = as_dict(answers.get("npi_review")).get("providers")
    if isinstance(raw, list):
        return as_dict(raw[index] if index < len(raw) else None)
    if isinstance(raw, dict):
        return as_dict(raw.get(str(index)) or raw.get(index))
    return {}


def is_current(review: dict, npi: str) -> bool:
    d = digits(npi)
    found = as_dict(review.get("found"))
    return d == digits(review.get("npi")) and len(d) == 10 and bool(found)


def validate_group(errors: dict, answers: dict, npi: str, path: str = "npi_review.group") -> None:
    d = digits(npi)
    if len(d) != 10:
        return
    r = group_review(answers)
    if not is_current(r, d):
        errors[f"{path}.correct"] = MSG_LOOKUP
        return
    if r.get("correct") not in ("Y", "N"):
        errors[f"{path}.correct"] = MSG_CONFIRM
        return
    if r.get("correct") == "N":
        ent = as_dict(r.get("entered"))
        if not (str(ent.get("name") or "").strip() and str(ent.get("street1") or "").strip()
                and str(ent.get("city") or "").strip() and str(ent.get("state") or "").strip()
                and str(ent.get("zip") or "").strip()):
            errors[f"{path}.entered"] = MSG_GROUP_ENTERED


def validate_provider(errors: dict, answers: dict, index: int, npi: str) -> None:
    d = digits(npi)
    if len(d) != 10:
        return
    r = provider_review(answers, index)
    path = f"npi_review.providers.{index}"
    if not is_current(r, d):
        errors[f"{path}.correct"] = MSG_LOOKUP
        return
    if r.get("correct") not in ("Y", "N"):
        errors[f"{path}.correct"] = MSG_CONFIRM
        return
    if r.get("correct") == "N":
        ent = as_dict(r.get("entered"))
        name = str(ent.get("name") or "").strip() or " ".join(x for x in (ent.get("first"), ent.get("last")) if str(x or "").strip()).strip()
        if not name:
            errors[f"{path}.entered"] = MSG_PROV_ENTERED


def summary_lines(answers: dict, provider_count: int = 0) -> list[tuple[str, str]]:
    """Admin / review labels for saved confirmations, including mismatches."""
    out: list[tuple[str, str]] = []
    g = group_review(answers)
    if g:
        out.append(("Group NPI registry", _line(g)))
    for i in range(max(provider_count, 0)):
        r = provider_review(answers, i)
        if r:
            out.append((f"Provider {i + 1} NPI registry", _line(r)))
    return out


def _line(r: dict) -> str:
    found = as_dict(r.get("found"))
    name = found.get("name") or " ".join(x for x in (found.get("first"), found.get("last")) if x)
    addr = ", ".join(x for x in (found.get("street1"), found.get("street2"),
                                 " ".join(x for x in (found.get("city"), found.get("state"), found.get("zip")) if x)) if x)
    snap = " · ".join(x for x in (name, addr, found.get("phone")) if x)
    if r.get("correct") == "Y":
        return f"Yes — matches the NPI Registry: {snap}" if snap else "Yes — matches the NPI Registry"
    if r.get("correct") == "N":
        ent = as_dict(r.get("entered"))
        entered = ", ".join(x for x in (
            ent.get("name") or " ".join(x for x in (ent.get("first"), ent.get("last")) if x),
            ent.get("street1"), ent.get("city"), ent.get("state"), ent.get("zip"), ent.get("phone")) if x)
        note = str(r.get("note") or "").strip()
        bits = [f"No — does not match the NPI Registry ({snap or 'see registry result'})"]
        if entered:
            bits.append(f"Entered: {entered}")
        if note:
            bits.append(f"Note: {note}")
        return ". ".join(bits)
    return "Not yet confirmed"



_FOUND_KEYS = ("name", "taxonomy", "taxonomy_desc", "taxonomy_code", "first", "last", "credential",
               "street1", "street2", "city", "state", "zip", "phone", "fax", "enumeration_type",
               "license_state", "license_number")
_ENTERED_KEYS = ("name", "first", "last", "street1", "street2", "city", "state", "zip", "phone")


def _trim(v: Any, n: int = 200) -> str:
    return str(v or "").strip()[:n]


def _clean_found(v: Any) -> dict:
    d = as_dict(v)
    return {k: _trim(d.get(k), 250 if k in ("taxonomy", "taxonomy_desc") else 200) for k in _FOUND_KEYS if _trim(d.get(k), 250)}


def _clean_entered(v: Any) -> dict:
    d = as_dict(v)
    return {k: _trim(d.get(k), 200) for k in _ENTERED_KEYS if _trim(d.get(k), 200)}


def _clean_one(v: Any) -> dict:
    r = as_dict(v)
    return {"npi": digits(r.get("npi"))[:10], "correct": r.get("correct") if r.get("correct") in ("Y", "N") else "",
            "note": _trim(r.get("note"), 1000), "found": _clean_found(r.get("found")), "entered": _clean_entered(r.get("entered"))}


def clean(v: Any) -> dict:
    d = as_dict(v)
    out: dict[str, Any] = {}
    if d.get("group"):
        out["group"] = _clean_one(d.get("group"))
    raw = d.get("providers")
    provs: list[dict] = []
    if isinstance(raw, list):
        provs = [_clean_one(x) for x in raw]
    elif isinstance(raw, dict):
        idxs = [int(k) for k in raw if str(k).isdigit()]
        provs = [_clean_one(raw.get(str(i)) or raw.get(i)) for i in range((max(idxs) + 1) if idxs else 0)]
    if provs:
        out["providers"] = provs
    return out


def parse_stored(raw: Any) -> dict:
    if isinstance(raw, dict):
        return clean(raw)
    if not raw:
        return {}
    try:
        return clean(json.loads(raw) if isinstance(raw, str) else {})
    except ValueError:
        return {}


def dump_stored(v: Any) -> str:
    return json.dumps(clean(v), separators=(",", ":"))
