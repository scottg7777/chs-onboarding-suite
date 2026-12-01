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

from . import billing, db, exports, lookups, tasks as taskgen
from .validation import (UPLOAD_LABELS, CHOICES, CREDENTIALS, DAYS, LABELS, MAX_PROVIDERS, SECURE_KINDS, STATES, account_valid, dob_valid,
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
             "provider_board": "prov"}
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
               (sub_id, iso(now()), actor, action, detail[:300]))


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
        raise HTTPException(410, "This link has expired. Please ask your CHS / PPS contact for a fresh one.")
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
    if kind == "tin":
        return f"••-•••{v[-4:]}"
    if kind == "ssn":
        return f"•••-••-{v[-4:]}"
    if kind == "dob":
        return f"••/••/{v[:4]}"
    if kind in ("routing", "account"):
        return "•" * 5 + v[-4:]
    return "On file (encrypted)"


def secure_kind(path: str) -> str | None:
    if path == "business.tin":
        return "tin"
    if path in ("banking.routing", "banking.account"):
        return path.split(".")[1]
    m = re.fullmatch(r"(owners|providers)\.([a-z0-9]{6,16})\.(ssn|dob|home_street)", path)
    if m and not (m.group(1) == "providers" and m.group(3) == "home_street"):
        return m.group(3)
    return None


def secure_map(sub_id: int) -> dict[str, str]:
    return {r["path"]: r["masked"] for r in db.all("SELECT path, masked FROM cred_secure WHERE submission_id = ?", (sub_id,))}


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
             "hospitals": "hospitals", "gaps": "gaps", "existing_enrollments": "existing_enrollments"}
PROV_DATES = {"start_date", "dea_exp", "board_exp", "mal_exp"}
PROV_LONG = {"education", "training", "hospitals", "gaps", "existing_enrollments"}
PROV_CHOICE = {"dea_yn": "provider.dea_yn", "board": "provider.board", "caqh_status": "provider.caqh_status",
               "caqh_access": "provider.caqh_access", "pecos_access": "provider.pecos_access"}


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
        "locations": [{k: l[k] or "" for k in ("name", "street1", "street2", "city", "state", "zip", "county", "phone", "landlord",
                                                "lease_start", "lease_end")} for l in locs],
        "coverage": {"clia": g("clia"), "clia_number": g("clia_number"), "gl": g("gl_coverage"), "gl_carrier": g("gl_carrier"),
                     "gl_policy": g("gl_policy"), "gl_eff": g("gl_effective"), "gl_exp": g("gl_expiration"), "wc": g("wc_coverage"),
                     "wc_carrier": g("wc_carrier"), "wc_policy": g("wc_policy"), "wc_eff": g("wc_effective"), "wc_exp": g("wc_expiration")},
        "banking": {"doc_type": g("eft_doc_type"), "bank_name": g("bank_name"), "account_name": g("bank_account_name"),
                    "account_type": g("bank_account_type")},
        "providers": {"roster": bool(r["providers_roster"]), "expected": r["providers_expected"],
                      "list": [dict({k: p[c] or "" for k, c in PROV_COLS.items()}, uid=p["uid"], first=p["first_name"] or "",
                                    last=p["last_name"] or "", licenses=lic.get(p["id"], [])) for p in provs]},
        "payers": {"selected": {p["payer_key"]: {"name": p["payer_name"], "group": p["payer_group"] or "", "program": p["program"],
                                                 "states": [x for x in (p["states"] or "").split(",") if x],
                                                 "stedi_payer_id": p["stedi_payer_id"] or "", "in_network": p["in_network"] or ""} for p in pay},
                   "other": g("payers_other"), "workers_comp": g("workers_comp_text")},
    }
    return a, r


def upload_counts(sub_id: int) -> dict[str, int]:
    out: dict[str, int] = {}
    for u in db.all("SELECT kind, ref FROM cred_uploads WHERE submission_id = ?", (sub_id,)):
        k = f"{u['kind']}:{u['ref']}" if u["ref"] else u["kind"]
        out[k] = out.get(k, 0) + 1
    return out


def _addr_cols(prefix: str, d: dict) -> dict:
    return {prefix + k: (st2(d.get(k)) if k == "state" else s(d.get(k), 200 if "street" in k else 100)) for k in ADDR}


def save_answers_db(row: dict, a: dict, step: int | None) -> None:
    """Writes the wizard payload into the normalized tables (sensitive values are handled by save_secure)."""
    sid = row["id"]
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
    if step is not None:
        cols["current_step"] = step
    tm = lambda v: v if re.fullmatch(r"\d{2}:\d{2}", s(v, 5)) else ""
    with db.tx() as conn:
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
                         "lease_start, lease_end) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (sid, i + 1, s(l.get("name"), 200), s(l.get("street1"), 200), s(l.get("street2"), 200), s(l.get("city"), 100),
                          st2(l.get("state")), s(l.get("zip"), 10), s(l.get("county"), 80), norm_phone(l.get("phone")),
                          s(l.get("landlord"), 200), dstr(l.get("lease_start")), dstr(l.get("lease_end"))))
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
                             else norm_phone(v) if k == "phone" else st2(v) if k == "dea_state" else s(v, 2000 if k in PROV_LONG else 200))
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
    errs = validate(a, upload_counts(sub_id), set(secure_map(sub_id)), today_local())
    if extra_errors:
        errs.update(extra_errors)
    total = len(validate(blank_like(a), {}, set(), today_local())) or 1
    pct = max(0, min(100, round(100 * (1 - len(errs) / max(total, len(errs)))))) if r["status"] in EDITABLE else 100
    db.execute("UPDATE cred_submissions SET completeness_pct = ? WHERE id = ?", (pct, sub_id))
    by_step: dict[int, list[str]] = defaultdict(list)
    for k in errs:
        by_step[step_of(k)].append(k)
    return {"errors": errs, "errors_by_step": by_step, "completeness_pct": pct}


