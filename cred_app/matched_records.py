"""Parse and normalize public-record (NPI) matches shown on page one of the Credentialing Kickoff.

The Pending CW onboarding flow currently sends these as free-text clarification questions
(group_npi_pick / group_npi_confirm, or "Is {npi} your group NPI?"). This module turns those
questions — and any structured `records` list sent on provision — into selectable cards, and
normalizes the customer's multi-select answer (`matched_records_selected`).
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

NONE = "none"
NPI_RE = re.compile(r"\b(\d{10})\b")
NPI_ADDR_RE = re.compile(r"\b(\d{10})\b\s*\(([^)]{3,240})\)")

# Clarification keys that are replaced by the record selector (not group_npi_missing / npi_bad_*).
RECORD_KEYS = {"group_npi_pick", "group_npi_confirm", "group_npi"}
_QUESTION_HINTS = (
    "which one is yours",
    "which record",
    "is this your practice's group npi",
    "is this your group npi",
    "your group npi?",
    "organization npi under",
)


def parse_selected(raw: Any) -> list[str]:
    """Return a clean list of NPI strings, or [NONE] if the customer chose none of the matches."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = [raw]
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for x in raw[:20]:
        v = str(x or "").strip()
        if v == NONE:
            return [NONE]
        if NPI_RE.fullmatch(v) and v not in out:
            out.append(v)
    return out


def normalize_selected(raw: Any, allowed_npis: set[str] | list[str] | None = None) -> list[str]:
    selected = parse_selected(raw)
    if not selected:
        return []
    if selected == [NONE]:
        return [NONE]
    allowed = set(allowed_npis or [])
    if not allowed:
        return selected
    return [n for n in selected if n in allowed]


ZIP_END_RE = re.compile(r"^(.*?\b[A-Z]{2}\s+\d{5}(?:-\d{4})?)(?:\s*,\s*(.+))?$", re.S)


def clean_address(addr: str) -> str:
    """Collapse whitespace and drop repeated address parts: '1050 CHINOE RD SUITE 203, SUITE 203, LEXINGTON' -> '1050 CHINOE RD SUITE 203, LEXINGTON'."""
    parts = [p.strip() for p in re.sub(r"\s+", " ", addr or "").split(",") if p.strip()]
    out: list[str] = []
    for p in parts:
        pl = p.lower()
        if out and (pl == out[-1].lower() or out[-1].lower().endswith(" " + pl)):
            continue          # same part twice, or address line 2 already contained in line 1 ("... SUITE 203" + "SUITE 203")
        out.append(p)
    return ", ".join(out)


def split_address_taxonomy(text: str) -> tuple[str, str]:
    """('street, city, ST 12345, Counselor, Mental Health') -> (address up to the ZIP, taxonomy after it)."""
    t = re.sub(r"\s+", " ", text or "").strip()
    m = ZIP_END_RE.match(t)
    if m:
        return clean_address(m.group(1)), (m.group(2) or "").strip()
    return clean_address(t), ""


