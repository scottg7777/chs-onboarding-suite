"""Credentialing Kickoff (formerly "Cred Implementation"; URLs and table names unchanged) - FastAPI backend (credentialing counterpart of RCM Onboarding).

Customer side:  /f/{token}   7-section wizard (About you, Business, Owners, Practice & locations, Coverage & banking,
                              Providers, Payers) with save/resume link and edit-after-submit (change history kept)
Admin side:     /admin       password-protected: submissions, generated task list, info still needed, enrollment matrix,
                              project notes & scope, change history, audit, XLSX/CSV export
Secrets (env):  ADMIN_PASSWORD, SESSION_SECRET, ENC_KEY, SYNC_TOKEN (never logged or returned)
No passwords of any kind are collected (CAQH, PECOS, payer portals, bank). Field values are never logged.
TIN, SSNs, DOBs, owner home street and bank routing/account numbers are Fernet-encrypted (cred_secure) and shown
masked everywhere, including exports; an admin can reveal one value at a time and every reveal is audit-logged.
"""
from __future__ import annotations

import asyncio
import base64
import csv
import datetime as dt
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import time
from collections import defaultdict, deque
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import baa, billing, db, exports, genesis, intake, lookups, matched_records as mrec, npi_review, payer_recs, projects, tasks as taskgen
from . import qb  # noqa: E402
from shared import sso  # noqa: E402  (Google sign-in for staff pages/APIs; AUTH_MODE=password restores the old password login)
from suite.answer_merge import LARGE_CLEAR_LIMIT, merge_answers, nonempty_leaves, removed_leaves
from .validation import (UPLOAD_LABELS, CHOICES, CREDENTIALS, DAYS, DISCLOSURE_KEYS, DISCLOSURES, LABELS, MAX_PROVIDERS, SECURE_KINDS, STATES, account_valid, dob_valid,
                         is_na, norm_npi, norm_phone, routing_valid, ssn_valid, step_of, tin_valid, validate)

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
DATA = os.path.join(HERE, "data")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
SESSION_SECRET = (os.environ.get("CRED_SESSION_SECRET") or secrets.token_hex(32)).encode()


def _fernet(k: str) -> Fernet | None:
    """Accepts a Fernet key or any long random secret (e.g. Render generateValue), from which a key is derived."""
    if not k:
        return None
    try:
        return Fernet(k.encode())
    except (ValueError, TypeError):
        return Fernet(base64.urlsafe_b64encode(hashlib.sha256(("cred-implementation:" + k).encode()).digest()))


FERNET = _fernet((os.environ.get("CRED_ENC_KEY") or "").strip())  # never falls back to the RCM key
SYNC_TOKEN = os.environ.get("CRED_SYNC_TOKEN", "").strip()
FORCE_HTTPS = os.environ.get("FORCE_HTTPS", "0") == "1"
LINK_DAYS = int(os.environ.get("LINK_EXPIRY_DAYS", "60"))
SESSION_HOURS = 12
NPPES_URL = "https://npiregistry.cms.hhs.gov/api/"
MAX_UPLOAD = 10 * 1024 * 1024
UPLOAD_KINDS = UPLOAD_LABELS
REF_KINDS = {"lease": "loc", "provider_cv": "prov", "provider_coi": "prov", "provider_license": "prov", "provider_dea": "prov",
             "provider_board": "prov", "provider_cds": "prov", "provider_diploma": "prov"}
UPLOAD_EXT = {".pdf", ".png", ".jpg", ".jpeg", ".heic", ".csv", ".xlsx", ".xls", ".doc", ".docx", ".txt"}
SPECIALTIES = json.load(open(os.path.join(DATA, "specialties.json")))
EHRS = json.load(open(os.path.join(DATA, "ehr_systems.json")))
PAYERS = json.load(open(os.path.join(DATA, "payers_by_state.json")))
PAYER_INDEX = json.load(open(os.path.join(DATA, "payer_index.json")))
STATE_NAMES = {k: v["name"] for k, v in PAYERS["states"].items()}
PT = ZoneInfo(os.environ.get("APP_TZ", "America/Los_Angeles"))
EDITABLE = ("draft", "editing")
TASK_STATUSES = ["Not Started", "In Progress", "Blocked", "Complete", "N/A"]
ENR_STATUSES = ["Not Started", "Submitted", "In Process", "Approved", "Denied", "Closed", "N/A"]

MOUNT_PREFIX = "/cred"  # served under /cred on chs-onboarding-suite (suite/main.py strips it)
app = FastAPI(title="Credentialing Kickoff", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(d: dt.datetime) -> str:
    return d.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def today_local() -> dt.date:
    return dt.datetime.now(PT).date()


@app.on_event("startup")
def _startup() -> None:
    db.init()
    KB.init()


# --------------------------------------------------------------------------- security (same approach as RCM Onboarding)
_buckets: dict[tuple[str, str], deque] = defaultdict(deque)
LIMITS = {"login": (10, 900), "miss": (30, 600), "wizard": (400, 60), "upload": (60, 600), "start": (10, 3600),
          "admin": (900, 60), "page": (120, 60), "sync": (120, 60), "reveal": (30, 600)}
CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; "
       "font-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'")


def client_ip(request: Request) -> str:
    return (request.client.host if request.client else "?") or "?"


def rate_ok(request: Request, kind: str, record: bool = True) -> bool:
    lim, window = LIMITS[kind]
    q = _buckets[(client_ip(request), kind)]
    t = time.monotonic()
    while q and t - q[0] > window:
        q.popleft()
    if len(q) >= lim:
        return False
    if record:
        q.append(t)
    return True


def limit(request: Request, kind: str) -> None:
    if not rate_ok(request, kind):
        raise HTTPException(429, "Too many requests. Please wait a few minutes and try again.")


@app.middleware("http")
async def security(request: Request, call_next):
    if FORCE_HTTPS and request.url.scheme == "http" and request.url.path != "/healthz":
        return RedirectResponse(str(request.url.replace(scheme="https")), status_code=308)
    response: Response = await call_next(request)
    h = response.headers
    h["Content-Security-Policy"] = CSP
    h["X-Content-Type-Options"] = "nosniff"
    h["X-Frame-Options"] = "DENY"
    h["Referrer-Policy"] = "no-referrer"
    h["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    h["X-Robots-Tag"] = "noindex, nofollow"
    if request.url.scheme == "https":
        h["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    if request.url.path.startswith(("/api/", "/f/", "/admin")):
        h["Cache-Control"] = "no-store"
    return response


def audit(sub_id: int | None, actor: str, action: str, detail: str = "") -> None:
    db.execute("INSERT INTO cred_audit (submission_id, at, actor, action, detail) VALUES (?,?,?,?,?)",
               (sub_id, iso(now()), sso.resolve_actor(actor), action, detail[:300]))


def enc(v: str) -> str:
    if not FERNET:
        raise HTTPException(500, "Server is missing its encryption key.")
    return FERNET.encrypt(v.encode()).decode()


def dec(v: str | None) -> str | None:
    if not v or not FERNET:
        return None
    try:
        return FERNET.decrypt(v.encode()).decode()
    except InvalidToken:
        return None


TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,64}$")
UID_RE = re.compile(r"^[a-z0-9]{6,16}$")


def sub_by_token(request: Request, token: str) -> dict:
    if not TOKEN_RE.match(token or "") or not rate_ok(request, "miss", record=False):
        rate_ok(request, "miss")
        raise HTTPException(404, "This link isn't valid.")
    row = db.one("SELECT * FROM cred_submissions WHERE token = ?", (token,))
    if not row or row["status"] == "cancelled":
        rate_ok(request, "miss")
        raise HTTPException(404, "This link isn't valid.")
    if row["status"] in EDITABLE and dt.datetime.fromisoformat(row["expires_at"]) < now():
        raise HTTPException(410, "This link has expired. Please ask your Continuant Healthcare Solutions contact for a fresh one.")
    return row


def base_url(request: Request) -> str:
    return f"{request.url.scheme}://{request.headers.get('host', request.url.netloc)}{MOUNT_PREFIX}"


async def _json(request: Request, cap: int = 600_000) -> dict:
    raw = await request.body()
    if len(raw) > cap:
        raise HTTPException(413, "Request too large.")
    try:
        body = json.loads(raw or b"{}")
    except json.JSONDecodeError:
        raise HTTPException(400, "Invalid request.")
    if not isinstance(body, dict):
        raise HTTPException(400, "Invalid request.")
    return body


def s(v: Any, n: int = 300) -> str:
    return str(v if v is not None else "").replace("\x00", "").strip()[:n]


def dstr(v: Any) -> str:
    v = s(v, 10)
    try:
        dt.date.fromisoformat(v)
        return v
    except ValueError:
        return ""


def ch(key: str, v: Any) -> str:
    v = s(v, 40)
    return v if v in CHOICES[key] else ""


def st2(v: Any) -> str:
    v = s(v, 2).upper()
    return v if v in STATES else ""


def uid_ok(v: Any) -> str:
    v = s(v, 16).lower()
    return v if UID_RE.match(v) else secrets.token_hex(5)


# --------------------------------------------------------------------------- sensitive values (cred_secure)
def _mask(kind: str, v: str) -> str:
    """Display-only mask. Last 4 in the clear; never the full value. DOB is year-only (see below)."""
    v = (v or "").strip()
    if kind in ("tin", "ssn", "routing", "account"):
        digits = re.sub(r"[\s-]", "", v)
        if len(digits) < 4:
            return "On file (encrypted)"
        last = digits[-4:]
        if kind == "tin":
            return f"XX-XXX{last}"
        if kind == "ssn":
            return f"XXX-XX-{last}"
        if kind == "routing":
            return f"XXXXX{last}"
        return f"XXXXXXXX{last}"
    if kind == "dob":
        # Birth year only. Last-4 of a YYYY-MM-DD value would be the month and day, which is more
        # sensitive than the year the form already disclosed, so last-4 is not used for DOB.
        m = re.match(r"(\d{4})", v)
        return f"XX/XX/{m.group(1)}" if m else "On file (encrypted)"
    if kind == "home_street":
        if len(v) > 4:
            return ("X" * 8) + v[-4:]
        return "On file (encrypted)"
    return "On file (encrypted)"


def secure_kind(path: str) -> str | None:
    if path == "business.tin":
        return "tin"
    if path in ("banking.routing", "banking.account"):
        return path.split(".")[1]
    m = re.fullmatch(r"(owners|providers)\.([a-z0-9]{6,16})\.(ssn|dob|home_street)", path)
    if m:
        return m.group(3)
    return None


def secure_map(sub_id: int) -> dict[str, str]:
    """Masks only (never plaintext). Recomputes from ciphertext so older rows use the current format."""
    out = {}
    for r in db.all("SELECT path, kind, value_enc, masked FROM cred_secure WHERE submission_id = ?", (sub_id,)):
        shown = r["masked"] or "On file (encrypted)"
        kind = r["kind"] or secure_kind(r["path"] or "")
        if kind:
            plain = dec(r["value_enc"])
            if plain:
                shown = _mask(kind, plain)
        out[r["path"]] = shown
    return out


def save_secure(row: dict, sens: dict, today: dt.date) -> list[str]:
    """Encrypts and stores each sensitive value. Returns the paths rejected as malformed (never echoes values)."""
    rejected = []
    t = iso(now())
    editing = row["status"] == "editing"
    for path, raw in list(sens.items())[:80]:
        kind = secure_kind(str(path))
        if not kind or not isinstance(raw, str):
            continue
        v = raw.strip()[:200]
        if not v:
            continue
        if kind in ("tin", "ssn", "routing", "account"):
            v = re.sub(r"[\s-]", "", v)
        ok = {"tin": tin_valid, "ssn": ssn_valid, "routing": routing_valid, "account": account_valid,
              "dob": lambda x: dob_valid(x, today), "home_street": lambda x: len(x) >= 4}[kind](v)
        if not ok:
            rejected.append(path)
            continue
        db.execute("INSERT INTO cred_secure (submission_id, path, kind, value_enc, masked, updated_at) VALUES (?,?,?,?,?,?) "
                   "ON CONFLICT (submission_id, path) DO UPDATE SET value_enc = excluded.value_enc, masked = excluded.masked, "
                   "updated_at = excluded.updated_at", (row["id"], path, kind, enc(v), _mask(kind, v), t))
        if editing:
            db.execute("INSERT INTO cred_changes (submission_id, edit_no, at, actor, path, change, old_value, new_value) VALUES (?,?,?,?,?,?,?,?)",
                       (row["id"], row["edit_count"], t, "customer", _human_path(row["id"], path), "updated (sensitive, encrypted)", None, None))
    return rejected


# --------------------------------------------------------------------------- normalized load / save
ADDR = ("street1", "street2", "city", "state", "zip")
PROV_COLS = {"credentials": "credentials", "npi": "npi", "specialty": "specialty", "taxonomy": "taxonomy", "email": "email",
             "phone": "phone", "start_date": "start_date", "dea_yn": "dea_yn", "dea_number": "dea_number", "dea_state": "dea_state",
             "dea_exp": "dea_exp", "board": "board", "board_name": "board_name", "board_exp": "board_exp",
             "caqh_status": "caqh_status", "caqh_id": "caqh_id", "caqh_access": "caqh_access", "caqh_login_holder": "caqh_login_holder",
             "medicare_ptan": "medicare_ptan", "pecos_access": "pecos_access", "mal_carrier": "mal_carrier", "mal_policy": "mal_policy",
             "mal_limits": "mal_limits", "mal_exp": "mal_exp", "education": "education", "training": "training",
             "hospitals": "hospitals", "gaps": "gaps", "existing_enrollments": "existing_enrollments",
             # Jotform parity (home street is encrypted in cred_secure; disclosures live in disclosures_json)
             "gender": "gender", "birth_city": "birth_city", "birth_state": "birth_state", "birth_country": "birth_country",
             "home_city": "home_city", "home_state": "home_state", "home_zip": "home_zip",
             "practice_locations": "practice_locations", "practice_locations_detail": "practice_locations_detail",
             "cds_yn": "cds_yn", "cds_number": "cds_number", "cds_state": "cds_state", "cds_exp": "cds_exp",
             "covering_yn": "covering_yn", "covering_name": "covering_name", "midlevel": "midlevel",
             "supervising_physician": "supervising_physician", "disclosure_explain": "disclosure_explain"}
PROV_DATES = {"start_date", "dea_exp", "board_exp", "mal_exp", "cds_exp"}
PROV_LONG = {"education", "training", "hospitals", "gaps", "existing_enrollments", "practice_locations_detail", "disclosure_explain"}
PROV_STATES = {"dea_state", "cds_state", "home_state"}
PROV_CHOICE = {"dea_yn": "provider.dea_yn", "board": "provider.board", "caqh_status": "provider.caqh_status",
               "caqh_access": "provider.caqh_access", "pecos_access": "provider.pecos_access", "gender": "provider.gender",
               "practice_locations": "provider.locations", "cds_yn": "provider.cds_yn", "covering_yn": "provider.covering_yn",
               "midlevel": "provider.midlevel"}


def _disclosures(raw: Any) -> dict:
    d = raw if isinstance(raw, dict) else {}
    return {k: d[k] for k in DISCLOSURE_KEYS if d.get(k) in ("Y", "N")}


def load_answers(sub_id: int) -> tuple[dict, dict]:
    r = db.one("SELECT * FROM cred_submissions WHERE id = ?", (sub_id,))
    owners = db.all("SELECT * FROM cred_owners WHERE submission_id = ? ORDER BY seq", (sub_id,))
    locs = db.all("SELECT * FROM cred_locations WHERE submission_id = ? ORDER BY seq", (sub_id,))
    hours = {h["day"]: h for h in db.all("SELECT * FROM cred_hours WHERE submission_id = ?", (sub_id,))}
    provs = db.all("SELECT * FROM cred_providers WHERE submission_id = ? ORDER BY seq", (sub_id,))
    lic = defaultdict(list)
    for x in db.all("SELECT l.* FROM cred_provider_licenses l JOIN cred_providers p ON p.id = l.provider_id WHERE p.submission_id = ? "
                    "ORDER BY l.provider_id, l.seq", (sub_id,)):
        lic[x["provider_id"]].append({"state": x["state"] or "", "number": x["number"] or "", "type": x["license_type"] or "", "exp": x["exp"] or ""})
    pay = db.all("SELECT * FROM cred_payers WHERE submission_id = ? AND payer_key NOT LIKE 'other:%' ORDER BY seq", (sub_id,))
    g = lambda k: r[k] or ""
    a = {
        "contact": {"name": g("contact_name"), "email": g("contact_email"), "phone": g("contact_phone")},
        "situation": {"kind": g("situation"), "other": g("situation_other"), "medicare": g("enroll_medicare"),
                      "medicaid": g("enroll_medicaid"), "california": g("any_location_ca"), "ein_registered": g("ein_registered")},
        "business": {"legal_name": g("legal_name"), "entity_type": g("entity_type"), "dba_yn": g("dba_yn"), "dba_name": g("dba_name"),
                     "license": g("business_license"), "license_number": g("business_license_number"),
                     "license_state": g("business_license_state"), "license_exp": g("business_license_exp"),
                     "specialty": g("specialty"), "opening_date": g("opening_date"), "npi_status": g("npi_status"),
                     "type2_npi": g("type2_npi"), "ehr": g("ehr_system"), "billing_agency": g("billing_agency")},
        "owners": {"count": g("owner_count"), "list": [{k: o[k] or "" for k in ("uid", "name", "title", "pct", "birth_city", "birth_state",
                                                                                 "birth_country", "home_city", "home_state", "home_zip")} for o in owners]},
        "signer": {"mode": g("signer_mode"), "name": g("signer_name"), "title": g("signer_title"), "email": g("signer_email"), "phone": g("signer_phone")},
        "office_manager": {"name": g("office_manager_name"), "email": g("office_manager_email"), "phone": g("office_manager_phone")},
        "practice": {"phone": g("practice_phone"), "fax": g("practice_fax"), "email": g("practice_email"), "website": g("website"),
                     "location_count": g("location_count"), "hours_same_all": g("hours_same_all"), "hours_notes": g("hours_notes"),
                     "patient_limits": g("patient_limits"), "mailing_same": g("mailing_same"),
                     "mailing": {k: g("mailing_" + k) for k in ADDR}, "remit_mode": g("remit_mode"),
                     "remit": {k: g("remit_" + k) for k in ADDR},
                     "hours": {d: {"open": (hours.get(d) or {}).get("open_time") or "", "close": (hours.get(d) or {}).get("close_time") or "",
                                   "closed": bool((hours.get(d) or {}).get("closed"))} for d in DAYS}},
        "locations": [{k: l.get(k) or "" for k in ("name", "street1", "street2", "city", "state", "zip", "county", "phone", "landlord",
                                                    "lease_start", "lease_end", "group_npi")} for l in locs],
        "billing_contacts": _billing_contacts(r.get("billing_contacts_json")),
        "coverage": {"clia": g("clia"), "clia_number": g("clia_number"), "gl": g("gl_coverage"), "gl_carrier": g("gl_carrier"),
                     "gl_policy": g("gl_policy"), "gl_eff": g("gl_effective"), "gl_exp": g("gl_expiration"), "wc": g("wc_coverage"),
                     "wc_carrier": g("wc_carrier"), "wc_policy": g("wc_policy"), "wc_eff": g("wc_effective"), "wc_exp": g("wc_expiration")},
        "banking": {"doc_type": g("eft_doc_type"), "bank_name": g("bank_name"), "account_name": g("bank_account_name"),
                    "account_type": g("bank_account_type")},
        "providers": {"roster": bool(r["providers_roster"]), "expected": r["providers_expected"],
                      "list": [dict({k: p[c] or "" for k, c in PROV_COLS.items()}, uid=p["uid"], first=p["first_name"] or "",
                                    last=p["last_name"] or "", licenses=lic.get(p["id"], []),
                                    disclosures=_disclosures(json.loads(p["disclosures_json"] or "{}"))) for p in provs]},
        "payers": {"selected": {p["payer_key"]: {"name": p["payer_name"], "group": p["payer_group"] or "", "program": p["program"],
                                                 "states": [x for x in (p["states"] or "").split(",") if x],
                                                 "stedi_payer_id": p["stedi_payer_id"] or "", "in_network": p["in_network"] or ""} for p in pay},
                   "other": g("payers_other"), "workers_comp": g("workers_comp_text"),
                   **payer_recs.parse(r.get("payer_recs_json"))},
        "matched_records_selected": mrec.parse_selected(r.get("matched_records_selected")),
        "practice_locations_selected": mrec.parse_location_selected(r.get("practice_locations_selected")),
        "practice_locations_other": r.get("practice_locations_other") or "",
        "npi_review": npi_review.parse_stored(r.get("npi_review_json")),
    }
    return a, r


def _billing_contacts(raw: Any) -> dict:
    """RCM billing contacts (asked in Section 1 'Owners & contacts' when billing is sold)."""
    try:
        d = json.loads(raw) if isinstance(raw, str) and raw else (raw if isinstance(raw, dict) else {})
    except ValueError:
        d = {}
    out = {}
    for role in ("primary", "secondary"):
        c = d.get(role) if isinstance(d.get(role), dict) else {}
        out[role] = {k: str(c.get(k) or "") for k in ("first", "last", "email", "phone")}
    return out


def upload_counts(sub_id: int) -> dict[str, int]:
    out: dict[str, int] = {}
    for u in db.all("SELECT kind, ref FROM cred_uploads WHERE submission_id = ?", (sub_id,)):
        k = f"{u['kind']}:{u['ref']}" if u["ref"] else u["kind"]
        out[k] = out.get(k, 0) + 1
    return out


def _addr_cols(prefix: str, d: dict) -> dict:
    return {prefix + k: (st2(d.get(k)) if k == "state" else s(d.get(k), 200 if "street" in k else 100)) for k in ADDR}


HISTORY_KEEP = 50


def _insert_answer_history(conn, sid: int, answers: dict, actor: str, reason: str, removed: int, step: int | None) -> int:
    """Stores a pre-write snapshot. Secure values stay encrypted; nothing is logged."""
    leaves = nonempty_leaves(answers)
    secure = {r["path"]: r["value_enc"] for r in conn.execute(
        "SELECT path, value_enc FROM cred_secure WHERE submission_id = ?", (sid,))}
    hid = conn.execute(
        "INSERT INTO cred_answer_history (submission_id, written_at, actor, reason, step, leaf_count, removed_leaves, answers_json, secure_json) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (sid, iso(now()), (sso.resolve_actor(actor or "system"))[:60], (reason or "save")[:40], step, len(leaves), removed,
         json.dumps(answers), json.dumps(secure))).lastrowid
    conn.execute("DELETE FROM cred_answer_history WHERE submission_id = ? AND id NOT IN "
                 "(SELECT id FROM cred_answer_history WHERE submission_id = ? ORDER BY id DESC LIMIT ?)",
                 (sid, sid, HISTORY_KEEP))
    return hid