def blank_like(a: dict) -> dict:
    keep = {"count", "location_count", "kind", "dba_yn", "license", "npi_status", "mode", "mailing_same", "remit_mode", "clia", "gl",
            "wc", "caqh_status", "caqh_access", "dea_yn", "board", "uid", "ein_registered", "roster", "hours_same_all"}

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
    return {"status": r["status"], "current_step": r["current_step"], "answers": a, "masks": secure_map(row["id"]),
            "uploads": uploads_public(row["id"]), "resume_link": f"{base_url(request)}/f/{r['token']}",
            "expires_at": r["expires_at"], "submitted_at": r["submitted_at"], "edit_count": r["edit_count"],
            "invited_practice": r["invited_practice"] or "", "invited_contact_name": r["invited_contact_name"] or "",
            "clarifications": clarifications(row["id"], customer_only=True), "recap": recap_public(row["id"]),
            "payments": payments_public(row["id"]), "lookups": {"usps": lookups.usps_enabled()}, **ev}


def clarifications(sub_id: int, customer_only: bool = False) -> list[dict]:
    """Questions to confirm (from the Pending CW onboarding match). Customer view hides internal items and dismissed ones."""
    q = "SELECT id, seq, qkey, topic, question, context, audience, status, answer, answered_at, source, created_at FROM cred_clarifications WHERE submission_id = ?"
    if customer_only:
        q += " AND audience = 'customer' AND status IN ('open', 'answered')"
    rows = db.all(q + " ORDER BY seq, id", (sub_id,))
    if customer_only:
        rows = [{k: r[k] for k in ("id", "topic", "question", "context", "status", "answer")} for r in rows]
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
        if db.one("SELECT id FROM cred_clarifications WHERE submission_id = ? AND qkey = ?", (sub_id, qkey)):
            continue
        db.execute("INSERT INTO cred_clarifications (submission_id, seq, qkey, topic, question, context, audience, status, source, created_at) "
                   "VALUES (?,?,?,?,?,?,?,?,?,?)", (sub_id, base + i + 1, qkey, s(it.get("topic"), 80), question, s(it.get("context"), 600),
                                                     aud, "open", s(it.get("source"), 80) or "pending_cw", iso(now())))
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
    return _page("wizard.html")


@app.get("/admin")
def admin_page(request: Request):
    limit(request, "page")
    return _page("admin.html")


@app.get("/robots.txt", response_class=PlainTextResponse)
def robots():
    return "User-agent: *\nDisallow: /\n"


@app.get("/healthz")
def healthz():
    return {"ok": True, "store": "sqlite", "encryption": bool(FERNET)}


@app.get("/api/lists")
def lists(request: Request):
    limit(request, "wizard")
    return {"states": STATES, "state_names": STATE_NAMES, "specialties": SPECIALTIES, "ehrs": EHRS, "credentials": CREDENTIALS,
            "choices": CHOICES, "labels": LABELS, "upload_kinds": UPLOAD_KINDS, "allowed_ext": sorted(UPLOAD_EXT),
            "max_upload_mb": MAX_UPLOAD // (1024 * 1024), "max_providers": MAX_PROVIDERS,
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
    step = st if isinstance(st, int) and 0 <= st <= 8 else None
    save_answers_db(row, a, step)
    sens = body.get("sensitive") if isinstance(body.get("sensitive"), dict) else {}
    rejected = save_secure(_row(row["id"]), sens, today_local()) if sens else []
    extra = {}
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
    out = public_state(_row(row["id"]), request, extra or None)
    out["sens_rejected"] = rejected
    return out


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
    if ev["errors"]:
        return JSONResponse(status_code=422, content={"detail": "A few answers still need attention.", **ev})
    a, _ = load_answers(row["id"])
    t = iso(now())
    resubmit = row["status"] == "editing"
    nchg = _record_changes(row, a) if resubmit else 0
    db.execute("UPDATE cred_submissions SET status = 'submitted', submitted_at = ?, first_submitted_at = COALESCE(first_submitted_at, ?), "
               "updated_at = ?, completeness_pct = 100, snapshot_json = ? WHERE id = ?", (t, t, t, json.dumps(a), row["id"]))
    audit(row["id"], "customer", "resubmitted" if resubmit else "submitted", f"edit {row['edit_count']}: {nchg} change(s)" if resubmit else "")
    n = regenerate_tasks(row["id"], "system")
    background.add_task(run_npi_checks_sync, row["id"])
    out = public_state(_row(row["id"]), request)
    out["tasks_generated"] = n
    out["changes_recorded"] = nchg
    return out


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
    errs = validate(a, upload_counts(sub_id), set(secure_map(sub_id)), today_local())
    group, prov = [], defaultdict(list)
    for k, msg in errs.items():
        bucket, who = _label_for(k, a)
        (prov[who] if bucket == "Provider" else group).append({"path": k, "message": msg})
    caqh = []
    for i, p in enumerate(a["providers"]["list"]):
        n = taskgen.pname(p, i)
        if p.get("caqh_status") == "none":
            caqh.append(f"{n}: no CAQH profile yet. AM to have the provider create one and grant PPS access (no login details by email).")
        elif p.get("caqh_status") == "needs_update":
            caqh.append(f"{n}: CAQH profile needs updating/re-attestation (ID {p.get('caqh_id') or '?'}).")
        if p.get("caqh_access") == "N":
            caqh.append(f"{n}: PPS does not have CAQH access yet; login holder: {p.get('caqh_login_holder') or '?'}. AM to request access.")
    expected = r["providers_expected"]
    got = len(a["providers"]["list"])
    count_note = f"Deal expected {expected} provider(s); the form lists {got}." if expected and expected != got else ""
    return {"group": group, "providers": [{"name": k, "items": v} for k, v in prov.items()], "caqh_note_to_am": caqh,
            "count_note": count_note, "total": len(errs)}


# --------------------------------------------------------------------------- admin auth (same approach as RCM Onboarding)
COOKIE = "chs_cred_admin"


def _sign(exp: int) -> str:
    return f"{exp}." + hmac.new(SESSION_SECRET, f"cred-admin:{exp}".encode(), hashlib.sha256).hexdigest()


def require_admin(request: Request) -> None:
    limit(request, "admin")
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
    return resp


@app.get("/api/admin/me")
def admin_me(request: Request):
    require_admin(request)
    return {"ok": True, "link_days": LINK_DAYS, "task_statuses": TASK_STATUSES, "enrollment_statuses": ENR_STATUSES}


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
            "customer_link": link, "link": f"{base_url(request)}/f/{r['token']}"}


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
            "info_needed": info_needed(sub_id), "clarifications": clarifications(sub_id), "billing": billing_admin(sub_id),
            "link": db.one("SELECT * FROM cred_customer_links WHERE submission_id = ?", (sub_id,)),
            "audit": db.all("SELECT at, actor, action, detail FROM cred_audit WHERE submission_id = ? ORDER BY id DESC LIMIT 80", (sub_id,))}


