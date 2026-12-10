"""Unified onboarding intake (user t312u): ONE private link and ONE managed project per deal.

Section 1 "Customer identity & locations" is collected once and stored at the customer level (customer_identity);
then only the products sold on the deal are asked, in phase order Consulting -> Credentialing -> RCM.

Storage (backward compatible, nothing is copied out of the old tables):
  * The deal's host record is a cred_submissions row (the Credentialing Kickoff tables already hold the identity superset
    and the encrypted-value store). For RCM-only / consulting-only deals the host has cred_sold = '0' and credentialing
    questions, tasks and status feeds are skipped.
  * RCM-only answers stay in the RCM app tables (rcm_submissions ...); the identity fields the RCM record needs
    (legal name, TIN, NPI, locations, billing contacts, provider roster) are written through from Section 1 on every save.
  * Consulting answers live on intake_deals.consulting_json.
  * intake_phases holds the product phases of the ONE managed project, ordered consulting -> credentialing -> rcm.

Old per-app links (/cred/f/<t>, /rcm/f/<t>) redirect to /intake/f/<host token>.
Never logs field values, tokens or sensitive values.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any

from . import db

PHASES = ("consulting", "credentialing", "rcm")
PHASE_LABEL = {"identity": "Customer identity", "payment": "First payment", "project": "Project created", "agreement": "Agreement", "consulting": "Consulting", "credentialing": "Credentialing", "rcm": "Revenue Cycle Management (billing)"}
PRODUCT_WORD = {"consulting": "consulting", "credentialing": "credentialing", "rcm": "billing"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS intake_deals (           -- one unified intake + managed project per deal
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  host_submission_id INTEGER UNIQUE NOT NULL REFERENCES cred_submissions(id),
  deal_id INTEGER UNIQUE, hubspot_deal_id TEXT, customer_id INTEGER, customer_key TEXT,
  practice_name TEXT,
  sold_consulting INTEGER NOT NULL DEFAULT 0, sold_credentialing INTEGER NOT NULL DEFAULT 0, sold_rcm INTEGER NOT NULL DEFAULT 0,
  rcm_submission_id INTEGER,                         -- rcm_submissions.id in the RCM tables (RCM-only answers)
  consulting_json TEXT,                              -- consulting-phase answers
  identity_verified_at TEXT, status TEXT NOT NULL DEFAULT 'draft', is_test INTEGER NOT NULL DEFAULT 0,
  migrated_from TEXT,                                -- JSON note when built from older per-app forms
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, submitted_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_intake_hs ON intake_deals(hubspot_deal_id);
CREATE INDEX IF NOT EXISTS ix_intake_rcm ON intake_deals(rcm_submission_id);
CREATE TABLE IF NOT EXISTS intake_phases (          -- product phases of the one managed project, in order
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  intake_id INTEGER NOT NULL REFERENCES intake_deals(id) ON DELETE CASCADE,
  phase TEXT NOT NULL, seq INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'collecting',         -- collecting | data_complete | in_progress | complete
  data_complete_at TEXT, milestone TEXT, milestone_at TEXT, updated_at TEXT NOT NULL,
  UNIQUE (intake_id, phase)
);
CREATE TABLE IF NOT EXISTS customer_identity (      -- Section 1, verified once, reused by every product and later deal
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  customer_key TEXT UNIQUE NOT NULL,                 -- c<customer_id> | hs<hubspot deal id> | d<deal id>
  customer_id INTEGER, legal_name TEXT,
  identity_json TEXT NOT NULL,                       -- non-sensitive identity answers (TIN stays encrypted in cred_secure)
  source_submission_id INTEGER, verified_at TEXT, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS intake_migrations (     -- full pre-migration copies of the old per-app answers (nothing is ever lost)
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  intake_id INTEGER NOT NULL, cred_submission_id INTEGER, rcm_submission_id INTEGER,
  cred_answers_json TEXT, rcm_answers_json TEXT,      -- non-sensitive answers only (sensitive values stay encrypted in their own tables)
  conflicts_json TEXT, report_json TEXT, migrated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS intake_legacy_links (    -- old per-app records folded into an intake (for redirects)
  app TEXT NOT NULL, submission_id INTEGER NOT NULL, intake_id INTEGER NOT NULL,
  PRIMARY KEY (app, submission_id)
);
"""

# ------------------------------------------------------------------ sections (ids are stored in current_step; never reuse)
# identity basics 10, first payment 16, then BAA 15, remaining identity 11-14, consulting 21,
# credentialing 1-7, RCM 31-34. 0 welcome / purchase confirmation, 8 review, 9 done.
SECTIONS = {
    10: ("identity", "Identity basics"),
    16: ("payment", "First payment"),
    11: ("identity", "Practice identity"), 12: ("identity", "Owners & contacts"), 13: ("identity", "Locations & addresses"),
    14: ("identity", "Tax ID & documents"),
    15: ("agreement", "Business Associate Agreement"),   # after the official-customer milestone; see baa.py
    17: ("project", "Project created"),                  # onboarding v2 step 5 (no questions; shows the official project)
    21: ("consulting", "Consulting goals"),
    1: ("credentialing", "Your situation"), 2: ("credentialing", "Credentialing details"), 3: ("credentialing", "Owner details"),
    4: ("credentialing", "Hours & proof of location"), 5: ("credentialing", "Insurance & banking"), 6: ("credentialing", "Providers"),
    7: ("credentialing", "Insurance plans (payers)"),
    31: ("rcm", "Billing setup"), 32: ("rcm", "Systems access"), 33: ("rcm", "Billing processes"), 34: ("rcm", "Payers for billing"),
}
CRED_ORDER = [1, 4, 7, 2, 3, 5, 6]      # standalone credentialing form order (payers already 3rd)
PAYER_STEP = 7                          # unified intake: payer selection is shown as step 3 (after identity basics + first payment)
VALID_STEPS = set(SECTIONS) | {0, 8, 9}