def save_answers_db(row: dict, a: dict, step: int | None, *, actor: str = "system",
                    allow_large_clear: bool = False, reason: str = "save") -> dict:
    """Merges the payload into the stored answers, then writes the result.

    An empty or missing payload never deletes stored answers; only current_step is updated when given.
    A write that would drop more than LARGE_CLEAR_LIMIT filled fields is rejected unless allow_large_clear is set.
    A snapshot (non-sensitive answers + still-encrypted secure blobs) is stored before each answers write.
    """
    sid = row["id"]
    patch = a if isinstance(a, dict) else {}
    current, _ = load_answers(sid)
    if not patch:
        n = len(nonempty_leaves(current))
        if step is None:
            return {"unchanged": True, "leaf_count": n, "removed": 0, "history_id": None}
        with db.tx() as conn:
            hid = _insert_answer_history(conn, sid, current, actor, "step", 0, step)
            conn.execute("UPDATE cred_submissions SET current_step = ?, updated_at = ? WHERE id = ?",
                         (step, iso(now()), sid))
        return {"step_only": True, "leaf_count": n, "removed": 0, "history_id": hid}
    merged = merge_answers(current, patch)
    removed = removed_leaves(current, merged)
    if len(removed) > LARGE_CLEAR_LIMIT and not allow_large_clear:
        with db.tx() as conn:
            _insert_answer_history(conn, sid, current, actor, "blocked_large_clear", len(removed),
                                   step if step is not None else row.get("current_step"))
        raise HTTPException(
            409,
            f"This save would clear {len(removed)} filled answers. The write was not applied, so existing data is unchanged. "
            "An explicit field-by-field clear, or an admin/sync retry with allow_large_clear, is required.",
        )
    a = merged
    D = lambda d, k: d.get(k) if isinstance(d.get(k), dict) else {}
    co, si, bu, ow, sg, om, pr, cv, bk, pv, py = (D(a, k) for k in ("contact", "situation", "business", "owners", "signer",
                                                                       "office_manager", "practice", "coverage", "banking", "providers", "payers"))
    sm = s(sg.get("mode"), 8)
    cols = {
        "contact_name": s(co.get("name"), 120), "contact_email": s(co.get("email"), 254), "contact_phone": norm_phone(co.get("phone")),
        "situation": ch("situation.kind", si.get("kind")), "situation_other": s(si.get("other"), 1000),
        "enroll_medicare": ch("situation.medicare", si.get("medicare")), "enroll_medicaid": ch("situation.medicaid", si.get("medicaid")),
        "any_location_ca": ch("situation.california", si.get("california")),
        "ein_registered": ch("situation.ein_registered", si.get("ein_registered")),
        "legal_name": s(bu.get("legal_name"), 200), "entity_type": ch("business.entity_type", bu.get("entity_type")),
        "dba_yn": ch("business.dba_yn", bu.get("dba_yn")), "dba_name": s(bu.get("dba_name"), 200),
        "business_license": ch("business.license", bu.get("license")), "business_license_number": s(bu.get("license_number"), 60),
        "business_license_state": st2(bu.get("license_state")), "business_license_exp": dstr(bu.get("license_exp")),
        "specialty": s(bu.get("specialty"), 120), "opening_date": dstr(bu.get("opening_date")),
        "npi_status": ch("business.npi_status", bu.get("npi_status")), "type2_npi": norm_npi(bu.get("type2_npi")),
        "ehr_system": s(bu.get("ehr"), 120), "billing_agency": s(bu.get("billing_agency"), 200),
        "owner_count": ch("owners.count", ow.get("count")),
        "signer_mode": sm if (sm == "other" or sm.isdigit()) else "", "signer_name": s(sg.get("name"), 120),
        "signer_title": s(sg.get("title"), 120), "signer_email": s(sg.get("email"), 254), "signer_phone": norm_phone(sg.get("phone")),
        "office_manager_name": s(om.get("name"), 120), "office_manager_email": s(om.get("email"), 254),
        "office_manager_phone": norm_phone(om.get("phone")),
        "practice_phone": norm_phone(pr.get("phone")), "practice_fax": norm_phone(pr.get("fax")), "practice_email": s(pr.get("email"), 254),
        "website": s(pr.get("website"), 200), "location_count": ch("practice.location_count", pr.get("location_count")),
        "hours_same_all": ch("practice.hours_same_all", pr.get("hours_same_all")), "hours_notes": s(pr.get("hours_notes"), 1000),
        "patient_limits": s(pr.get("patient_limits"), 500), "mailing_same": ch("practice.mailing_same", pr.get("mailing_same")),
        "remit_mode": ch("practice.remit_mode", pr.get("remit_mode")),
        **_addr_cols("mailing_", D(pr, "mailing")), **_addr_cols("remit_", D(pr, "remit")),
        "clia": ch("coverage.clia", cv.get("clia")), "clia_number": s(cv.get("clia_number"), 12).upper(),
        "gl_coverage": ch("coverage.gl", cv.get("gl")), "gl_carrier": s(cv.get("gl_carrier"), 120), "gl_policy": s(cv.get("gl_policy"), 60),
        "gl_effective": dstr(cv.get("gl_eff")), "gl_expiration": dstr(cv.get("gl_exp")),
        "wc_coverage": ch("coverage.wc", cv.get("wc")), "wc_carrier": s(cv.get("wc_carrier"), 120), "wc_policy": s(cv.get("wc_policy"), 60),
        "wc_effective": dstr(cv.get("wc_eff")), "wc_expiration": dstr(cv.get("wc_exp")),
        "eft_doc_type": ch("banking.doc_type", bk.get("doc_type")), "bank_name": s(bk.get("bank_name"), 120),
        "bank_account_name": s(bk.get("account_name"), 200), "bank_account_type": ch("banking.account_type", bk.get("account_type")),
        "providers_roster": 1 if pv.get("roster") else 0, "payers_other": s(py.get("other"), 3000),
        "workers_comp_text": s(py.get("workers_comp"), 1000), "updated_at": iso(now()),
    }
    if isinstance(a.get("billing_contacts"), dict):
        bc = _billing_contacts(a["billing_contacts"])
        for role in bc.values():
            role.update(first=s(role["first"], 80), last=s(role["last"], 80), email=s(role["email"], 254), phone=norm_phone(role["phone"]))
        cols["billing_contacts_json"] = json.dumps(bc)
    cols["npi_review_json"] = npi_review.dump_stored(a.get("npi_review"))
    cols["payer_recs_json"] = payer_recs.dump(py)
    if step is not None:
        cols["current_step"] = step
    tm = lambda v: v if re.fullmatch(r"\d{2}:\d{2}", s(v, 5)) else ""
    with db.tx() as conn:
        hid = _insert_answer_history(conn, sid, current, actor, ("large_clear" if len(removed) > LARGE_CLEAR_LIMIT else reason), len(removed), step if step is not None else row.get("current_step"))
        conn.execute("UPDATE cred_submissions SET " + ", ".join(f"{k} = ?" for k in cols) + " WHERE id = ?", tuple(cols.values()) + (sid,))
        # owners: keep up to 6 rows even when the count is lowered, so switching back does not lose data
        conn.execute("DELETE FROM cred_owners WHERE submission_id = ?", (sid,))
        keep = set()
        for i, o in enumerate([x for x in (ow.get("list") or []) if isinstance(x, dict)][:6]):
            u = uid_ok(o.get("uid"))
            keep.add(f"owners.{u}.")
            conn.execute("INSERT INTO cred_owners (submission_id, seq, uid, name, title, pct, birth_city, birth_state, birth_country, "
                         "home_city, home_state, home_zip) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                         (sid, i + 1, u, s(o.get("name"), 120), s(o.get("title"), 120), s(o.get("pct"), 6), s(o.get("birth_city"), 100),
                          s(o.get("birth_state"), 60), s(o.get("birth_country"), 60), s(o.get("home_city"), 100), st2(o.get("home_state")),
                          s(o.get("home_zip"), 10)))
        conn.execute("DELETE FROM cred_locations WHERE submission_id = ?", (sid,))
        for i, l in enumerate([x for x in (a.get("locations") or []) if isinstance(x, dict)][:4]):
            conn.execute("INSERT INTO cred_locations (submission_id, seq, name, street1, street2, city, state, zip, county, phone, landlord, "
                         "lease_start, lease_end, group_npi) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (sid, i + 1, s(l.get("name"), 200), s(l.get("street1"), 200), s(l.get("street2"), 200), s(l.get("city"), 100),
                          st2(l.get("state")), s(l.get("zip"), 10), s(l.get("county"), 80), norm_phone(l.get("phone")),
                          s(l.get("landlord"), 200), dstr(l.get("lease_start")), dstr(l.get("lease_end")), norm_npi(l.get("group_npi"))))
        hours = D(pr, "hours")
        conn.execute("DELETE FROM cred_hours WHERE submission_id = ?", (sid,))
        for d in DAYS:
            h = D(hours, d)
            conn.execute("INSERT INTO cred_hours (submission_id, day, open_time, close_time, closed) VALUES (?,?,?,?,?)",
                         (sid, d, tm(h.get("open")), tm(h.get("close")), 1 if h.get("closed") else 0))
        conn.execute("DELETE FROM cred_providers WHERE submission_id = ?", (sid,))
        for i, p in enumerate([x for x in (pv.get("list") or []) if isinstance(x, dict)][:MAX_PROVIDERS]):
            u = uid_ok(p.get("uid"))
            keep.add(f"providers.{u}.")
            vals = {"first_name": s(p.get("first"), 80), "last_name": s(p.get("last"), 80)}
            for k, col in PROV_COLS.items():
                v = p.get(k)
                vals[col] = (dstr(v) if k in PROV_DATES else ch(PROV_CHOICE[k], v) if k in PROV_CHOICE else norm_npi(v) if k == "npi"
                             else norm_phone(v) if k == "phone" else st2(v) if k in PROV_STATES else s(v, 10) if k == "home_zip"
                             else s(v, 2000 if k in PROV_LONG else 200))
            vals["disclosures_json"] = json.dumps(_disclosures(p.get("disclosures")))
            pid = conn.execute("INSERT INTO cred_providers (submission_id, seq, uid, " + ", ".join(vals) + ") VALUES (?,?,?," +
                               ",".join("?" * len(vals)) + ")", (sid, i + 1, u, *vals.values())).lastrowid
            for j, x in enumerate([x for x in (p.get("licenses") or []) if isinstance(x, dict)][:8]):
                conn.execute("INSERT INTO cred_provider_licenses (provider_id, seq, state, number, license_type, exp) VALUES (?,?,?,?,?,?)",
                             (pid, j + 1, st2(x.get("state")), s(x.get("number"), 40), s(x.get("type"), 60), dstr(x.get("exp"))))
        # drop encrypted values that belong to removed owner/provider rows
        for r in conn.execute("SELECT path FROM cred_secure WHERE submission_id = ? AND (path LIKE 'owners.%' OR path LIKE 'providers.%')",
                              (sid,)).fetchall():
            if not any(r["path"].startswith(k) for k in keep):
                conn.execute("DELETE FROM cred_secure WHERE submission_id = ? AND path = ?", (sid, r["path"]))
        conn.execute("DELETE FROM cred_payers WHERE submission_id = ?", (sid,))
        sel = D(py, "selected")
        seq = 0
        for key, p in list(sel.items())[:120]:
            if not isinstance(p, dict) or not re.fullmatch(r"[A-Za-z0-9:_.-]{1,40}", str(key)):
                continue
            seq += 1
            name, grp = s(p.get("name"), 200) or str(key), s(p.get("group"), 60)
            conn.execute("INSERT INTO cred_payers (submission_id, seq, payer_key, payer_name, payer_group, program, states, stedi_payer_id, in_network) "
                         "VALUES (?,?,?,?,?,?,?,?,?)", (sid, seq, str(key), name, grp, taskgen.classify(name, grp),
                                                        ",".join(st2(x) for x in (p.get("states") or [])[:20] if st2(x)),
                                                        s(p.get("stedi_payer_id"), 20), ch("payer.in_network", p.get("in_network"))))
        typed = _split_lines(cols["payers_other"]) + [f"{x} (workers' comp)" for x in _split_lines(cols["workers_comp_text"])]
        for j, name in enumerate(typed):
            seq += 1
            grp = "Workers' compensation" if name.endswith("(workers' comp)") else "Other (typed)"
            conn.execute("INSERT OR IGNORE INTO cred_payers (submission_id, seq, payer_key, payer_name, payer_group, program, in_network) "
                         "VALUES (?,?,?,?,?,?,?)", (sid, seq, f"other:{j + 1}", name[:200], grp, taskgen.classify(name, grp), "unsure"))
    return {"leaf_count": len(nonempty_leaves(a)), "removed": len(removed), "history_id": hid}


def _split_lines(text: str) -> list[str]:
    out, seen = [], set()
    for p in re.split(r"[\n;,]+", text or ""):
        p = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", p).strip()
        if p and not is_na(p) and p.lower() not in seen:
            seen.add(p.lower())
            out.append(p)
    return out[:40]


def _human_path(sub_id: int, path: str) -> str:
    m = re.fullmatch(r"(owners|providers)\.([a-z0-9]+)\.(\w+)", path)
    if not m:
        return path
    tbl = "cred_owners" if m.group(1) == "owners" else "cred_providers"
    r = db.one(f"SELECT seq FROM {tbl} WHERE submission_id = ? AND uid = ?", (sub_id, m.group(2)))
    return f"{m.group(1)}.{(r['seq'] - 1) if r else '?'}.{m.group(3)}"


def evaluate(sub_id: int, extra_errors: dict | None = None) -> dict:
    a, r = load_answers(sub_id)
    ups, sec = upload_counts(sub_id), set(secure_map(sub_id))
    errs = validate(a, ups, sec, today_local())
    it = intake.by_host(sub_id)
    if it:   # unified intake: identity + only the products sold on the deal
        errs = intake.unified_errors(it, intake.enrich_answers(it, a), errs, ups, "business.tin" in sec, today_local())
        if baa.enabled() and baa.required() and not baa.current(it["id"]):
            errs["baa.signed"] = "Please review and sign the Business Associate Agreement."
        if it.get("sold_credentialing") and projects.flow_v2(it):
            from . import milestone
            ps = milestone.payer_status(it, a, recap_public(sub_id))
            if ps["over"]:
                errs["payers.selected"] = _payer_cap_msg(ps["selected"], ps["cap"])
    if extra_errors:
        errs.update(extra_errors)
    if it:
        b = intake.blank_unified(it, blank_like(a))
        total = len(intake.unified_errors(dict(it, rcm_submission_id=None), b, validate(b, {}, set(), today_local()), {}, False,
                                          today_local())) or 1
    else:
        total = len(validate(blank_like(a), {}, set(), today_local())) or 1
    pct = max(0, min(100, round(100 * (1 - len(errs) / max(total, len(errs)))))) if r["status"] in EDITABLE else 100
    db.execute("UPDATE cred_submissions SET completeness_pct = ? WHERE id = ?", (pct, sub_id))
    by_step: dict[int, list[str]] = defaultdict(list)
    for k in errs:
        by_step[intake.step_of(k, it) if it else step_of(k)].append(k)
    return {"errors": errs, "errors_by_step": by_step, "completeness_pct": pct}



def skipped_steps_of(row: dict) -> list[int]:
    try:
        xs = json.loads(row.get("skipped_steps_json") or "[]")
        return sorted({int(x) for x in xs if str(x).lstrip("-").isdigit()})
    except (TypeError, ValueError, json.JSONDecodeError):
        return []


def mark_step_skipped(sub_id: int, step: int | None) -> None:
    if step is None:
        return
    row = _row(sub_id)
    xs = skipped_steps_of(row or {})
    if step not in xs:
        xs.append(int(step))
        db.execute("UPDATE cred_submissions SET skipped_steps_json = ? WHERE id = ?", (json.dumps(sorted(set(xs))), sub_id))


def still_needed_items(sub_id: int, ev: dict | None = None) -> list[dict]:
    """Current required-field gaps, with step titles. Used by the customer review, progress, and admin follow-up list."""
    ev = ev or evaluate(sub_id)
    it = intake.by_host(sub_id)
    titles = {sid: title for sid, (_phase, title) in intake.SECTIONS.items()}
    items = []
    for path, msg in (ev.get("errors") or {}).items():
        step = intake.step_of(path, it) if it else step_of(path)
        items.append({"path": path, "message": msg, "step": step, "step_title": titles.get(step) or f"Section {step}"})
    items.sort(key=lambda x: (x["step"], x["path"]))
    return items


def followups_of(row: dict) -> list[dict]:
    try:
        xs = json.loads(row.get("followups_json") or "[]")
        return xs if isinstance(xs, list) else []
    except (TypeError, ValueError, json.JSONDecodeError):
        return []


def intake_link(request: Request, token: str) -> str:
    return f"{request.url.scheme}://{request.headers.get('host', request.url.netloc)}/intake/f/{token}"


def blank_like(a: dict) -> dict:
    keep = {"count", "location_count", "kind", "dba_yn", "license", "npi_status", "mode", "mailing_same", "remit_mode", "clia", "gl",
            "wc", "caqh_status", "caqh_access", "dea_yn", "board", "uid", "ein_registered", "roster", "hours_same_all", "cds_yn",
            "covering_yn", "practice_locations"}

    def walk(v, key=""):
        if isinstance(v, dict):
            return {k: (x if k in keep else walk(x, k)) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        return "" if isinstance(v, str) else v
    b = walk(a)
    b.setdefault("practice", {})["hours"] = {}
    return b


def uploads_public(sub_id: int) -> list[dict]:
    return [{"id": u["id"], "kind": u["kind"], "ref": u["ref"], "name": u["original_name"], "size": u["size_bytes"], "uploaded_at": u["uploaded_at"]}
            for u in db.all("SELECT * FROM cred_uploads WHERE submission_id = ? ORDER BY id", (sub_id,))]


def public_state(row: dict, request: Request, extra_errors: dict | None = None) -> dict:
    a, r = load_answers(row["id"])
    ev = evaluate(row["id"], extra_errors)
    it = intake.by_host(row["id"])
    if it:
        a = intake.enrich_answers(it, a)
    return {"status": r["status"], "current_step": r["current_step"], "answers": a, "masks": secure_map(row["id"]),
            "skipped_steps": skipped_steps_of(r), "still_needed": still_needed_items(row["id"], ev),
            "followups": followups_of(r),
            "intake": intake.public(it) if it else None, "baa": baa_state(it),
            "uploads": uploads_public(row["id"]),
            "resume_link": intake_link(request, r["token"]) if it else f"{base_url(request)}/f/{r['token']}",
            "expires_at": r["expires_at"], "submitted_at": r["submitted_at"], "edit_count": r["edit_count"],
            "invited_practice": r["invited_practice"] or "", "invited_contact_name": r["invited_contact_name"] or "",
            "clarifications": clarifications(row["id"], customer_only=True), "matched_records": matched_records_for(row["id"]),
            "matched_locations": matched_locations_for(row["id"]), "recap": recap_public(row["id"]),
            "payments": payments_public(row["id"]), "lookups": {"usps": lookups.usps_enabled()},
            "milestone": _milestone_public(row["id"], it, a), "project": projects.customer_view(it) if it else None, **ev}


def matched_records_for(sub_id: int) -> list[dict]:
    """Public-record matches (usually organization NPIs) for the page-one selector."""
    return mrec.collect_records(db.all(
        "SELECT qkey, topic, question, context, records_json FROM cred_clarifications "
        "WHERE submission_id = ? AND audience = 'customer' ORDER BY seq, id", (sub_id,)))


def save_matched_records_selected(sub_id: int, raw: Any) -> list[str]:
    """Persist the customer's multi-select and mirror it onto the replaced clarification answer(s)."""
    records = matched_records_for(sub_id)
    selected = mrec.normalize_selected(raw, {r["npi"] for r in records})
    prev = mrec.parse_selected((db.one("SELECT matched_records_selected FROM cred_submissions WHERE id = ?", (sub_id,)) or {}).get("matched_records_selected"))
    db.execute("UPDATE cred_submissions SET matched_records_selected = ?, updated_at = ? WHERE id = ?",
               (json.dumps(selected), iso(now()), sub_id))
    if selected == prev:
        return selected
    text = mrec.format_selected(selected, records)
    for q in db.all("SELECT id, qkey, topic, question, context, records_json, audience, status FROM cred_clarifications "
                    "WHERE submission_id = ? AND audience = 'customer' AND status IN ('open','answered')", (sub_id,)):
        if not (mrec.is_record_clarification(q) and mrec.records_from_clarification(q)):
            continue
        db.execute("UPDATE cred_clarifications SET answer = ?, status = ?, answered_at = ? WHERE id = ?",
                   (text or None, "answered" if text else "open", iso(now()) if text else None, q["id"]))
    return selected


def matched_locations_for(sub_id: int) -> list[dict]:
    """Known practice locations for the page-one location choices (location question + matched records, de-duplicated)."""
    rows = db.all("SELECT qkey, topic, question, context, records_json, locations_json FROM cred_clarifications "
                  "WHERE submission_id = ? AND audience = 'customer' ORDER BY seq, id", (sub_id,))
    return mrec.collect_locations(rows, matched_records_for(sub_id))


def save_practice_locations(sub_id: int, raw_selected: Any, raw_other: Any) -> dict:
    """Persist the customer's location choices (+ 'other' free text) and mirror them onto the location question's answer."""
    locs = matched_locations_for(sub_id)
    cur = db.one("SELECT practice_locations_selected, practice_locations_other FROM cred_submissions WHERE id = ?", (sub_id,)) or {}
    sel = mrec.normalize_location_selected(raw_selected if raw_selected is not None else cur.get("practice_locations_selected"), {l["id"] for l in locs})
    other = s(raw_other if raw_other is not None else cur.get("practice_locations_other"), 1000)
    if mrec.OTHER not in sel and other:
        sel.append(mrec.OTHER)                       # typing an address counts as choosing "Other"
    if mrec.OTHER not in sel:
        other = ""
    db.execute("UPDATE cred_submissions SET practice_locations_selected = ?, practice_locations_other = ?, updated_at = ? WHERE id = ?",
               (json.dumps(sel), other or None, iso(now()), sub_id))
    text = mrec.format_locations_selected(sel, other, locs) if (sel or other) else ""
    for q in db.all("SELECT id, qkey, topic, question, locations_json, audience, status, answer FROM cred_clarifications "
                    "WHERE submission_id = ? AND audience = 'customer' AND status IN ('open','answered')", (sub_id,)):
        if not (mrec.is_location_clarification(q) and mrec.locations_from_clarification(q)):
            continue
        if (q.get("answer") or "") == text:
            continue
        db.execute("UPDATE cred_clarifications SET answer = ?, status = ?, answered_at = ? WHERE id = ?",
                   (text or None, "answered" if text else "open", iso(now()) if text else None, q["id"]))
    return {"selected": sel, "other": other}


def clarifications(sub_id: int, customer_only: bool = False) -> list[dict]:
    """Questions to confirm (from the Pending CW onboarding match). Customer view hides internal items and dismissed ones."""
    q = "SELECT id, seq, qkey, topic, question, context, audience, status, answer, answered_at, source, created_at, records_json, locations_json FROM cred_clarifications WHERE submission_id = ?"
    if customer_only:
        q += " AND audience = 'customer' AND status IN ('open', 'answered')"
    rows = db.all(q + " ORDER BY seq, id", (sub_id,))
    if customer_only:
        out = []
        for r in rows:
            item = {k: r[k] for k in ("id", "topic", "question", "context", "status", "answer")}
            if mrec.is_record_clarification(r) and mrec.records_from_clarification(r):
                item["input"] = "records"
            elif mrec.is_location_clarification(r) and mrec.locations_from_clarification(r):
                item["input"] = "locations"
            out.append(item)
        return out
    return rows


def upsert_clarifications(sub_id: int, items: Any) -> int:
    """Insert new questions (keyed by qkey). Never overwrites a question the customer already answered. Returns rows added."""
    if not isinstance(items, list):
        return 0
    added = 0
    base = (db.one("SELECT COALESCE(MAX(seq), 0) AS m FROM cred_clarifications WHERE submission_id = ?", (sub_id,)) or {}).get("m") or 0
    for i, it in enumerate(items[:40]):
        if not isinstance(it, dict):
            continue
        qkey = re.sub(r"[^A-Za-z0-9:_.-]", "", str(it.get("key") or it.get("qkey") or ""))[:80]
        question = s(it.get("question"), 600)
        if not qkey or not question:
            continue
        aud = "internal" if it.get("audience") == "internal" else "customer"
        recs = it.get("records") if isinstance(it.get("records"), list) else it.get("options")
        rec_json = json.dumps(mrec.normalize_record_list(recs)) if isinstance(recs, list) and recs else None
        loc_json = json.dumps(mrec.normalize_location_list(it.get("locations"))) if isinstance(it.get("locations"), list) and it.get("locations") else None
        ex = db.one("SELECT id, status, answer, question, context, records_json, locations_json FROM cred_clarifications WHERE submission_id = ? AND qkey = ?", (sub_id, qkey))
        if ex:
            # Never touches the customer's answer. Unanswered questions take the latest wording/context; structured choices fill in when missing.
            if ex.get("status") == "open" and not ex.get("answer") and (ex.get("question") != question or (ex.get("context") or "") != s(it.get("context"), 600)):
                db.execute("UPDATE cred_clarifications SET question = ?, context = ? WHERE id = ?", (question, s(it.get("context"), 600), ex["id"]))
            unanswered = ex.get("status") == "open" and not ex.get("answer")
            if rec_json and (not ex.get("records_json") or (unanswered and ex.get("records_json") != rec_json)):
                db.execute("UPDATE cred_clarifications SET records_json = ? WHERE id = ?", (rec_json, ex["id"]))
            if loc_json and (not ex.get("locations_json") or (unanswered and ex.get("locations_json") != loc_json)):
                db.execute("UPDATE cred_clarifications SET locations_json = ? WHERE id = ?", (loc_json, ex["id"]))
            continue
        db.execute("INSERT INTO cred_clarifications (submission_id, seq, qkey, topic, question, context, audience, status, source, created_at, records_json, locations_json) "
                   "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (sub_id, base + i + 1, qkey, s(it.get("topic"), 80), question, s(it.get("context"), 600),
                                                     aud, "open", s(it.get("source"), 80) or "pending_cw", iso(now()), rec_json, loc_json))
        added += 1
    if added:
        audit(sub_id, "sync", "clarifications_added", str(added))
    return added