@app.get("/api/admin/submissions/{sub_id}")
def admin_detail(request: Request, sub_id: int):
    require_admin(request)
    b = bundle(sub_id, request)
    r = b.pop("row")
    b["summary"] = summary_row(r, request)
    b["labels"] = LABELS
    b["secure_kinds"] = SECURE_KINDS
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
        if not r or r["status"] == "cancelled":
            continue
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


@app.post("/api/sync/provision")
async def sync_provision(request: Request):
    """Create (or return) a draft Credentialing Kickoff form for a Closed/Won deal that purchased Credentialing. Idempotent on deal_id.
    Prefills practice and contact. Never logs field values or the private token."""
    require_sync(request)
    b = await _json(request)
    deal_id = b.get("deal_id")
    if not isinstance(deal_id, int):
        raise HTTPException(400, "deal_id required")
    if "credentialing_sold" in b and b.get("credentialing_sold") not in (1, True, "1", "yes", "Yes"):
        raise HTTPException(400, "Credentialing Kickoff links are only created when the Deal purchased Credentialing.")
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


# --------------------------------------------------------------------------- Qwilr recap + payment schedule + Stripe
def _jl(v: Any) -> list:
    try:
        x = json.loads(v or "[]")
        return x if isinstance(x, list) else []
    except (TypeError, ValueError):
        return []


def _jd(v: Any) -> dict:
    try:
        x = json.loads(v or "{}")
        return x if isinstance(x, dict) else {}
    except (TypeError, ValueError):
        return {}


def _money(c: int | float | None) -> str:
    return f"${(c or 0) / 100:,.2f}".replace(".00", "")


def _strs(v: Any, n: int = 8, ln: int = 300) -> list[str]:
    return [s(x, ln) for x in (v if isinstance(v, list) else []) if isinstance(x, (str, int, float)) and s(x, ln)][:n]


def recap_row(sub_id: int) -> dict | None:
    return db.one("SELECT * FROM cred_deal_recap WHERE submission_id = ?", (sub_id,))


def payments_rows(sub_id: int) -> list[dict]:
    today = today_local().isoformat()
    out = []
    for p in db.all("SELECT * FROM cred_payments WHERE submission_id = ? ORDER BY seq, id", (sub_id,)):
        if p["status"] == "scheduled" and p["due_date"] and p["due_date"] <= today:
            p["status"] = "due"
        p["amount"] = _money(p["amount_cents"])
        out.append(p)
    return out


def _anchor(rc: dict) -> dt.date:
    for k in ("accepted_at", "start_date"):
        v = (rc.get(k) or "")[:10]
        try:
            return dt.date.fromisoformat(v)
        except ValueError:
            continue
    return today_local()