# ------------------------------------------------------------------ field map (docs/intake_field_map.md is generated from this)
IDENTITY_PREFIXES = (
    "contact.", "business.legal_name", "business.entity_type", "business.dba_yn", "business.dba_name", "business.specialty",
    "business.npi_status", "business.type2_npi", "npi_review.", "business.tin", "situation.ein_registered",
    "owners.count", "owners.total_pct", "signer.", "office_manager.", "billing_contacts.",
    "practice.phone", "practice.fax", "practice.email", "practice.website", "practice.location_count", "practice.mailing",
    "practice.remit", "uploads.ein_letter", "uploads.w9", "uploads.dba_proof", "uploads.address_file",
)
OWNER_IDENTITY = ("name", "title", "pct")
LOCATION_IDENTITY = ("name", "street1", "street2", "city", "state", "zip", "county", "phone", "group_npi")
ROSTER_SHARED = ("first", "last", "npi", "medicare_ptan")

# RCM path -> unified path. Anything not listed (and not derived) becomes "rcm.<path>".
RCM_TO_UNIFIED = {
    "group.legal_name": "business.legal_name", "group.specialty": "business.specialty", "group.type2_npi": "business.type2_npi",
    "group.tin": "business.tin", "group.location_count": "practice.location_count", "systems.pm_emr": "business.ehr",
    "uploads.w9": "uploads.w9", "uploads.ein_letter": "uploads.ein_letter", "uploads.address_file": "uploads.address_file",
    "uploads.provider_roster": "uploads.provider_roster",
}
# Duplicates removed: the same question used to be asked by both the Credentialing Kickoff and the RCM form.
DUPLICATES = [
    ("Legal business name", "business.legal_name", "group.legal_name"),
    ("Practice specialty", "business.specialty", "group.specialty"),
    ("Group (Type 2) NPI", "business.type2_npi", "group.type2_npi"),
    ("TIN / EIN (encrypted)", "business.tin", "group.tin"),
    ("Number of locations", "practice.location_count", "group.location_count"),
    ("Location street", "locations.N.street1", "locations.N.street1"),
    ("Location suite", "locations.N.street2", "locations.N.street2"),
    ("Location city", "locations.N.city", "locations.N.city"),
    ("Location state", "locations.N.state", "locations.N.state"),
    ("Location ZIP", "locations.N.zip", "locations.N.zip"),
    ("Location county", "locations.N.county", "locations.N.county"),
    ("Provider name", "providers.list.N.first/last", "providers.list.N.name"),
    ("Provider NPI", "providers.list.N.npi", "providers.list.N.npi"),
    ("Provider Medicare PTAN", "providers.list.N.medicare_ptan", "providers.list.N.ptan"),
    ("Signed W-9 upload", "uploads.w9", "uploads.w9"),
    ("IRS EIN letter upload", "uploads.ein_letter", "uploads.ein_letter"),
    ("Location list upload (many locations)", "uploads.address_file", "uploads.address_file"),
    ("Provider roster upload", "uploads.provider_roster", "uploads.provider_roster"),
    ("EHR / practice-management system", "business.ehr", "systems.pm_emr"),
    ("Is CHS/PPS doing your credentialing? (derived when Credentialing is sold)", "products sold", "group.pps_credentialing"),
    ("Group type: new / established (derived from 'Your situation' when Credentialing is sold)", "situation.kind", "group.group_type"),
]


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(d: dt.datetime) -> str:
    return d.replace(microsecond=0).isoformat()


def s(v: Any, n: int = 300) -> str:
    return str(v if v is not None else "").strip()[:n]


# ------------------------------------------------------------------ lookups
def by_host(sub_id: int) -> dict | None:
    return db.one("SELECT * FROM intake_deals WHERE host_submission_id = ?", (sub_id,))


def by_rcm(rcm_id: int) -> dict | None:
    return db.one("SELECT * FROM intake_deals WHERE rcm_submission_id = ?", (rcm_id,)) or (
        db.one("SELECT d.* FROM intake_legacy_links l JOIN intake_deals d ON d.id = l.intake_id WHERE l.app = 'rcm' AND l.submission_id = ?", (rcm_id,)))


def by_id(iid: int) -> dict | None:
    return db.one("SELECT * FROM intake_deals WHERE id = ?", (iid,))


def products(it: dict | None) -> list[str]:
    if not it:
        return []
    return [p for p in PHASES if it.get(f"sold_{p}")]


def cred_sold(it: dict | None) -> bool:
    return bool(it and it.get("sold_credentialing"))


def rcm_sold(it: dict | None) -> bool:
    return bool(it and it.get("sold_rcm"))