# --------------------------------------------------------------------------- pages
def _page(name: str) -> FileResponse:
    return FileResponse(os.path.join(STATIC, name), media_type="text/html")


@app.get("/")
def home(request: Request):
    limit(request, "page")
    return _page("home.html")


@app.get("/f/{token}")
def wizard_page(request: Request, token: str):
    limit(request, "page")
    if TOKEN_RE.match(token or ""):
        r = db.one("SELECT id FROM cred_submissions WHERE token = ?", (token,))
        if r and intake.by_host(r["id"]):
            return RedirectResponse(f"/intake/f/{token}", status_code=307)
    return _page("wizard.html")


@app.get("/admin")
def admin_page(request: Request):
    limit(request, "page")
    return _page("admin.html")


@app.get("/admin/projects")
def admin_projects_page(request: Request):
    """Staff-only Projects grid (the page itself holds no data; every API call needs the admin session)."""
    limit(request, "page")
    return _page("projects.html")


@app.get("/robots.txt", response_class=PlainTextResponse)
def robots():
    return "User-agent: *\nDisallow: /\n"


@app.get("/healthz")
def healthz():
    return {"ok": True, "store": "sqlite", "encryption": bool(FERNET), "stripe": billing.stripe_mode()}


@app.get("/api/lists")
def lists(request: Request):
    limit(request, "wizard")
    return {"states": STATES, "state_names": STATE_NAMES, "specialties": SPECIALTIES, "ehrs": EHRS, "credentials": CREDENTIALS,
            "choices": CHOICES, "labels": LABELS, "upload_kinds": UPLOAD_KINDS, "allowed_ext": sorted(UPLOAD_EXT),
            "max_upload_mb": MAX_UPLOAD // (1024 * 1024), "max_providers": MAX_PROVIDERS,
            "disclosures": [{"key": k, "q": q} for k, q in DISCLOSURES],
            "templates": [{"file": "bank_letter_template_eft.docx", "label": "Bank letter template (EFT / direct deposit)"},
                          {"file": "bank_letter_template_account_verification.docx", "label": "Bank account verification letter template"},
                          {"file": "provider_roster_template.xlsx", "label": "Provider roster template (16+ providers)"}],
            "irs": {"w9": "https://www.irs.gov/pub/irs-pdf/fw9.pdf",
                    "cp575": "https://www.irs.gov/businesses/small-businesses-self-employed/lost-or-misplaced-your-ein",
                    "ein_apply": "https://www.irs.gov/businesses/small-businesses-self-employed/apply-for-an-employer-identification-number-ein-online"}}


def new_submission(source: str, practice: str = "", contact: str = "", email: str = "", created_by: str = "", is_test: bool = False) -> dict:
    token = secrets.token_urlsafe(32)
    t = now()
    sid = db.execute(
        "INSERT INTO cred_submissions (token, source, invited_practice, invited_contact_name, invited_contact_email, created_by, "
        "is_test, created_at, updated_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (token, source, practice, contact, email, created_by, 1 if is_test else 0, iso(t), iso(t), iso(t + dt.timedelta(days=LINK_DAYS))))
    audit(sid, "sync" if source == "closed_won" else ("admin" if source == "invite" else "customer"), "created", source)
    return {"id": sid, "token": token}


def _row(sub_id: int) -> dict:
    return db.one("SELECT * FROM cred_submissions WHERE id = ?", (sub_id,))


# --------------------------------------------------------------------------- customer API
@app.post("/api/start")
def start(request: Request):
    limit(request, "start")
    sub = new_submission("self")
    return {"token": sub["token"], "link": f"{base_url(request)}/f/{sub['token']}"}


@app.get("/api/f/{token}")
def get_form(request: Request, token: str):
    limit(request, "wizard")
    row = sub_by_token(request, token)
    if not row["opened_at"]:
        db.execute("UPDATE cred_submissions SET opened_at = ? WHERE id = ?", (iso(now()), row["id"]))
        audit(row["id"], "customer", "opened")
    return public_state(row, request)


def _need_editable(row: dict) -> None:
    if row["status"] not in EDITABLE:
        raise HTTPException(409, "This form was submitted. Use \u201cEdit my answers\u201d to make changes.")


@app.put("/api/f/{token}/answers")
async def put_answers(request: Request, token: str):
    limit(request, "wizard")
    row = sub_by_token(request, token)
    _need_editable(row)
    body = await _json(request)
    a = body.get("answers") if isinstance(body.get("answers"), dict) else {}
    st = body.get("step")
    it = intake.by_host(row["id"])
    step = st if isinstance(st, int) and (st in intake.VALID_STEPS if it else 0 <= st <= 8) else None
    cap_msg = _payer_cap_guard(row["id"], it, a)
    save_answers_db(row, a, step, actor="customer")
    if body.get("skip") is True:
        mark_step_skipped(row["id"], step if step is not None else row.get("current_step"))
    if "matched_records_selected" in a:
        save_matched_records_selected(row["id"], a.get("matched_records_selected"))
    if "practice_locations_selected" in a or "practice_locations_other" in a:
        save_practice_locations(row["id"], a.get("practice_locations_selected"), a.get("practice_locations_other"))
    sens = body.get("sensitive") if isinstance(body.get("sensitive"), dict) else {}
    rejected = save_secure(_row(row["id"]), sens, today_local()) if sens else []
    extra = {"payers.selected": cap_msg} if cap_msg else {}
    msgs = {"tin": "TIN / EIN should be 9 digits, like 12-3456789.", "ssn": "That SSN doesn't look valid (9 digits).",
            "dob": "Enter a valid date of birth (age 18 to 100).", "routing": "Routing numbers are 9 digits and must pass the ABA check.",
            "account": "Account numbers are 4 to 17 digits.", "home_street": "Enter the street address."}
    for p in rejected:
        k = secure_kind(p)
        m = re.fullmatch(r"(owners|providers)\.([a-z0-9]+)\.(\w+)", p)
        key = p
        if m:
            idx = next((i for i, x in enumerate((a.get(m.group(1)) or {}).get("list") or []) if isinstance(x, dict) and x.get("uid") == m.group(2)), None)
            key = f"{m.group(1)}.list.{idx}.{m.group(3)}" if idx is not None else p
        extra[key] = msgs.get(k or "", "Please check this value.")
    if it and a:
        intake_after_save(it, a, sens, rejected)
    out = public_state(_row(row["id"]), request, extra or None)
    out["sens_rejected"] = rejected
    return out


def _payer_cap(sub_id: int) -> int | None:
    cap = (recap_public(sub_id) or {}).get("payer_count")
    return int(cap) if isinstance(cap, (int, float)) and cap > 0 else None


def _payer_cap_msg(n: int, cap: int) -> str:
    return (f"You've selected {n} of the {cap} payers in your agreement. Remove {n - cap} to continue, or contact your "
            f"Account Executive to add more payers to your agreement.")


def _payer_cap_guard(sub_id: int, it: dict | None, a: dict) -> str | None:
    """Onboarding v2 step 3: never let a save grow the payer selection past the number purchased in the signed agreement.
    Additions past the cap are dropped (existing selections are never removed by the server)."""
    if not it or not it.get("sold_credentialing") or not projects.flow_v2(it):
        return None
    py = a.get("payers")
    if not isinstance(py, dict) or not isinstance(py.get("selected"), dict):
        return None
    cap = _payer_cap(sub_id)
    new = py["selected"]
    if not cap or len(new) <= cap:
        return None
    old_a, _ = load_answers(sub_id)
    old = ((old_a.get("payers") or {}).get("selected") or {}) if isinstance(old_a.get("payers"), dict) else {}
    if len(new) <= len(old):
        return None                                     # trimming an older over-cap selection is always allowed
    keep = {k: v for k, v in new.items() if k in old}
    for k, v in new.items():
        if len(keep) >= cap:
            break
        keep.setdefault(k, v)
    py["selected"] = keep
    return _payer_cap_msg(len(new), cap)


def intake_after_save(it: dict, a: dict, sens: dict, rejected: list[str]) -> None:
    """Unified intake: consulting answers, RCM write-through (identity from Section 1 + RCM-only answers), customer identity."""
    intake.save_consulting(it, a)
    la, _ = load_answers(it["host_submission_id"])
    la["rcm"] = a["rcm"] if isinstance(a.get("rcm"), dict) else intake.rcm_part_from(intake.rcm_answers(it))
    tin_raw = None
    if isinstance(sens.get("business.tin"), str) and "business.tin" not in rejected:
        tin_raw = sens["business.tin"]
    elif it.get("rcm_submission_id") and not intake.rcm_tin_on_file(it):
        tin_raw = _secure_plain(it["host_submission_id"], "business.tin")
    intake.save_rcm(it, la, tin_raw)
    intake.save_identity(it, la)


def _secure_plain(sub_id: int, path: str) -> str | None:
    """Decrypts one stored value in-process (never logged or returned to a client)."""
    r = db.one("SELECT value_enc FROM cred_secure WHERE submission_id = ? AND path = ?", (sub_id, path))
    return dec(r["value_enc"]) if r else None


def _flatten(v: Any, p: str = "") -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(v, dict):
        for k, x in v.items():
            out.update(_flatten(x, f"{p}.{k}" if p else str(k)))
    elif isinstance(v, list):
        for i, x in enumerate(v):
            out.update(_flatten(x, f"{p}.{i}"))
    elif v not in (None, "", False):
        out[p] = str(v)
    return out


def _record_changes(row: dict, new_a: dict) -> int:
    """Diffs the answers at the previous submit against the resubmitted answers (sensitive values are logged separately, valueless)."""
    old = _flatten(json.loads(row["snapshot_json"] or "{}"))
    new = _flatten(new_a)
    t = iso(now())
    n = 0
    with db.tx() as conn:
        for k in sorted(set(old) | set(new)):
            if k.endswith(".uid") or old.get(k) == new.get(k):
                continue
            chg = "added" if k not in old else "removed" if k not in new else "changed"
            conn.execute("INSERT INTO cred_changes (submission_id, edit_no, at, actor, path, change, old_value, new_value) VALUES (?,?,?,?,?,?,?,?)",
                         (row["id"], row["edit_count"], t, "customer", k[:200], chg, (old.get(k) or "")[:500] or None, (new.get(k) or "")[:500] or None))
            n += 1
    return n


@app.post("/api/f/{token}/submit")
async def submit(request: Request, token: str, background: BackgroundTasks):
    limit(request, "wizard")
    row = sub_by_token(request, token)
    _need_editable(row)
    ev = evaluate(row["id"])
    errs = ev["errors"] or {}
    # A required unsigned BAA still blocks submit; other outstanding required fields are recorded as follow-ups.
    if "baa.signed" in errs:
        return JSONResponse(status_code=422, content={"detail": "Please review and sign the Business Associate Agreement before you submit.", **ev})
    followups = still_needed_items(row["id"], ev)
    a, _ = load_answers(row["id"])
    t = iso(now())
    resubmit = row["status"] == "editing"
    nchg = _record_changes(row, a) if resubmit else 0
    pct = ev["completeness_pct"] if followups else 100
    db.execute("UPDATE cred_submissions SET status = 'submitted', submitted_at = ?, first_submitted_at = COALESCE(first_submitted_at, ?), "
               "updated_at = ?, completeness_pct = ?, snapshot_json = ?, followups_json = ? WHERE id = ?",
               (t, t, t, pct, json.dumps(a), json.dumps(followups), row["id"]))
    note = f"edit {row['edit_count']}: {nchg} change(s)" if resubmit else ""
    if followups:
        note = (note + "; " if note else "") + f"{len(followups)} follow-up(s)"
    audit(row["id"], "customer", "resubmitted" if resubmit else "submitted", note)
    it = intake.by_host(row["id"])
    n = 0
    if not it or intake.cred_sold(it):
        n = regenerate_tasks(row["id"], "system")
        background.add_task(run_npi_checks_sync, row["id"])
    if it:
        n += intake_submit(it, background)
    out = public_state(_row(row["id"]), request)
    out["tasks_generated"] = n
    out["changes_recorded"] = nchg
    return out


def intake_submit(it: dict, background: BackgroundTasks | None = None) -> int:
    """Marks the deal's RCM record submitted (tasks from the merged answers), the phases data-complete and identity verified."""
    n = 0
    if it.get("rcm_submission_id"):
        R = intake._rcm()
        r = R.db.one("SELECT * FROM rcm_submissions WHERE id = ?", (it["rcm_submission_id"],))
        if r and r["status"] in ("draft", "editing"):
            t = iso(now())
            R.db.execute("UPDATE rcm_submissions SET status = 'submitted', submitted_at = COALESCE(submitted_at, ?), updated_at = ?, "
                         "completeness_pct = 100 WHERE id = ?", (t, t, r["id"]))
            R.audit(r["id"], "customer", "submitted", "via unified intake")
            n += R.regenerate_tasks(r["id"], "system")
            if background is not None:
                background.add_task(R.run_npi_checks_sync, r["id"])
    a, _ = load_answers(it["host_submission_id"])
    intake.save_identity(it, a, verified=True)
    db.execute("UPDATE intake_deals SET identity_verified_at = COALESCE(identity_verified_at, ?) WHERE id = ?", (iso(now()), it["id"]))
    intake.mark_submitted(it)
    audit(it["host_submission_id"], "customer", "intake_submitted", "products: " + ",".join(intake.products(it)))
    return n


@app.post("/api/f/{token}/edit")
def start_edit(request: Request, token: str):
    """PPS 'EDIT' flow: reopens a submitted form for the customer with the same link. Every change is recorded on resubmit."""
    limit(request, "wizard")
    row = sub_by_token(request, token)
    if row["status"] not in ("submitted", "verified"):
        raise HTTPException(409, "This form is already open for changes.")
    t = now()
    db.execute("UPDATE cred_submissions SET status = 'editing', edit_count = edit_count + 1, expires_at = ?, updated_at = ? WHERE id = ?",
               (iso(t + dt.timedelta(days=LINK_DAYS)), iso(t), row["id"]))
    audit(row["id"], "customer", "edit_started", f"edit {row['edit_count'] + 1}")
    it = intake.by_host(row["id"])
    if it:
        db.execute("UPDATE intake_deals SET status = 'editing', updated_at = ? WHERE id = ?", (iso(t), it["id"]))
        if it.get("rcm_submission_id"):
            R = intake._rcm()
            R.db.execute("UPDATE rcm_submissions SET status = 'draft', updated_at = ? WHERE id = ? AND status = 'submitted'",
                         (iso(t), it["rcm_submission_id"]))
    return public_state(_row(row["id"]), request)


@app.put("/api/f/{token}/clarifications")
async def put_clarifications(request: Request, token: str):
    """Customer answers to the 'please confirm' questions. Works in any status except cancelled. Values are never logged."""
    limit(request, "wizard")
    row = sub_by_token(request, token)
    if row["status"] == "cancelled":
        raise HTTPException(409, "This form is closed.")
    b = await _json(request, 60_000)
    ans = b.get("answers") if isinstance(b.get("answers"), dict) else {}
    n = 0
    for k, v in list(ans.items())[:40]:
        try:
            cid = int(k)
        except (TypeError, ValueError):
            continue
        c = db.one("SELECT id FROM cred_clarifications WHERE id = ? AND submission_id = ? AND audience = 'customer' AND status IN ('open','answered')",
                   (cid, row["id"]))
        if not c:
            continue
        text = s(v, 1000)
        db.execute("UPDATE cred_clarifications SET answer = ?, status = ?, answered_at = ? WHERE id = ?",
                   (text or None, "answered" if text else "open", iso(now()) if text else None, cid))
        n += 1
    if n:
        audit(row["id"], "customer", "clarifications_answered", str(n))
    return public_state(_row(row["id"]), request)


def _sniff_ok(ext: str, head: bytes) -> bool:
    if ext == ".pdf":
        return head.startswith(b"%PDF")
    if ext == ".png":
        return head.startswith(b"\x89PNG")
    if ext in (".jpg", ".jpeg"):
        return head.startswith(b"\xff\xd8")
    if ext == ".heic":
        return head[4:8] == b"ftyp"
    if ext in (".xlsx", ".docx"):
        return head.startswith(b"PK")
    if ext in (".xls", ".doc"):
        return head.startswith(b"\xd0\xcf\x11\xe0")
    if ext in (".csv", ".txt"):
        try:
            head.decode("utf-8")
            return b"\x00" not in head
        except UnicodeDecodeError:
            return False
    return False


def _valid_ref(row: dict, kind: str, ref: str) -> str:
    need = REF_KINDS.get(kind)
    if not need:
        return ""
    if need == "loc":
        if not re.fullmatch(r"[0-3]", ref or ""):
            raise HTTPException(400, "Unknown location.")
        return ref
    if not UID_RE.match(ref or "") or not db.one("SELECT 1 AS x FROM cred_providers WHERE submission_id = ? AND uid = ?", (row["id"], ref)):
        raise HTTPException(400, "Save the provider first, then upload.")
    return ref


@app.post("/api/f/{token}/uploads")
async def upload(request: Request, token: str, kind: str, file: UploadFile, ref: str = ""):
    limit(request, "upload")
    row = sub_by_token(request, token)
    _need_editable(row)
    if kind not in UPLOAD_KINDS:
        raise HTTPException(400, "Unknown upload type.")
    ref = _valid_ref(row, kind, s(ref, 16))
    orig = os.path.basename(file.filename or "file")[:120]
    ext = os.path.splitext(orig)[1].lower()
    if ext not in UPLOAD_EXT:
        raise HTTPException(400, "Please upload a PDF, image, Word, Excel, CSV or text file.")
    data = await file.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "That file is larger than 10 MB.")
    if not data or not _sniff_ok(ext, data[:16]):
        raise HTTPException(400, "That file doesn't look like a valid " + ext.lstrip(".").upper() + " file.")
    if not FERNET:
        raise HTTPException(500, "Server is missing its encryption key.")
    if kind != "other":  # one file per kind/ref; "other" allows several
        db.execute("DELETE FROM cred_uploads WHERE submission_id = ? AND kind = ? AND ref = ?", (row["id"], kind, ref))
    elif db.one("SELECT COUNT(*) AS n FROM cred_uploads WHERE submission_id = ? AND kind = 'other'", (row["id"],))["n"] >= 10:
        raise HTTPException(400, "Up to 10 other documents.")
    stored = secrets.token_hex(16) + ext
    uid = db.execute("INSERT INTO cred_uploads (submission_id, kind, ref, original_name, stored_name, content_type, size_bytes, sha256, uploaded_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?)", (row["id"], kind, ref, orig, stored, file.content_type or "", len(data),
                                                    hashlib.sha256(data).hexdigest(), iso(now())))
    db.execute("INSERT INTO cred_upload_blobs (upload_id, data_enc) VALUES (?, ?)", (uid, FERNET.encrypt(data)))
    audit(row["id"], "customer", "uploaded", kind + (f":{ref}" if ref else ""))
    if row["status"] == "editing":
        db.execute("INSERT INTO cred_changes (submission_id, edit_no, at, actor, path, change) VALUES (?,?,?,?,?,?)",
                   (row["id"], row["edit_count"], iso(now()), "customer", f"uploads.{kind}" + (f":{ref}" if ref else ""), "file uploaded"))
    return public_state(row, request)


@app.delete("/api/f/{token}/uploads/{upload_id}")
def delete_upload(request: Request, token: str, upload_id: int):
    limit(request, "wizard")
    row = sub_by_token(request, token)
    _need_editable(row)
    u = db.one("SELECT * FROM cred_uploads WHERE id = ? AND submission_id = ?", (upload_id, row["id"]))
    if not u:
        raise HTTPException(404, "File not found.")
    db.execute("DELETE FROM cred_uploads WHERE id = ?", (upload_id,))
    audit(row["id"], "customer", "upload_removed", u["kind"])
    return public_state(row, request)