def rebuild_schedule(sub_id: int, force: bool = False) -> dict:
    """(Re)builds unpaid installments from the stored recap. Never touches a paid installment or an active subscription:
    once anything is paid the schedule is locked unless an admin forces a rebuild (paid rows are kept either way)."""
    rc = recap_row(sub_id)
    if not rc:
        return {"rebuilt": False, "reason": "no recap"}
    paid = db.all("SELECT * FROM cred_payments WHERE submission_id = ? AND status IN ('paid', 'active')", (sub_id,))
    if paid and not force:
        return {"rebuilt": False, "reason": "locked (a payment was already made)"}
    recap = {"one_time_total": rc["one_time_total"], "recurring_monthly": rc["recurring_monthly"], "payment_terms": _jd(rc["payment_terms_json"])}
    rows, notes = billing.build_schedule(recap, _anchor(rc), today_local())
    t = iso(now())
    bill = db.one("SELECT * FROM cred_billing WHERE submission_id = ?", (sub_id,)) or {}
    with db.tx() as conn:
        # Update unpaid rows in place (matched by kind + seq) so payment ids stay stable for any open Stripe Checkout.
        open_rows = {(x["kind"], x["seq"]): x for x in conn.execute(
            "SELECT * FROM cred_payments WHERE submission_id = ? AND status NOT IN ('paid', 'active')", (sub_id,)).fetchall()}
        paid_kinds = [(p["kind"], p["amount_cents"]) for p in paid]
        for r in rows:
            if (r["kind"], r["amount_cents"]) in paid_kinds:
                paid_kinds.remove((r["kind"], r["amount_cents"]))
                continue
            if r["kind"] == "maintenance" and bill.get("project_completed_at"):
                r["status"], r["due_date"], r["due_label"] = "due", bill["project_completed_at"][:10], "Starts now: your project is complete"
            ex = open_rows.pop((r["kind"], r["seq"]), None)
            if ex:
                conn.execute("UPDATE cred_payments SET label = ?, amount_cents = ?, due_rule = ?, due_date = ?, due_label = ?, status = ?, updated_at = ? "
                             "WHERE id = ?", (r["label"], r["amount_cents"], r["due_rule"], r["due_date"], r["due_label"], r["status"], t, ex["id"]))
            else:
                conn.execute("INSERT INTO cred_payments (submission_id, seq, kind, label, amount_cents, due_rule, due_date, due_label, status, created_at, updated_at) "
                             "VALUES (?,?,?,?,?,?,?,?,?,?,?)", (sub_id, r["seq"], r["kind"], r["label"], r["amount_cents"], r["due_rule"], r["due_date"],
                                                                r["due_label"], r["status"], t, t))
        for ex in open_rows.values():
            if ex["stripe_session_id"]:
                conn.execute("UPDATE cred_payments SET status = 'cancelled', note = 'Removed from the Qwilr schedule', updated_at = ? WHERE id = ?", (t, ex["id"]))
            else:
                conn.execute("DELETE FROM cred_payments WHERE id = ?", (ex["id"],))
        conn.execute("UPDATE cred_deal_recap SET schedule_notes_json = ? WHERE submission_id = ?", (json.dumps(notes), sub_id))
    audit(sub_id, "system", "payment_schedule_built", f"{len(rows)} installment(s)")
    return {"rebuilt": True, "installments": len(rows), "notes": notes}


def recap_public(sub_id: int) -> dict | None:
    """Customer-facing recap (only once published). No internal notes, no HubSpot data."""
    rc = recap_row(sub_id)
    if not rc or not rc["published"]:
        return None
    return {"summary": rc["summary"] or "", "goals": _jl(rc["goals_json"]), "special_notes": _jl(rc["special_notes_json"]),
            "start_date": rc["start_date"], "provider_count": rc["provider_count"], "payer_count": rc["payer_count"], "location": rc["location"] or "",
            "line_items": _jl(rc["line_items_json"]), "one_time_total": rc["one_time_total"], "recurring_monthly": rc["recurring_monthly"],
            "terms": _jl(rc["terms_text_json"]), "confirmed": rc["customer_confirmed"] or "", "correction": rc["customer_correction"] or ""}


def payments_public(sub_id: int) -> dict | None:
    rc = recap_row(sub_id)
    if not rc or not rc["published"]:
        return None
    rows = payments_rows(sub_id)
    if not rows:
        return None
    keep = ("id", "seq", "kind", "label", "amount_cents", "amount", "due_date", "due_label", "status", "paid_at")
    return {"stripe_enabled": billing.stripe_enabled(), "items": [{k: p[k] for k in keep} for p in rows],
            "due_now_cents": sum(p["amount_cents"] for p in rows if p["status"] == "due" and p["kind"] == "one_time"),
            "paid_cents": sum(p["amount_cents"] for p in rows if p["status"] == "paid"),
            "project_complete": bool((db.one("SELECT project_completed_at FROM cred_billing WHERE submission_id = ?", (sub_id,)) or {}).get("project_completed_at"))}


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