def products_phrase(ps: list[str]) -> str:
    words = [PRODUCT_WORD[p] for p in ps]
    if not words:
        return "onboarding"
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def baa_on() -> bool:
    from . import baa
    return baa.enabled()


# Onboarding v2 (Scott Graham, t455u): five onboarding steps, then the detail forms as post-project tasks.
#   1 purchase confirmation (welcome page 0) -> 2 identity & group info (10) -> 3 payers (7, when Credentialing is sold)
#   -> 4 first payment (16) -> 5 project created (17). Everything after 17 is a project task (BAA, remaining identity,
#   Consulting goals, Credentialing Kickoff detail, RCM Onboarding detail). ONBOARDING_FLOW=v1 restores the old order.
ONBOARDING_STEPS = (10, PAYER_STEP, 16, 17)


def flow_v2(it: dict | None = None) -> bool:
    from . import projects
    return projects.flow_v2(it)


def section_order(it: dict) -> list[int]:
    if flow_v2(it):
        out = [10] + ([PAYER_STEP] if it.get("sold_credentialing") else []) + [16, 17]
        out += ([15] if baa_on() else []) + [11, 12, 13, 14]
        if it.get("sold_consulting"):
            out.append(21)
        if it.get("sold_credentialing"):
            out += [s for s in CRED_ORDER if s != PAYER_STEP]
        if it.get("sold_rcm"):
            out += [31, 32, 33, 34]
            if not it.get("sold_credentialing"):
                out.append(6)
        return out
    return section_order_v1(it)


def section_order_v1(it: dict) -> list[int]:
    # Early milestone first: identity basics + first payment. The BAA follows the official-customer
    # gate (it is filled from identity basics) and comes before remaining identity and any product section.
    # Payer selection (7) is step 3 when credentialing is sold: its only hard dependency is the practice state,
    # which identity basics (10) collects with the primary clinic address. Ids are unchanged, so saved current_step resumes.
    out = [10, 16] + ([PAYER_STEP] if it.get("sold_credentialing") else []) + ([15] if baa_on() else []) + [11, 12, 13, 14]
    if it.get("sold_consulting"):
        out.append(21)
    if it.get("sold_credentialing"):
        out += [s for s in CRED_ORDER if s != PAYER_STEP]
    if it.get("sold_rcm"):
        out += [31, 32, 33, 34]
        if not it.get("sold_credentialing"):
            out.append(6)                      # shared provider roster (name, NPI, PTAN) when only RCM needs it
    return out


def sections_public(it: dict) -> list[dict]:
    order = section_order(it)
    out = []
    v2 = flow_v2(it)
    for sid in order:
        phase, title = SECTIONS[sid]
        if sid == 6 and not it.get("sold_credentialing"):
            phase = "rcm"
        if v2 and sid == 10:
            title = "Identity & group info"
        if v2 and sid == 11:
            title = "Practice details"
        if v2 and sid == PAYER_STEP:
            title = "Payers"
        out.append({"id": sid, "phase": phase, "title": title, "stage": ("onboarding" if sid in ONBOARDING_STEPS else "project_task") if v2 else ""})
    return out


def public(it: dict) -> dict:
    ps = products(it)
    phases = db.all("SELECT phase, seq, status, data_complete_at, milestone, milestone_at FROM intake_phases WHERE intake_id = ? ORDER BY seq",
                    (it["id"],))
    return {"id": it["id"], "products": ps, "products_phrase": products_phrase(ps), "sections": sections_public(it), "flow": "v2" if flow_v2(it) else "v1",
            "phase_labels": {p: PHASE_LABEL[p] for p in ps}, "phases": phases, "cred_sold": cred_sold(it), "rcm_sold": rcm_sold(it),
            "identity_verified_at": it.get("identity_verified_at"), "status": it.get("status")}


# ------------------------------------------------------------------ path classification
def _idx_tail(path: str, root: str) -> tuple[int, str] | None:
    m = re.match(rf"{re.escape(root)}\.(\d+)\.(.+)$", path)
    return (int(m.group(1)), m.group(2)) if m else None


def is_identity_path(path: str) -> bool:
    if path.startswith(IDENTITY_PREFIXES):
        return True
    t = _idx_tail(path, "owners.list")
    if t and t[1] in OWNER_IDENTITY:
        return True
    t = _idx_tail(path, "locations")
    return bool(t and t[1] in LOCATION_IDENTITY)