# --------------------------------------------------------------------------- payers (reuses the CSA-6 / prospect-wizard payer data)
@app.get("/api/f/{token}/payers")
def payers_for_states(request: Request, token: str, states: str = ""):
    limit(request, "wizard")
    sub_by_token(request, token)
    out = []
    for st in [x for x in s(states, 200).upper().split(",") if x in PAYERS["states"]][:12]:
        out.append({"state": st, "name": STATE_NAMES.get(st, st), "groups": PAYERS["states"][st].get("groups", [])})
    return {"states": out, "meta": {k: v for k, v in (PAYERS.get("meta") or {}).items() if k in ("source", "generated_at")}}


@app.post("/api/f/{token}/payer-recommendations")
async def payer_recommendations(request: Request, token: str):
    """Rank the top N payers for the practice's county + specialty from cached public aggregate data (no PHI)."""
    limit(request, "wizard")
    row = sub_by_token(request, token)
    _need_editable(row)
    body = await _json(request)
    a, _ = load_answers(row["id"])
    rc = recap_public(row["id"]) or {}
    n = rc.get("payer_count") or body.get("n") or 10
    try:
        n = int(n)
    except (TypeError, ValueError):
        n = 10
    st = (((a.get("locations") or [{}]) or [{}])[0] or {}).get("state") or ""
    res = payer_recs.analyze(a, n, state_catalog=PAYERS["states"].get(str(st).upper()[:2]), payer_index=PAYER_INDEX,
                             county_from_zip=lookups.zip_lookup)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "Could not analyze payers for this location.")
    save_answers_db(row, {"payers": {"mode": "analyze", "recommendation": res}}, None, actor="customer", allow_large_clear=True,
                    reason="payer_recommendations")
    audit(row["id"], "customer", "payer_recommendations", f"{res['inputs']['county']}, {res['inputs']['state']} · {len(res['results'])}")
    out = public_state(_row(row["id"]), request)
    out["recommendation"] = payer_recs.clean_stored(res)
    return out


@app.get("/api/f/{token}/payer-search")
def payer_search(request: Request, token: str, q: str = ""):
    limit(request, "wizard")
    sub_by_token(request, token)
    ql = s(q, 60).lower()
    if len(ql) < 2:
        return {"results": []}
    res = [x for x in PAYER_INDEX if isinstance(x, list) and len(x) >= 2 and ql in str(x[1]).lower()][:25]
    return {"results": [{"key": x[0], "name": x[1], "stedi_payer_id": x[0], "group": "Added by you",
                         "states": x[2] if len(x) > 2 else []} for x in res]}


@app.get("/api/f/{token}/npi/{npi}")
async def npi_lookup(request: Request, token: str, npi: str):
    """Public NPPES registry lookup to prefill a provider or group (directory data only)."""
    limit(request, "wizard")
    sub_by_token(request, token)
    if not re.fullmatch(r"\d{10}", npi):
        raise HTTPException(400, "NPI must be 10 digits.")
    async with httpx.AsyncClient(timeout=10) as client:
        res, name, etype, tax, extra = await _nppes(client, npi)
    return {"result": res, "name": name, "enumeration_type": etype, "taxonomy": tax, **extra}


@app.get("/api/f/{token}/zip/{zipcode}")
async def zip_lookup(request: Request, token: str, zipcode: str):
    """ZIP -> city, state, county (free public data: zippopotam.us + FCC Area API)."""
    limit(request, "wizard")
    sub_by_token(request, token)
    if not re.fullmatch(r"\d{5}", zipcode or ""):
        raise HTTPException(400, "ZIP must be 5 digits.")
    return await asyncio.to_thread(lookups.zip_lookup, zipcode)


@app.post("/api/f/{token}/address-verify")
async def address_verify(request: Request, token: str):
    """Standardizes a practice / mailing / remittance address and finds its county (USPS API when configured, else US Census).
    Not used for owner home addresses (the home street is encrypted and never leaves the server)."""
    limit(request, "wizard")
    sub_by_token(request, token)
    b = await _json(request, 4000)
    return await asyncio.to_thread(lookups.verify_address, s(b.get("street1"), 120), s(b.get("street2"), 60), s(b.get("city"), 80),
                                   st2(b.get("state")), s(b.get("zip"), 10))


@app.get("/api/f/{token}/npi-search")
async def npi_search(request: Request, token: str, first: str = "", last: str = "", state: str = "", org: str = ""):
    """Find an NPI by provider (or organization) name + state in the public NPPES registry."""
    limit(request, "wizard")
    sub_by_token(request, token)
    return await asyncio.to_thread(lookups.npi_search, first, last, state, org)


async def _nppes(client: httpx.AsyncClient, npi: str) -> tuple[str, str, str, str, dict]:
    try:
        r = await client.get(NPPES_URL, params={"version": "2.1", "number": npi})
        res = (r.json().get("results") or [])
        if not res:
            return "not_found", "", "", "", {}
        x = res[0]
        bi = x.get("basic") or {}
        name = bi.get("organization_name") or " ".join(v for v in (bi.get("first_name"), bi.get("last_name")) if v)
        etype = "NPI-2" if x.get("enumeration_type") == "NPI-2" else "NPI-1"
        tx = next((t for t in (x.get("taxonomies") or []) if t.get("primary")), (x.get("taxonomies") or [{}])[0] if x.get("taxonomies") else {})
        tax = " ".join(v for v in (tx.get("code"), tx.get("desc")) if v)
        loc = next((a for a in (x.get("addresses") or []) if a.get("address_purpose") == "LOCATION"), {})
        mail = next((a for a in (x.get("addresses") or []) if a.get("address_purpose") == "MAILING"), {})
        addr = lambda a: {"street1": lookups.tc(a.get("address_1") or ""), "street2": lookups.tc(a.get("address_2") or ""),
                          "city": lookups.tc(a.get("city") or ""), "state": a.get("state") or "", "zip": (a.get("postal_code") or "")[:5],
                          "phone": a.get("telephone_number") or "", "fax": a.get("fax_number") or ""} if a else {}
        extra = {"first": bi.get("first_name") or "", "last": bi.get("last_name") or "", "credential": (bi.get("credential") or "").replace(".", ""),
                 "taxonomy_code": tx.get("code") or "", "taxonomy_desc": tx.get("desc") or "", "license_state": tx.get("state") or "",
                 "license_number": tx.get("license") or "", "organization_name": bi.get("organization_name") or "",
                 "location": addr(loc), "mailing": addr(mail)}
        return ("found" if bi.get("status", "A") == "A" else "inactive"), name[:150], etype, tax[:150], extra
    except Exception:
        return "error", "", "", "", {}


# --------------------------------------------------------------------------- tasks, enrollment matrix, NPI checks
def npi_summary(sub_id: int) -> str:
    rows = db.all("SELECT * FROM cred_npi_checks WHERE submission_id = ? ORDER BY id", (sub_id,))
    if not rows:
        return ""
    found = sum(1 for r in rows if r["result"] == "found")
    bad = [f"{r['used_for']} {r['result'].replace('_', ' ')}" for r in rows if r["result"] != "found"]
    return f"{found}/{len(rows)} NPIs found active in NPPES" + (f"; check: {', '.join(bad)}" if bad else "")


def scope_of(r: dict) -> dict:
    return {"rec_group": None if r["scope_rec_group"] is None else bool(r["scope_rec_group"]),
            "rec_providers": r["scope_rec_providers"], "providers_expected": r["providers_expected"],
            "payer_target_count": r["payer_target_count"], "excluded_programs": r["excluded_programs"] or "",
            "narrative": r["scope_narrative"] or "", "account_manager": r["account_manager"] or "", "rcm_also_sold": bool(r["rcm_also_sold"])}


def payer_rows(sub_id: int) -> list[dict]:
    return db.all("SELECT payer_key, payer_name, payer_group, program, states, stedi_payer_id, in_network FROM cred_payers "
                  "WHERE submission_id = ? ORDER BY seq", (sub_id,))


def regenerate_tasks(sub_id: int, actor: str) -> int:
    """(Re)builds the task list and enrollment matrix; keeps status, named owner and notes edits by task_code / cell."""
    a, r = load_answers(sub_id)
    if r.get("cred_sold") == "0":     # unified-intake host of a deal without Credentialing: no credentialing tasks
        return 0
    received = dt.datetime.fromisoformat(r["first_submitted_at"] or r["submitted_at"]).astimezone(PT).date() \
        if (r["first_submitted_at"] or r["submitted_at"]) else today_local()
    T, meta, plan = taskgen.generate(a, payer_rows(sub_id), scope_of(r), received, upload_counts(sub_id), npi_summary(sub_id))
    prev = {t["task_code"]: t for t in db.all("SELECT * FROM cred_tasks WHERE submission_id = ?", (sub_id,))}
    prev_e = {(e["payer_key"], e["enrollee"]): e for e in db.all("SELECT * FROM cred_enrollments WHERE submission_id = ?", (sub_id,))}
    t_now = iso(now())
    with db.tx() as conn:
        conn.execute("DELETE FROM cred_tasks WHERE submission_id = ?", (sub_id,))
        for i, t in enumerate(T):
            p = prev.get(t["task_code"]) or {}
            status = p.get("status") if p and p.get("status") != "Not Started" else t["status"]
            if t["task_code"] == "CRED-01" and r["status"] == "verified":
                status = "Complete"
            conn.execute(
                "INSERT INTO cred_tasks (submission_id, task_code, sort, title, phase, milestone, checklist_key, kickoff_ref, owner_role, "
                "named_owner, depends_on, lag_bd, duration_bd, start_date, due_date, status, rule, notes, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (sub_id, t["task_code"], i, t["title"], t["phase"], t["milestone"], t.get("checklist_key"), t.get("kickoff_ref") or "",
                 t["owner_role"], p.get("named_owner"), t["depends_on"], t["lag_bd"], t["duration_bd"], t["start_date"], t["due_date"],
                 status, t["rule"], t["notes"] if not p else (p.get("notes") or t["notes"]), p.get("created_at") or t_now, t_now))
        conn.execute("DELETE FROM cred_enrollments WHERE submission_id = ?", (sub_id,))
        for e in plan:
            p = prev_e.get((e["payer_key"], e["enrollee"])) or {}
            conn.execute("INSERT OR IGNORE INTO cred_enrollments (submission_id, payer_key, payer_name, program, enrollee, enrollee_name, kind, "
                         "status, submitted_date, last_follow_up, effective_date, payer_provider_id, notes, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (sub_id, e["payer_key"], e["payer_name"], e["program"], e["enrollee"], e.get("enrollee_name"), e.get("kind"),
                          p.get("status") or "Not Started", p.get("submitted_date"), p.get("last_follow_up"), p.get("effective_date"),
                          p.get("payer_provider_id"), p.get("notes"), p.get("updated_at") or t_now))
        conn.execute("UPDATE cred_submissions SET opening_risk = ?, earliest_all_effective = ?, earliest_medicare_effective = ? WHERE id = ?",
                     (1 if meta["risk"] else 0, meta["earliest_all_effective"], meta["earliest_medicare_effective"], sub_id))
    audit(sub_id, actor, "tasks_generated", f"{len(T)} tasks, {len(plan)} enrollments; opening risk={meta['risk']}")
    return len(T)


async def run_npi_checks(sub_id: int) -> dict:
    """Looks up every NPI on the form in the public CMS NPPES registry (directory data, not PHI). No eligibility calls."""
    a, _ = load_answers(sub_id)
    targets: list[tuple[str, str]] = []
    if re.fullmatch(r"\d{10}", a["business"].get("type2_npi") or ""):
        targets.append((a["business"]["type2_npi"], "Group (Type 2)"))
    for i, p in enumerate(a["providers"]["list"]):
        if re.fullmatch(r"\d{10}", p.get("npi") or ""):
            targets.append((p["npi"], f"Provider {i + 1}"))
    async with httpx.AsyncClient(timeout=12) as client:
        results = await asyncio.gather(*[_nppes(client, n) for n, _ in targets])
    t = iso(now())
    with db.tx() as conn:
        conn.execute("DELETE FROM cred_npi_checks WHERE submission_id = ?", (sub_id,))
        for (npi, used), (res, name, etype, tax, _x) in zip(targets, results):
            if res == "found" and ((used.startswith("Provider") and etype == "NPI-2") or (used.startswith("Group") and etype == "NPI-1")):
                res = "type_mismatch"
            conn.execute("INSERT INTO cred_npi_checks (submission_id, npi, used_for, result, nppes_name, enumeration_type, taxonomy, checked_at) "
                         "VALUES (?,?,?,?,?,?,?,?)", (sub_id, npi, used, res, name, etype, tax, t))
    audit(sub_id, "system", "npi_checks", f"{len(targets)} NPIs checked")
    summ = npi_summary(sub_id)
    if summ:
        db.execute("UPDATE cred_tasks SET notes = ?, updated_at = ? WHERE submission_id = ? AND task_code = 'CRED-06'", ("NPPES: " + summ, t, sub_id))
    return {"checked": len(targets), "summary": summ}


def run_npi_checks_sync(sub_id: int) -> None:
    try:
        asyncio.run(run_npi_checks(sub_id))
    except Exception:
        audit(sub_id, "system", "npi_checks_failed")


# --------------------------------------------------------------------------- "Info still needed" (PPS Onboarding Notes), Group vs Provider
def _label_for(path: str, a: dict) -> tuple[str, str]:
    """Returns (bucket, who) for an error path: Group, or the provider's name."""
    m = re.match(r"(?:providers\.list\.(\d+)|uploads\.provider_\w+:([a-z0-9]+))", path)
    if m:
        provs = a["providers"]["list"]
        if m.group(1) is not None:
            i = int(m.group(1))
        else:
            i = next((k for k, p in enumerate(provs) if p.get("uid") == m.group(2)), -1)
        return "Provider", taskgen.pname(provs[i], i) if 0 <= i < len(provs) else "Provider"
    return "Group", a["business"].get("legal_name") or "Group"


def info_needed(sub_id: int) -> dict:
    a, r = load_answers(sub_id)
    ev = evaluate(sub_id)
    errs = ev["errors"]
    group, prov = [], defaultdict(list)
    for k, msg in errs.items():
        bucket, who = _label_for(k, a)
        item = next((x for x in still_needed_items(sub_id, ev) if x["path"] == k),
                    {"path": k, "message": msg, "step": None, "step_title": ""})
        (prov[who] if bucket == "Provider" else group).append(item)
    caqh = []
    for i, p in enumerate(a["providers"]["list"]):
        n = taskgen.pname(p, i)
        if p.get("caqh_status") == "none":
            caqh.append(f"{n}: no CAQH profile yet. AM to have the provider create one and grant Continuant Healthcare Solutions access (no login details by email).")
        elif p.get("caqh_status") == "needs_update":
            caqh.append(f"{n}: CAQH profile needs updating/re-attestation (ID {p.get('caqh_id') or '?'}).")
        if p.get("caqh_access") == "N":
            caqh.append(f"{n}: Continuant Healthcare Solutions does not have CAQH access yet; login holder: {p.get('caqh_login_holder') or '?'}. AM to request access.")
    expected = r["providers_expected"]
    got = len(a["providers"]["list"])
    count_note = f"Deal expected {expected} provider(s); the form lists {got}." if expected and expected != got else ""
    return {"group": group, "providers": [{"name": k, "items": v} for k, v in prov.items()], "caqh_note_to_am": caqh,
            "count_note": count_note, "total": len(errs), "items": still_needed_items(sub_id, ev),
            "followups": followups_of(r), "skipped_steps": skipped_steps_of(r)}


# --------------------------------------------------------------------------- admin auth (same approach as RCM Onboarding)
COOKIE = "chs_cred_admin"


def _sign(exp: int) -> str:
    return f"{exp}." + hmac.new(SESSION_SECRET, f"cred-admin:{exp}".encode(), hashlib.sha256).hexdigest()


def require_admin(request: Request) -> None:
    limit(request, "admin")
    if sso.sso_enabled():          # AUTH_MODE=sso (default): Google session only; AUTH_MODE=password restores the legacy cookie below
        if not sso.require_user(request):
            raise HTTPException(401, "Please sign in.")
        return
    cookie = request.cookies.get(COOKIE, "")
    try:
        exp = int(cookie.split(".", 1)[0])
    except ValueError:
        raise HTTPException(401, "Please sign in.")
    if exp < time.time() or not hmac.compare_digest(_sign(exp), cookie):
        raise HTTPException(401, "Please sign in.")


@app.post("/api/admin/login")
async def admin_login(request: Request):
    limit(request, "login")
    if sso.sso_enabled():
        raise HTTPException(410, "Password sign-in is turned off. Use Google sign-in (/auth/google/login).")
    body = await _json(request)
    pw = str(body.get("password") or "")
    if not ADMIN_PASSWORD or not hmac.compare_digest(pw.encode(), ADMIN_PASSWORD.encode()):
        audit(None, "admin", "login_failed")
        raise HTTPException(401, "That password didn't match.")
    exp = int(time.time()) + SESSION_HOURS * 3600
    resp = JSONResponse({"ok": True})
    resp.set_cookie(COOKIE, _sign(exp), max_age=SESSION_HOURS * 3600, httponly=True,
                    secure=request.url.scheme == "https", samesite="strict", path="/")
    audit(None, "admin", "login")
    return resp


@app.post("/api/admin/logout")
def admin_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/")
    resp.delete_cookie(sso.SESSION_COOKIE, path="/")
    return resp


@app.get("/api/admin/me")
def admin_me(request: Request):
    require_admin(request)
    return {"ok": True, "link_days": LINK_DAYS, "task_statuses": TASK_STATUSES, "enrollment_statuses": ENR_STATUSES,
            "email": sso.actor(""), "auth_mode": sso.auth_mode()}


def _sub(sub_id: int) -> dict:
    r = _row(sub_id)
    if not r:
        raise HTTPException(404, "Not found.")
    return r


def summary_row(r: dict, request: Request) -> dict:
    tk = db.all("SELECT status FROM cred_tasks WHERE submission_id = ?", (r["id"],))
    en = db.all("SELECT status FROM cred_enrollments WHERE submission_id = ?", (r["id"],))
    link = db.one("SELECT * FROM cred_customer_links WHERE submission_id = ?", (r["id"],))
    expired = r["status"] in EDITABLE and dt.datetime.fromisoformat(r["expires_at"]) < now()
    return {"id": r["id"], "status": "expired" if expired else r["status"], "practice": r["legal_name"] or r["invited_practice"] or "",
            "contact": r["invited_contact_name"] or r["contact_name"] or "", "source": r["source"], "is_test": bool(r["is_test"]),
            "completeness_pct": r["completeness_pct"], "step": r["current_step"], "edit_count": r["edit_count"],
            "opening_date": r["opening_date"], "opening_risk": bool(r["opening_risk"]), "earliest_all_effective": r["earliest_all_effective"],
            "created_at": r["created_at"], "updated_at": r["updated_at"], "submitted_at": r["submitted_at"],
            "tasks_total": len(tk), "tasks_done": sum(1 for t in tk if t["status"] in ("Complete", "N/A")),
            "enrollments_total": len(en), "enrollments_approved": sum(1 for e in en if e["status"] == "Approved"),
            "customer_link": link, "link": f"{base_url(request)}/f/{r['token']}", **_intake_summary(r, request)}


def _intake_summary(r: dict, request: Request) -> dict:
    it = intake.by_host(r["id"])
    if not it:
        return {"intake": None}
    return {"link": intake_link(request, r["token"]),
            "intake": {"id": it["id"], "products": intake.products(it), "status": it["status"], "rcm_submission_id": it["rcm_submission_id"],
                       "cred_sold": intake.cred_sold(it), "deal_id": it["deal_id"], "baa": baa.status_of(it["id"])}}


def intake_admin(sub_id: int) -> dict | None:
    """Deal & phases view for the admin and the submission export (no tokens, sensitive values never included)."""
    it = intake.by_host(sub_id)
    if not it:
        return None
    rd = None
    if it.get("rcm_submission_id"):
        R = intake._rcm()
        rr = R.db.one("SELECT id, status, completeness_pct, go_live_date, submitted_at, tin_last4 FROM rcm_submissions WHERE id = ?",
                      (it["rcm_submission_id"],))
        if rr:
            rd = {"id": rr["id"], "status": rr["status"], "completeness_pct": rr["completeness_pct"], "go_live_date": rr["go_live_date"],
                  "submitted_at": rr["submitted_at"], "tin_on_file": bool(rr["tin_last4"]),
                  "answers": intake.rcm_part_from(intake.rcm_answers(it)),
                  "tasks": R.db.all("SELECT task_code, title, status, due_date FROM rcm_tasks WHERE submission_id = ? ORDER BY sort", (rr["id"],))}
    try:
        mig = json.loads(it.get("migrated_from") or "null")
    except ValueError:
        mig = None
    return {"id": it["id"], "deal_id": it["deal_id"], "hubspot_deal_id": it["hubspot_deal_id"], "customer_id": it["customer_id"],
            "products": intake.products(it), "products_phrase": intake.products_phrase(intake.products(it)), "status": it["status"],
            "identity_verified_at": it["identity_verified_at"], "submitted_at": it["submitted_at"], "is_test": bool(it["is_test"]),
            "phases": db.all("SELECT phase, seq, status, data_complete_at, milestone, milestone_at FROM intake_phases WHERE intake_id = ? ORDER BY seq",
                             (it["id"],)),
            "sections": intake.sections_public(it), "consulting": intake.consulting_answers(it) if it["sold_consulting"] else None,
            "rcm": rd, "migrated_from": mig, "baa": baa_admin(it), "genesis": genesis.admin_view(it["id"]),
            "milestone": _milestone_public(sub_id, it, intake.enrich_answers(it, load_answers(sub_id)[0]))}


@app.get("/api/admin/submissions")
def admin_list(request: Request):
    require_admin(request)
    return {"submissions": [summary_row(r, request) for r in db.all("SELECT * FROM cred_submissions WHERE status != 'cancelled' ORDER BY id DESC")]}


@app.post("/api/admin/invites")
async def admin_invite(request: Request):
    require_admin(request)
    b = await _json(request)
    sub = new_submission("invite", s(b.get("practice"), 200), s(b.get("contact_name"), 120), s(b.get("contact_email"), 254),
                         s(b.get("created_by"), 120), bool(b.get("is_test")))
    if b.get("practice"):
        save_answers_db(_row(sub["id"]), {"business": {"legal_name": s(b.get("practice"), 200)},
                                          "contact": {"name": s(b.get("contact_name"), 120), "email": s(b.get("contact_email"), 254)}}, None)
    cid = b.get("customer_id")
    if isinstance(cid, int):
        _link(sub["id"], cid, None, None, "chosen at invite")
    return {"id": sub["id"], "link": f"{base_url(request)}/f/{sub['token']}"}