def apply_recap(sub_id: int, b: dict, deal_id: int | None, hs_id: str) -> dict:
    """Stores the Qwilr recap pushed from the box and rebuilds the unpaid schedule. Customer answers are never touched."""
    rc = b.get("recap") if isinstance(b.get("recap"), dict) else b
    items = []
    for x in (rc.get("line_items") if isinstance(rc.get("line_items"), list) else [])[:30]:
        if not isinstance(x, dict):
            continue
        try:
            qty = float(x.get("qty") or 0)
        except (TypeError, ValueError):
            qty = 0
        if qty <= 0:
            continue
        num = lambda k: (float(x[k]) if isinstance(x.get(k), (int, float)) else None)
        items.append({"name": s(x.get("name"), 200), "qty": qty, "unit_price": num("unit_price"), "line_total": num("line_total"),
                      "billing": "monthly" if str(x.get("billing_type") or x.get("billing") or "").lower().startswith(("recurring", "monthly")) else "one-time"})
    terms = rc.get("payment_terms") if isinstance(rc.get("payment_terms"), dict) else {}
    num = lambda k: float(rc[k]) if isinstance(rc.get(k), (int, float)) and rc[k] >= 0 else None
    pc = rc.get("provider_count")
    pub = b.get("publish")
    prev = recap_row(sub_id)
    published = (1 if pub in (True, 1, "1") else 0) if pub is not None else (prev["published"] if prev else 0)
    vals = {"deal_id": deal_id, "hubspot_deal_id": hs_id or None, "proposal_name": s(rc.get("proposal_name"), 200),
            "summary": s(rc.get("summary"), 2400), "goals_json": json.dumps(_strs(rc.get("goals"))),
            "special_notes_json": json.dumps(_strs(rc.get("special_notes"))), "start_date": dstr(rc.get("start_date")) or None,
            "provider_count": pc if isinstance(pc, int) and 0 < pc < 1000 else None,
            "payer_count": rc.get("payer_count") if isinstance(rc.get("payer_count"), int) and 0 < rc["payer_count"] < 500 else None,
            "location": s(rc.get("location"), 120), "line_items_json": json.dumps(items),
            "one_time_total": num("one_time_total"), "recurring_monthly": num("recurring_monthly"),
            "payment_terms_json": json.dumps(terms)[:20000], "terms_text_json": json.dumps(_strs(rc.get("terms_text"), 10, 400)),
            "accepted": 1 if rc.get("accepted") in (True, 1, "1") else 0, "accepted_at": s(rc.get("accepted_at"), 40) or None,
            "published": published, "source": s(b.get("source"), 40) or "qwilr", "pushed_at": iso(now())}
    cols = ", ".join(vals)
    db.execute(f"INSERT INTO cred_deal_recap (submission_id, {cols}) VALUES (?{', ?' * len(vals)}) ON CONFLICT (submission_id) DO UPDATE SET " +
               ", ".join(f"{k} = excluded.{k}" for k in vals), (sub_id, *vals.values()))
    if isinstance(vals["provider_count"], int) and published:   # admin-only previews never touch the form's scope fields
        db.execute("UPDATE cred_submissions SET providers_expected = COALESCE(providers_expected, ?) WHERE id = ?", (vals["provider_count"], sub_id))
    audit(sub_id, "sync", "recap_pushed", f"{len(items)} line item(s); published={published}")
    res = rebuild_schedule(sub_id)
    return {"submission_id": sub_id, "published": bool(published), "schedule": res, "payments": [
        {k: p[k] for k in ("seq", "kind", "label", "amount_cents", "due_date", "due_label", "status")} for p in payments_rows(sub_id)]}


@app.post("/api/sync/deal-recap")
async def sync_deal_recap(request: Request):
    """Box pushes the signed Qwilr proposal recap for a provisioned deal (bearer SYNC_TOKEN). Idempotent.
    Body: {deal_id, hubspot_deal_id?, publish?: bool, recap: {summary, goals[], special_notes[], start_date, provider_count,
    payer_count, location, line_items[], one_time_total, recurring_monthly, payment_terms{items[]}, terms_text[], accepted, accepted_at}}"""
    require_sync(request)
    b = await _json(request, 200_000)
    deal_id = b.get("deal_id") if isinstance(b.get("deal_id"), int) else None
    hs_id = str(b.get("hubspot_deal_id") or "").strip()
    hs_id = hs_id if re.fullmatch(r"\d{3,20}", hs_id) else ""
    sid = _sub_for_deal(deal_id, hs_id)
    if not sid:
        raise HTTPException(404, "not provisioned")
    return apply_recap(sid, b, deal_id, hs_id)


@app.get("/api/sync/payments")
def sync_payments(request: Request, deal_id: int):
    """Payment schedule and status for a deal (bearer SYNC_TOKEN). Stripe ids only."""
    require_sync(request)
    sid = _sub_for_deal(deal_id, "")
    if not sid:
        raise HTTPException(404, "not provisioned")
    bill = db.one("SELECT project_completed_at FROM cred_billing WHERE submission_id = ?", (sid,)) or {}
    rc = recap_row(sid) or {}
    return {"deal_id": deal_id, "submission_id": sid, "published": bool(rc.get("published")), "project_completed_at": bill.get("project_completed_at"),
            "recap_confirmed": rc.get("customer_confirmed"), "recap_correction": rc.get("customer_correction"),
            "payments": [{k: p[k] for k in ("seq", "kind", "label", "amount_cents", "due_date", "status", "paid_at", "paid_via")} for p in payments_rows(sid)]}


@app.put("/api/f/{token}/recap-confirm")
async def recap_confirm(request: Request, token: str):
    """Customer's 'Did we get this right?' answer (Y/N + optional correction). Works in any status except cancelled."""
    limit(request, "wizard")
    row = sub_by_token(request, token)
    if not recap_public(row["id"]):
        raise HTTPException(404, "Nothing to confirm.")
    b = await _json(request, 10_000)
    yn = s(b.get("confirmed"), 1).upper()
    yn = yn if yn in ("Y", "N") else ""
    db.execute("UPDATE cred_deal_recap SET customer_confirmed = ?, customer_correction = ?, confirmed_at = ? WHERE submission_id = ?",
               (yn or None, s(b.get("correction"), 2000) or None, iso(now()) if yn else None, row["id"]))
    audit(row["id"], "customer", "recap_confirmed", yn or "cleared")
    return public_state(_row(row["id"]), request)