def step_of(path: str, it: dict) -> int:
    from .validation import step_of as cred_step_of
    # Identity basics (official-customer minimum) are collected on step 10.
    if path.startswith(("contact.", "business.legal_name", "business.dba_yn", "business.dba_name",
                        "business.npi_status", "business.type2_npi", "npi_review.group", "situation.ein_registered", "business.tin",
                        "milestone.")):
        return 10
    if path.startswith("npi_review.providers"):
        return 6
    if path.startswith(("locations.0.street1", "locations.0.street2", "locations.0.city", "locations.0.state",
                        "locations.0.zip", "locations.0.county")):
        return 10
    if path.startswith(("contact.", "business.legal_name", "business.entity_type", "business.dba", "business.specialty",
                        "business.npi_status", "business.type2_npi", "uploads.dba_proof")):
        return 11
    if path.startswith(("owners.count", "owners.total_pct", "signer.", "office_manager.", "billing_contacts.")):
        return 12
    t = _idx_tail(path, "owners.list")
    if t:
        return 12 if t[1] in OWNER_IDENTITY else 3
    if path.startswith(("practice.phone", "practice.fax", "practice.email", "practice.website", "practice.location_count",
                        "practice.mailing", "practice.remit", "uploads.address_file")):
        return 13
    t = _idx_tail(path, "locations")
    if t:
        return 13 if t[1] in LOCATION_IDENTITY else 4
    if path.startswith(("situation.ein_registered", "business.tin", "uploads.ein_letter", "uploads.w9")):
        return 14
    if path.startswith("consulting."):
        return 21
    if path.startswith("baa."):
        return 15
    if path.startswith("project."):
        return 17
    if path == "business.ehr" and not it.get("sold_credentialing"):
        return 32
    if path.startswith("rcm."):
        sub = path[4:]
        if sub.startswith("group."):
            return 31
        if sub.startswith("systems."):
            return 32
        if sub.startswith("billing."):
            return 33
        if sub.startswith("payers."):
            return 34
        if sub.startswith("providers."):
            return 6
        return 31
    if path.startswith("uploads.lease"):
        return 4
    return cred_step_of(path)


# ------------------------------------------------------------------ RCM bridge
def _rcm():
    from rcm_app import main as R          # same process (suite); imported lazily to avoid an import cycle
    return R


RCM_ONLY_KEYS = {
    "group": ("group_type", "pps_credentialing", "go_live_date", "treats_medicare", "billing_npi_mode", "bills_facility_charges",
              "medicare_group_ptan"),
    "systems": ("pm_emr_access", "payer_portal_access", "uses_clearinghouse", "clearinghouse_name", "clearinghouse_access",
                "clearinghouse_login_holder"),
    "billing": ("procedure_summary", "billing_rules_engine", "coding_rules_engine", "claims_timing", "claims_timing_other", "objectives"),
    "payers": ("in_network_text", "fee_schedules"),
    "providers": ("over_10",),
}


def rcm_part_from(rcm_a: dict) -> dict:
    """The RCM-only slice of an RCM answers dict (what the unified wizard shows under rcm.*)."""
    out: dict = {}
    for sec, keys in RCM_ONLY_KEYS.items():
        src = rcm_a.get(sec) if isinstance(rcm_a.get(sec), dict) else {}
        out[sec] = {k: src.get(k, "" if k not in ("objectives", "over_10") else ([] if k == "objectives" else False)) for k in keys}
    out["providers"]["over_10"] = "true" if truthy(out["providers"].get("over_10")) else "false"
    return out


def truthy(v: Any) -> bool:
    return v is True or str(v or "").strip().lower() in ("true", "1", "y", "yes")


LOC_COUNT_TO_RCM = {"1": "1", "2": "2", "3": "3", "4": "4+", "5+": "4+"}


def rcm_payload(it: dict, a: dict) -> dict:
    """Full RCM answers built from the unified answers: identity fields from Section 1, RCM-only fields from a['rcm']."""
    part = a.get("rcm") if isinstance(a.get("rcm"), dict) else {}
    g = dict(part.get("group") or {})
    bu, pr, si = (a.get(k) if isinstance(a.get(k), dict) else {} for k in ("business", "practice", "situation"))
    if it.get("sold_credentialing"):
        # derived from the credentialing answers, unless the customer already answered it (older RCM form): never overwrite
        g["pps_credentialing"] = g.get("pps_credentialing") or "Y"
        g["group_type"] = g.get("group_type") or ("brand_new" if si.get("kind") == "brand_new" else "established_cred_billing")
    g["legal_name"] = bu.get("legal_name") or ""
    g["specialty"] = bu.get("specialty") or ""
    g["type2_npi"] = bu.get("type2_npi") if bu.get("npi_status") == "have" else ("N/A" if bu.get("npi_status") == "need" else "")
    g["location_count"] = LOC_COUNT_TO_RCM.get(pr.get("location_count") or "", "")
    bc = a.get("billing_contacts") if isinstance(a.get("billing_contacts"), dict) else {}
    locs = []
    for l in (a.get("locations") or [])[:3]:
        if isinstance(l, dict):
            locs.append({k: l.get(k) or "" for k in ("street1", "street2", "city", "state", "zip", "county", "group_npi")})
    rows = []
    for p in ((a.get("providers") or {}).get("list") or []):
        if isinstance(p, dict) and any(str(p.get(k) or "").strip() for k in ("first", "last", "npi", "medicare_ptan")):
            rows.append({"name": f"{p.get('first') or ''} {p.get('last') or ''}".strip(), "npi": p.get("npi") or "",
                         "ptan": p.get("medicare_ptan") or ""})
    sy = dict(part.get("systems") or {})
    sy["pm_emr"] = bu.get("ehr") or ""
    pv = part.get("providers") if isinstance(part.get("providers"), dict) else {}
    over = truthy(pv.get("over_10")) and not it.get("sold_credentialing")
    return {"group": g, "contacts": {"primary": dict(bc.get("primary") or {}), "secondary": dict(bc.get("secondary") or {})},
            "locations": locs, "providers": {"over_10": over, "list": rows[:10]},
            "payers": dict(part.get("payers") or {}), "systems": sy, "billing": dict(part.get("billing") or {}),
            "npi_review": a.get("npi_review") if isinstance(a.get("npi_review"), dict) else {}}   # one NPI confirmation (Section 1) for both