def address_key(addr: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", clean_address(addr).lower()).strip()


def location_id(addr: str) -> str:
    return "L" + hashlib.sha1(address_key(addr).encode()).hexdigest()[:8]


def normalize_record(item: Any) -> dict | None:
    if not isinstance(item, dict):
        return None
    npi = re.sub(r"\D", "", str(item.get("npi") or item.get("number") or ""))
    if not NPI_RE.fullmatch(npi):
        return None
    raw_addr = _s(item.get("address") or item.get("practice_address") or item.get("location"), 300)
    addr, tax_in_addr = split_address_taxonomy(raw_addr)
    rec = {"npi": npi, "name": _s(item.get("name") or item.get("organization_name") or item.get("legal_name"), 200),
           "address": _s(addr, 240)}
    tax = _s(item.get("taxonomy") or item.get("taxonomy_desc") or tax_in_addr, 120)
    if tax:
        rec["taxonomy"] = tax
    return rec


def normalize_record_list(items: Any) -> list[dict]:
    if not isinstance(items, list):
        return []
    seen: set[str] = set()
    out: list[dict] = []
    for it in items[:12]:
        rec = normalize_record(it)
        if rec and rec["npi"] not in seen:
            seen.add(rec["npi"])
            out.append(rec)
    return out


def records_from_json(raw: Any) -> list[dict]:
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return []
    return normalize_record_list(raw)


def is_record_clarification(q: dict | None) -> bool:
    """True when this customer question should be replaced by the multi-select record cards."""
    if not isinstance(q, dict):
        return False
    key = str(q.get("qkey") or q.get("key") or "").strip()
    if key in RECORD_KEYS:
        return True
    if key.startswith("group_npi_") and not any(x in key for x in ("missing", "bad")):
        return True
    text = f"{q.get('question') or ''} {q.get('topic') or ''}".lower()
    if not any(h in text for h in _QUESTION_HINTS) and "which one is yours" not in text:
        return False
    blob = f"{q.get('question') or ''} {q.get('context') or ''}"
    return bool(NPI_RE.search(blob))


def parse_records_from_text(question: str = "", context: str = "") -> list[dict]:
    """Pull NPI / name / address out of the existing free-text clarification wording."""
    q, ctx = question or "", context or ""
    blob = f"{q} {ctx}".strip()
    if not blob:
        return []
    name = _name_from_text(q, ctx)
    found: list[dict] = []
    seen: set[str] = set()
    for npi, addr in NPI_ADDR_RE.findall(q) + NPI_ADDR_RE.findall(ctx):
        if npi in seen:
            continue
        seen.add(npi)
        a2, t2 = split_address_taxonomy(addr)
        found.append({"npi": npi, "name": name, "address": _s(a2, 240), **({"taxonomy": t2} if t2 else {})})
    for npi in NPI_RE.findall(q) + NPI_RE.findall(ctx):
        if npi in seen:
            continue
        seen.add(npi)
        addr, tax = _address_from_context(ctx, name) if not found else ("", "")
        found.append({"npi": npi, "name": name, "address": addr, **({"taxonomy": tax} if tax else {})})
    return found


def records_from_clarification(q: dict | None) -> list[dict]:
    if not isinstance(q, dict):
        return []
    structured = records_from_json(q.get("records") if q.get("records") is not None else q.get("records_json"))
    if structured:
        return structured
    if not is_record_clarification(q):
        # Still honor structured-only payloads; free text without a record-question shape is ignored.
        return []
    return parse_records_from_text(q.get("question") or "", q.get("context") or "")


def collect_records(questions: list[dict] | None) -> list[dict]:
    """Unique matched records across all record-style clarifications, first mention wins."""
    seen: set[str] = set()
    out: list[dict] = []
    for q in questions or []:
        for rec in records_from_clarification(q):
            if rec["npi"] not in seen:
                seen.add(rec["npi"])
                out.append(rec)
    return out


def format_selected(selected: Any, records: list[dict] | None = None) -> str:
    sel = parse_selected(selected)
    if sel == [NONE]:
        return "None of these are mine"
    if not sel:
        return ""
    by = {r["npi"]: r for r in (records or []) if r.get("npi")}
    parts = []
    for npi in sel:
        r = by.get(npi) or {"npi": npi}
        bit = f"NPI {npi}"
        if r.get("name"):
            bit += f" ({r['name']}" + (f", {r['address']}" if r.get("address") else "") + ")"
        elif r.get("address"):
            bit += f" ({r['address']})"
        parts.append(bit)
    return "; ".join(parts)


def _s(v: Any, n: int) -> str:
    return re.sub(r"\s+", " ", str(v if v is not None else "").replace("\x00", "")).strip()[:n]


def _name_from_text(question: str, context: str) -> str:
    m = re.search(r"\bunder\s+(.+?):\s*\d{10}", question, re.I)
    if m:
        return _s(m.group(1), 200)
    m = re.search(r"We found\s+(.+?)\s+in the NPI Registry", question, re.I)
    if m:
        return _s(m.group(1), 200)
    m = re.search(r"NPI Registry:\s*([^,]+)", context or "", re.I)
    if m:
        return _s(m.group(1), 200)
    return ""


def _address_from_context(context: str, name: str) -> tuple[str, str]:
    """(address, taxonomy) from 'NPI Registry: NAME, street, city, ST ZIP[, taxonomy]'. The taxonomy is never part of the address."""
    ctx = (context or "").strip()
    if not ctx:
        return "", ""
    ctx = re.sub(r"^NPI Registry:\s*", "", ctx, flags=re.I)
    if name and ctx.lower().startswith(name.lower()):
        ctx = ctx[len(name):].lstrip(" ,")
    if re.fullmatch(r"(?:Found in (?:the )?NPI Registry\.?|NPI Registry\.?)", ctx, re.I):
        return "", ""
    if not re.search(r"\d", ctx):
        return "", ""
    addr, tax = split_address_taxonomy(ctx)
    if not tax:
        # No ZIP to anchor on: drop a trailing taxonomy-like clause (no digits, short) after the last comma.
        parts = [p.strip() for p in addr.split(",") if p.strip()]
        if len(parts) >= 2 and not re.search(r"\d", parts[-1]) and len(parts[-1]) <= 60:
            addr, tax = ", ".join(parts[:-1]), parts[-1]
    return _s(addr, 240), _s(tax, 120)


# --------------------------------------------------------------------------- practice locations (page-one choices)
OTHER = "other"
LOCATION_KEYS = {"practice_location"}
_LOC_Q_RE = re.compile(r"^\s*Is\s+(.+?)\s+your practice location\b", re.I | re.S)


def normalize_location(item: Any, source: str = "") -> dict | None:
    if isinstance(item, str):
        item = {"address": item}
    if not isinstance(item, dict):
        return None
    addr = clean_address(_s(item.get("address") or item.get("street") or item.get("location"), 300))
    if not addr:
        return None
    out = {"id": location_id(addr), "address": _s(addr, 240)}
    label = _s(item.get("label") or item.get("name"), 120)
    if label:
        out["label"] = label
    src = _s(item.get("source") or source, 80)
    if src:
        out["source"] = src
    return out


def normalize_location_list(items: Any, source: str = "") -> list[dict]:
    if not isinstance(items, list):
        return []
    seen: set[str] = set()
    out: list[dict] = []
    for it in items[:12]:
        loc = normalize_location(it, source)
        if loc and loc["id"] not in seen:
            seen.add(loc["id"])
            out.append(loc)
    return out


def is_location_clarification(q: dict | None) -> bool:
    if not isinstance(q, dict):
        return False
    key = str(q.get("qkey") or q.get("key") or "").strip()
    if key in LOCATION_KEYS or key.startswith("practice_location"):
        return True
    return bool(_LOC_Q_RE.match(q.get("question") or "")) and (q.get("topic") or "").lower() == "location"


def locations_from_clarification(q: dict | None) -> list[dict]:
    if not isinstance(q, dict):
        return []
    raw = q.get("locations") if q.get("locations") is not None else q.get("locations_json")
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = None
    structured = normalize_location_list(raw)
    if structured:
        return structured
    if not is_location_clarification(q):
        return []
    m = _LOC_Q_RE.match(q.get("question") or "")
    return normalize_location_list([m.group(1)], "NPI Registry") if m else []


def collect_locations(questions: list[dict] | None, records: list[dict] | None = None) -> list[dict]:
    """Known practice locations for the page-one choice cards (only when a location question exists): the question's own
    addresses plus the matched public records' addresses, de-duplicated by normalized address."""
    qs = [q for q in (questions or []) if isinstance(q, dict)]
    seen: set[str] = set()
    out: list[dict] = []
    has_q = False
    for q in qs:
        locs = locations_from_clarification(q)
        if locs or is_location_clarification(q):
            has_q = True
        for loc in locs:
            if loc["id"] not in seen:
                seen.add(loc["id"])
                out.append(loc)
    if has_q:
        for r in records or []:
            loc = normalize_location({"address": r.get("address"), "source": f"NPI {r['npi']}" if r.get("npi") else "NPI Registry"})
            if loc and loc["id"] not in seen:
                seen.add(loc["id"])
                out.append(loc)
    return out if has_q else []


def parse_location_selected(raw: Any) -> list[str]:
    """Clean list of location ids (plus 'other'). Order preserved."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = [raw]
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for x in raw[:20]:
        v = str(x or "").strip()
        if (v == OTHER or re.fullmatch(r"L[0-9a-f]{8}", v)) and v not in out:
            out.append(v)
    return out


def normalize_location_selected(raw: Any, allowed_ids: set[str] | list[str] | None = None) -> list[str]:
    sel = parse_location_selected(raw)
    allowed = set(allowed_ids or [])
    return [x for x in sel if x == OTHER or x in allowed]


def format_locations_selected(selected: Any, other: str = "", locations: list[dict] | None = None) -> str:
    sel = parse_location_selected(selected)
    by = {l["id"]: l for l in (locations or [])}
    parts = [by[x]["address"] for x in sel if x in by]
    other = _s(other, 1000)
    if OTHER in sel or other:
        parts.append("Other / additional location: " + (other or "(details not entered yet)"))
    return "; ".join(parts)