def _pay_urls(request: Request) -> tuple[str, str]:
    base = base_url(request)
    return f"{base}/pay/return?session_id={{CHECKOUT_SESSION_ID}}", f"{base}/pay/return?cancelled=1"


@app.post("/api/f/{token}/payments/{pay_id}/checkout")
def pay_checkout(request: Request, token: str, pay_id: int):
    """Creates a Stripe Checkout Session for one installment and returns its URL (opened in a new tab).
    The private form token is never sent to Stripe; the return page needs only the Checkout session id."""
    limit(request, "wizard")
    row = sub_by_token(request, token)
    if not payments_public(row["id"]):
        raise HTTPException(404, "No invoice yet.")
    p = next((x for x in payments_rows(row["id"]) if x["id"] == pay_id), None)
    if not p:
        raise HTTPException(404, "Invoice not found.")
    if p["status"] in ("paid", "active"):
        raise HTTPException(409, "This invoice is already paid. Thank you!")
    if p["kind"] == "maintenance" and p["status"] != "due":
        raise HTTPException(409, "Monthly maintenance starts when your credentialing project is complete.")
    if not billing.stripe_enabled():
        raise HTTPException(503, "Online payment is coming soon. Your CHS team will send payment instructions.")
    practice = row["legal_name"] or row["invited_practice"] or "Your practice"
    email = row["contact_email"] or row["invited_contact_email"] or None
    ok, cancel = _pay_urls(request)
    bill = db.one("SELECT * FROM cred_billing WHERE submission_id = ?", (row["id"],)) or {}
    try:
        if p["kind"] == "maintenance":
            cs = billing.checkout_subscription(p, practice, email, ok, cancel, row["id"], bill.get("stripe_customer_id"))
        else:
            cs = billing.checkout_one_time(p, practice, email, ok, cancel, row["id"])
    except billing.StripeError as exc:
        audit(row["id"], "customer", "checkout_failed", str(exc)[:120])
        raise HTTPException(502, "We couldn't open the payment page right now. Please try again in a few minutes.")
    db.execute("UPDATE cred_payments SET stripe_session_id = ?, updated_at = ? WHERE id = ?", (cs.get("id"), iso(now()), p["id"]))
    audit(row["id"], "customer", "checkout_started", f"payment {p['id']}")
    return {"url": cs.get("url")}


def _billing_upsert(sub_id: int, **kw) -> None:
    db.execute("INSERT INTO cred_billing (submission_id, updated_at) VALUES (?, ?) ON CONFLICT (submission_id) DO NOTHING", (sub_id, iso(now())))
    if kw:
        db.execute("UPDATE cred_billing SET " + ", ".join(f"{k} = ?" for k in kw) + ", updated_at = ? WHERE submission_id = ?",
                   (*kw.values(), iso(now()), sub_id))


def _session_paid(cs: dict, via: str) -> bool:
    """Marks the installment behind a completed Checkout Session as paid / the maintenance as active. Idempotent."""
    md = cs.get("metadata") or {}
    if md.get("app") != "cred":
        return False
    try:
        sid, pid = int(md.get("submission_id")), int(md.get("payment_id"))
    except (TypeError, ValueError):
        return False
    p = db.one("SELECT * FROM cred_payments WHERE id = ? AND submission_id = ?", (pid, sid))
    if not p:
        return False
    t = iso(now())
    cust = cs.get("customer") if isinstance(cs.get("customer"), str) else None
    if cs.get("mode") == "subscription":
        if cs.get("status") != "complete":
            return False
        db.execute("UPDATE cred_payments SET status = 'active', stripe_subscription_id = ?, stripe_session_id = ?, paid_at = COALESCE(paid_at, ?), "
                   "paid_via = ?, updated_at = ? WHERE id = ?", (cs.get("subscription"), cs.get("id"), t, via, t, pid))
    else:
        if cs.get("payment_status") != "paid":
            return False
        if p["status"] == "paid":
            return True
        amt = cs.get("amount_total")
        note = (f"Stripe charged {_money(amt)}, schedule says {_money(p['amount_cents'])}: please review"
                if isinstance(amt, int) and amt != p["amount_cents"] else None)
        db.execute("UPDATE cred_payments SET status = 'paid', stripe_session_id = ?, stripe_payment_intent = ?, paid_at = ?, paid_via = ?, note = ?, updated_at = ? "
                   "WHERE id = ?", (cs.get("id"), cs.get("payment_intent") if isinstance(cs.get("payment_intent"), str) else None, t, via, note, t, pid))
        pm = None
        try:
            if isinstance(cs.get("payment_intent"), str) and billing.stripe_enabled():
                pm = billing.stripe_call("GET", f"/payment_intents/{cs['payment_intent']}").get("payment_method")
        except billing.StripeError:
            pm = None
        upd = {}
        if cust:
            upd["stripe_customer_id"] = cust
        if isinstance(pm, str):
            upd["stripe_payment_method"] = pm
        _billing_upsert(sid, **upd)
    audit(sid, "stripe", "payment_received", f"payment {pid} via {via}")
    return True