def save_rcm(it: dict, a: dict, tin_raw: str | None = None) -> None:
    """Write unified identity + RCM-only answers through to the RCM record.

    Empty derived collections (locations, providers) and blank legal-name / specialty
    fields never overwrite values already stored on the RCM side — that is what let a
    wiped credentialing PUT cascade into the RCM record.
    """
    if not it.get("rcm_submission_id"):
        return
    R = _rcm()
    row = R.db.one("SELECT * FROM rcm_submissions WHERE id = ?", (it["rcm_submission_id"],))
    if not row or row["status"] == "cancelled":
        return
    payload = rcm_payload(it, a)
    current, _ = R.load_answers(row["id"])
    # Drop empty derived fields so the RCM merge leaves existing values in place.
    # Never replace a longer stored list with a shorter derived one (and never replace with empty).
    if len(payload.get("locations") or []) < len(current.get("locations") or []):
        payload.pop("locations", None)
    elif payload.get("locations") and current.get("locations"):
        merged_locs = []
        for i, loc in enumerate(payload["locations"]):
            prev = current["locations"][i] if i < len(current["locations"]) and isinstance(current["locations"][i], dict) else {}
            loc = dict(loc or {})
            for k, v in prev.items():
                if not str(loc.get(k) or "").strip() and str(v or "").strip():
                    loc[k] = v
            merged_locs.append(loc)
        payload["locations"] = merged_locs
    p_new, p_old = payload.get("providers") or {}, current.get("providers") or {}
    if len(p_new.get("list") or []) < len(p_old.get("list") or []):
        payload["providers"] = {**p_new, "list": p_old["list"]}
    sy_new, sy_old = payload.setdefault("systems", {}), current.get("systems") or {}
    for k, v in sy_old.items():
        if not str(sy_new.get(k) or "").strip() and str(v or "").strip():
            sy_new[k] = v
    g_new, g_old = payload.setdefault("group", {}), current.get("group") or {}
    for k in ("legal_name", "specialty", "type2_npi", "location_count"):
        if not str(g_new.get(k) or "").strip() and str(g_old.get(k) or "").strip():
            g_new[k] = g_old[k]
    ct_new, ct_old = payload.get("contacts") or {}, current.get("contacts") or {}
    for role in ("primary", "secondary"):
        nv, ov = ct_new.get(role) or {}, ct_old.get(role) or {}
        if not any(str(nv.get(k) or "").strip() for k in ("first", "last", "email", "phone")) and any(str(ov.get(k) or "").strip() for k in ("first", "last", "email", "phone")):
            payload.setdefault("contacts", {})[role] = ov
    R.save_answers_db(row, payload, tin_raw, None, actor="system", reason="write_through")


def rcm_answers(it: dict) -> dict:
    if not it.get("rcm_submission_id"):
        return {}
    R = _rcm()
    if not R.db.one("SELECT id FROM rcm_submissions WHERE id = ?", (it["rcm_submission_id"],)):
        return {}
    a, _ = R.load_answers(it["rcm_submission_id"])
    return a


def rcm_upload_counts(it: dict) -> dict[str, int]:
    if not it.get("rcm_submission_id"):
        return {}
    return _rcm().upload_counts(it["rcm_submission_id"])


def rcm_tin_on_file(it: dict) -> bool:
    if not it.get("rcm_submission_id"):
        return False
    r = _rcm().db.one("SELECT tin_enc FROM rcm_submissions WHERE id = ?", (it["rcm_submission_id"],))
    return bool(r and r["tin_enc"])


# ------------------------------------------------------------------ consulting
CONSULTING_CHOICES = {"consulting.focus": ["startup", "revenue", "compliance", "operations", "payer_strategy", "other"]}
CONSULTING_LABELS = {"startup": "Starting a new practice", "revenue": "Revenue & collections", "compliance": "Compliance & policies",
                     "operations": "Operations & workflow", "payer_strategy": "Payer contracting strategy", "other": "Something else"}


def consulting_answers(it: dict) -> dict:
    try:
        c = json.loads(it.get("consulting_json") or "{}")
    except ValueError:
        c = {}
    return {"focus": c.get("focus") or "", "goals": c.get("goals") or "", "challenges": c.get("challenges") or "",
            "timeline": c.get("timeline") or "", "stakeholders": c.get("stakeholders") or "", "notes": c.get("notes") or ""}


def save_consulting(it: dict, a: dict) -> None:
    c = a.get("consulting") if isinstance(a.get("consulting"), dict) else None
    if c is None or not it.get("sold_consulting"):
        return
    f = s(c.get("focus"), 40)
    out = {"focus": f if f in CONSULTING_CHOICES["consulting.focus"] else "", "goals": s(c.get("goals"), 3000),
           "challenges": s(c.get("challenges"), 3000), "timeline": s(c.get("timeline"), 200), "stakeholders": s(c.get("stakeholders"), 1000),
           "notes": s(c.get("notes"), 3000)}
    db.execute("UPDATE intake_deals SET consulting_json = ?, updated_at = ? WHERE id = ?", (json.dumps(out), iso(now()), it["id"]))