def bundle(sub_id: int, request: Request | None = None) -> dict:
    """Everything the admin view and exports need. Sensitive values appear only as masks."""
    r = _sub(sub_id)
    a, _ = load_answers(sub_id)
    return {"row": r, "answers": a, "masks": secure_map(sub_id), "uploads": uploads_public(sub_id), "scope": scope_of(r),
            "tasks": db.all("SELECT * FROM cred_tasks WHERE submission_id = ? ORDER BY sort", (sub_id,)),
            "enrollments": db.all("SELECT * FROM cred_enrollments WHERE submission_id = ? ORDER BY program, payer_name, enrollee <> 'group', enrollee_name", (sub_id,)),
            "payers": payer_rows(sub_id),
            "npi_checks": db.all("SELECT npi, used_for, result, nppes_name, enumeration_type, taxonomy, checked_at FROM cred_npi_checks WHERE submission_id = ? ORDER BY id", (sub_id,)),
            "notes": db.all("SELECT id, at, initials, note FROM cred_notes WHERE submission_id = ? ORDER BY at DESC, id DESC", (sub_id,)),
            "changes": db.all("SELECT edit_no, at, actor, path, change, old_value, new_value FROM cred_changes WHERE submission_id = ? ORDER BY id DESC LIMIT 400", (sub_id,)),
            "info_needed": info_needed(sub_id), "clarifications": clarifications(sub_id),
            "matched_records": matched_records_for(sub_id), "matched_locations": matched_locations_for(sub_id),
            "billing": billing_admin(sub_id),
            "link": db.one("SELECT * FROM cred_customer_links WHERE submission_id = ?", (sub_id,)),
            "intake": intake_admin(sub_id),
            "audit": db.all("SELECT at, actor, action, detail FROM cred_audit WHERE submission_id = ? ORDER BY id DESC LIMIT 80", (sub_id,))}


@app.get("/api/admin/submissions/{sub_id}")
def admin_detail(request: Request, sub_id: int):
    require_admin(request)
    b = bundle(sub_id, request)
    r = b.pop("row")
    b["summary"] = summary_row(r, request)
    b["labels"] = LABELS
    b["secure_kinds"] = SECURE_KINDS
    b["disclosures"] = [{"key": k, "q": q} for k, q in DISCLOSURES]
    return b


@app.post("/api/admin/submissions/{sub_id}/reveal")
async def admin_reveal(request: Request, sub_id: int):
    """Reveals ONE sensitive value to a signed-in admin. Audit-logged by path only (never the value)."""
    require_admin(request)
    limit(request, "reveal")
    _sub(sub_id)
    b = await _json(request)
    path = s(b.get("path"), 80)
    row = db.one("SELECT kind, value_enc FROM cred_secure WHERE submission_id = ? AND path = ?", (sub_id, path))
    if not row:
        raise HTTPException(404, "No value on file.")
    v = dec(row["value_enc"])
    if v is None:
        raise HTTPException(500, "This value can't be decrypted with the current key.")
    audit(sub_id, "admin", "sensitive_revealed", path)
    if row["kind"] == "tin":
        v = f"{v[:2]}-{v[2:]}"
    elif row["kind"] == "ssn":
        v = f"{v[:3]}-{v[3:5]}-{v[5:]}"
    return {"path": path, "value": v}


@app.get("/api/admin/submissions/{sub_id}/uploads/{upload_id}")
def admin_download(request: Request, sub_id: int, upload_id: int):
    require_admin(request)
    u = db.one("SELECT * FROM cred_uploads WHERE id = ? AND submission_id = ?", (upload_id, sub_id))
    if not u:
        raise HTTPException(404, "Not found.")
    blob = db.one("SELECT data_enc FROM cred_upload_blobs WHERE upload_id = ?", (upload_id,))
    if not blob or not FERNET:
        raise HTTPException(404, "File content not found.")
    try:
        data = FERNET.decrypt(bytes(blob["data_enc"]))
    except InvalidToken:
        raise HTTPException(500, "This file can't be decrypted with the current key.")
    audit(sub_id, "admin", "upload_downloaded", u["kind"])
    safe = re.sub(r'[^A-Za-z0-9._ -]', "_", u["original_name"])
    return Response(data, media_type="application/octet-stream", headers={"Content-Disposition": f'attachment; filename="{safe}"'})


@app.post("/api/admin/submissions/{sub_id}/npi-check")
async def admin_npi(request: Request, sub_id: int):
    require_admin(request)
    _sub(sub_id)
    return await run_npi_checks(sub_id)


@app.post("/api/admin/submissions/{sub_id}/regenerate-tasks")
def admin_regen(request: Request, sub_id: int):
    require_admin(request)
    r = _sub(sub_id)
    if r["status"] == "draft":
        raise HTTPException(409, "Tasks are generated once the form is submitted.")
    return {"tasks": regenerate_tasks(sub_id, "admin")}


@app.post("/api/admin/submissions/{sub_id}/verify")
def admin_verify(request: Request, sub_id: int):
    require_admin(request)
    r = _sub(sub_id)
    if r["status"] != "submitted":
        raise HTTPException(409, "Only a submitted form can be marked verified.")
    t = iso(now())
    db.execute("UPDATE cred_submissions SET status='verified', verified_at=?, verified_by='admin', updated_at=? WHERE id=?", (t, t, sub_id))
    db.execute("UPDATE cred_tasks SET status='Complete', updated_at=? WHERE submission_id=? AND task_code='CRED-01'", (t, sub_id))
    audit(sub_id, "admin", "verified")
    return {"ok": True}


@app.post("/api/admin/submissions/{sub_id}/reopen")
def admin_reopen(request: Request, sub_id: int):
    """Sends a submitted form back to the customer for changes (same link); changes are recorded on resubmit."""
    require_admin(request)
    r = _sub(sub_id)
    t = now()
    if r["status"] in ("submitted", "verified"):
        db.execute("UPDATE cred_submissions SET status='editing', edit_count = edit_count + 1, expires_at=?, updated_at=? WHERE id=?",
                   (iso(t + dt.timedelta(days=LINK_DAYS)), iso(t), sub_id))
    else:
        db.execute("UPDATE cred_submissions SET expires_at=?, updated_at=? WHERE id=?", (iso(t + dt.timedelta(days=LINK_DAYS)), iso(t), sub_id))
    audit(sub_id, "admin", "reopened")
    return {"ok": True}


@app.patch("/api/admin/tasks/{task_id}")
async def admin_task(request: Request, task_id: int):
    require_admin(request)
    t = db.one("SELECT * FROM cred_tasks WHERE id = ?", (task_id,))
    if not t:
        raise HTTPException(404, "Not found.")
    b = await _json(request)
    status = b.get("status", t["status"])
    if status not in TASK_STATUSES:
        raise HTTPException(400, "Unknown status.")
    owner = s(b.get("named_owner", t["named_owner"] or ""), 120)
    notes = s(b.get("notes", t["notes"] or ""), 2000)
    db.execute("UPDATE cred_tasks SET status=?, named_owner=?, notes=?, updated_at=? WHERE id=?", (status, owner, notes, iso(now()), task_id))
    audit(t["submission_id"], "admin", "task_updated", f"{t['task_code']}: {status}")
    return db.one("SELECT * FROM cred_tasks WHERE id = ?", (task_id,))


@app.patch("/api/admin/enrollments/{enr_id}")
async def admin_enrollment(request: Request, enr_id: int):
    require_admin(request)
    e = db.one("SELECT * FROM cred_enrollments WHERE id = ?", (enr_id,))
    if not e:
        raise HTTPException(404, "Not found.")
    b = await _json(request)
    status = b.get("status", e["status"])
    if status not in ENR_STATUSES:
        raise HTTPException(400, "Unknown status.")
    vals = {"status": status}
    for k in ("submitted_date", "last_follow_up", "effective_date"):
        if k in b:
            v = s(b.get(k), 10)
            if v and not dstr(v):
                raise HTTPException(400, f"{k}: use YYYY-MM-DD.")
            vals[k] = v or None
    for k, n in (("payer_provider_id", 40), ("notes", 1000)):
        if k in b:
            vals[k] = s(b.get(k), n)
    vals["updated_at"] = iso(now())
    db.execute("UPDATE cred_enrollments SET " + ", ".join(f"{k}=?" for k in vals) + " WHERE id=?", (*vals.values(), enr_id))
    audit(e["submission_id"], "admin", "enrollment_updated", f"{e['payer_key']} / {'group' if e['enrollee'] == 'group' else 'provider'}: {status}")
    return db.one("SELECT * FROM cred_enrollments WHERE id = ?", (enr_id,))


@app.post("/api/admin/submissions/{sub_id}/notes")
async def admin_note(request: Request, sub_id: int):
    require_admin(request)
    _sub(sub_id)
    b = await _json(request)
    initials = re.sub(r"[^A-Za-z]", "", s(b.get("initials"), 6)).upper()[:4]
    note = s(b.get("note"), 2000)
    if not initials or not note:
        raise HTTPException(400, "Initials and a note are required.")
    when = dstr(b.get("date")) or today_local().isoformat()
    nid = db.execute("INSERT INTO cred_notes (submission_id, at, initials, note) VALUES (?,?,?,?)", (sub_id, when, initials, note))
    audit(sub_id, "admin", "note_added", initials)
    return {"id": nid}


@app.delete("/api/admin/notes/{note_id}")
def admin_note_delete(request: Request, note_id: int):
    require_admin(request)
    n = db.one("SELECT submission_id FROM cred_notes WHERE id = ?", (note_id,))
    if not n:
        raise HTTPException(404, "Not found.")
    db.execute("DELETE FROM cred_notes WHERE id = ?", (note_id,))
    audit(n["submission_id"], "admin", "note_deleted")
    return {"ok": True}


@app.put("/api/admin/submissions/{sub_id}/scope")
async def admin_scope(request: Request, sub_id: int):
    """Internal scope (PPS Onboarding Notes): Rec Grp / Rec Prov, provider count, payer target, excluded programs, narrative, AM."""
    require_admin(request)
    r = _sub(sub_id)
    b = await _json(request)

    def opt_int(k, lo=0, hi=999):
        v = b.get(k)
        if v in (None, ""):
            return None
        try:
            v = int(v)
        except (TypeError, ValueError):
            raise HTTPException(400, f"{k} must be a number.")
        return max(lo, min(hi, v))
    rg = b.get("rec_group")
    vals = {"scope_rec_group": None if rg in (None, "") else (1 if rg in (True, 1, "1", "Y", "yes") else 0),
            "scope_rec_providers": opt_int("rec_providers"), "providers_expected": opt_int("providers_expected"),
            "payer_target_count": opt_int("payer_target_count"), "excluded_programs": s(b.get("excluded_programs"), 200),
            "scope_narrative": s(b.get("narrative"), 4000), "account_manager": s(b.get("account_manager"), 120),
            "rcm_also_sold": 1 if b.get("rcm_also_sold") in (True, 1, "1", "Y", "yes") else 0, "updated_at": iso(now())}
    db.execute("UPDATE cred_submissions SET " + ", ".join(f"{k}=?" for k in vals) + " WHERE id=?", (*vals.values(), sub_id))
    audit(sub_id, "admin", "scope_updated")
    n = regenerate_tasks(sub_id, "admin") if r["status"] not in EDITABLE else None
    return {"ok": True, "tasks": n, "scope": scope_of(_row(sub_id))}


@app.get("/api/admin/customers")
def admin_customers(request: Request, q: str = ""):
    require_admin(request)
    return {"customers": db.customers(s(q, 80))}


def _cust_by_id(cid: int) -> dict | None:
    d = db.one("SELECT * FROM cred_customer_directory WHERE customer_id = ?", (cid,))
    if d:
        return {"id": d["customer_id"], "practice_name": d["practice_name"], "deal_id": d["deal_id"], "services": d["services"],
                "projects": json.loads(d["projects_json"] or "[]"), "status_as_stated": d["status"]}
    return next((c for c in db.customers("") if c["id"] == cid), None)


def _link(sub_id: int, cid: int | None, deal_id: int | None, project_id: int | None, method: str, linked_by: str = "admin",
          practice: str = "") -> dict:
    name = practice
    if cid is not None:
        cust = _cust_by_id(cid)
        if not cust:
            raise HTTPException(404, "Customer not found in the directory.")
        if project_id is None:
            cr = [p for p in cust["projects"] if "credential" in (p.get("project_type") or "").lower()]
            project_id = cr[0]["project_id"] if cr else None
        if deal_id is None:
            deal_id = cust.get("deal_id")
        name = cust["practice_name"]
    db.execute("INSERT INTO cred_customer_links (submission_id, customer_id, deal_id, project_id, customer_practice_name, match_method, "
               "linked_at, linked_by) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT (submission_id) DO UPDATE SET customer_id = excluded.customer_id, "
               "deal_id = excluded.deal_id, project_id = excluded.project_id, customer_practice_name = excluded.customer_practice_name, "
               "match_method = excluded.match_method, linked_at = excluded.linked_at, linked_by = excluded.linked_by",
               (sub_id, cid, deal_id, project_id, name, method, iso(now()), linked_by))
    db.execute("UPDATE cred_submissions SET updated_at = ? WHERE id = ?", (iso(now()), sub_id))
    audit(sub_id, linked_by, "linked_customer", f"customer {cid}" if cid is not None else f"deal {deal_id}")
    return db.one("SELECT * FROM cred_customer_links WHERE submission_id = ?", (sub_id,))


@app.post("/api/admin/submissions/{sub_id}/link")
async def admin_link(request: Request, sub_id: int):
    require_admin(request)
    _sub(sub_id)
    b = await _json(request)
    deal = b.get("deal_id") if isinstance(b.get("deal_id"), int) else None
    proj = b.get("project_id") if isinstance(b.get("project_id"), int) else None
    if b.get("customer_id") in (None, ""):
        if deal:
            return {"link": _link(sub_id, None, deal, None, "manual (deal only)")}
        db.execute("DELETE FROM cred_customer_links WHERE submission_id = ?", (sub_id,))
        audit(sub_id, "admin", "unlinked_customer")
        return {"link": None}
    try:
        cid = int(b["customer_id"])
    except (TypeError, ValueError):
        raise HTTPException(400, "Pick a customer.")
    return {"link": _link(sub_id, cid, deal, proj, "manual")}


@app.get("/api/admin/submissions/{sub_id}/link-suggestions")
def admin_link_suggest(request: Request, sub_id: int):
    require_admin(request)
    r = _sub(sub_id)
    name = (r["legal_name"] or r["invited_practice"] or "").lower()
    stop = {"llc", "inc", "pllc", "group", "the", "and", "medical", "practice", "clinic", "health", "test", "services"}
    words = {w for w in re.findall(r"[a-z]{3,}", name) if w not in stop}
    scored = []
    for c in db.customers(""):
        sc = len(words & set(re.findall(r"[a-z]{3,}", (c["practice_name"] or "").lower())))
        if sc:
            scored.append((sc, c))
    scored.sort(key=lambda x: -x[0])
    return {"suggestions": [c for _, c in scored[:8]]}


@app.delete("/api/admin/submissions/{sub_id}")
def admin_delete(request: Request, sub_id: int, confirm: str = ""):
    """Permanently deletes a submission, its encrypted values and uploaded files (used to clear test data)."""
    require_admin(request)
    _sub(sub_id)
    if confirm != "DELETE":
        raise HTTPException(400, "Pass confirm=DELETE.")
    with db.tx() as conn:
        conn.execute("DELETE FROM cred_provisions WHERE submission_id = ?", (sub_id,))
        for it in conn.execute("SELECT id FROM intake_deals WHERE host_submission_id = ?", (sub_id,)).fetchall():
            conn.execute("DELETE FROM intake_phases WHERE intake_id = ?", (it["id"],))
            conn.execute("DELETE FROM intake_legacy_links WHERE intake_id = ?", (it["id"],))
            conn.execute("DELETE FROM intake_migrations WHERE intake_id = ?", (it["id"],))
            conn.execute("DELETE FROM baa_records WHERE intake_id = ?", (it["id"],))
            conn.execute("DELETE FROM intake_deals WHERE id = ?", (it["id"],))
        conn.execute("UPDATE customer_identity SET source_submission_id = NULL WHERE source_submission_id = ?", (sub_id,))
        conn.execute("DELETE FROM cred_submissions WHERE id = ?", (sub_id,))
    audit(sub_id, "admin", "deleted")
    return {"ok": True}


# --------------------------------------------------------------------------- exports (sensitive values masked; no passwords exist)
def _xlsx_response(data: bytes, name: str) -> Response:
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


def _fname(r: dict) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", (r["legal_name"] or r["invited_practice"] or f"submission_{r['id']}"))[:50].strip("_")


@app.get("/api/admin/submissions/{sub_id}/tasks.xlsx")
def admin_tasks_xlsx(request: Request, sub_id: int):
    require_admin(request)
    b = bundle(sub_id)
    audit(sub_id, "admin", "exported", "tasks.xlsx")
    return _xlsx_response(exports.tasks_xlsx(b), f"Cred_Tasks_{_fname(b['row'])}.xlsx")


@app.get("/api/admin/submissions/{sub_id}/submission.xlsx")
def admin_sub_xlsx(request: Request, sub_id: int):
    require_admin(request)
    b = bundle(sub_id)
    audit(sub_id, "admin", "exported", "submission.xlsx")
    return _xlsx_response(exports.submission_xlsx(b), f"Cred_Implementation_{_fname(b['row'])}.xlsx")


def _flat_all() -> tuple[list[str], list[list]]:
    rows = []
    for r in db.all("SELECT * FROM cred_submissions WHERE status != 'cancelled' ORDER BY id"):
        a, _ = load_answers(r["id"])
        link = db.one("SELECT customer_id FROM cred_customer_links WHERE submission_id=?", (r["id"],)) or {}
        rows.append(exports.flat_row(r, a, secure_map(r["id"]), upload_counts(r["id"]), link.get("customer_id"), payer_rows(r["id"])))
    return exports.FLAT_COLS, rows