@app.get("/pay/return")
def pay_return(request: Request, session_id: str = "", cancelled: str = ""):
    """Where Stripe Checkout sends the customer back. Confirms the session with Stripe (server-side), so the payment is
    recorded even before the webhook arrives. Shows no form data."""
    limit(request, "page")
    msg, ok = "Payment cancelled. Nothing was charged. You can close this tab and return to your form.", False
    if session_id and re.fullmatch(r"cs_(test|live)_[A-Za-z0-9]{10,200}", session_id) and billing.stripe_enabled():
        try:
            cs = billing.stripe_call("GET", f"/checkout/sessions/{session_id}")
            ok = _session_paid(cs, "checkout_return")
            msg = ("Thank you! Your payment was received. You can close this tab and return to your form."
                   if ok else "We're confirming your payment with the bank. You can close this tab; your form will update shortly.")
        except billing.StripeError:
            msg = "We're confirming your payment. You can close this tab; your form will update shortly."
    elif not cancelled:
        msg = "You can close this tab and return to your form."
    from fastapi.responses import HTMLResponse
    return HTMLResponse(f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>Payment</title><link rel="stylesheet" href="{MOUNT_PREFIX}/static/base.css"><link rel="stylesheet" href="{MOUNT_PREFIX}/static/app.css"></head>
<body><main><div class="card center"><div class="emoji">{'✅' if ok else '💳'}</div><h1>{'Payment received' if ok else 'Payment'}</h1><p class="lead">{msg}</p>
<p class="hint">Continuant Healthcare Solutions · Credentialing Kickoff</p></div></main></body></html>""")


@app.post("/api/stripe/webhook")
async def stripe_webhook(request: Request):
    """Stripe webhook (signature-verified with STRIPE_WEBHOOK_SECRET). Marks installments paid, maintenance active/cancelled."""
    limit(request, "sync")
    secret = billing.stripe_webhook_secret()
    raw = await request.body()
    if len(raw) > 500_000:
        raise HTTPException(413, "Too large.")
    if not secret:
        raise HTTPException(503, "Webhook not configured.")
    if not billing.verify_webhook(raw, request.headers.get("stripe-signature", ""), secret):
        raise HTTPException(400, "Bad signature.")
    try:
        ev = json.loads(raw)
    except json.JSONDecodeError:
        raise HTTPException(400, "Bad payload.")
    eid, typ = s(ev.get("id"), 80), s(ev.get("type"), 80)
    if eid and db.one("SELECT 1 AS x FROM cred_stripe_events WHERE event_id = ?", (eid,)):
        return {"received": True, "duplicate": True}
    obj = ((ev.get("data") or {}).get("object") or {})
    handled = False
    if typ in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        handled = _session_paid(obj, "webhook")
    elif typ in ("customer.subscription.deleted", "customer.subscription.updated"):
        md = obj.get("metadata") or {}
        if md.get("app") == "cred" and str(md.get("payment_id") or "").isdigit():
            st = obj.get("status")
            new = "cancelled" if typ.endswith("deleted") or st in ("canceled", "incomplete_expired") else "active" if st in ("active", "trialing", "past_due") else None
            if new:
                db.execute("UPDATE cred_payments SET status = ?, stripe_subscription_id = ?, note = ?, updated_at = ? WHERE id = ? AND kind = 'maintenance'",
                           (new, obj.get("id"), f"Stripe subscription {st}", iso(now()), int(md["payment_id"])))
                handled = True
    elif typ in ("invoice.paid", "invoice.payment_failed"):
        sub_id = obj.get("subscription") if isinstance(obj.get("subscription"), str) else None
        if sub_id:
            p = db.one("SELECT id, submission_id FROM cred_payments WHERE stripe_subscription_id = ?", (sub_id,))
            if p:
                note = (f"Last monthly invoice paid {today_local().isoformat()}" if typ == "invoice.paid"
                        else f"Monthly invoice payment failed {today_local().isoformat()}")
                db.execute("UPDATE cred_payments SET note = ?, updated_at = ? WHERE id = ?", (note, iso(now()), p["id"]))
                audit(p["submission_id"], "stripe", typ.replace(".", "_"))
                handled = True
    if eid:
        db.execute("INSERT OR IGNORE INTO cred_stripe_events (event_id, type, received_at) VALUES (?,?,?)", (eid, typ, iso(now())))
    return {"received": True, "handled": handled}


# admin
def billing_admin(sub_id: int) -> dict:
    rc = recap_row(sub_id)
    bill = db.one("SELECT project_completed_at, project_completed_by, stripe_customer_id IS NOT NULL AS has_customer, "
                  "stripe_payment_method IS NOT NULL AS has_card FROM cred_billing WHERE submission_id = ?", (sub_id,)) or {}
    out = {"stripe_mode": billing.stripe_mode(), "webhook_configured": bool(billing.stripe_webhook_secret()), "billing": bill, "recap": None,
           "payments": payments_rows(sub_id)}
    if rc:
        out["recap"] = {k: rc[k] for k in ("deal_id", "hubspot_deal_id", "proposal_name", "summary", "start_date", "provider_count", "payer_count",
                                           "location", "one_time_total", "recurring_monthly", "accepted", "accepted_at", "published",
                                           "customer_confirmed", "customer_correction", "confirmed_at", "source", "pushed_at")}
        out["recap"].update(goals=_jl(rc["goals_json"]), special_notes=_jl(rc["special_notes_json"]), line_items=_jl(rc["line_items_json"]),
                            terms=_jl(rc["terms_text_json"]), payment_terms=_jd(rc["payment_terms_json"]), schedule_notes=_jl(rc["schedule_notes_json"]))
    return out


@app.post("/api/admin/submissions/{sub_id}/recap/publish")
async def admin_recap_publish(request: Request, sub_id: int):
    require_admin(request)
    _sub(sub_id)
    b = await _json(request)
    if not recap_row(sub_id):
        raise HTTPException(404, "No Qwilr recap pushed for this form yet.")
    v = 1 if b.get("published") in (True, 1, "1") else 0
    db.execute("UPDATE cred_deal_recap SET published = ? WHERE submission_id = ?", (v, sub_id))
    audit(sub_id, "admin", "recap_published" if v else "recap_unpublished")
    return billing_admin(sub_id)


@app.post("/api/admin/submissions/{sub_id}/schedule/rebuild")
def admin_schedule_rebuild(request: Request, sub_id: int):
    require_admin(request)
    _sub(sub_id)
    res = rebuild_schedule(sub_id, force=True)
    return dict(billing_admin(sub_id), result=res)


@app.post("/api/admin/payments/{pay_id}/mark-paid")
async def admin_mark_paid(request: Request, pay_id: int):
    """Records an offline payment (check / ACH outside Stripe)."""
    require_admin(request)
    p = db.one("SELECT * FROM cred_payments WHERE id = ?", (pay_id,))
    if not p:
        raise HTTPException(404, "Not found.")
    b = await _json(request)
    undo = b.get("undo") in (True, 1, "1")
    t = iso(now())
    if undo:
        if p["paid_via"] not in ("offline", None):
            raise HTTPException(409, "Only offline payments can be undone here; refund Stripe payments in Stripe.")
        db.execute("UPDATE cred_payments SET status = CASE WHEN kind = 'maintenance' THEN 'waiting' ELSE 'scheduled' END, paid_at = NULL, paid_via = NULL, "
                   "note = NULL, updated_at = ? WHERE id = ?", (t, pay_id))
    else:
        db.execute("UPDATE cred_payments SET status = ?, paid_at = ?, paid_via = 'offline', note = ?, updated_at = ? WHERE id = ?",
                   ("active" if p["kind"] == "maintenance" else "paid", t, s(b.get("note"), 200) or None, t, pay_id))
    audit(p["submission_id"], "admin", "payment_unmarked" if undo else "payment_marked_paid", f"payment {pay_id}")
    return billing_admin(p["submission_id"])


@app.post("/api/admin/submissions/{sub_id}/project-complete")
async def admin_project_complete(request: Request, sub_id: int):
    """Marks the initial credentialing project complete, which starts monthly maintenance:
    with Stripe and a card saved at an earlier payment, the subscription starts right away; otherwise the customer's
    payment section offers 'Start monthly maintenance' (Stripe Checkout, subscription mode)."""
    require_admin(request)
    r = _sub(sub_id)
    b = await _json(request)
    undo = b.get("undo") in (True, 1, "1")
    t = iso(now())
    maint = db.one("SELECT * FROM cred_payments WHERE submission_id = ? AND kind = 'maintenance' ORDER BY id LIMIT 1", (sub_id,))
    if undo:
        if maint and maint["status"] == "active" and maint["paid_via"] != "offline":
            raise HTTPException(409, "Maintenance is already active in Stripe; cancel the subscription in Stripe first.")
        _billing_upsert(sub_id, project_completed_at=None, project_completed_by=None)
        if maint:
            db.execute("UPDATE cred_payments SET status = 'waiting', due_date = NULL, due_label = ?, paid_at = NULL, paid_via = NULL, updated_at = ? WHERE id = ?",
                       ("Starts when your credentialing project is complete", t, maint["id"]))
        audit(sub_id, "admin", "project_complete_undone")
        return billing_admin(sub_id)
    _billing_upsert(sub_id, project_completed_at=t, project_completed_by=s(b.get("by"), 60) or "admin")
    result = "no maintenance in the proposal"
    if maint and maint["status"] in ("waiting", "due"):
        db.execute("UPDATE cred_payments SET status = 'due', due_date = ?, due_label = ?, updated_at = ? WHERE id = ?",
                   (today_local().isoformat(), "Starts now: your project is complete", t, maint["id"]))
        result = "maintenance due: customer can start it from the form"
        bill = db.one("SELECT * FROM cred_billing WHERE submission_id = ?", (sub_id,)) or {}
        if billing.stripe_enabled() and bill.get("stripe_customer_id"):
            try:
                sub = billing.start_subscription(dict(maint), r["legal_name"] or r["invited_practice"] or "Practice", bill["stripe_customer_id"],
                                                 bill.get("stripe_payment_method"), sub_id)
                db.execute("UPDATE cred_payments SET status = 'active', stripe_subscription_id = ?, paid_at = ?, paid_via = 'stripe_subscription', "
                           "note = ?, updated_at = ? WHERE id = ?", (sub.get("id"), t, f"Stripe subscription {sub.get('status')}", t, maint["id"]))
                result = f"maintenance subscription started ({sub.get('status')})"
            except billing.StripeError as exc:
                result = f"maintenance due; automatic start failed ({str(exc)[:80]}), customer can start it from the form"
    audit(sub_id, "admin", "project_complete", result)
    return dict(billing_admin(sub_id), result=result)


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
    db.execute("INSERT OR REPLACE INTO cred_meta (key, value) VALUES ('migration_imported_at', ?)", (iso(now()),))
    return {"imported": True, "tables": counts}


# (one-time secure transfer endpoint used for the 2026-11-30 migration was removed after it succeeded)