def consulting_errors(c: dict) -> dict[str, str]:
    e = {}
    if not c.get("focus"):
        e["consulting.focus"] = "Please choose the main focus."
    if not str(c.get("goals") or "").strip():
        e["consulting.goals"] = "Tell us what a great outcome looks like."
    if not str(c.get("timeline") or "").strip():
        e["consulting.timeline"] = "When would you like to see results?"
    if not str(c.get("stakeholders") or "").strip():
        e["consulting.stakeholders"] = "Who should take part in the consulting sessions?"
    return e


# ------------------------------------------------------------------ unified answers + errors
def enrich_answers(it: dict, a: dict) -> dict:
    """Adds the RCM-only slice and consulting answers to the host answers (identity + credentialing)."""
    a = dict(a)
    if it.get("sold_rcm"):
        a["rcm"] = rcm_part_from(rcm_answers(it))
        if it.get("sold_credentialing"):
            a["rcm"]["group"].pop("pps_credentialing", None)
            a["rcm"]["group"].pop("group_type", None)
    if it.get("sold_consulting"):
        a["consulting"] = consulting_answers(it)
    return a


def _map_rcm_error(path: str) -> str | None:
    if path in RCM_TO_UNIFIED:
        return RCM_TO_UNIFIED[path]
    m = re.match(r"locations\.(\d+)\.(\w+)$", path)
    if m:
        return path
    m = re.match(r"contacts\.(primary|secondary)\.(\w+)$", path)
    if m:
        return f"billing_contacts.{m.group(1)}.{m.group(2)}"
    if path.startswith("npi_review."):
        return path                                    # same Section 1 confirmation the Credentialing side asks
    m = re.match(r"providers\.list\.(\d+)\.(name|npi|ptan)$", path)
    if m:
        return f"providers.list.{m.group(1)}." + {"name": "first", "npi": "npi", "ptan": "medicare_ptan"}[m.group(2)]
    return "rcm." + path


def unified_errors(it: dict, a: dict, cred_errs: dict, cred_uploads: dict, tin_on_file: bool, today: dt.date) -> dict[str, str]:
    """Credentialing Kickoff errors (all of them when Credentialing is sold, else Section 1 only) + RCM + consulting."""
    if it.get("sold_credentialing"):
        errs = dict(cred_errs)
    else:
        errs = {k: v for k, v in cred_errs.items() if is_identity_path(k)}
    if it.get("sold_rcm"):
        R = _rcm()
        from rcm_app.validation import validate as rcm_validate
        ups = dict(rcm_upload_counts(it))
        for k, n in cred_uploads.items():
            ups[k] = ups.get(k, 0) + n
        bu = a.get("business") if isinstance(a.get("business"), dict) else {}
        pr = a.get("practice") if isinstance(a.get("practice"), dict) else {}
        for k, msg in rcm_validate(rcm_payload(it, a), ups, tin_on_file or rcm_tin_on_file(it), today).items():
            u = _map_rcm_error(k)
            if u == "business.ehr" and it.get("sold_credentialing"):
                continue                                   # Credentialing asks the same question
            if u == "rcm.payers.in_network_text":
                from cred_app.validation import enrollment_names_on_file
                if enrollment_names_on_file(a):
                    continue                               # already collected on the payer page / provider enrollments
            if u == "business.type2_npi" and not bu.get("npi_status"):
                continue                                   # "Do you have a group NPI?" is asked first
            if u == "uploads.address_file" and pr.get("location_count") != "5+":
                continue                                   # every location (up to 4) is entered with its group NPI instead
            if it.get("sold_credentialing") and (u == "uploads.provider_roster" or
                                                (u.startswith("providers.list.") and not u.endswith(".medicare_ptan"))):
                continue                                   # the shared roster is validated by Credentialing (PTAN added for billing)
            errs.setdefault(u, msg)
        # group NPI for a 4th location (the RCM record keeps 3 addresses; the 4th is kept on the intake)
        locs = a.get("locations") or []
        if pr.get("location_count") == "4" and len(locs) > 3 and isinstance(locs[3], dict):
            v = str(locs[3].get("group_npi") or "").strip()
            from rcm_app.validation import is_na as rcm_na, npi_valid as rcm_npi_valid
            if not v:
                errs.setdefault("locations.3.group_npi", "Enter the 10-digit NPI (or N/A).")
            elif not rcm_na(v) and not rcm_npi_valid(v):
                errs.setdefault("locations.3.group_npi", "That NPI doesn't pass the NPI check-digit test. Please double-check the 10 digits.")
        _ = R
    if it.get("sold_consulting"):
        errs.update(consulting_errors(a.get("consulting") if isinstance(a.get("consulting"), dict) else consulting_answers(it)))
    return errs


def blank_unified(it: dict, blank_cred: dict) -> dict:
    b = dict(blank_cred)
    if it.get("sold_rcm"):
        b["rcm"] = {"group": {}, "systems": {}, "billing": {"claims_timing": ""}, "payers": {}, "providers": {"over_10": False}}
        b["billing_contacts"] = {}
    if it.get("sold_consulting"):
        b["consulting"] = {}
    return b