@app.get("/api/admin/export.csv")
def admin_export_csv(request: Request):
    require_admin(request)
    cols, rows = _flat_all()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    w.writerows(rows)
    audit(None, "admin", "exported", "all.csv")
    return Response(buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="cred_implementation_all.csv"'})


@app.get("/api/admin/export.xlsx")
def admin_export_xlsx(request: Request):
    require_admin(request)
    cols, rows = _flat_all()
    audit(None, "admin", "exported", "all.xlsx")
    return _xlsx_response(exports.table_xlsx("Credentialing Kickoff submissions", cols, rows), "cred_implementation_all.xlsx")


# --------------------------------------------------------------------------- box sync API (bearer SYNC_TOKEN)
def require_sync(request: Request) -> None:
    limit(request, "sync")
    auth = request.headers.get("authorization", "")
    tok = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not SYNC_TOKEN or not tok or not hmac.compare_digest(tok.encode(), SYNC_TOKEN.encode()):
        raise HTTPException(401, "Sync token required.")


def _profile(r: dict) -> dict:
    """Business facts for the kickoff Deal Basics sheet. TIN masked; no SSNs, DOBs, bank numbers, contacts, notes or uploads."""
    sid = r["id"]
    masks = secure_map(sid)
    n_prov = db.one("SELECT COUNT(*) AS n FROM cred_providers WHERE submission_id = ?", (sid,))["n"]
    n_loc = db.one("SELECT COUNT(*) AS n FROM cred_locations WHERE submission_id = ? AND street1 <> ''", (sid,))["n"]
    loc1 = db.one("SELECT street1, city, state, zip FROM cred_locations WHERE submission_id = ? ORDER BY seq LIMIT 1", (sid,)) or {}
    mail = (", ".join(x for x in (r["mailing_street1"], r["mailing_city"], r["mailing_state"], r["mailing_zip"]) if x)
            if r["mailing_same"] == "N" else "Same as primary location")
    return {"legal_name": r["legal_name"], "dba": r["dba_name"] if r["dba_yn"] == "Y" else "None",
            "tin_masked": masks.get("business.tin"), "entity_type": LABELS.get(r["entity_type"], r["entity_type"]),
            "type2_npi": r["type2_npi"] if r["npi_status"] == "have" else ("Needed" if r["npi_status"] == "need" else None),
            "specialty": r["specialty"], "primary_location": ", ".join(x for x in (loc1.get("street1"), loc1.get("city"), loc1.get("state"), loc1.get("zip")) if x),
            "mailing_address": mail, "eft_bank_on_file": bool(masks.get("banking.account")) and bool(r["bank_name"]),
            "provider_count": "16+ (roster uploaded)" if r["providers_roster"] else n_prov, "location_count": r["location_count"] or n_loc,
            "opening_date": r["opening_date"], "medicare": r["enroll_medicare"], "medicaid": r["enroll_medicaid"],
            "payer_count": db.one("SELECT COUNT(*) AS n FROM cred_payers WHERE submission_id = ?", (sid,))["n"],
            "situation": LABELS.get(r["situation"], r["situation"])}


def _feed_row(r: dict, l: dict | None, prov: dict | None) -> dict:
    sid = r["id"]
    en = db.all("SELECT program, status, effective_date FROM cred_enrollments WHERE submission_id = ?", (sid,))
    by_status: dict[str, int] = defaultdict(int)
    for e in en:
        by_status[e["status"]] += 1
    tasks = db.all("SELECT task_code, title, phase, milestone, checklist_key, kickoff_ref, owner_role, named_owner, depends_on, duration_bd, "
                   "start_date, due_date, status, updated_at FROM cred_tasks WHERE submission_id = ? ORDER BY sort", (sid,))
    m7 = any(t["task_code"] == "CRED-94" and t["status"] == "Complete" for t in tasks)
    link = {k: (l or {}).get(k) for k in ("customer_id", "deal_id", "project_id", "customer_practice_name", "linked_at")}
    if prov:
        link["deal_id"] = link["deal_id"] or prov["deal_id"]
        link["customer_id"] = link["customer_id"] or prov["customer_id"]
        link["project_id"] = link["project_id"] or prov["project_id"]
    return {"submission_id": sid, "status": r["status"], "is_test": bool(r["is_test"]), "legal_name": r["legal_name"] or r["invited_practice"],
            "created_at": r["created_at"], "opened_at": r["opened_at"], "submitted_at": r["submitted_at"],
            "first_submitted_at": r["first_submitted_at"], "verified_at": r["verified_at"], "updated_at": r["updated_at"],
            "edit_count": r["edit_count"], "completeness_pct": r["completeness_pct"], "opening_date": r["opening_date"],
            "opening_risk": bool(r["opening_risk"]), "earliest_all_effective": r["earliest_all_effective"],
            "earliest_medicare_effective": r["earliest_medicare_effective"],
            "info_needed_total": info_needed(sid)["total"] if r["status"] in EDITABLE else 0,
            "enrollments": {"total": len(en), "by_status": dict(by_status),
                            "last_effective": max((e["effective_date"] for e in en if e["effective_date"]), default=None)},
            "m7_declared": m7, "profile": _profile(r), "link": link, "tasks": tasks}


@app.get("/api/sync/linked")
def sync_linked(request: Request):
    """Status feed for the box-side sync: submissions linked to a customer or a deal. No sensitive values, notes, contacts or uploads."""
    require_sync(request)
    links = {l["submission_id"]: l for l in db.all("SELECT * FROM cred_customer_links")}
    provs = {p["submission_id"]: p for p in db.all("SELECT * FROM cred_provisions")}
    out = []
    for sid in sorted(set(links) | set(provs)):
        r = _row(sid)
        if not r or r["status"] == "cancelled" or r.get("cred_sold") == "0":
            continue      # cred_sold '0' = unified-intake host of a deal without Credentialing (no credentialing project)
        out.append(_feed_row(r, links.get(sid), provs.get(sid)))
    db.execute("INSERT INTO cred_meta (key, value) VALUES ('last_sync_pull', ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value", (iso(now()),))
    return {"generated_at": iso(now()), "submissions": out}


def _upsert_directory(c: dict) -> None:
    projs = [p for p in (c.get("projects") or []) if isinstance(p, dict)][:20]
    db.execute("INSERT INTO cred_customer_directory (customer_id, practice_name, services, status, deal_id, projects_json, pushed_at) "
               "VALUES (?,?,?,?,?,?,?) ON CONFLICT (customer_id) DO UPDATE SET practice_name = excluded.practice_name, "
               "services = excluded.services, status = excluded.status, deal_id = excluded.deal_id, "
               "projects_json = excluded.projects_json, pushed_at = excluded.pushed_at",
               (c["id"], s(c.get("practice_name"), 200), s(c.get("services"), 200), s(c.get("status_as_stated") or c.get("status"), 80),
                c.get("deal_id") if isinstance(c.get("deal_id"), int) else None,
                json.dumps([{k: p.get(k) for k in ("project_id", "project_type", "status")} for p in projs]), iso(now())))


@app.post("/api/sync/customers")
async def sync_customers(request: Request):
    """Box pushes the customers.db directory (id, practice name, services, status, deal id, project ids) for linking."""
    require_sync(request)
    body = await _json(request, cap=3_000_000)
    rows = body.get("customers")
    if not isinstance(rows, list):
        raise HTTPException(400, "customers list required")
    with db.tx() as conn:
        conn.execute("DELETE FROM cred_customer_directory")
    n = 0
    for c in rows[:5000]:
        if isinstance(c, dict) and isinstance(c.get("id"), int):
            _upsert_directory(c)
            n += 1
    return {"ok": True, "count": n}


def _provision_payload(request: Request, sub: dict, deal_id: int, existing: bool, cid=None, pid=None) -> dict:
    return {"id": sub["id"], "deal_id": deal_id, "link": f"{base_url(request)}/f/{sub['token']}", "existing": existing,
            "customer_id": cid, "project_id": pid, "status": sub["status"]}


def provision_core(request: Request, b: dict) -> dict:
    """Create (or return) a draft Credentialing Kickoff form for a Closed/Won deal that purchased Credentialing. Idempotent on deal_id.
    Prefills practice and contact. Never logs field values or the private token."""
    deal_id = b.get("deal_id")
    if not isinstance(deal_id, int):
        raise HTTPException(400, "deal_id required")
    cid = b.get("customer_id") if isinstance(b.get("customer_id"), int) else None
    project_id = b.get("project_id") if isinstance(b.get("project_id"), int) else None
    hs_id = str(b.get("hubspot_deal_id") or "").strip()
    hs_id = hs_id if re.fullmatch(r"\d{3,20}", hs_id) else ""
    source = s(b.get("source"), 40) or "closed_won"
    existing = db.one("SELECT * FROM cred_provisions WHERE deal_id = ?", (deal_id,))
    if not existing and hs_id:
        # Same HubSpot deal already provisioned by the other flow (Pending CW vs Notify Closed/Won): reuse that form.
        hs = db.one("SELECT * FROM cred_hubspot_deals WHERE hubspot_deal_id = ?", (hs_id,))
        if hs and _row(hs["submission_id"]):
            prev = db.one("SELECT * FROM cred_provisions WHERE submission_id = ? ORDER BY created_at LIMIT 1", (hs["submission_id"],)) or {}
            existing = {"submission_id": hs["submission_id"], "customer_id": cid or prev.get("customer_id"), "project_id": project_id or prev.get("project_id")}
            db.execute("INSERT INTO cred_provisions (deal_id, submission_id, customer_id, project_id, created_at) VALUES (?,?,?,?,?) "
                       "ON CONFLICT (deal_id) DO NOTHING", (deal_id, hs["submission_id"], existing["customer_id"], existing["project_id"], iso(now())))
            audit(hs["submission_id"], "sync", "provision_reused", f"deal {deal_id} (same HubSpot deal)")
    if not existing:
        link = db.one("SELECT * FROM cred_customer_links WHERE deal_id = ? ORDER BY submission_id LIMIT 1", (deal_id,))
        if link:
            existing = link
            db.execute("INSERT INTO cred_provisions (deal_id, submission_id, customer_id, project_id, created_at) VALUES (?,?,?,?,?) "
                       "ON CONFLICT (deal_id) DO NOTHING", (deal_id, link["submission_id"], link["customer_id"], link["project_id"], iso(now())))
    if existing:
        sub = _row(existing["submission_id"])
        if sub:
            if hs_id:
                db.execute("INSERT INTO cred_hubspot_deals (hubspot_deal_id, submission_id, deal_id, source, created_at) VALUES (?,?,?,?,?) "
                           "ON CONFLICT (hubspot_deal_id) DO NOTHING", (hs_id, sub["id"], deal_id, source, iso(now())))
            upsert_clarifications(sub["id"], b.get("clarifications"))
            if isinstance(b.get("recap"), dict):
                apply_recap(sub["id"], {"recap": b["recap"], "publish": b.get("publish_recap"), "source": source}, deal_id, hs_id)
            return _provision_payload(request, sub, deal_id, True, existing.get("customer_id"), existing.get("project_id"))
    practice = s(b.get("practice_name") or "", 200)
    if not practice:
        raise HTTPException(400, "practice_name required")
    contact_name, contact_email = s(b.get("contact_name"), 120), s(b.get("contact_email"), 254)
    sub = new_submission("closed_won", practice, contact_name, contact_email, "closed_won_provision", bool(b.get("is_test")))
    answers = {"business": {"legal_name": practice}, "contact": {"name": contact_name, "email": contact_email,
                                                                  "phone": s(b.get("contact_phone"), 40)}}
    _merge_prefill(answers, b.get("prefill"))
    save_answers_db(_row(sub["id"]), answers, None)
    pe = b.get("providers_expected")
    db.execute("UPDATE cred_submissions SET providers_expected = ?, rcm_also_sold = ? WHERE id = ?",
               (pe if isinstance(pe, int) and 0 < pe < 1000 else None, 1 if b.get("rcm_also_sold") in (1, True, "1") else 0, sub["id"]))
    if cid is not None:
        _upsert_directory({"id": cid, "practice_name": practice, "deal_id": deal_id, "status": s(b.get("status"), 80),
                           "services": s(b.get("services"), 200),
                           "projects": ([{"project_id": project_id, "project_type": "Credentialing"}] if project_id else [])})
    _link(sub["id"], cid, deal_id, project_id, "closed_won_provision", linked_by="sync", practice=practice)
    db.execute("INSERT INTO cred_provisions (deal_id, submission_id, customer_id, project_id, created_at) VALUES (?,?,?,?,?)",
               (deal_id, sub["id"], cid, project_id, iso(now())))
    if hs_id:
        db.execute("INSERT INTO cred_hubspot_deals (hubspot_deal_id, submission_id, deal_id, source, created_at) VALUES (?,?,?,?,?) "
                   "ON CONFLICT (hubspot_deal_id) DO NOTHING", (hs_id, sub["id"], deal_id, source, iso(now())))
    upsert_clarifications(sub["id"], b.get("clarifications"))
    if isinstance(b.get("recap"), dict):
        apply_recap(sub["id"], {"recap": b["recap"], "publish": b.get("publish_recap"), "source": source}, deal_id, hs_id)
    audit(sub["id"], "sync", "provisioned", f"deal {deal_id}" + (f" ({source})" if source != "closed_won" else ""))
    return _provision_payload(request, _row(sub["id"]), deal_id, False, cid, project_id)


@app.post("/api/sync/provision")
async def sync_provision(request: Request):
    """Closed/Won provisioner entry point (unchanged contract). New deals get the unified intake; the returned link is the
    single unified link when the deal has one."""
    require_sync(request)
    b = await _json(request)
    if "credentialing_sold" in b and b.get("credentialing_sold") not in (1, True, "1", "yes", "Yes"):
        raise HTTPException(400, "Credentialing Kickoff links are only created when the Deal purchased Credentialing.")
    out = provision_core(request, b)
    it = intake_ensure(request, b, cred_sub_id=out["id"], create=(not out["existing"] or bool(b.get("intake"))) and b.get("unified") is not False)
    if it and (b.get("ae_name") or b.get("ae_email")):
        projects.set_team(it, b.get("ae_name"), b.get("ae_email"))       # AE = HubSpot deal owner (optional, merge-only)
    return _with_intake(request, out, it)



# --------------------------------------------------------------------------- unified intake provisioning (one link per deal)
def _products_from(b: dict) -> set[str]:
    out: set[str] = set()
    for p in b.get("products") or []:
        p = str(p).strip().lower()
        p = {"billing": "rcm", "rcm onboarding": "rcm", "cred": "credentialing"}.get(p, p)
        if p in intake.PHASES:
            out.add(p)
    yes = lambda v: v in (1, True, "1") or str(v or "").strip().lower() in ("yes", "y", "true")
    if yes(b.get("credentialing_sold")):
        out.add("credentialing")
    if yes(b.get("rcm_also_sold")) or yes(b.get("rcm_sold")) or yes(b.get("rcm_purchased")):
        out.add("rcm")
    if yes(b.get("consulting_sold")):
        out.add("consulting")
    return out


def _with_intake(request: Request, out: dict, it: dict | None) -> dict:
    if it:
        host = _row(it["host_submission_id"])
        out = dict(out, link=intake_link(request, host["token"]), intake_id=it["id"], unified=True,
                   products=intake.products(it), host_submission_id=it["host_submission_id"], rcm_submission_id=it.get("rcm_submission_id"))
    return out


def merge_rcm_into_host(it: dict) -> dict:
    """Moves RCM-form answers into the unified record where the unified record is blank (nothing is overwritten or lost).
    Returns {"filled": n, "conflicts": [paths]} (paths only, never values)."""
    if not it.get("rcm_submission_id"):
        return {"filled": 0, "conflicts": []}
    R = intake._rcm()
    ra = intake.rcm_answers(it)
    if not ra:
        return {"filled": 0, "conflicts": []}
    a, r = load_answers(it["host_submission_id"])
    filled, conflicts = 0, []

    def put(sec: str, key: str, val: Any, path: str) -> None:
        nonlocal filled
        v = str(val or "").strip()
        if not v:
            return
        cur = str((a.setdefault(sec, {}) or {}).get(key) or "").strip()
        if not cur:
            a[sec][key] = v
            filled += 1
        elif cur.lower() != v.lower():
            conflicts.append(path)

    g = ra.get("group") or {}
    put("business", "legal_name", g.get("legal_name"), "business.legal_name")
    put("business", "specialty", g.get("specialty"), "business.specialty")
    t2 = str(g.get("type2_npi") or "").strip()
    if t2 and not is_na(t2):
        if not a["business"].get("npi_status"):
            a["business"]["npi_status"] = "have"
        put("business", "type2_npi", t2, "business.type2_npi")
    put("business", "ehr", (ra.get("systems") or {}).get("pm_emr"), "business.ehr")
    lc = {"1": "1", "2": "2", "3": "3", "4+": "4"}.get(g.get("location_count") or "")
    if lc and not a["practice"].get("location_count"):
        a["practice"]["location_count"] = lc
        filled += 1
    locs = a.get("locations") or []
    for i, rl in enumerate(ra.get("locations") or []):
        if not isinstance(rl, dict):
            continue
        while len(locs) <= i:
            locs.append({})
        hl = locs[i]
        for k in ("street1", "street2", "city", "state", "zip", "county", "group_npi"):
            v = str(rl.get(k) or "").strip()
            if v and not str(hl.get(k) or "").strip():
                hl[k] = v
                filled += 1
            elif v and str(hl.get(k) or "").strip().lower() != v.lower():
                conflicts.append(f"locations.{i}.{k}")
    a["locations"] = locs
    bc = a.get("billing_contacts") or {}
    for role in ("primary", "secondary"):
        src = (ra.get("contacts") or {}).get(role) or {}
        dst = bc.setdefault(role, {})
        for k in ("first", "last", "email", "phone"):
            if str(src.get(k) or "").strip() and not str(dst.get(k) or "").strip():
                dst[k] = src[k]
                filled += 1
    a["billing_contacts"] = bc
    pv = a.get("providers") or {}
    rows = pv.get("list") or []
    for rp in ((ra.get("providers") or {}).get("list") or []):
        if not isinstance(rp, dict) or not any(str(rp.get(k) or "").strip() for k in ("name", "npi", "ptan")):
            continue
        npi = re.sub(r"\D", "", str(rp.get("npi") or ""))
        hit = next((x for x in rows if npi and re.sub(r"\D", "", str(x.get("npi") or "")) == npi), None)
        if hit is None:
            nm = str(rp.get("name") or "").strip()
            hit = next((x for x in rows if nm and f"{x.get('first') or ''} {x.get('last') or ''}".strip().lower() == nm.lower()), None)
        if hit is None:
            if len(rows) >= MAX_PROVIDERS:
                conflicts.append("providers.list (roster full)")
                continue
            first, _, last = str(rp.get("name") or "").strip().partition(" ")
            hit = {"uid": secrets.token_hex(5), "first": first, "last": last}
            rows.append(hit)
            filled += 1
        for hk, rk in (("npi", "npi"), ("medicare_ptan", "ptan")):
            if str(rp.get(rk) or "").strip() and not str(hit.get(hk) or "").strip():
                hit[hk] = rp[rk]
                filled += 1
    pv["list"] = rows
    a["providers"] = pv
    save_answers_db(_row(it["host_submission_id"]), a, None)
    # TIN: copy the encrypted RCM value into the unified record when it has none (decrypted only in memory)
    if "business.tin" not in secure_map(it["host_submission_id"]):
        rr = R.db.one("SELECT tin_enc FROM rcm_submissions WHERE id = ?", (it["rcm_submission_id"],))
        plain = R.dec(rr["tin_enc"]) if rr and rr["tin_enc"] else None
        if plain:
            save_secure(_row(it["host_submission_id"]), {"business.tin": plain}, today_local())
            if not a["situation"].get("ein_registered"):
                db.execute("UPDATE cred_submissions SET ein_registered = 'Y' WHERE id = ?", (it["host_submission_id"],))
            filled += 1
    # RCM uploads stay in the RCM tables; counted together with the unified record's uploads
    return {"filled": filled, "conflicts": conflicts}


def seed_from_identity(it: dict) -> int:
    """Prefills a new deal's identity from the customer's verified identity (collected once, reused). Blank fields only."""
    ci = intake.identity_for_key(it.get("customer_key") or "")
    if not ci or ci.get("source_submission_id") == it["host_submission_id"]:
        return 0
    a, _ = load_answers(it["host_submission_id"])
    n = 0
    for sec, vals in (ci["identity"] or {}).items():
        if isinstance(vals, dict) and sec in intake.IDENTITY_KEYS:
            dst = a.setdefault(sec, {})
            for k, v in vals.items():
                if v not in (None, "") and not dst.get(k):
                    dst[k] = v
                    n += 1
    if not any(str(l.get("street1") or "").strip() for l in a.get("locations") or []) and ci["identity"].get("locations"):
        a["locations"] = ci["identity"]["locations"]
        n += 1
    ow = a.get("owners") or {}
    if not ow.get("list") and (ci["identity"].get("owners") or {}).get("list"):
        a["owners"] = ci["identity"]["owners"]
        n += 1
    if n:
        save_answers_db(_row(it["host_submission_id"]), a, None)
    src = ci.get("source_submission_id")
    if src and src != it["host_submission_id"] and "business.tin" not in secure_map(it["host_submission_id"]):
        plain = _secure_plain(src, "business.tin")
        if plain:
            save_secure(_row(it["host_submission_id"]), {"business.tin": plain}, today_local())
            n += 1
    return n


def write_through(it: dict) -> None:
    it = intake.by_id(it["id"])
    if not it.get("rcm_submission_id"):
        return
    la, _ = load_answers(it["host_submission_id"])
    la["rcm"] = intake.rcm_part_from(intake.rcm_answers(it))
    tin = None if intake.rcm_tin_on_file(it) else _secure_plain(it["host_submission_id"], "business.tin")
    intake.save_rcm(it, la, tin)


def intake_ensure(request: Request, b: dict, *, cred_sub_id: int | None = None, rcm_sub_id: int | None = None,
                  create: bool = True) -> dict | None:
    """Finds or creates the deal's unified intake and makes sure every product sold has its record. Idempotent."""
    deal_id = b.get("deal_id") if isinstance(b.get("deal_id"), int) else None
    hs_id = str(b.get("hubspot_deal_id") or "").strip()
    hs_id = hs_id if re.fullmatch(r"\d{3,20}", hs_id) else ""
    prods = _products_from(b)
    if cred_sub_id:
        prods.add("credentialing")
    if rcm_sub_id:
        prods.add("rcm")
    it = intake.find(deal_id, hs_id, host_id=cred_sub_id, rcm_id=rcm_sub_id)
    if not it:
        if not create:
            return None
        cid = b.get("customer_id") if isinstance(b.get("customer_id"), int) else None
        host_id = cred_sub_id or _sub_for_deal(deal_id, hs_id)
        if host_id and intake.by_host(host_id):
            it = intake.by_host(host_id)
        else:
            if not host_id:
                hb = dict(b)
                hb.pop("project_id", None)     # the Credentialing project id only belongs to a Credentialing deal
                if "credentialing" in prods:
                    hb["project_id"] = b.get("project_id") if not rcm_sub_id else None
                host_id = provision_core(request, hb)["id"]
            practice = s(b.get("practice_name") or b.get("practice") or (_row(host_id) or {}).get("invited_practice") or "", 200)
            it = intake.create(host_id, deal_id=deal_id, hs_id=hs_id, customer_id=cid, practice=practice, prods=prods,
                               rcm_id=rcm_sub_id, is_test=bool(b.get("is_test")))
            audit(host_id, "sync", "intake_created", "products: " + ",".join(intake.products(it)))
            seed_from_identity(it)
    it = intake.add_products(it, prods, rcm_sub_id)
    if it.get("sold_rcm") and not it.get("rcm_submission_id"):
        R = intake._rcm()
        rb = {k: b.get(k) for k in ("deal_id", "hubspot_deal_id", "customer_id", "practice_name", "contact_name", "contact_email",
                                    "contact_phone", "is_test", "source", "go_live_date", "status", "services")}
        rb["practice_name"] = rb.get("practice_name") or it.get("practice_name") or "Practice"
        rb["project_id"] = b.get("rcm_project_id") if isinstance(b.get("rcm_project_id"), int) else None
        if not isinstance(rb.get("deal_id"), int):
            rb["deal_id"] = -it["id"]        # placeholder key for intakes without a box deal id
        rid = R.provision_core(request, {k: v for k, v in rb.items() if v is not None})["id"]
        it = intake.add_products(it, {"rcm"}, rid)
    if it.get("rcm_submission_id"):
        merge_rcm_into_host(it)
        write_through(it)
    return intake.by_id(it["id"])


@app.post("/api/sync/intake")
async def sync_intake(request: Request):
    """Pending CW / Closed/Won: create (or return) the ONE unified intake for a deal. Body: deal_id, hubspot_deal_id, products
    [consulting|credentialing|rcm], practice_name, contact_*, customer_id, project_id (cred), rcm_project_id, prefill,
    clarifications, recap, is_test. Returns the single unified link. Never logs field values or the private token."""
    require_sync(request)
    b = await _json(request)
    if not isinstance(b.get("deal_id"), int):
        raise HTTPException(400, "deal_id required")
    prods = _products_from(b)
    if not prods:
        raise HTTPException(400, "products required (consulting, credentialing and/or rcm)")
    existed = intake.find(b["deal_id"], str(b.get("hubspot_deal_id") or ""))
    cred_id = None
    if "credentialing" in prods:
        cred_id = provision_core(request, b)["id"]
    it = intake_ensure(request, b, cred_sub_id=cred_id)
    host = _row(it["host_submission_id"])
    if not cred_id:
        upsert_clarifications(host["id"], b.get("clarifications"))
        if isinstance(b.get("prefill"), dict):
            a, _ = load_answers(host["id"])
            before = json.dumps(a, sort_keys=True)
            pre: dict = {}
            _merge_prefill(pre, b["prefill"])
            for sec, vals in pre.items():
                for k, v in vals.items():
                    if not (a.get(sec) or {}).get(k):
                        a.setdefault(sec, {})[k] = v
            if json.dumps(a, sort_keys=True) != before:
                save_answers_db(host, a, None)
        if isinstance(b.get("recap"), dict):
            apply_recap(host["id"], {"recap": b["recap"], "publish": b.get("publish_recap"), "source": s(b.get("source"), 40)},
                        b["deal_id"], str(b.get("hubspot_deal_id") or ""))
    write_through(it)
    out = {"id": host["id"], "deal_id": b["deal_id"], "existing": bool(existed), "status": host["status"]}
    return _with_intake(request, out, intake.by_id(it["id"]))


def _leaves(o: Any, pre: str = "") -> dict[str, str]:
    """Non-empty leaf values of an answers dict by path (list rows by index; uid keys skipped)."""
    out: dict[str, str] = {}
    if isinstance(o, dict):
        for k, v in o.items():
            if k != "uid":
                out.update(_leaves(v, f"{pre}.{k}" if pre else str(k)))
    elif isinstance(o, list):
        for i, v in enumerate(o):
            out.update(_leaves(v, f"{pre}.{i}"))
    elif o not in (None, "", False, "false") and str(o).strip():
        out[pre] = str(o).strip()
    return out


@app.post("/api/sync/intake/migrate")
async def sync_intake_migrate(request: Request):
    """Folds an in-flight per-app form pair (Credentialing #cred_submission_id and/or RCM #rcm_submission_id) into ONE unified
    intake. Blank-only merge; a full copy of both old answer sets is kept in intake_migrations; old links redirect to the new
    one (same private token as the host record). Returns counts and conflict PATHS only (never values or tokens)."""
    require_sync(request)
    b = await _json(request)
    cid = b.get("cred_submission_id") if isinstance(b.get("cred_submission_id"), int) else None
    rid = b.get("rcm_submission_id") if isinstance(b.get("rcm_submission_id"), int) else None
    if not cid and not rid:
        raise HTTPException(400, "cred_submission_id or rcm_submission_id required")
    R = intake._rcm()
    host = _row(cid) if cid else None
    rrow = R.db.one("SELECT * FROM rcm_submissions WHERE id = ?", (rid,)) if rid else None
    if (cid and not host) or (rid and not rrow):
        raise HTTPException(404, "record not found")
    for st in ([host["status"]] if host else []) + ([rrow["status"]] if rrow else []):
        if st in ("cancelled", "verified", "complete") and not b.get("force"):
            raise HTTPException(409, "closed records are not migrated (they stay readable as they are)")
    deal_id = b.get("deal_id") if isinstance(b.get("deal_id"), int) else None
    if deal_id is None:
        prev = intake.find(None, "", host_id=cid, rcm_id=rid)
        pr = (prev and {"deal_id": prev["deal_id"]}) or (cid and db.one("SELECT deal_id FROM cred_provisions WHERE submission_id = ?", (cid,))) \
            or (rid and R.db.one("SELECT deal_id FROM rcm_provisions WHERE submission_id = ?", (rid,)))
        deal_id = pr["deal_id"] if pr else None
    old_c = load_answers(cid)[0] if cid else {}
    old_r = R.load_answers(rid)[0] if rid else {}
    prior = intake.find(deal_id, "", host_id=cid, rcm_id=rid)
    body = dict(b, deal_id=deal_id)
    if not body.get("products"):
        body["products"] = (["credentialing"] if cid and str((host or {}).get("cred_sold") or "1") != "0" else []) + (["rcm"] if rid else [])
    it = intake_ensure(request, body, cred_sub_id=cid, rcm_sub_id=rid)
    if not it.get("migrated_from"):
        db.execute("UPDATE intake_deals SET migrated_from = ? WHERE id = ?",
                   (json.dumps({"cred": cid, "rcm": rid, "at": iso(now()), "note": s(b.get("note"), 120)}), it["id"]))
    it = intake.by_id(it["id"])
    m = merge_rcm_into_host(it)
    new_c = load_answers(it["host_submission_id"])[0]
    new_r = intake.rcm_answers(it)
    lc, lr = _leaves(old_c), _leaves(old_r)
    nl = {**{f"cred:{k}": v for k, v in _leaves(new_c).items()}, **{f"rcm:{k}": v for k, v in _leaves(new_r).items()}}
    vals = {v.lower() for v in nl.values()}
    in_place = sum(1 for k, v in lc.items() if nl.get(f"cred:{k}") == v) + sum(1 for k, v in lr.items() if nl.get(f"rcm:{k}") == v)
    moved = [k for k, v in list(lc.items()) + list(lr.items()) if v.lower() in vals] 
    total = len(lc) + len(lr)
    archived_only = [("cred:" + k) for k, v in lc.items() if v.lower() not in vals] + [("rcm:" + k) for k, v in lr.items() if v.lower() not in vals]
    report = {"intake_id": it["id"], "host_submission_id": it["host_submission_id"], "rcm_submission_id": it.get("rcm_submission_id"),
              "products": intake.products(it), "old_answers": {"cred": len(lc), "rcm": len(lr), "total": total},
              "new_answers": len(nl), "preserved_same_path": in_place, "preserved_value_present": len(moved),
              "archived_only_paths": archived_only, "existing": bool(prior),
              # values that differed between the two old forms: the unified answer wins, the other copy stays in intake_migrations
              "conflict_paths": sorted(set(m.get("conflicts", [])) | {p for p in archived_only})}
    if not prior or b.get("snapshot_again"):
        db.execute("INSERT INTO intake_migrations (intake_id, cred_submission_id, rcm_submission_id, cred_answers_json, rcm_answers_json, "
                   "conflicts_json, report_json, migrated_at) VALUES (?,?,?,?,?,?,?,?)",
                   (it["id"], cid, rid, json.dumps(old_c), json.dumps(old_r), json.dumps(m.get("conflicts", [])),
                    json.dumps({k: v for k, v in report.items() if k != "archived_only_paths"}), iso(now())))
    audit(it["host_submission_id"], "sync", "intake_migrated", f"cred {cid or '-'} + rcm {rid or '-'}: {total} answers")
    return _with_intake(request, report, it)


# ------------------------------------------------------------------ HIPAA Business Associate Agreement (unified intake section 15)
def baa_state(it: dict | None) -> dict | None:
    """Small BAA summary carried in every form state (the full text is fetched only when the BAA section opens)."""
    if not it or not baa.enabled():
        return None
    r = baa.current(it["id"])
    return {"enabled": True, "required": baa.required(), "status": r["status"] if r else "not_started", "record": baa.public_record(r)}


def baa_admin(it: dict) -> dict:
    r = baa.current(it["id"])
    st = baa.status_of(it["id"])
    return {"enabled": baa.enabled(), "required": baa.required(), "status": st, "status_label": baa.STATUS_LABEL.get(st, st),
            "record": baa.admin_record(r), "is_test": bool(it["is_test"]),
            "history": db.all("SELECT id, status, signer_name, signed_at, voided_at, void_reason FROM baa_records WHERE intake_id = ? ORDER BY id",
                              (it["id"],))}


def baa_feed(it: dict) -> dict:
    r = baa.current(it["id"])
    return {"status": baa.status_of(it["id"]), "required": baa.required(), "signed_at": r["signed_at"] if r else None,
            "signer_name": r["signer_name"] if r else None, "countersigned_at": r["cs_at"] if r else None,
            "countersigned_date": r["cs_date"] if r else None, "doc_sha256": r["doc_sha256"] if r else None}


def _fwd_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "")
    return (xff.split(",")[0].strip() if xff else client_ip(request))[:64]