# ------------------------------------------------------------------ customer-level identity (collected once, reused)
IDENTITY_KEYS = {
    "contact": ("name", "email", "phone"),
    "business": ("legal_name", "entity_type", "dba_yn", "dba_name", "specialty", "npi_status", "type2_npi"),
    "situation": ("ein_registered",),
    "signer": ("mode", "name", "title", "email", "phone"),
    "office_manager": ("name", "email", "phone"),
    "practice": ("phone", "fax", "email", "website", "location_count", "mailing_same", "mailing", "remit_mode", "remit"),
}


def identity_from(a: dict) -> dict:
    out: dict = {}
    for sec, keys in IDENTITY_KEYS.items():
        src = a.get(sec) if isinstance(a.get(sec), dict) else {}
        out[sec] = {k: src.get(k) for k in keys if src.get(k) not in (None, "")}
    ow = a.get("owners") if isinstance(a.get("owners"), dict) else {}
    out["owners"] = {"count": ow.get("count") or "", "list": [{k: o.get(k) or "" for k in ("uid",) + OWNER_IDENTITY}
                                                             for o in (ow.get("list") or []) if isinstance(o, dict)]}
    out["locations"] = [{k: l.get(k) or "" for k in LOCATION_IDENTITY} for l in (a.get("locations") or []) if isinstance(l, dict)]
    out["billing_contacts"] = a.get("billing_contacts") if isinstance(a.get("billing_contacts"), dict) else {}
    return out


def customer_key(customer_id: Any, hs_id: str, deal_id: Any) -> str:
    if isinstance(customer_id, int):
        return f"c{customer_id}"
    if hs_id:
        return f"hs{hs_id}"
    return f"d{deal_id}"


def save_identity(it: dict, a: dict, verified: bool = False) -> None:
    key = it.get("customer_key") or customer_key(it.get("customer_id"), it.get("hubspot_deal_id") or "", it.get("deal_id"))
    ident = identity_from(a)
    t = iso(now())
    db.execute("INSERT INTO customer_identity (customer_key, customer_id, legal_name, identity_json, source_submission_id, verified_at, updated_at) "
               "VALUES (?,?,?,?,?,?,?) ON CONFLICT (customer_key) DO UPDATE SET customer_id = COALESCE(excluded.customer_id, customer_id), "
               "legal_name = excluded.legal_name, identity_json = excluded.identity_json, source_submission_id = excluded.source_submission_id, "
               "verified_at = COALESCE(excluded.verified_at, verified_at), updated_at = excluded.updated_at",
               (key, it.get("customer_id"), (ident.get("business") or {}).get("legal_name") or "", json.dumps(ident),
                it["host_submission_id"], t if verified else None, t))


def identity_for_key(key: str) -> dict | None:
    r = db.one("SELECT * FROM customer_identity WHERE customer_key = ?", (key,))
    if not r:
        return None
    try:
        return dict(r, identity=json.loads(r["identity_json"] or "{}"))
    except ValueError:
        return None


# ------------------------------------------------------------------ create / join
def ensure_phases(it: dict) -> None:
    t = iso(now())
    for i, p in enumerate(PHASES):
        if it.get(f"sold_{p}"):
            db.execute("INSERT INTO intake_phases (intake_id, phase, seq, status, updated_at) VALUES (?,?,?,?,?) "
                       "ON CONFLICT (intake_id, phase) DO UPDATE SET seq = excluded.seq", (it["id"], p, i + 1, "collecting", t))


def record_legacy(app: str, sub_id: int, intake_id: int) -> None:
    db.execute("INSERT INTO intake_legacy_links (app, submission_id, intake_id) VALUES (?,?,?) ON CONFLICT (app, submission_id) DO NOTHING",
               (app, sub_id, intake_id))


def create(host_id: int, *, deal_id: int | None, hs_id: str, customer_id: int | None, practice: str, prods: set[str],
           rcm_id: int | None, is_test: bool, migrated_from: dict | None = None) -> dict:
    t = iso(now())
    key = customer_key(customer_id, hs_id, deal_id)
    iid = db.execute(
        "INSERT INTO intake_deals (host_submission_id, deal_id, hubspot_deal_id, customer_id, customer_key, practice_name, sold_consulting, "
        "sold_credentialing, sold_rcm, rcm_submission_id, is_test, migrated_from, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (host_id, deal_id, hs_id or None, customer_id, key, practice, int("consulting" in prods), int("credentialing" in prods),
         int("rcm" in prods), rcm_id, 1 if is_test else 0, json.dumps(migrated_from) if migrated_from else None, t, t))
    it = by_id(iid)
    ensure_phases(it)
    record_legacy("cred", host_id, iid)
    if rcm_id:
        record_legacy("rcm", rcm_id, iid)
    db.execute("UPDATE cred_submissions SET cred_sold = ? WHERE id = ?", ("1" if "credentialing" in prods else "0", host_id))
    return by_id(iid)


def add_products(it: dict, prods: set[str], rcm_id: int | None = None) -> dict:
    sets = {f"sold_{p}": 1 for p in prods if p in PHASES and not it.get(f"sold_{p}")}
    if rcm_id and not it.get("rcm_submission_id"):
        sets["rcm_submission_id"] = rcm_id
    if sets:
        sets["updated_at"] = iso(now())
        db.execute("UPDATE intake_deals SET " + ", ".join(f"{k} = ?" for k in sets) + " WHERE id = ?", (*sets.values(), it["id"]))
        it = by_id(it["id"])
        ensure_phases(it)
        if rcm_id:
            record_legacy("rcm", rcm_id, it["id"])
        if "credentialing" in prods:
            db.execute("UPDATE cred_submissions SET cred_sold = '1' WHERE id = ?", (it["host_submission_id"],))
    return it


def find(deal_id: int | None = None, hs_id: str = "", host_id: int | None = None, rcm_id: int | None = None) -> dict | None:
    if host_id:
        r = by_host(host_id)
        if r:
            return r
    if rcm_id:
        r = by_rcm(rcm_id)
        if r:
            return r
    if isinstance(deal_id, int):
        r = db.one("SELECT * FROM intake_deals WHERE deal_id = ?", (deal_id,))
        if r:
            return r
    if hs_id:
        return db.one("SELECT * FROM intake_deals WHERE hubspot_deal_id = ? ORDER BY id LIMIT 1", (hs_id,))
    return None


def mark_submitted(it: dict) -> None:
    t = iso(now())
    db.execute("UPDATE intake_deals SET status = 'submitted', submitted_at = COALESCE(submitted_at, ?), updated_at = ? WHERE id = ?",
               (t, t, it["id"]))
    db.execute("UPDATE intake_phases SET status = CASE WHEN status = 'collecting' THEN 'data_complete' ELSE status END, "
               "data_complete_at = COALESCE(data_complete_at, ?), updated_at = ? WHERE intake_id = ?", (t, t, it["id"]))


def field_map_markdown() -> str:
    """docs/intake_field_map.md: field -> new section, duplicates merged."""
    rows = ["| Field (unified path) | New section | Phase | Was asked in |", "|---|---|---|---|"]
    from .validation import step_of as cred_step_of  # noqa: F401
    plan = [
        ("contact.name / email / phone", 11, "Cred (About you)"), ("business.legal_name", 11, "Cred + RCM (dup)"),
        ("business.entity_type", 11, "Cred"), ("business.dba_yn / dba_name + DBA proof", 11, "Cred"),
        ("business.specialty", 11, "Cred + RCM (dup)"), ("business.npi_status / type2_npi + matched-record selector", 11, "Cred + RCM (dup)"),
        ("owners.count, owners.list.N.name / title / pct", 12, "Cred (Owners & officials)"), ("signer.*", 12, "Cred"),
        ("office_manager.*", 12, "Cred"), ("billing_contacts.primary / secondary (RCM sold)", 12, "RCM (About your group)"),
        ("practice.location_count", 13, "Cred + RCM (dup)"), ("locations.N street / suite / city / state / ZIP / county", 13, "Cred + RCM (dup)"),
        ("locations.N.name / phone", 13, "Cred"), ("locations.N.group_npi (RCM sold)", 13, "RCM"),
        ("practice.phone / fax / email / website", 13, "Cred"), ("practice.mailing*, practice.remit*", 13, "Cred"),
        ("uploads.address_file", 13, "Cred + RCM (dup)"), ("location choice cards (page one)", 0, "Pending CW confirm question"),
        ("situation.ein_registered", 14, "Cred"), ("business.tin (encrypted)", 14, "Cred + RCM (dup)"),
        ("uploads.ein_letter, uploads.w9", 14, "Cred + RCM (dup)"),
        ("consulting.focus / goals / challenges / timeline / stakeholders / notes", 21, "new"),
        ("situation.kind / other / medicare / medicaid / california", 1, "Cred"),
        ("business.license*, opening_date, ehr, billing_agency", 2, "Cred (ehr = RCM pm_emr, dup)"),
        ("owners.list.N.dob / ssn / birth_* / home_* (encrypted where sensitive)", 3, "Cred"),
        ("practice.hours*, patient_limits, locations.N.landlord / lease_*, lease uploads", 4, "Cred"),
        ("coverage.*, banking.* (encrypted routing/account)", 5, "Cred"),
        ("providers.list.N (shared roster: first/last/NPI/PTAN + credentialing details, Jotform parity)", 6, "Cred + RCM (dup name/NPI/PTAN)"),
        ("payers.*", 7, "Cred"),
        ("rcm.group.group_type / pps_credentialing (asked only when Credentialing is not sold)", 31, "RCM"),
        ("rcm.group.go_live_date / treats_medicare / billing_npi_mode / bills_facility_charges / medicare_group_ptan", 31, "RCM"),
        ("rcm.systems.* (EHR question shared with Credentialing)", 32, "RCM"), ("rcm.billing.*", 33, "RCM"), ("rcm.payers.*", 34, "RCM"),
    ]
    for f, sid, was in plan:
        phase, title = SECTIONS.get(sid, ("identity", "Welcome (page one)"))
        rows.append(f"| {f} | {sid} {title} | {phase} | {was} |")
    rows += ["", f"Duplicates merged: {len(DUPLICATES)}", "", "| Question | Unified field | Old RCM field |", "|---|---|---|"]
    rows += [f"| {q} | {u} | {r} |" for q, u, r in DUPLICATES]
    return "\n".join(rows) + "\n"