def _baa_intake(request: Request, token: str) -> tuple[dict, dict]:
    row = sub_by_token(request, token)
    it = intake.by_host(row["id"])
    if not it or not baa.enabled():
        raise HTTPException(404, "There is no Business Associate Agreement for this form.")
    return row, it


def _pdf_response(data: bytes, name: str, inline: bool) -> Response:
    return Response(data, media_type="application/pdf", headers={
        "Content-Disposition": f'{"inline" if inline else "attachment"}; filename="{name}"', "Cache-Control": "no-store"})


def _baa_fname(r: dict | None, it: dict, kind: str) -> str:
    nm = re.sub(r"[^A-Za-z0-9]+", "_", (r or {}).get("ce_name") or it.get("practice_name") or "practice").strip("_")[:50] or "practice"
    return f"BAA_{nm}_{kind}.pdf"


@app.get("/api/f/{token}/baa")
def baa_get(request: Request, token: str):
    limit(request, "wizard")
    row, it = _baa_intake(request, token)
    r = baa.current(it["id"])
    a, _ = load_answers(row["id"])
    if r:     # show exactly what was signed
        blocks = baa.blocks_of(r)
        return {"enabled": True, "required": baa.required(), "status": r["status"], "record": baa.public_record(r), "blocks": blocks,
                "signature": baa.sig_block(r["ce_name"], r, ({"cs_name": r["cs_name"], "cs_title": r["cs_title"],
                                                              "cs_date": r["cs_date"]} if r["cs_name"] else None),
                                           r["agreement_date"]),
                "doc_sha256": r["doc_sha256"], "agreement_date": r["agreement_date"], "ce_name": r["ce_name"], "ce_address": r["ce_address"],
                "ready": True, "missing": [], "ba": baa.BA}
    pv = baa.preview(a)
    pv.pop("doc_text", None)
    return {**pv, "required": baa.required(), "status": "not_started", "record": None,
            "prefill": {"signer_name": (a.get("contact") or {}).get("name") or "", "signer_email": (a.get("contact") or {}).get("email") or "",
                        "signer_phone": (a.get("contact") or {}).get("phone") or ""}}


@app.post("/api/f/{token}/baa/sign")
async def baa_sign(request: Request, token: str):
    limit(request, "wizard")
    row, it = _baa_intake(request, token)
    b = await _json(request, cap=400_000)
    a, _ = load_answers(row["id"])
    try:
        out = baa.sign(it["id"], row["id"], a, b, _fwd_ip(request), request.headers.get("user-agent", ""), enc)
    except PermissionError:
        raise HTTPException(409, "This agreement is already signed.")
    except ValueError:
        raise HTTPException(409, "Please finish your practice's legal name and primary location address in Section 1 first.")
    except RuntimeError:
        raise HTTPException(409, "The agreement was updated (date or practice details changed). Please review the updated agreement and sign again.")
    except LookupError:
        raise HTTPException(404, "There is no Business Associate Agreement for this form.")
    if out.get("errors"):
        return JSONResponse(status_code=422, content={"detail": "A few details still need attention.", "errors": out["errors"]})
    audit(row["id"], "customer", "baa_signed", f"BAA record {out['id']}")
    audit(row["id"], "system", "baa_auto_countersigned",
          f"BAA record {out['id']} auto-countersigned as {baa.BA['name']}, {baa.BA['title']} at customer signing")
    return public_state(_row(row["id"]), request)


@app.get("/api/f/{token}/baa.pdf")
def baa_customer_pdf(request: Request, token: str, inline: int = 0):
    limit(request, "wizard")
    row, it = _baa_intake(request, token)
    r = baa.current(it["id"])
    if r:
        data = baa.pdf_bytes(r, "executed" if r["status"] == "countersigned" else "signed", dec)
        if not data:
            raise HTTPException(404, "The signed copy is not available.")
        return _pdf_response(data, _baa_fname(r, it, "executed" if r["status"] == "countersigned" else "signed"), bool(inline))
    a, _ = load_answers(row["id"])
    return _pdf_response(baa.draft_pdf(a), _baa_fname(None, it, "unsigned_draft"), bool(inline))


def _admin_intake(sub_id: int) -> dict:
    it = intake.by_host(sub_id)
    if not it:
        raise HTTPException(404, "This record is not a unified onboarding intake.")
    return it


# --------------------------------------------------------------------------- Genesis push (admin + box alert feed)
@app.get("/api/admin/genesis")
def admin_genesis(request: Request, ping: int = 0):
    """Genesis sync overview for the admin: configuration, counts, open alerts. No field values, payloads or token."""
    require_admin(request)
    counts = {r["status"]: r["n"] for r in db.all("SELECT status, COUNT(*) AS n FROM genesis_outbox GROUP BY status")}
    out = {"configured": genesis.configured(), "base": genesis.base_url() if genesis.configured() else "", "counts": counts,
           "alerts": genesis.alerts()}
    if ping:
        out["ping"] = genesis.ping()
    return out


@app.post("/api/admin/submissions/{sub_id}/genesis/retry")
def admin_genesis_retry(request: Request, sub_id: int):
    require_admin(request)
    it = intake.by_host(sub_id)
    if not it:
        raise HTTPException(404, "No unified intake for this form.")
    if not genesis.retry(it["id"]):
        raise HTTPException(409, "Nothing to retry (not confirmed yet, test record, or a send is in progress).")
    return genesis.admin_view(it["id"])


@app.post("/api/admin/genesis/ack")
def admin_genesis_ack(request: Request):
    require_admin(request)
    n = 0
    with db.tx() as c:
        n = c.execute("UPDATE genesis_outbox SET alert_ack_at = ? WHERE status = 'failed' AND alert_ack_at IS NULL", (iso(now()),)).rowcount
    return {"acknowledged": n}


@app.get("/api/sync/genesis-alerts")
def sync_genesis_alerts(request: Request):
    """For the box: open Genesis sync failures (safe fields only) so Scott can be emailed. Bearer SYNC_TOKEN."""
    require_sync(request)
    return {"alerts": genesis.alerts()}


@app.post("/api/sync/genesis-alerts/ack")
async def sync_genesis_alerts_ack(request: Request):
    require_sync(request)
    b = await _json(request)
    ids = b.get("intake_ids") if isinstance(b.get("intake_ids"), list) else []
    return {"acknowledged": genesis.ack_alerts(ids)}


@app.get("/api/admin/submissions/{sub_id}/baa")
def admin_baa(request: Request, sub_id: int):
    require_admin(request)
    return baa_admin(_admin_intake(sub_id))


@app.get("/api/admin/submissions/{sub_id}/baa.pdf")
def admin_baa_pdf(request: Request, sub_id: int, which: str = "latest", inline: int = 0):
    require_admin(request)
    it = _admin_intake(sub_id)
    r = baa.current(it["id"])
    if not r:
        raise HTTPException(404, "Not signed yet.")
    kind = ("executed" if r["status"] == "countersigned" else "signed") if which == "latest" else which
    data = baa.pdf_bytes(r, kind, dec)
    if not data:
        raise HTTPException(404, "That version is not available.")
    audit(sub_id, "admin", "baa_pdf_downloaded", kind)
    return _pdf_response(data, _baa_fname(r, it, kind), bool(inline))


@app.post("/api/admin/submissions/{sub_id}/baa/countersign")
async def admin_baa_countersign(request: Request, sub_id: int):
    require_admin(request)
    it = _admin_intake(sub_id)
    b = await _json(request)
    r = baa.current(it["id"])
    if not r:
        raise HTTPException(409, "The customer has not signed yet.")
    if r["status"] == "countersigned":
        raise HTTPException(409, "Already countersigned.")
    name, title = s(b.get("name"), 120), s(b.get("title"), 120)
    try:
        d = dt.date.fromisoformat(str(b.get("date") or today_local().isoformat()))
    except ValueError:
        raise HTTPException(400, "Date must be YYYY-MM-DD.")
    if not name or not title:
        raise HTTPException(400, "Name and title are required.")
    if baa.sha(baa.doc_text(baa.blocks_of(r), r["ce_name"])) != r["doc_sha256"]:
        raise HTTPException(409, "The stored document no longer matches its signed hash. Do not countersign; contact support.")
    baa.countersign(r, name, title, d.isoformat(), _fwd_ip(request), enc, dec)
    audit(sub_id, "admin", "baa_countersigned", f"BAA record {r['id']}")
    return baa_admin(it)


@app.post("/api/admin/submissions/{sub_id}/baa/reset")
async def admin_baa_reset(request: Request, sub_id: int):
    """Test records only: voids the current signature (kept as history) so the BAA can be signed again."""
    require_admin(request)
    it = _admin_intake(sub_id)
    b = await _json(request)
    if not it["is_test"]:
        raise HTTPException(403, "Only test records can be reset. A signed BAA on a real record is kept as signed.")
    if b.get("confirm") != "RESET":
        raise HTTPException(400, "Pass confirm=RESET.")
    r = baa.current(it["id"])
    if r:
        baa.void(r, s(b.get("reason") or "test reset", 200))
        audit(sub_id, "admin", "baa_reset", f"BAA record {r['id']} voided (test)")
    return baa_admin(it)


@app.get("/api/admin/settings")
def admin_settings(request: Request):
    require_admin(request)
    t = baa.template()
    return {"baa_required": baa.required(), "baa_enabled": bool(t), "baa_template_version": t["version"] if t else None}


@app.put("/api/admin/settings")
async def admin_settings_put(request: Request):
    require_admin(request)
    b = await _json(request)
    if "baa_required" in b:
        baa.set_setting("baa_required", "1" if b["baa_required"] is True else "0")
        audit(None, "admin", "setting_changed", f"baa_required={baa.required()}")
    return admin_settings(request)


@app.post("/api/sync/baa-template")
async def sync_baa_template(request: Request):
    """Loads (or re-activates) the BAA legal template. Body: {title, source, blocks:[{k,lvl,t}], signature_labels}. The text is kept
    verbatim; the three blanks of the opening paragraph must be the placeholders {{AGREEMENT_DATE}}, {{COVERED_ENTITY_NAME}},
    {{COVERED_ENTITY_ADDRESS}}. Signed records keep the version they were signed on."""
    require_sync(request)
    b = await _json(request, cap=400_000)
    try:
        out = baa.store_template(b)
    except ValueError as e:
        raise HTTPException(400, str(e))
    audit(None, "sync", "baa_template_loaded", out["version"][:16])
    return out



def answer_stats(sub_id: int) -> dict:
    """Leaf counts only (no values, no tokens) for the live record vs the latest migration snapshot."""
    a, _ = load_answers(sub_id)
    it = intake.by_host(sub_id)
    cred_n = len(nonempty_leaves(a))
    rcm_n = len(nonempty_leaves(intake.rcm_answers(it))) if it and it.get("rcm_submission_id") else 0
    secure_n = (db.one("SELECT COUNT(*) AS n FROM cred_secure WHERE submission_id = ?", (sub_id,)) or {"n": 0})["n"]
    mig = None
    if it:
        row = db.one("SELECT id, cred_answers_json, rcm_answers_json, report_json, migrated_at FROM intake_migrations "
                     "WHERE intake_id = ? ORDER BY id DESC LIMIT 1", (it["id"],))
        if row:
            try:
                cred_s = json.loads(row["cred_answers_json"] or "{}")
            except ValueError:
                cred_s = {}
            try:
                rcm_s = json.loads(row["rcm_answers_json"] or "{}")
            except ValueError:
                rcm_s = {}
            try:
                report = json.loads(row["report_json"] or "{}")
            except ValueError:
                report = {}
            mig = {"id": row["id"], "migrated_at": row["migrated_at"],
                   "cred_leaves": len(nonempty_leaves(cred_s)), "rcm_leaves": len(nonempty_leaves(rcm_s)),
                   "report_old_answers": (report or {}).get("old_answers")}
            live_c, live_r = set(nonempty_leaves(a)), set(nonempty_leaves(intake.rcm_answers(it) if it else {}))
            snap_c, snap_r = set(nonempty_leaves(cred_s)), set(nonempty_leaves(rcm_s))
            mig["cred_missing"] = sorted(snap_c - live_c)
            mig["cred_extra"] = sorted(live_c - snap_c)
            mig["rcm_missing"] = sorted(snap_r - live_r)
            mig["rcm_extra"] = sorted(live_r - snap_r)
    hist_n = (db.one("SELECT COUNT(*) AS n FROM cred_answer_history WHERE submission_id = ?", (sub_id,)) or {"n": 0})["n"]
    return {"cred_leaves": cred_n, "rcm_leaves": rcm_n, "secure_paths": secure_n, "history_rows": hist_n, "migration": mig}


def _keep_current_identity(current: dict, merged: dict) -> dict:
    """When restoring, do not overwrite a legal name or primary address already present on the live record."""
    name = str(((current.get("business") or {}) if isinstance(current.get("business"), dict) else {}).get("legal_name") or "").strip()
    if name:
        merged.setdefault("business", {})["legal_name"] = name
    clocs = current.get("locations") if isinstance(current.get("locations"), list) else []
    mlocs = merged.get("locations") if isinstance(merged.get("locations"), list) else []
    c0 = clocs[0] if clocs and isinstance(clocs[0], dict) else {}
    if any(str(c0.get(k) or "").strip() for k in ("street1", "city", "state", "zip")):
        if not mlocs:
            merged["locations"] = [dict(c0)]
        else:
            m0 = dict(mlocs[0]) if isinstance(mlocs[0], dict) else {}
            for k in ("street1", "street2", "city", "state", "zip"):
                if str(c0.get(k) or "").strip():
                    m0[k] = c0[k]
            merged["locations"] = [m0] + list(mlocs[1:])
    return merged


def restore_secure_from_snapshot(sid: int, secure: dict) -> int:
    """Re-inserts still-encrypted blobs that are missing. Does not decrypt or overwrite a newer value at the same path."""
    if not isinstance(secure, dict) or not secure:
        return 0
    n = 0
    t = iso(now())
    with db.tx() as conn:
        have = {r["path"] for r in conn.execute("SELECT path FROM cred_secure WHERE submission_id = ?", (sid,))}
        for path, enc in secure.items():
            if not isinstance(path, str) or not isinstance(enc, str) or not enc or path in have:
                continue
            kind = path.rsplit(".", 1)[-1]
            if kind not in ("tin", "ssn", "dob", "home_street", "routing", "account"):
                continue
            conn.execute("INSERT OR IGNORE INTO cred_secure (submission_id, path, kind, value_enc, masked, updated_at) VALUES (?,?,?,?,?,?)",
                         (sid, path, kind, enc, "••••", t))
            n += 1
    return n


@app.get("/api/admin/submissions/{sub_id}/answer-stats")
def admin_answer_stats(request: Request, sub_id: int):
    require_admin(request)
    _admin_intake = _row(sub_id)
    if not _admin_intake:
        raise HTTPException(404, "not found")
    return answer_stats(sub_id)


@app.get("/api/admin/submissions/{sub_id}/answer-history")
def admin_answer_history(request: Request, sub_id: int):
    """Ids and counts only — no answer values and no ciphertext."""
    require_admin(request)
    if not _row(sub_id):
        raise HTTPException(404, "not found")
    rows = db.all("SELECT id, written_at, actor, reason, step, leaf_count, removed_leaves FROM cred_answer_history "
                  "WHERE submission_id = ? ORDER BY id DESC LIMIT 50", (sub_id,))
    return {"submission_id": sub_id, "history": rows}


@app.post("/api/admin/submissions/{sub_id}/answers")
async def admin_put_answers(request: Request, sub_id: int):
    """Admin merge-save. allow_large_clear is honored only here (and on restore), never on the customer PUT."""
    require_admin(request)
    row = _row(sub_id)
    if not row:
        raise HTTPException(404, "not found")
    body = await _json(request)
    a = body.get("answers") if isinstance(body.get("answers"), dict) else {}
    st = body.get("step")
    it = intake.by_host(row["id"])
    step = st if isinstance(st, int) and (st in intake.VALID_STEPS if it else 0 <= st <= 8) else None
    out = save_answers_db(row, a, step, actor="admin", allow_large_clear=bool(body.get("allow_large_clear")),
                          reason=str(body.get("reason") or "admin_save")[:40])
    if it and a:
        intake_after_save(it, load_answers(row["id"])[0], {}, [])
    audit(sub_id, "admin", "answers_saved", f"removed={out.get('removed')} leaves={out.get('leaf_count')}")
    return {"ok": True, **out, "stats": answer_stats(sub_id)}


@app.post("/api/admin/submissions/{sub_id}/answers/restore")
async def admin_restore_answers(request: Request, sub_id: int):
    """Restore stored answers from the pre-migration snapshot or from a history row. Counts only in the response."""
    require_admin(request)
    row = _row(sub_id)
    if not row:
        raise HTTPException(404, "not found")
    body = await _json(request)
    if s(body.get("confirm"), 20) != "RESTORE":
        raise HTTPException(400, "confirm=RESTORE required")
    source = s(body.get("source"), 20)
    current, _ = load_answers(sub_id)
    snapshot, secure, meta = None, {}, {}
    it = intake.by_host(sub_id)
    if source == "history":
        hid = body.get("history_id")
        if not isinstance(hid, int):
            raise HTTPException(400, "history_id required")
        h = db.one("SELECT * FROM cred_answer_history WHERE id = ? AND submission_id = ?", (hid, sub_id))
        if not h:
            raise HTTPException(404, "history row not found")
        snapshot = json.loads(h["answers_json"] or "{}")
        secure = json.loads(h["secure_json"] or "{}") if h["secure_json"] else {}
        meta = {"history_id": hid, "written_at": h["written_at"]}
        rcm_snap = {}
    elif source == "migration":
        if not it:
            raise HTTPException(404, "not a unified intake")
        m = db.one("SELECT * FROM intake_migrations WHERE intake_id = ? ORDER BY id DESC LIMIT 1", (it["id"],))
        if not m:
            raise HTTPException(404, "no migration snapshot")
        snapshot = json.loads(m["cred_answers_json"] or "{}")
        meta = {"migration_id": m["id"], "migrated_at": m["migrated_at"]}
        # RCM snapshot is applied below after the cred write
        rcm_snap = json.loads(m["rcm_answers_json"] or "{}") if m["rcm_answers_json"] else {}
    else:
        raise HTTPException(400, "source must be history or migration")
    if not isinstance(snapshot, dict):
        raise HTTPException(400, "snapshot is unreadable")
    # Use the snapshot as a field-level patch (fills wiped fields; does not invent missing ones) and keep the
    # live legal name / primary address when they are already set.
    merged = _keep_current_identity(current, merge_answers(current, snapshot))
    before = answer_stats(sub_id)
    out = save_answers_db(row, merged, None, actor="admin", allow_large_clear=True, reason=f"restore_{source}")
    restored_secure = restore_secure_from_snapshot(sub_id, secure) if secure else 0
    rcm_restored = False
    if it:
        # write-through first (identity -> RCM), then re-apply the RCM snapshot so write-through cannot shrink it
        intake_after_save(it, load_answers(sub_id)[0], {}, [])
    if source == "migration" and it and it.get("rcm_submission_id"):
        R = intake._rcm()
        rrow = R.db.one("SELECT * FROM rcm_submissions WHERE id = ?", (it["rcm_submission_id"],))
        if rrow and rcm_snap:
            R.save_answers_db(rrow, rcm_snap, None, None, actor="admin", allow_large_clear=True, reason="restore_migration")
            rcm_restored = True
    after = answer_stats(sub_id)
    audit(sub_id, "admin", "answers_restored", f"source={source} cred_leaves {before['cred_leaves']}->{after['cred_leaves']} secure+{restored_secure}")
    return {"ok": True, "source": source, "meta": meta, "before": before, "after": after,
            "secure_restored": restored_secure, "rcm_snapshot_applied": rcm_restored, "save": {k: out.get(k) for k in ("leaf_count", "removed", "history_id")}}


def _milestone_feed(it: dict, host: dict) -> dict:
    from . import milestone
    a, _ = load_answers(it["host_submission_id"]) if it.get("host_submission_id") else ({}, None)
    a = intake.enrich_answers(it, a)
    tin = "business.tin" in set(secure_map(it["host_submission_id"])) if it.get("host_submission_id") else False
    return milestone.feed_fields(it, a, recap_public(it["host_submission_id"]), payments_public(it["host_submission_id"]), tin)


@app.post("/api/sync/chs-ids")
async def sync_chs_ids(request: Request):
    """CHS Customer IDs minted on the box (t525u). Merge-only: fills blanks on projects / intakes / customer directory, reports conflicts."""
    require_sync(request)
    from . import chs_ids
    b = await _json(request)
    items = b.get("items") if isinstance(b.get("items"), list) else []
    if len(items) > 2000:
        raise HTTPException(400, "Too many items.")
    res = chs_ids.set_ids(items)
    audit(None, "sync", "chs_ids", f"items={len(items)} filled={res['filled']} conflicts={len(res['conflicts'])}")
    return res


@app.get("/api/sync/intakes")
def sync_intakes(request: Request):
    """Feed for the box: every unified intake with its phases (no answers, no tokens)."""
    require_sync(request)
    from . import chs_ids
    chs_ids.ensure_schema()
    out = []
    for it in db.all("SELECT * FROM intake_deals ORDER BY id"):
        host = _row(it["host_submission_id"]) or {}
        out.append({"intake_id": it["id"], "deal_id": it["deal_id"], "hubspot_deal_id": it["hubspot_deal_id"],
                     "chs_customer_id": it.get("chs_customer_id"), "hubspot_company_id": it.get("hubspot_company_id"),
                     "customer_id": it["customer_id"], "practice_name": it["practice_name"], "products": intake.products(it),
                     "status": host.get("status"), "intake_status": it["status"], "completeness_pct": host.get("completeness_pct"),
                     "host_submission_id": it["host_submission_id"], "rcm_submission_id": it["rcm_submission_id"],
                     "is_test": bool(it["is_test"]), "identity_verified_at": it["identity_verified_at"], "submitted_at": it["submitted_at"],
                     "phases": db.all("SELECT phase, seq, status, data_complete_at FROM intake_phases WHERE intake_id = ? ORDER BY seq",
                                      (it["id"],)), "baa": baa_feed(it),
                     "milestone": _milestone_feed(it, host),
                     "answers": answer_stats(it["host_submission_id"])})
    return {"generated_at": iso(now()), "intakes": out}

# Prefill (Pending CW onboarding): only these verified, non-sensitive public fields may be set by the box.
PREFILL_ALLOWED = {
    "contact": {"name", "email", "phone"},
    "business": {"legal_name", "dba_yn", "dba_name", "specialty", "npi_status", "type2_npi"},
    "practice": {"phone", "fax", "email", "website", "mailing"},
}


def _merge_prefill(answers: dict, prefill: Any) -> None:
    if not isinstance(prefill, dict):
        return
    for sec, keys in PREFILL_ALLOWED.items():
        src = prefill.get(sec)
        if not isinstance(src, dict):
            continue
        dst = answers.setdefault(sec, {})
        for k in keys:
            v = src.get(k)
            if k == "mailing":
                if isinstance(v, dict):
                    dst["mailing"] = {a: s(v.get(a), 200) for a in ADDR if v.get(a)}
            elif isinstance(v, (str, int)) and str(v).strip():
                dst[k] = s(v, 200)


@app.get("/api/sync/clarifications")
def sync_clarifications(request: Request, deal_id: int):
    """Questions and the customer's answers for a provisioned deal (bearer SYNC_TOKEN). For the box sync / PM follow-up."""
    require_sync(request)
    p = db.one("SELECT submission_id FROM cred_provisions WHERE deal_id = ?", (deal_id,))
    if not p:
        raise HTTPException(404, "not provisioned")
    return {"deal_id": deal_id, "submission_id": p["submission_id"], "items": clarifications(p["submission_id"])}


@app.get("/api/admin/sync-status")
def admin_sync_status(request: Request):
    require_admin(request)
    m = db.one("SELECT value FROM cred_meta WHERE key = 'last_sync_pull'")
    d = db.one("SELECT COUNT(*) AS n, MAX(pushed_at) AS at FROM cred_customer_directory")
    return {"last_sync_pull": m["value"] if m else None, "directory_count": d["n"] if d else 0, "directory_pushed_at": d["at"] if d else None}


# --------------------------------------------------------------------------- Qwilr recap + payment schedule + quick-pay + Stripe
# One shared implementation for both wizards (shared/kickoff.py); tables cred_deal_recap / cred_payments / cred_billing.
from shared import kickoff as _kick  # noqa: E402

KB = _kick.Kickoff("cred", db, "cred_submissions", audit, now, iso, today_local,
                   project_label="Initial credentialing project", maint_label="Monthly credentialing maintenance",
                   maint_wait="Invoiced separately · starts when your credentialing project is complete", product="Credentialing Kickoff")


def _sub_for_deal(deal_id: int | None, hs_id: str) -> int | None:
    if hs_id:
        r = db.one("SELECT submission_id FROM cred_hubspot_deals WHERE hubspot_deal_id = ?", (hs_id,))
        if r:
            return r["submission_id"]
    if isinstance(deal_id, int):
        r = db.one("SELECT submission_id FROM cred_provisions WHERE deal_id = ?", (deal_id,)) or \
            db.one("SELECT submission_id FROM cred_customer_links WHERE deal_id = ? ORDER BY submission_id LIMIT 1", (deal_id,))
        if r:
            return r["submission_id"]
    return None


def _on_published(sub_id: int, vals: dict) -> None:
    if isinstance(vals.get("provider_count"), int):
        db.execute("UPDATE cred_submissions SET providers_expected = COALESCE(providers_expected, ?) WHERE id = ?", (vals["provider_count"], sub_id))


def _milestone_public(sub_id: int, it, a) -> dict | None:
    if not it:
        return None
    from . import milestone
    tin = "business.tin" in set(secure_map(sub_id))
    return milestone.snapshot(it, a, recap_public(sub_id), payments_public(sub_id), tin)


def recap_public(sub_id: int) -> dict | None:
    return KB.recap_public(sub_id)


def payments_public(sub_id: int) -> dict | None:
    return KB.payments_public(sub_id)


def billing_admin(sub_id: int) -> dict:
    return KB.billing_admin(sub_id)


def apply_recap(sub_id: int, b: dict, deal_id: int | None, hs_id: str) -> dict:
    return KB.apply_recap(sub_id, b, deal_id, hs_id, _on_published)


_kick.install_routes(app, KB, _kick.SimpleNamespace(
    limit=limit, sub_by_token=sub_by_token, row=_row, public_state=public_state, require_admin=require_admin, require_sync=require_sync,
    sub=_sub, json=_json, base_url=base_url, mount=MOUNT_PREFIX, title="Credentialing Kickoff", fwd_ip=_fwd_ip,
    practice=lambda r: r["legal_name"] or r["invited_practice"] or "Your practice",
    email=lambda r: r["contact_email"] or r["invited_contact_email"] or None,
    sub_for_deal=_sub_for_deal, on_published=_on_published))


# --------------------------------------------------------------------------- migration (bearer SYNC_TOKEN)
def _sqlite_tables() -> list[str]:
    return [r["name"] for r in db.all("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]


@app.get("/api/sync/migration/counts")
def migration_counts(request: Request):
    """Row count per table (no values). Bearer SYNC_TOKEN."""
    require_sync(request)
    return {"tables": {t: db.one(f'SELECT COUNT(*) AS n FROM "{t}"')["n"] for t in _sqlite_tables()},
            "encrypted_values": {k: db.one(q)["n"] for k, q in {"cred_secure": "SELECT COUNT(*) AS n FROM cred_secure", "cred_upload_blobs": "SELECT COUNT(*) AS n FROM cred_upload_blobs"}.items()}}


@app.get("/api/sync/migration/export")
def migration_export(request: Request):
    """Consistent SQLite backup of this service's database (encrypted columns stay encrypted). Bearer SYNC_TOKEN."""
    require_sync(request)
    audit(None, "sync", "migration_export", "full database backup requested")
    import sqlite3 as _sq, tempfile as _tf
    fd, tmp = _tf.mkstemp(suffix=".db")
    os.close(fd)
    try:
        src = _sq.connect(db.SQLITE_PATH, timeout=10)
        dst = _sq.connect(tmp)
        src.backup(dst)
        dst.close()
        src.close()
        data = open(tmp, "rb").read()
    finally:
        os.remove(tmp)
    return Response(data, media_type="application/octet-stream", headers={"Cache-Control": "no-store"})


@app.post("/api/sync/migration/import")
async def migration_import(request: Request):
    """One-time import of a legacy service's SQLite backup. Bearer SYNC_TOKEN. Refused once anything real exists here
    (submissions) or after a previous import, so it cannot overwrite live data. The upload is integrity-checked first."""
    require_sync(request)
    import sqlite3 as _sq, tempfile as _tf
    if db.one("SELECT value FROM cred_meta WHERE key = 'migration_imported_at'"):
        raise HTTPException(409, "Already imported.")
    if db.one("SELECT COUNT(*) AS n FROM cred_submissions")["n"]:
        raise HTTPException(409, "Target already has submissions; refusing to overwrite.")
    raw = await request.body()
    if not raw.startswith(b"SQLite format 3\x00") or len(raw) > 200 * 1024 * 1024:
        raise HTTPException(400, "Not a SQLite database.")
    fd, tmp = _tf.mkstemp(suffix=".db", dir=os.path.dirname(db.SQLITE_PATH) or None)
    os.close(fd)
    try:
        open(tmp, "wb").write(raw)
        src = _sq.connect(tmp)
        if src.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            src.close()
            raise HTTPException(400, "Integrity check failed.")
        counts = {r[0]: src.execute(f'SELECT COUNT(*) FROM "{r[0]}"').fetchone()[0]
                  for r in src.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        with db._lock:
            dst = _sq.connect(db.SQLITE_PATH, timeout=30)
            src.backup(dst)
            dst.close()
        src.close()
    finally:
        os.remove(tmp)
    db.init()  # adds any tables/columns newer than the legacy schema
    KB.init()
    db.execute("INSERT OR REPLACE INTO cred_meta (key, value) VALUES ('migration_imported_at', ?)", (iso(now()),))
    return {"imported": True, "tables": counts}


# (one-time secure transfer endpoint used for the 2026-11-30 migration was removed after it succeeded)


# --------------------------------------------------------------------------- onboarding v2: Projects DB (steps 5, 7, 8, 9)
STAFF_RE = re.compile(r"[^A-Za-z0-9 .,'@_-]")


def _actor(request: Request) -> str:
    """SSO mode: the signed-in Google e-mail. Password mode (rollback): the shared password has no identity, so the grid sends
    the person's typed name (X-Staff-Name)."""
    if sso.sso_enabled() and sso.actor(""):
        return sso.actor("")[:80]
    name = STAFF_RE.sub("", (request.headers.get("x-staff-name") or "").strip())[:60]
    return f"staff:{name}" if name else "staff"


def _project_or_404(pid: int) -> dict:
    d = projects.detail(pid)
    if not d:
        raise HTTPException(404, "Project not found.")
    return d


@app.get("/api/admin/projects")
def admin_projects(request: Request):
    require_admin(request)
    return {"rows": projects.list_rows(), "columns": list(projects.GRID_COLUMNS), "editable": list(projects.EDITABLE),
            "statuses": projects.STATUSES, "products": list(projects.PRODUCTS), "config": projects.config_view()}


@app.get("/api/admin/projects.csv")
def admin_projects_csv(request: Request):
    require_admin(request)
    return Response(projects.csv_text(projects.list_rows()), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="projects-{today_local().isoformat()}.csv"'})


@app.get("/api/admin/projects/{pid}")
def admin_project(request: Request, pid: int):
    require_admin(request)
    return _project_or_404(pid)


@app.post("/api/admin/projects")
async def admin_project_add(request: Request):
    require_admin(request)
    b = await _json(request)
    try:
        row = projects.add(b.get("fields") if isinstance(b.get("fields"), dict) else {}, _actor(request))
    except projects.GridError as exc:
        raise HTTPException(400, str(exc))
    return _project_or_404(row["id"])


@app.patch("/api/admin/projects/{pid}")
async def admin_project_patch(request: Request, pid: int):
    """Merge-only cell edits: only the keys in fields change. if_updated_at (optional) refuses stale edits with 409."""
    require_admin(request)
    b = await _json(request)
    f = b.get("fields") if isinstance(b.get("fields"), dict) else {}
    if not f:
        raise HTTPException(400, "Nothing to change.")
    try:
        projects.patch(pid, f, _actor(request), b.get("if_updated_at") if isinstance(b.get("if_updated_at"), str) else None)
    except KeyError:
        raise HTTPException(404, "Project not found.")
    except projects.GridError as exc:
        if str(exc) == "conflict":
            raise HTTPException(409, "Someone else changed this row. Reload to see the latest values.")
        raise HTTPException(400, str(exc))
    return _project_or_404(pid)


@app.delete("/api/admin/projects/{pid}")
def admin_project_delete(request: Request, pid: int, confirm: str = ""):
    require_admin(request)
    if confirm != "DELETE":
        raise HTTPException(400, "Add confirm=DELETE to delete a project row.")
    if not projects.delete(pid, _actor(request)):
        raise HTTPException(404, "Project not found.")
    return {"deleted": pid}


@app.get("/api/admin/project-settings")
def admin_project_settings(request: Request):
    require_admin(request)
    return projects.config_view()


@app.put("/api/admin/project-settings")
async def admin_project_settings_put(request: Request):
    require_admin(request)
    b = await _json(request)
    for k, v in b.items():
        if k in projects.CONFIG_KEYS and isinstance(v, str):
            v = v.strip()[:20000] if k in projects.TEXT_SETTINGS else v.strip()[:400 if k in projects.LIST_SETTINGS else 200]
            if k in projects.LIST_SETTINGS:
                bad = [x for x in re.split(r"[,;\s]+", v) if x and x != "*" and not projects.EMAIL_RE.match(x)]
                if bad:
                    raise HTTPException(400, f"{k}: not a valid email address: {bad[0][:60]}")
            elif v and k not in projects.TEXT_SETTINGS and not k.endswith("_name") and not projects.EMAIL_RE.match(v):
                raise HTTPException(400, f"{k}: not a valid email address.")
            projects.set_setting(k, v)
            audit(None, "admin", "setting_changed", k)
    return projects.config_view()


@app.get("/api/admin/quickbooks-queue")
def admin_quickbooks_queue(request: Request, status: str = "pending"):
    require_admin(request)
    return {"queue": qb.pending(include_blocked=True), "config": projects.config_view()["quickbooks"]}


@app.get("/api/sync/projects")
def sync_projects(request: Request):
    require_sync(request)
    return {"projects": projects.sync_feed()}


@app.get("/api/sync/project-notifications")
def sync_project_notifications(request: Request, status: str = "queued"):
    require_sync(request)
    return {"notifications": projects.notifications(status if status in ("queued", "delivered", "cancelled") else "queued")}


@app.post("/api/sync/project-notifications/ack")
async def sync_project_notifications_ack(request: Request):
    require_sync(request)
    b = await _json(request)
    return {"acknowledged": projects.ack_notifications(b.get("ids") if isinstance(b.get("ids"), list) else [], s(b.get("delivered_by"), 80))}


@app.post("/api/sync/project-messages")
async def sync_project_messages(request: Request):
    """Project email repository ingest: parsed messages (from, to, cc, subject, date, snippet, message_id) filed by +proj-<id>."""
    require_sync(request)
    b = await _json(request)
    msgs = b.get("messages") if isinstance(b.get("messages"), list) else ([b] if b.get("message_id") else [])
    return projects.ingest(msgs, s(b.get("source"), 40) or "api")


@app.patch("/api/sync/projects/{pid}")
async def sync_project_patch(request: Request, pid: int):
    """Merge-only edit of one project (sync token), same validation and change log as the grid. Only the keys sent are changed. Editing these cells
    queues no email and no QuickBooks / Genesis work (only a status change to Complete can queue QuickBooks recurring items, as in the grid)."""
    require_sync(request)
    b = await _json(request)
    f = b.get("fields") if isinstance(b.get("fields"), dict) else {}
    if not f:
        raise HTTPException(400, "Nothing to change.")
    try:
        projects.patch(pid, f, "sync:project-update", source="sync")
    except KeyError:
        raise HTTPException(404, "Project not found.")
    except projects.GridError as exc:
        raise HTTPException(400, str(exc))
    return _project_or_404(pid)


@app.post("/api/sync/projects/load")
async def sync_projects_load(request: Request):
    """Bulk-load grid rows from a deal list (sync token). Default is a DRY RUN. replace_all additionally HARD-deletes every project and its
    dependent rows first and needs confirm='DELETE ALL PROJECTS'. Rows are created like '+ Add row': no email, QuickBooks or Genesis side effects."""
    require_sync(request)
    b = await _json(request)
    rows = b.get("projects") if isinstance(b.get("projects"), list) else []
    if len(rows) > 300:
        raise HTTPException(400, "Too many rows.")
    replace_all = b.get("replace_all") is True
    dry = b.get("dry_run") is not False
    if replace_all and not dry and b.get("confirm") != "DELETE ALL PROJECTS":
        raise HTTPException(400, "replace_all needs confirm='DELETE ALL PROJECTS'.")
    try:
        out = projects.load_deals(rows, "sync:deal-load", replace_all=replace_all, dry_run=dry)
    except projects.GridError as exc:
        raise HTTPException(400, str(exc))
    if not dry:
        audit(None, "sync", "projects_load", f"replace_all={replace_all} rows={len(rows)}")
    return out


@app.post("/api/sync/project-staff")
async def sync_project_staff(request: Request):
    """Known staff list for Lead matching (the box pushes customers.db resources: name + email only)."""
    require_sync(request)
    b = await _json(request)
    if not isinstance(b.get("staff"), list):
        raise HTTPException(400, "staff must be a list of {name, email}.")
    return {"ok": True, "count": projects.set_staff(b["staff"])}


@app.post("/api/sync/project-team")
async def sync_project_team(request: Request):
    """AE (HubSpot deal owner) for a deal's intake / project. Merge-only: never overwrites a value staff already set."""
    require_sync(request)
    b = await _json(request)
    it = None
    if isinstance(b.get("intake_id"), int):
        it = intake.by_id(b["intake_id"])
    if not it and isinstance(b.get("deal_id"), int):
        it = db.one("SELECT * FROM intake_deals WHERE deal_id = ?", (b["deal_id"],))
    if not it and s(b.get("hubspot_deal_id"), 30):
        it = db.one("SELECT * FROM intake_deals WHERE hubspot_deal_id = ?", (s(b.get("hubspot_deal_id"), 30),))
    if not it:
        raise HTTPException(404, "No intake for that deal.")
    projects.set_team(it, b.get("ae_name"), b.get("ae_email"))
    return {"intake_id": it["id"], "project": projects.public_row(projects.by_intake(it["id"]))}


@app.get("/api/sync/quickbooks-queue")
def sync_quickbooks_queue(request: Request):
    """Alias of /api/sync/qb/pending (kept for the first draft of the box job)."""
    require_sync(request)
    return {"queue": qb.pending(include_test=False)}


# ---- QuickBooks queue for the connector sync job (bearer CRED_SYNC_TOKEN). The suite never calls QuickBooks itself.
@app.get("/api/sync/qb/pending")
def sync_qb_pending(request: Request, include_blocked: int = 0, include_test: int = 0):
    """Ready items. Test records (is_test) are left out unless include_test=1, so synthetic projects never reach QuickBooks."""
    require_sync(request)
    return {"items": qb.pending(include_blocked=bool(include_blocked), include_test=bool(include_test))}


@app.get("/api/sync/qb/items/{qid}")
def sync_qb_item(request: Request, qid: int):
    require_sync(request)
    r = qb.item(qid)
    if not r:
        raise HTTPException(404, "No such QuickBooks queue item.")
    return r


@app.post("/api/sync/qb/items/{qid}/synced")
async def sync_qb_synced(request: Request, qid: int):
    require_sync(request)
    b = await _json(request)
    try:
        return qb.mark_synced(qid, s(b.get("qbo_id"), 64), s(b.get("doc_number"), 40), bool(b.get("matched_existing")),
                              "sync:" + (s(b.get("by"), 60) or "qbo-connector"))
    except KeyError:
        raise HTTPException(404, "No such QuickBooks queue item.")
    except qb.QBError as e:
        raise HTTPException(409, str(e))


@app.post("/api/sync/qb/items/{qid}/failed")
async def sync_qb_failed(request: Request, qid: int):
    require_sync(request)
    b = await _json(request)
    try:
        return qb.mark_failed(qid, s(b.get("error"), 1000), "sync:" + (s(b.get("by"), 60) or "qbo-connector"))
    except KeyError:
        raise HTTPException(404, "No such QuickBooks queue item.")
    except qb.QBError as e:
        raise HTTPException(409, str(e))
