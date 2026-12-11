"""Official project register for onboarding flow v2 (steps 5-9).

Step 5  create_official(): when steps 1-4 pass (purchase confirmed, identity basics, payers within the purchased count,
        first payment paid / skipped / nothing due) the milestone gate calls this once per intake. It writes ONE
        suite_projects row (the official project), queues the internal "new project, assign Leads" notification
        (suite_project_notifications, delivered by the box), hands off to Genesis (genesis.enqueue, demo API only) and
        queues the QuickBooks customer / invoices / payments (cred_app/qb.py qb_sync; a sync job writes them through the QuickBooks connector).
Step 8  grid helpers: merge-only patch with per-field audit (suite_project_audit), add, soft delete, CSV.
Step 9  per-project email repository: <inbox local>+proj-<id>@<domain> CC address, ingest() files parsed messages.

Recipients and inbox are config (suite_settings row overrides env var, env overrides the default):
  PROJECT_NOTIFY_PM, PROJECT_NOTIFY_CRED_MANAGER, PROJECT_NOTIFY_RCM_MANAGER, PROJECT_NOTIFY_AE (used only when the deal
  owner's email is unknown), PROJECT_NOTIFY_DEFAULT (fallback for every unknown recipient; default scottg@continuant.com),
  PROJECT_EMAIL_INBOX (e.g. projects@continuant.com; no CC address is shown until it is set).
Never stores or logs TINs, SSNs, tokens or secrets. Project rows hold business contact facts only.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import re
from typing import Any

from . import db

DEFAULT_RECIPIENT = "scottg@continuant.com"
PRODUCTS = ("consulting", "credentialing", "rcm")
PRODUCT_LABEL = {"consulting": "Consulting", "credentialing": "Credentialing", "rcm": "RCM"}
LEAD_ASSIGNER = {"consulting": "Consulting Manager", "credentialing": "Credentialing Manager", "rcm": "RCM Manager"}
# who owns (assigns the Lead for) each product, and the project-row column that holds that person's email
PRODUCT_ROLE = {"consulting": "consulting_manager", "credentialing": "credential_manager", "rcm": "rcm_manager"}
ROLE_KEYS = {"project_manager": ("project_notify_pm", "pm_email"),
             "consulting_manager": ("project_notify_consulting_manager", "consulting_manager_email"),
             "credential_manager": ("project_notify_cred_manager", "cred_manager_email"),
             "rcm_manager": ("project_notify_rcm_manager", "rcm_manager_email")}
ROLE_LABEL = {"ae": "Account Executive", "project_manager": "Project Manager", "consulting_manager": "Consulting Manager",
              "credential_manager": "Credentialing Manager", "rcm_manager": "RCM Manager"}
STATUSES = ["New", "Leads assigned", "Kickoff scheduled", "In progress", "On hold", "Complete", "Cancelled", "No action required"]

# setting key -> (env var, label)
CONFIG_KEYS = {
    "project_notify_default": ("PROJECT_NOTIFY_DEFAULT", "Fallback for every unknown recipient"),
    "project_notify_ae": ("PROJECT_NOTIFY_AE", "AE fallback (used only when the HubSpot deal owner's email is unknown)"),
    "project_notify_pm": ("PROJECT_NOTIFY_PM", "Project Manager email"),
    "project_notify_pm_name": ("PROJECT_NOTIFY_PM_NAME", "Project Manager name"),
    "project_notify_consulting_manager": ("PROJECT_NOTIFY_CONSULTING_MANAGER", "Consulting Manager email (assigns the Consulting Lead)"),
    "project_notify_consulting_manager_name": ("PROJECT_NOTIFY_CONSULTING_MANAGER_NAME", "Consulting Manager name"),
    "project_notify_cred_manager": ("PROJECT_NOTIFY_CRED_MANAGER", "Credentialing Manager email (assigns the Credentialing Lead)"),
    "project_notify_cred_manager_name": ("PROJECT_NOTIFY_CRED_MANAGER_NAME", "Credentialing Manager name"),
    "project_notify_rcm_manager": ("PROJECT_NOTIFY_RCM_MANAGER", "RCM Manager email (assigns the RCM Lead)"),
    "project_notify_rcm_manager_name": ("PROJECT_NOTIFY_RCM_MANAGER_NAME", "RCM Manager name"),
    "project_email_inbox": ("PROJECT_EMAIL_INBOX", "Project email repository inbox (plus-addressed per project; also the Reply-To for Lead replies)"),
    "project_staff": ("PROJECT_STAFF", "Known staff for Lead matching, one per line: Name <email>"),
    "project_mail_allowlist": ("PROJECT_MAIL_ALLOWLIST", "Outgoing project email restriction: comma list of addresses that may receive mail; * = no restriction"),
}
# Defaults Scott named (2026-12-09). A grid setting overrides the env var, which overrides these.
# The inbox moves to projects@drcred.com later: set project_email_inbox (grid Settings) or PROJECT_EMAIL_INBOX; nothing else changes.
CONFIG_DEFAULTS = {
    "project_notify_pm": "scottg@continuant.com", "project_notify_pm_name": "Scott Graham",
    # Scott t477u (2026-12-10): Kim Evans is the default Consulting Manager for consulting deals.
    "project_notify_consulting_manager": "kim@drcred.com", "project_notify_consulting_manager_name": "Kim Evans",
    "project_notify_cred_manager": "lindsay@drcred.com", "project_notify_cred_manager_name": "Lindsay Pauly",
    "project_notify_rcm_manager": "brigette@drcred.com", "project_notify_rcm_manager_name": "Brigette Caldwell",
    "project_email_inbox": "scott.graham@drcred.com",
    # Scott, 2026-12-09: "Don't send emails yet to anyone but me." Everyone else's copy is held back and listed in the body.
    # Lift later by setting project_mail_allowlist to * (or to the full list) in the grid Settings or PROJECT_MAIL_ALLOWLIST.
    "project_mail_allowlist": "scottg@continuant.com",
}
TEXT_SETTINGS = ("project_staff",)
LIST_SETTINGS = ("project_mail_allowlist",)
QUICKBOOKS_KEYS = ("QUICKBOOKS_ENV", "QUICKBOOKS_REALM_ID", "QUICKBOOKS_CLIENT_ID", "QUICKBOOKS_CLIENT_SECRET",
                   "QUICKBOOKS_REFRESH_TOKEN", "QUICKBOOKS_SETUP_ITEM", "QUICKBOOKS_RECURRING_ITEM", "QUICKBOOKS_DEPOSIT_ACCOUNT")

SCHEMA = """
CREATE TABLE IF NOT EXISTS suite_projects (          -- the official project register (onboarding v2 step 5, staff grid step 8)
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  intake_id INTEGER UNIQUE,                          -- intake_deals.id (NULL for rows added by staff in the grid)
  project_code TEXT UNIQUE,                          -- P-00012
  practice_name TEXT, legal_name TEXT, deal_id INTEGER, hubspot_deal_id TEXT,
  products TEXT,                                     -- csv, phase order: consulting,credentialing,rcm
  status TEXT NOT NULL DEFAULT 'New',
  ae_name TEXT, ae_email TEXT, pm_email TEXT, cred_manager_email TEXT, rcm_manager_email TEXT,
  consulting_lead TEXT, consulting_lead_assigned_at TEXT,
  credentialing_lead TEXT, credentialing_lead_assigned_at TEXT,
  rcm_lead TEXT, rcm_lead_assigned_at TEXT,
  contact_name TEXT, contact_email TEXT, contact_phone TEXT,
  kickoff_date TEXT, target_go_live TEXT, eta TEXT,
  first_payment_status TEXT, first_payment_cents INTEGER,
  notes TEXT, is_test INTEGER NOT NULL DEFAULT 0, source TEXT,
  created_at TEXT NOT NULL, created_by TEXT, updated_at TEXT NOT NULL, updated_by TEXT, deleted_at TEXT, deleted_by TEXT
);
CREATE TABLE IF NOT EXISTS suite_project_audit (     -- who changed what in the grid (and system writes)
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id INTEGER NOT NULL, at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
  field TEXT, old_value TEXT, new_value TEXT
);
CREATE INDEX IF NOT EXISTS ix_spa_project ON suite_project_audit(project_id);
CREATE TABLE IF NOT EXISTS suite_project_notifications (   -- internal notifications; the box delivers them and acks
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  dedupe_key TEXT UNIQUE NOT NULL, project_id INTEGER, intake_id INTEGER, kind TEXT NOT NULL,
  recipients_json TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued',             -- queued | delivered | cancelled
  created_at TEXT NOT NULL, delivered_at TEXT, delivered_by TEXT
);
CREATE TABLE IF NOT EXISTS suite_project_messages (  -- project email repository (messages CC'd to +proj-<id>)
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id INTEGER NOT NULL, message_id TEXT NOT NULL, from_addr TEXT, to_json TEXT, cc_json TEXT,
  subject TEXT, sent_at TEXT, snippet TEXT, tag TEXT, source TEXT, received_at TEXT NOT NULL,
  UNIQUE (project_id, message_id)
);
CREATE INDEX IF NOT EXISTS ix_spm_project ON suite_project_messages(project_id);
"""

# Grid money / count columns (user t471u). Money is stored as integer cents; counts as integers. NULL = blank.
MONEY_SCHEMA = (("provider_count", "INTEGER"), ("payer_count", "INTEGER"), ("tcv_cents", "INTEGER"),
                ("project_cents", "INTEGER"), ("first_pmt_cents", "INTEGER"), ("mrr_est_cents", "INTEGER"))
# Customer Signed Date (user t477u): the customer's own Qwilr acceptance, Pacific date (YYYY-MM-DD). NULL = unknown.
SIGNED_SCHEMA = (("customer_signed_date", "TEXT"),)
SIGNED_FIELDS = ("customer_signed_date",)
# Project tier (user t483u, 2026-12-10): every HubSpot Closed/Won deal gets a project, and every project one tier. Derived, never typed:
# Platinum = TCV >= $10,000 (any product mix, RCM or not); Gold = TCV $5,000 to $9,999 OR any RCM sold; Silver = TCV under $5,000 and no RCM.
# NULL tier = TCV unknown and no RCM, so it cannot be tiered yet (it is tagged as soon as a TCV is saved).
TIER_SCHEMA = (("project_tier", "TEXT"),)
# Commission (user t484u, 2026-12-10): deals that need no resources assigned (Tebra SPIF / SPIFF only). They are logged with products = "commission",
# take precedence over the TCV tiers, get no Leads / managers / tasks / template work and show "No action required". A SPIF bundled with other
# services is NOT commission: the products are the real ones and the deal is tiered normally.
TIERS = ("Platinum", "Gold", "Silver", "Commission")
COMMISSION = "commission"
NO_ACTION_STATUS = "No action required"
PLATINUM_MIN_CENTS = 1_000_000
GOLD_MIN_CENTS = 500_000
COUNT_FIELDS = ("provider_count", "payer_count")
MONEY_FIELDS = ("tcv_cents", "project_cents", "first_pmt_cents", "mrr_est_cents")
EDITABLE = ("practice_name", "legal_name", "status", "products", "deal_id", "hubspot_deal_id",
            "ae_name", "ae_email", "pm_email", "consulting_manager_email", "cred_manager_email", "rcm_manager_email",
            "consulting_lead", "credentialing_lead", "rcm_lead", "contact_name", "contact_email", "contact_phone",
            "kickoff_date", "target_go_live", "eta", "notes") + COUNT_FIELDS + MONEY_FIELDS + SIGNED_FIELDS
GRID_COLUMNS = ("id", "project_code", "practice_name", "products", "status", "ae_name", "ae_email",
                "consulting_lead", "credentialing_lead", "rcm_lead", "pm_email", "consulting_manager_email", "cred_manager_email", "rcm_manager_email",
                "contact_name", "contact_email", "contact_phone", "kickoff_date", "target_go_live", "eta",
                "first_payment_status", "deal_id", "hubspot_deal_id", "legal_name", "notes", "created_at", "updated_at", "updated_by") \
    + COUNT_FIELDS + MONEY_FIELDS + SIGNED_FIELDS + ("project_tier", "chs_customer_id", "hubspot_company_id")
DATE_FIELDS = ("kickoff_date", "target_go_live", "eta") + SIGNED_FIELDS
EMAIL_FIELDS = ("ae_email", "pm_email", "consulting_manager_email", "cred_manager_email", "rcm_manager_email", "contact_email")
EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[A-Za-z]{2,}$")


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(d: dt.datetime | None = None) -> str:
    # milliseconds: updated_at doubles as the grid's optimistic-concurrency token (two edits in one second must differ)
    return (d or now()).isoformat(timespec="milliseconds")


def _s(v: Any, n: int = 300) -> str:
    return str(v if v is not None else "").strip()[:n]


def tier_of(tcv_cents: Any, products: Any) -> str | None:
    """Platinum / Gold / Silver from the project's TCV (cents) and products (RCM sold = 'rcm' in products). Platinum wins over RCM."""
    raw = {x.strip().lower() for x in str(products or "").split(",") if x.strip()}
    if COMMISSION in raw and not any(p in raw for p in PRODUCTS):
        return "Commission"                                  # commission-only wins over any TCV
    rcm = "rcm" in raw
    try:
        tcv = None if tcv_cents in (None, "") else int(tcv_cents)
    except (TypeError, ValueError):
        tcv = None
    if tcv is not None and tcv >= PLATINUM_MIN_CENTS:
        return "Platinum"
    if rcm or (tcv is not None and tcv >= GOLD_MIN_CENTS):
        return "Gold"
    return "Silver" if tcv is not None else None


def retier_all(actor: str = "system:tier") -> int:
    """Tags every live project whose stored tier differs from the rule (idempotent; does not touch updated_at). Returns rows changed."""
    n = 0
    for r in db.all("SELECT id, tcv_cents, products, project_tier FROM suite_projects WHERE deleted_at IS NULL"):
        new = tier_of(r["tcv_cents"], r["products"])
        if new != r["project_tier"]:
            db.execute("UPDATE suite_projects SET project_tier = ? WHERE id = ?", (new, r["id"]))
            audit(r["id"], actor, "edit", "project_tier", r["project_tier"], new)
            n += 1
    return n


def ensure_schema() -> None:
    with db.tx() as c:
        c.executescript(re.sub(r"--[^\n]*", "", SCHEMA))
        have = {r[1] for r in c.execute("PRAGMA table_info(intake_deals)").fetchall()}
        for col in ("ae_name", "ae_email"):
            if have and col not in have:
                c.execute(f"ALTER TABLE intake_deals ADD COLUMN {col} TEXT")
        have = {r[1] for r in c.execute("PRAGMA table_info(suite_projects)").fetchall()}
        extra = [("consulting_manager_email", "TEXT")] + [(f"{p}_lead_{x}", t) for p in PRODUCTS for x, t in
                                                          (("email", "TEXT"), ("assigned_by", "TEXT"), ("verified", "INTEGER"), ("source", "TEXT"))]
        for col, typ in extra:
            if col not in have:
                c.execute(f"ALTER TABLE suite_projects ADD COLUMN {col} {typ}")
        have = {r[1] for r in c.execute("PRAGMA table_info(suite_projects)").fetchall()}
        for col, typ in MONEY_SCHEMA + SIGNED_SCHEMA + TIER_SCHEMA:
            if col not in have:
                c.execute(f"ALTER TABLE suite_projects ADD COLUMN {col} {typ}")
        have = {r[1] for r in c.execute("PRAGMA table_info(suite_project_notifications)").fetchall()}
        if "completed_at" not in {r[1] for r in c.execute("PRAGMA table_info(suite_projects)").fetchall()}:
            c.execute("ALTER TABLE suite_projects ADD COLUMN completed_at TEXT")
        for col in ("reply_to", "message_id"):
            if col not in have:
                c.execute(f"ALTER TABLE suite_project_notifications ADD COLUMN {col} TEXT")
    from . import chs_ids
    chs_ids.ensure_schema()
    retier_all()        # tags rows created before the tier existed (or whose TCV / products changed outside patch / add)


# ------------------------------------------------------------------ config
def setting(key: str) -> str:
    try:
        r = db.one("SELECT value FROM suite_settings WHERE key = ?", (key,))
    except Exception:
        r = None
    if r and _s(r.get("value")):
        return _s(r["value"])
    env = CONFIG_KEYS.get(key, (key.upper(), ""))[0]
    return _s(os.environ.get(env)) or CONFIG_DEFAULTS.get(key, "")


def set_setting(key: str, value: str) -> None:
    if key not in CONFIG_KEYS:
        raise ValueError("unknown setting")
    db.execute("INSERT INTO suite_settings (key, value, updated_at) VALUES (?,?,?) ON CONFLICT (key) DO UPDATE SET value = excluded.value, "
               "updated_at = excluded.updated_at", (key, value, iso()))


def default_recipient() -> str:
    return setting("project_notify_default") or DEFAULT_RECIPIENT


def recipient(key: str) -> str:
    return setting(key) or default_recipient()


def config_view() -> dict:
    """Which keys are set and where each value comes from. Recipient addresses are staff emails, not secrets."""
    out = {}
    for k, (env, label) in CONFIG_KEYS.items():
        try:
            row = db.one("SELECT value FROM suite_settings WHERE key = ?", (k,))
        except Exception:
            row = None
        src = "setting" if row and _s(row.get("value")) else ("env" if _s(os.environ.get(env)) else "default")
        val = setting(k)
        if not val and k.startswith("project_notify_") and not k.endswith("_name"):
            val = default_recipient()
        out[k] = {"env": env, "label": label, "value": val, "source": src}
    out["mail_restricted"] = mail_allowlist() is not None
    out["quickbooks"] = {"connected": False, "mode": "automatic queue", "keys": {k: bool(_s(os.environ.get(k))) for k in QUICKBOOKS_KEYS},
                         "note": "Automatic: customer, invoices and Stripe payments are queued at project creation; the QuickBooks connector "
                                 "sync job writes them (GET /cred/api/sync/qb/pending, POST .../synced or .../failed)."}
    return out


_SINCE: list = []


def flow_since() -> str:
    """When this database first ran the v2 flow (stamped once, at the first start of the v2 code). Customers who confirmed
    their purchase before then were mid-way through v1: they keep the v1 steps and are never given a project automatically."""
    if _SINCE:
        return _SINCE[0]
    ensure_schema()
    db.execute("INSERT INTO suite_settings (key, value, updated_at) VALUES ('flow_v2_since', ?, ?) ON CONFLICT (key) DO NOTHING", (iso(), iso()))
    r = db.one("SELECT value FROM suite_settings WHERE key = 'flow_v2_since'")
    _SINCE.append(r["value"] if r else iso())
    return _SINCE[0]


def flow_v2(it: dict | None = None) -> bool:
    """True when the v2 flow applies. ONBOARDING_FLOW=v1 turns it off everywhere. With an intake: one that was already
    confirmed under v1 (confirmed before flow_v2_since, no v2 project) stays on the v1 steps so its link keeps working unchanged."""
    if (os.environ.get("ONBOARDING_FLOW") or "v2").strip().lower() == "v1":
        return False
    if it and it.get("customer_confirmed_at") and str(it["customer_confirmed_at"]) < flow_since() and not by_intake(it["id"]):
        return False
    return True


# ------------------------------------------------------------------ people: managers, staff, Lead matching
ADDR_RE = re.compile(r"[^@\s,;<>\"'()]+@[^@\s,;<>\"'()]+\.[A-Za-z]{2,}")


def email_of(v: Any) -> str:
    m = ADDR_RE.search(str(v or ""))
    return m.group(0).lower() if m else ""


def staff_list() -> list[dict]:
    """Known staff for Lead matching: the project_staff setting (one 'Name <email>' per line, pushed by the box from
    customers.db resources or typed in Settings) plus the configured managers."""
    out, seen = [], set()
    for line in re.split(r"[\n;]+", setting("project_staff")):
        e = email_of(line)
        n = _s(re.sub((r"<[^>]*>|" + re.escape(e)) if e else r"<[^>]*>", "", line, flags=re.I).strip(" ,-\"'"), 200)
        if (n or e) and (n.lower(), e) not in seen:
            seen.add((n.lower(), e)); out.append({"name": n, "email": e})
    for role, (key, _col) in ROLE_KEYS.items():
        e, n = setting(key).lower(), setting(key + "_name")
        if e and (n.lower(), e) not in seen:
            seen.add((n.lower(), e)); out.append({"name": n, "email": e})
    return out


MANAGER_COL = {"consulting": "consulting_manager_email", "credentialing": "cred_manager_email", "rcm": "rcm_manager_email"}
MANAGER_SETTING = {"consulting": "project_notify_consulting_manager", "credentialing": "project_notify_cred_manager",
                   "rcm": "project_notify_rcm_manager"}


def manager_rules(products: list[str], given: dict, current: dict | None = None) -> dict:
    """Scott t477u: a product's manager column is filled only when that product was sold; Consulting Manager defaults to Kim.
    given = cleaned fields of this write; current = the stored row (None for a new row). Returns the manager columns to set.
    Existing values on sold products are kept; nothing is cleared except a manager whose product is not sold."""
    out = {}
    for p, col in MANAGER_COL.items():
        cur = _s((current or {}).get(col))
        val = _s(given[col]) if col in given else cur
        if p not in products:
            if val or col in given:
                out[col] = None
            continue
        if not val and not (current is not None and col in given):
            # blank default: new rows, and rows whose products were just changed to include this product
            default = recipient(MANAGER_SETTING[p])
            if default and (current is None or "products" in given):
                out[col] = default
    # keep a clear (None) when the write itself supplied a value for an unsold product, so that value is not stored
    return {k: v for k, v in out.items() if _s((current or {}).get(k)) != _s(v) or (v is None and _s(given.get(k)))}


def _products_list(v) -> list[str]:
    have = {x.strip().lower() for x in (v or "").split(",") if x.strip()}
    return [p for p in PRODUCTS if p in have]


def match_staff(text: str) -> dict | None:
    """Exact match on email, or on the full name (case-insensitive). No fuzzy guessing."""
    e = email_of(text)
    name = _s(re.sub((r"<[^>]*>|" + re.escape(e)) if e else r"<[^>]*>", "", str(text or ""), flags=re.I)).strip(" ,-\"'").lower()
    for st in staff_list():
        if e and st["email"] == e:
            return st
    for st in staff_list():
        if name and st["name"] and st["name"].lower() == name:
            return st
    return None


def role_email(row: dict, role: str) -> str:
    key, col = ROLE_KEYS[role]
    return _s(row.get(col)) or recipient(key)


def role_name(row: dict, role: str) -> str:
    key, _col = ROLE_KEYS[role]
    e = role_email(row, role).lower()
    if e and e == setting(key).lower():
        return setting(key + "_name")
    st = match_staff(e) if e else None
    return st["name"] if st else ""


# ------------------------------------------------------------------ email repository addressing
def cc_address(project_id: int | None) -> str:
    inbox = setting("project_email_inbox")
    if not project_id or not EMAIL_RE.match(inbox or ""):
        return ""
    local, domain = inbox.split("@", 1)
    local = local.split("+", 1)[0]
    return f"{local}+proj-{int(project_id)}@{domain}"


TAG_RE = re.compile(r"\+proj-(\d{1,9})@", re.I)


def tags_in(addrs: list[str]) -> list[int]:
    out: list[int] = []
    for a in addrs:
        for m in TAG_RE.finditer(str(a or "")):
            v = int(m.group(1))
            if v not in out:
                out.append(v)
    return out


# ------------------------------------------------------------------ audit
def audit(project_id: int, actor: str, action: str, field: str | None = None, old: Any = None, new: Any = None) -> None:
    db.execute("INSERT INTO suite_project_audit (project_id, at, actor, action, field, old_value, new_value) VALUES (?,?,?,?,?,?,?)",
               (project_id, iso(), _s(actor, 80) or "system", action, field,
                None if old is None else _s(old, 2000), None if new is None else _s(new, 2000)))


# ------------------------------------------------------------------ project rows
def by_id(pid: int) -> dict | None:
    return db.one("SELECT * FROM suite_projects WHERE id = ?", (pid,))


def by_intake(intake_id: int) -> dict | None:
    try:
        return db.one("SELECT * FROM suite_projects WHERE intake_id = ?", (intake_id,))
    except Exception:
        return None


def products_of(row: dict) -> list[str]:
    have = {p.strip().lower() for p in (row.get("products") or "").split(",")}
    return [p for p in PRODUCTS if p in have]


def leads_needed(row: dict) -> list[str]:
    return [p for p in products_of(row) if not _s(row.get(f"{p}_lead"))]


def _code(pid: int) -> str:
    return f"P-{pid:05d}"


def public_row(row: dict | None, counts: dict | None = None) -> dict | None:
    if not row:
        return None
    out = {k: row.get(k) for k in GRID_COLUMNS}
    out["is_test"] = bool(row.get("is_test"))
    out["intake_id"] = row.get("intake_id")
    out["leads_needed"] = leads_needed(row)
    out["leads"] = {p: {"lead": row.get(f"{p}_lead") or "", "email": row.get(f"{p}_lead_email") or "",
                        "assigned_at": row.get(f"{p}_lead_assigned_at"), "assigned_by": row.get(f"{p}_lead_assigned_by") or "",
                        "verified": bool(row.get(f"{p}_lead_verified")), "source": row.get(f"{p}_lead_source") or "",
                        "owner_role": LEAD_ASSIGNER[p], "owner_email": role_email(row, PRODUCT_ROLE[p]),
                        "owner_name": role_name(row, PRODUCT_ROLE[p])} for p in products_of(row)}
    out["lead_info"] = "; ".join(f"{PRODUCT_LABEL[p]}: {v['lead']} by {v['assigned_by'] or 'n/a'}" + ("" if v["verified"] else " (unverified)")
                                 for p, v in out["leads"].items() if v["lead"])
    out["cc_address"] = cc_address(row["id"])
    if counts is not None:
        out["message_count"] = counts.get(row["id"], 0)
    return out


def customer_view(it: dict | None) -> dict | None:
    """What the customer sees on step 5 (no staff emails)."""
    if not it:
        return None
    row = by_intake(it["id"])
    if not row:
        return None
    return {"project_code": row["project_code"], "created_at": row["created_at"], "products": products_of(row),
            "ae_name": row.get("ae_name") or "", "cc_address": cc_address(row["id"]),
            "leads": {p: row.get(f"{p}_lead") or "" for p in products_of(row)}}


def _identity(it: dict) -> dict:
    from . import intake
    from . import main as M
    a, _ = M.load_answers(it["host_submission_id"])
    a = intake.enrich_answers(it, a)
    bu = a.get("business") if isinstance(a.get("business"), dict) else {}
    ct = a.get("contact") if isinstance(a.get("contact"), dict) else {}
    loc = ((a.get("locations") or [{}])[0] if isinstance(a.get("locations"), list) else {}) or {}
    return {"legal_name": _s(bu.get("legal_name"), 255), "dba_name": _s(bu.get("dba_name"), 255) if bu.get("dba_yn") == "Y" else "",
            "contact_name": _s(ct.get("name"), 200), "contact_email": _s(ct.get("email"), 200), "contact_phone": _s(ct.get("phone"), 50),
            "address": {k: _s(loc.get(k), 200) for k in ("street1", "street2", "city", "state", "zip")}}


def _payment(it: dict) -> dict:
    from . import main as M
    from . import milestone
    sid = it["host_submission_id"]
    pp = M.payments_public(sid)
    st = milestone.payment_status(pp, it)
    fp = (pp or {}).get("first_payment") or {}
    bill = M.KB.bill(sid)
    rows = M.KB.payments_rows(sid)
    first = next((p for p in rows if p["kind"] == "one_time" and p.get("seq") == 1), None) or {}
    return {"status": st["code"], "label": st["label"], "first_cents": int(fp.get("first_cents") or 0),
            "paid_cents": int(first.get("paid_cents") or (fp.get("first_cents") if fp.get("paid") else 0) or 0),
            "paid_at": fp.get("paid_at"), "lines": fp.get("lines") or [], "terms": fp.get("terms") or [],
            "stripe": {"invoice_id": bill.get("first_invoice_id") or None, "customer_id": bill.get("stripe_customer_id") or None,
                       "checkout_session": first.get("stripe_session_id") or None, "payment_intent": first.get("stripe_payment_intent") or None,
                       "paid_via": first.get("paid_via") or None}}


LOAD_SOURCE = "deal_load"


def _loaded_for(it: dict) -> dict | None:
    """A staff-loaded project (source deal_load, no intake yet) for the same HubSpot deal as this intake."""
    hs, did = _s(it.get("hubspot_deal_id"), 40), it.get("deal_id")
    for key, val in (("hubspot_deal_id", hs), ("deal_id", did)):
        if val in (None, ""):
            continue
        r = db.one(f"SELECT * FROM suite_projects WHERE intake_id IS NULL AND deleted_at IS NULL AND source = ? AND {key} = ? ORDER BY id LIMIT 1",
                   (LOAD_SOURCE, val))
        if r:
            return r
    return None


def create_official(it: dict, actor: str = "system") -> dict | None:
    """Idempotent. Creates the official project for an intake that passed the gate, then queues notification,
    Genesis and QuickBooks. Returns the project row. Never raises into the customer request."""
    ensure_schema()
    if not it or not it.get("id"):
        return None
    row = by_intake(it["id"])
    if row:
        return row
    from . import intake
    ident = _identity(it)
    pay = _payment(it)
    t = iso()
    ps = intake.products(it)
    vals = {
        "intake_id": it["id"], "practice_name": _s(it.get("practice_name") or ident["dba_name"] or ident["legal_name"], 255),
        "legal_name": ident["legal_name"], "deal_id": it.get("deal_id"), "hubspot_deal_id": it.get("hubspot_deal_id"),
        "products": ",".join(ps), "status": "New",
        "ae_name": _s(it.get("ae_name"), 200), "ae_email": _s(it.get("ae_email"), 200),
        "pm_email": recipient("project_notify_pm"),
        "contact_name": ident["contact_name"], "contact_email": ident["contact_email"], "contact_phone": ident["contact_phone"],
        "first_payment_status": pay["label"], "first_payment_cents": pay["first_cents"],
        "is_test": 1 if it.get("is_test") else 0, "source": "onboarding_gate",
        "created_at": t, "created_by": actor, "updated_at": t, "updated_by": actor,
    }
    vals.update({k: v for k, v in manager_rules(ps, {}).items() if v})
    orphan = _loaded_for(it)
    if orphan:
        # A project that staff loaded from the deal list (no intake yet) is adopted instead of creating a duplicate.
        db.execute("UPDATE suite_projects SET intake_id = ?, legal_name = COALESCE(NULLIF(legal_name, ''), ?), first_payment_status = ?, "
                   "first_payment_cents = ?, updated_at = ?, updated_by = ? WHERE id = ? AND intake_id IS NULL",
                   (it["id"], vals["legal_name"], vals["first_payment_status"], vals["first_payment_cents"], t, _s(actor, 80), orphan["id"]))
        fresh = by_intake(it["id"]) is not None
        row = by_intake(it["id"])
        if not row:
            return None
        if fresh:
            audit(row["id"], actor, "adopted", None, None, f"intake {it['id']}: project was loaded from the deal list, not duplicated")
    else:
        cols = ", ".join(vals)
        with db.tx() as c:
            cur = c.execute(f"INSERT INTO suite_projects ({cols}) VALUES ({', '.join('?' for _ in vals)}) ON CONFLICT (intake_id) DO NOTHING",
                            tuple(vals.values()))
            fresh = cur.rowcount > 0
        row = by_intake(it["id"])
        if not row:
            return None
        if not fresh:
            return row
        db.execute("UPDATE suite_projects SET project_code = ? WHERE id = ?", (_code(row["id"]), row["id"]))
        row = by_id(row["id"])
        audit(row["id"], actor, "created", None, None, f"intake {it['id']}; products {row['products'] or 'none'}")
    try:
        queue_new_project_notification(row)
    except Exception:
        audit(row["id"], "system", "notification_failed")
    try:
        from . import qb
        qb.sync_project(row, it)
        audit(row["id"], "system", "quickbooks_queued")
    except Exception:
        audit(row["id"], "system", "quickbooks_queue_failed")
    return row


# ------------------------------------------------------------------ step 5 notification
def recipients_for(row: dict) -> dict:
    ae = _s(row.get("ae_email")) if EMAIL_RE.match(_s(row.get("ae_email"))) else recipient("project_notify_ae")
    out = {"ae": ae}
    for role in ROLE_KEYS:
        out[role] = role_email(row, role)
    return out


def reply_message_id(row: dict) -> str:
    dom = (setting("project_email_inbox").split("@", 1) + ["continuant.com"])[1] or "continuant.com"
    return f"<suite-proj-{int(row['id'])}-new-project@{dom}>"


def new_project_message(row: dict) -> tuple[str, str]:
    ps = products_of(row)
    need = leads_needed(row)
    code = row["project_code"]
    subj = f"[{code}] New project: {row.get('practice_name') or 'New customer'} - assign Leads ({', '.join(PRODUCT_LABEL[p] for p in need) or 'none needed'})"
    lines = [
        "A new official project has been created in the Continuant Healthcare Solutions Onboarding Suite.",
        "",
        f"Project: {code}",
        f"Practice: {row.get('practice_name') or ''}" + (f" (legal name {row['legal_name']})" if row.get("legal_name") and row.get("legal_name") != row.get("practice_name") else ""),
        f"Products purchased: {', '.join(PRODUCT_LABEL[p] for p in ps) or 'none recorded'}",
        f"Account Executive: {row.get('ae_name') or 'not on file'}" + (f" <{row['ae_email']}>" if row.get("ae_email") else ""),
        f"Project Manager: {role_name(row, 'project_manager') or role_email(row, 'project_manager')}",
        f"HubSpot deal id: {row.get('hubspot_deal_id') or 'n/a'} | deal id: {row.get('deal_id') or 'n/a'}",
        f"First payment: {row.get('first_payment_status') or 'n/a'}",
        "",
        "Who owns each product (and assigns its Lead):",
    ]
    for p in ps:
        role = PRODUCT_ROLE[p]
        who = role_name(row, role)
        em = role_email(row, role)
        lines.append(f"  - {PRODUCT_LABEL[p]}: {who + ' <' + em + '>' if who else em}, {ROLE_LABEL[role]}. "
                     f"Current Lead: {row.get(p + '_lead') or 'NOT ASSIGNED'}")
    if not ps:
        lines.append("  - none (no Consulting, Credentialing or RCM product on the deal)")
    lines.append("")
    reply = cc_address(row["id"])
    if reply:
        lines += [
            "HOW TO ASSIGN YOUR LEAD BY EMAIL",
            f"Reply to this email (it goes to {reply}). Put the Lead's name or email on the FIRST LINE ONLY,",
            "for example:  Casey Smith   or   casey@drcred.com",
            "Keep the [" + code + "] tag in the subject. Your reply sets the Lead for the product(s) you own on this project.",
            "If you own more than one product here, you can name one per reply, e.g.  Credentialing: Casey Smith",
            "",
            f"Project email repository: CC {reply} on every email about this project so it is filed on the project record.",
            "",
        ]
    lines += ["You can also set or change a Lead in the Projects grid (staff sign-in): /cred/admin/projects", ""]
    lines.append("Next: schedule the 30-minute kickoff (introduce the team, review the purchased scope, timeline and critical path, set expectations).")
    return subj, "\n".join(lines)


def queue_notification(key: str, kind: str, recipients: dict, subject: str, body: str, project_id: int | None = None,
                       intake_id: int | None = None, reply_to: str = "", message_id: str = "") -> bool:
    ensure_schema()
    with db.tx() as c:
        cur = c.execute("INSERT INTO suite_project_notifications (dedupe_key, project_id, intake_id, kind, recipients_json, subject, body, created_at, "
                        "reply_to, message_id) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT (dedupe_key) DO NOTHING",
                        (key, project_id, intake_id, kind, json.dumps(recipients), subject[:300], body[:8000], iso(), reply_to or None,
                         message_id or None))
        return cur.rowcount > 0


def queue_new_project_notification(row: dict) -> bool:
    subj, body = new_project_message(row)
    ok = queue_notification(f"new_project:{row['id']}", "new_project", recipients_for(row), subj, body, row["id"], row.get("intake_id"),
                            reply_to=cc_address(row["id"]), message_id=reply_message_id(row))
    if ok:
        audit(row["id"], "system", "notification_queued", "new_project")
    return ok


def queue_purchase_flag(it: dict, correction: str) -> bool:
    """Step 1 'Something's not right': tell the AE and the Project Manager (no customer data beyond the practice name)."""
    rec = {"ae": _s(it.get("ae_email")) if EMAIL_RE.match(_s(it.get("ae_email"))) else recipient("project_notify_ae"),
           "project_manager": recipient("project_notify_pm")}
    subj = f"Purchase flagged by customer: {it.get('practice_name') or 'intake ' + str(it['id'])}"
    body = (f"The customer chose \"Something's not right\" on the purchase confirmation step (intake {it['id']}, "
            f"HubSpot deal id {it.get('hubspot_deal_id') or 'n/a'}).\n\nWhat they said:\n{_s(correction, 2000) or '(no note yet)'}\n\n"
            "Review the signed Qwilr agreement against HubSpot and reply to the customer. The project is not created until they confirm.")
    key = f"purchase_flag:{it['id']}"
    if queue_notification(key, "purchase_flagged", rec, subj, body, None, it["id"]):
        return True
    # the note is usually typed after the click: keep the queued message current until the box delivers it
    db.execute("UPDATE suite_project_notifications SET body = ?, recipients_json = ? WHERE dedupe_key = ? AND status = 'queued'",
               (body[:8000], json.dumps(rec), key))
    return False


def mail_allowlist() -> list[str] | None:
    """Addresses that may receive project email right now; None = unrestricted (setting *)."""
    v = setting("project_mail_allowlist") or CONFIG_DEFAULTS["project_mail_allowlist"]
    items = [email_of(x) or x.strip().lower() for x in re.split(r"[,;\s]+", v) if x.strip()]
    return None if "*" in items else [x for x in items if x]


_HOWTO_RE = re.compile(r"HOW TO ASSIGN YOUR LEAD BY EMAIL.*?(?=Project email repository:)", re.S)


def _role_text(row: dict | None, roles: list[str], kind: str) -> tuple[str, str]:
    """(intro, label) shown at the top of one recipient's copy."""
    labels = [ROLE_LABEL.get(r, r) for r in roles]
    label = " and ".join(labels)
    if kind != "new_project" or not row:
        return f"You are receiving this as: {label}.", label
    owned = [PRODUCT_LABEL[p] for p in products_of(row) if ROLE_KEY_OF[PRODUCT_ROLE[p]] in roles or PRODUCT_ROLE[p] in roles]
    if owned:
        return (f"ACTION NEEDED: you are the {label} for this project and own the {' and '.join(owned)} Lead. "
                f"Reply to this email with the Lead's name or email on the first line only."), label
    if "project_manager" in roles:
        return (f"You are receiving this as the {label}. No reply is needed; the product managers below are assigning Leads. "
                "Track them in the Projects grid and schedule the kickoff once Leads are set."), label
    return (f"You are receiving this as the {label} on this deal. No reply is needed; the managers below are assigning the Leads. "
            "Reach out to the customer's contact if scope questions come up."), label


ROLE_KEY_OF = {k: k for k in ROLE_KEYS}


_CONFIGURED = object()


def messages_for(n: dict, allow: Any = _CONFIGURED) -> list[dict]:
    """One message per distinct recipient address (roles merged), with the delivery restriction applied. A recipient who is
    not on the allowlist is never addressed: their copy goes to the allowlist with a 'would have gone to' header instead."""
    allow = mail_allowlist() if allow is _CONFIGURED else allow      # None = unrestricted
    row = by_id(n["project_id"]) if n.get("project_id") else None
    rec = n.get("recipients") or {}
    by_addr: dict[str, list[str]] = {}
    for role, addr in rec.items():
        a = (addr or "").strip().lower()
        if a:
            by_addr.setdefault(a, []).append(role)
    out = []
    review_to = (allow or [""])[0]
    held_for_review: dict[str, dict] = {}
    for addr, roles in by_addr.items():
        intro, label = _role_text(row, roles, n.get("kind") or "")
        body = n["body"]
        if n.get("kind") == "new_project":
            if any(r in ("ae",) for r in roles) and not any(r != "ae" for r in roles):
                body = _HOWTO_RE.sub("", body)
            body = f"{intro}\n\n{body}"
        elif n.get("kind"):
            body = f"{intro}\n\n{body}"
        name = role_name(row, [r for r in roles if r in ROLE_KEYS][0]) if row and any(r in ROLE_KEYS for r in roles) else ""
        if name == "" and "ae" in roles and row:
            name = _s(row.get("ae_name"))
        who = {"name": name, "email": addr, "roles": [ROLE_LABEL.get(r, r) for r in roles]}
        slug = "-".join(sorted(roles))
        msg = {"role": label, "roles": roles, "subject": n["subject"], "body": body, "reply_to": n.get("reply_to") or "",
               "message_id": (n.get("message_id") or "").replace("-new-project@", f"-new-project-{slug}@"), "intended": who}
        if allow is None or addr in allow:
            msg.update(to=[addr], held_back=[])
        else:
            msg.update(to=[review_to] if review_to else [], held_back=[who])
            held_for_review[addr] = msg
            msg["subject"] = "[Review copy] " + n["subject"]
            msg["body"] = ("REVIEW COPY. Project email is restricted to Scott right now, so this was NOT sent to its intended recipient.\n"
                           f"Would have gone to: {name + ' ' if name else ''}<{addr}> ({', '.join(who['roles'])})\n"
                           + "-" * 60 + "\n\n" + body)
        out.append(msg)
    return out


def notifications(status: str | None = "queued", limit: int = 100) -> list[dict]:
    ensure_schema()
    q = "SELECT * FROM suite_project_notifications" + (" WHERE status = ?" if status else "") + " ORDER BY id LIMIT ?"
    rows = db.all(q, ((status, limit) if status else (limit,)))
    allow = mail_allowlist()
    for r in rows:
        r["recipients"] = json.loads(r.pop("recipients_json") or "{}")
        r["mail_restriction"] = {"allowlist": allow if allow is not None else "*"}
        r["messages"] = messages_for(r, allow)
    return rows


def ack_notifications(ids: list, by: str) -> int:
    n = 0
    for i in ids[:500]:
        if isinstance(i, int):
            with db.tx() as c:
                n += c.execute("UPDATE suite_project_notifications SET status = 'delivered', delivered_at = ?, delivered_by = ? "
                               "WHERE id = ? AND status = 'queued'", (iso(), _s(by, 80) or "box", i)).rowcount
    return n


# ------------------------------------------------------------------ step 7 QuickBooks (queued only)
def _cents(c: int | None) -> float:
    return round((c or 0) / 100.0, 2)


def refresh_after_payment(it: dict) -> None:
    """Called whenever the gate is re-checked (e.g. the Stripe webhook): updates the payment fields and the pending
    QuickBooks payload. Rows already sent to QuickBooks are never rewritten."""
    row = by_intake(it["id"]) if it else None
    if not row:
        return
    pay = _payment(it)
    if pay["label"] != (row.get("first_payment_status") or ""):
        db.execute("UPDATE suite_projects SET first_payment_status = ?, first_payment_cents = ?, updated_at = ? WHERE id = ?",
                   (pay["label"], pay["first_cents"], iso(), row["id"]))
        audit(row["id"], "system", "payment_updated", "first_payment_status", row.get("first_payment_status"), pay["label"])
    try:
        from . import qb
        qb.sync_project(by_id(row["id"]), it)        # new Stripe payments become QuickBooks payments (idempotent)
    except Exception:
        audit(row["id"], "system", "quickbooks_queue_failed")


def quickbooks_queue(status: str = "pending") -> list[dict]:
    from . import qb
    return qb.pending(include_blocked=True) if status == "pending" else []


def _qb_sync(row: dict) -> None:
    from . import intake, qb
    if not row or not row.get("intake_id"):
        return
    it = intake.by_id(row["intake_id"])
    if it:
        qb.sync_project(row, it)


# ------------------------------------------------------------------ step 8 grid
class GridError(ValueError):
    pass


def _clean_number(field: str, v: Any) -> int | None:
    """Counts and money. Accepts 12, "12", "$12,500", "12500.50"; blank clears the cell. Money is returned in cents."""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, bool):
        raise GridError(f"{field}: enter a number.")
    raw = re.sub(r"[$,\s]", "", str(v))
    if field in COUNT_FIELDS:
        # Scott 2026-12-10: consulting-only projects with no provider / payer count show "N/A" (stored as the text 'N/A' in the INTEGER column).
        if raw.upper() in ("N/A", "NA"):
            return "N/A"
        if not re.fullmatch(r"\d{1,6}(?:\.0+)?", raw):
            raise GridError(f"{field}: enter a whole number (0 or more).")
        return int(float(raw))
    if not re.fullmatch(r"\d{1,10}(?:\.\d{1,2})?", raw):
        raise GridError(f"{field}: enter a dollar amount, for example $12,500.")
    return int(round(float(raw) * 100))


def _clean(field: str, v: Any) -> Any:
    if field in COUNT_FIELDS or field in MONEY_FIELDS:
        return _clean_number(field, v)
    if field == "deal_id":
        if v in (None, ""):
            return None
        if not re.fullmatch(r"\d{1,12}", str(v).strip()):
            raise GridError("Deal id must be a number.")
        return int(str(v).strip())
    v = _s(v, 4000 if field == "notes" else 300)
    if field in DATE_FIELDS and v and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        raise GridError(f"{field}: use YYYY-MM-DD.")
    if field in EMAIL_FIELDS and v and not EMAIL_RE.match(v):
        raise GridError(f"{field}: not a valid email address.")
    if field == "status" and v and v not in STATUSES:
        raise GridError("Unknown status.")
    if field == "products":
        ps = [p.strip().lower() for p in re.split(r"[,\s]+", v) if p.strip()]
        ps = [{"cred": "credentialing", "billing": "rcm", "spif": COMMISSION, "spiff": COMMISSION}.get(p, p) for p in ps]
        bad = [p for p in ps if p not in PRODUCTS and p != COMMISSION]
        if bad:
            raise GridError("Products must be consulting, credentialing and/or rcm (or commission for a SPIF-only deal).")
        v = ",".join(p for p in PRODUCTS if p in ps) or (COMMISSION if COMMISSION in ps else "")   # commission only stands alone; bundled with real products it is dropped
    return v


def patch(pid: int, fields: dict, actor: str, if_updated_at: str | None = None, source: str = "grid") -> dict:
    """Merge-only: only the keys sent are changed; nothing else is touched. Each changed cell is audited."""
    row = by_id(pid)
    if not row or row.get("deleted_at"):
        raise KeyError(pid)
    if if_updated_at and row["updated_at"] != if_updated_at:
        raise GridError("conflict")
    unknown = [k for k in fields if k not in EDITABLE]
    if unknown:
        raise GridError("Read-only or unknown column: " + ", ".join(unknown[:5]))
    changes, meta = {}, {}
    for k, v in fields.items():
        nv = _clean(k, v)
        if k.endswith("_lead") and k[:-5] in PRODUCTS and _s(nv):
            st = match_staff(nv)
            if st:
                nv = st["name"] or st["email"]
            meta[k] = {"email": (st or {}).get("email") or email_of(nv) or None, "verified": 1 if st else 0}
        ov = row.get(k)
        if (ov if ov is not None else "") != (nv if nv is not None else ""):
            changes[k] = (ov, nv)
    # Scott t477u: manager columns only when that product was sold (consulting -> Kim by default)
    final = dict(row)
    for k, (_ov, nv) in changes.items():
        final[k] = nv
    for col, nv in manager_rules(_products_list(final.get("products")), dict(fields), row).items():
        ov = row.get(col)
        if (ov if ov is not None else "") != (nv if nv is not None else "") or col in changes:
            changes[col] = (ov, nv)      # overrides a value the same write tried to set on an unsold product
    # t483u: the tier follows TCV and products (Platinum >= $10k; Gold $5k-$9,999 or RCM; Silver otherwise), never edited directly
    new_tier = tier_of(final.get("tcv_cents"), final.get("products"))
    if new_tier != row.get("project_tier"):
        changes["project_tier"] = (row.get("project_tier"), new_tier)
    cur_status = changes["status"][1] if "status" in changes else row.get("status")
    if new_tier == "Commission" and cur_status in ("New", "Leads assigned"):
        changes["status"] = (row.get("status"), NO_ACTION_STATUS)
    elif new_tier != "Commission" and cur_status == NO_ACTION_STATUS and "status" not in changes:
        changes["status"] = (cur_status, "New")               # no longer commission-only: it needs resources now
    if not changes:
        return row
    t = iso()
    sets, vals = [], []
    for k, (_ov, nv) in changes.items():
        sets.append(f"{k} = ?"); vals.append(nv)
        if k.endswith("_lead") and k[:-5] in PRODUCTS:
            mt = meta.get(k) or {}
            sets += [f"{k}_assigned_at = ?", f"{k}_assigned_by = ?", f"{k}_email = ?", f"{k}_verified = ?", f"{k}_source = ?"]
            vals += [t if _s(nv) else None, _s(actor, 80) if _s(nv) else None, mt.get("email"), mt.get("verified", 0) if _s(nv) else None,
                     _s(source, 40) if _s(nv) else None]
    sets += ["updated_at = ?", "updated_by = ?"]
    vals += [t, _s(actor, 80), pid]
    db.execute(f"UPDATE suite_projects SET {', '.join(sets)} WHERE id = ?", tuple(vals))
    for k, (ov, nv) in changes.items():
        if k in meta:
            audit(pid, actor, "lead_assigned", k, ov, f"{nv}" + (f" <{meta[k]['email']}>" if meta[k]["email"] and meta[k]["email"] not in nv else "")
                  + (" (verified staff)" if meta[k]["verified"] else " (unverified: not in the staff list)") + f" via {source}")
        else:
            audit(pid, actor, "edit", k, ov, nv)
    row = by_id(pid)
    if "status" in changes and row["status"] == "Complete" and not row.get("completed_at"):
        db.execute("UPDATE suite_projects SET completed_at = ? WHERE id = ?", (t, pid))
        row = by_id(pid)
        try:
            _qb_sync(row)                            # recurring / maintenance fees start at project completion
        except Exception:
            audit(pid, "system", "quickbooks_queue_failed")
    if row["status"] == "New" and products_of(row) and not leads_needed(row):
        db.execute("UPDATE suite_projects SET status = 'Leads assigned', updated_at = ? WHERE id = ?", (iso(), pid))
        audit(pid, "system", "edit", "status", "New", "Leads assigned")
        row = by_id(pid)
    return row


def add(fields: dict, actor: str, source: str = "grid", precleaned: bool = False) -> dict:
    ensure_schema()
    clean = {k: (v if precleaned else _clean(k, v)) for k, v in fields.items() if k in EDITABLE}
    if not _s(clean.get("practice_name")):
        raise GridError("Practice name is required.")
    clean.setdefault("status", "New")
    clean["status"] = clean["status"] or "New"
    t = iso()
    clean.update(created_at=t, created_by=_s(actor, 80), updated_at=t, updated_by=_s(actor, 80), source=_s(source, 40) or "grid")
    clean.update(manager_rules(_products_list(clean.get("products")), clean))
    clean["project_tier"] = tier_of(clean.get("tcv_cents"), clean.get("products"))
    if clean["project_tier"] == "Commission" and clean["status"] in ("New", "Leads assigned"):
        clean["status"] = NO_ACTION_STATUS                   # logged only; no Leads, managers, tasks or template work
    for p in PRODUCTS:
        if _s(clean.get(f"{p}_lead")):
            st = match_staff(clean[f"{p}_lead"])
            if st:
                clean[f"{p}_lead"] = st["name"] or st["email"]
            clean.update({f"{p}_lead_assigned_at": t, f"{p}_lead_assigned_by": _s(actor, 80), f"{p}_lead_source": _s(source, 40) or "grid",
                          f"{p}_lead_verified": 1 if st else 0, f"{p}_lead_email": (st or {}).get("email") or email_of(clean[f"{p}_lead"]) or None})
    cols = ", ".join(clean)
    with db.tx() as c:
        cur = c.execute(f"INSERT INTO suite_projects ({cols}) VALUES ({', '.join('?' for _ in clean)})", tuple(clean.values()))
        pid = cur.lastrowid
        c.execute("UPDATE suite_projects SET project_code = ? WHERE id = ?", (_code(pid), pid))
    audit(pid, actor, "created", None, None, "added in grid" if source == "grid" else f"loaded via {source}")
    return by_id(pid)


def delete(pid: int, actor: str) -> bool:
    """Soft delete (row hidden from the grid, kept for the audit trail and Genesis / QuickBooks references)."""
    row = by_id(pid)
    if not row or row.get("deleted_at"):
        return False
    db.execute("UPDATE suite_projects SET deleted_at = ?, deleted_by = ?, updated_at = ? WHERE id = ?", (iso(), _s(actor, 80), iso(), pid))
    audit(pid, actor, "deleted")
    from . import qb
    qb.cancel_project(pid)
    return True


def list_rows(include_test: bool = True) -> list[dict]:
    ensure_schema()
    counts = {r["project_id"]: r["n"] for r in db.all("SELECT project_id, COUNT(*) AS n FROM suite_project_messages GROUP BY project_id")}
    rows = db.all("SELECT * FROM suite_projects WHERE deleted_at IS NULL" + ("" if include_test else " AND is_test = 0") + " ORDER BY id DESC")
    return [public_row(r, counts) for r in rows]


def detail(pid: int) -> dict | None:
    row = by_id(pid)
    if not row or row.get("deleted_at"):
        return None
    out = public_row(row, {pid: 0})
    out["messages"] = db.all("SELECT id, message_id, from_addr, to_json, cc_json, subject, sent_at, snippet, received_at FROM suite_project_messages "
                             "WHERE project_id = ? ORDER BY COALESCE(sent_at, received_at) DESC LIMIT 200", (pid,))
    for m in out["messages"]:
        m["to"] = json.loads(m.pop("to_json") or "[]")
        m["cc"] = json.loads(m.pop("cc_json") or "[]")
    out["message_count"] = len(out["messages"])
    out["audit"] = db.all("SELECT at, actor, action, field, old_value, new_value FROM suite_project_audit WHERE project_id = ? ORDER BY id DESC LIMIT 200", (pid,))
    out["notifications"] = [{k: n[k] for k in ("id", "kind", "status", "subject", "created_at", "delivered_at")} for n in
                            db.all("SELECT * FROM suite_project_notifications WHERE project_id = ? ORDER BY id", (pid,))]
    from . import qb
    out["quickbooks"] = qb.summary(pid)
    try:
        g = db.one("SELECT status, genesis_project_id IS NOT NULL AS has_project, genesis_group_id IS NOT NULL AS has_group, last_error "
                   "FROM genesis_outbox WHERE intake_id = ?", (row.get("intake_id"),)) if row.get("intake_id") else None
    except Exception:
        g = None
    out["genesis"] = g
    return out


def csv_text(rows: list[dict]) -> str:
    buf = io.StringIO()
    cols = list(GRID_COLUMNS) + ["leads_needed", "cc_address", "message_count"]
    w = csv.writer(buf)
    w.writerow(cols)
    for r in rows:
        vals = []
        for c in cols:
            v = r.get(c)
            v = ",".join(v) if isinstance(v, list) else ("" if v is None else str(v))
            if v[:1] in ("=", "+", "-", "@"):
                v = "'" + v                                   # no spreadsheet formula injection
            vals.append(v)
        w.writerow(vals)
    return buf.getvalue()


# ------------------------------------------------------------------ step 9 ingest
def _addr_list(v: Any) -> list[str]:
    if isinstance(v, str):
        v = re.split(r"[,;]\s*", v)
    return [_s(x, 320) for x in (v if isinstance(v, list) else []) if _s(x)][:50]


def ingest(msgs: list, source: str = "api") -> dict:
    """Files parsed messages by their +proj-<id> tag. Idempotent per (project, message id). Never fetches mail."""
    ensure_schema()
    out = {"filed": 0, "duplicate": 0, "unmatched": 0, "results": []}
    for m in msgs[:200]:
        if not isinstance(m, dict):
            continue
        mid = _s(m.get("message_id"), 500)
        to, cc = _addr_list(m.get("to")), _addr_list(m.get("cc"))
        ids = tags_in(to + cc + _addr_list(m.get("delivered_to")))
        for x in REPLY_REF_RE.findall(" ".join(_addr_list(m.get("in_reply_to")) + _addr_list(m.get("references")))):
            if int(x) not in ids:
                ids.append(int(x))
        if isinstance(m.get("project_id"), int):
            ids = ids or [m["project_id"]]
        if not mid or not ids:
            out["unmatched"] += 1
            out["results"].append({"message_id": mid, "status": "unmatched"})
            continue
        for pid in ids:
            row = by_id(pid)
            if not row or row.get("deleted_at"):
                out["unmatched"] += 1
                out["results"].append({"message_id": mid, "project_id": pid, "status": "unknown_project"})
                continue
            with db.tx() as c:
                cur = c.execute("INSERT INTO suite_project_messages (project_id, message_id, from_addr, to_json, cc_json, subject, sent_at, snippet, tag, source, received_at) "
                                "VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT (project_id, message_id) DO NOTHING",
                                (pid, mid, _s(m.get("from"), 320), json.dumps(to), json.dumps(cc), _s(m.get("subject"), 500),
                                 _s(m.get("date"), 40) or None, _s(m.get("snippet") or m.get("body_snippet"), 1000), f"proj-{pid}", _s(source, 40), iso()))
                new = cur.rowcount > 0
            out["filed" if new else "duplicate"] += 1
            res = {"message_id": mid, "project_id": pid, "status": "filed" if new else "duplicate"}
            out["results"].append(res)
            if new:
                audit(pid, "system", "message_filed", None, None, _s(m.get("subject"), 200))
                try:
                    lead = lead_from_reply(pid, m)
                except Exception:          # a bad reply never blocks filing
                    lead = {"status": "error"}
                if lead:
                    res["lead"] = lead
    return out


REPLY_REF_RE = re.compile(r"<suite-proj-(\d{1,9})-", re.I)
PRODUCT_WORDS = {"consulting": "consulting", "credentialing": "credentialing", "cred": "credentialing", "rcm": "rcm", "billing": "rcm"}


def first_line(m: dict) -> str:
    """The first line the sender typed (quoted text, signatures and 'On ... wrote:' are ignored)."""
    txt = m.get("first_line") or m.get("body_text") or m.get("snippet") or ""
    for line in str(txt).splitlines():
        ln = line.strip()
        if not ln:
            continue
        if ln.startswith(">") or re.match(r"^(on .+ wrote:?|-----original message-----|from: )", ln, re.I):
            return ""
        return ln[:200]
    return ""


def lead_from_reply(pid: int, m: dict) -> dict | None:
    """A product owner's reply to the new-project email sets the Lead for the product(s) they own on this project.
    Counts as a reply only when it references our message (In-Reply-To / References) or its subject is 'Re:' with the
    project tag. The sender must be the configured owner (manager) email for that product."""
    row = by_id(pid)
    if not row:
        return None
    sender = email_of(m.get("from"))
    owned = [p for p in products_of(row) if sender and role_email(row, PRODUCT_ROLE[p]).lower() == sender]
    if not owned:
        return None
    refs = " ".join(_addr_list(m.get("in_reply_to")) + _addr_list(m.get("references")))
    subj = _s(m.get("subject"), 500)
    is_reply = f"<suite-proj-{pid}-" in refs or (re.match(r"^\s*(re|aw|sv)\s*:", subj, re.I) and row["project_code"] in subj)
    if not is_reply:
        return None
    line = first_line(m)
    if not line:
        return {"status": "no_lead_named", "products": owned}
    mm = re.match(r"^(consulting|credentialing|cred|rcm|billing)\s*(?:lead)?\s*[:=\-]\s*(.+)$", line, re.I)
    if mm:
        want = PRODUCT_WORDS[mm.group(1).lower()]
        if want not in owned:
            return {"status": "not_owner_of_" + want, "products": owned}
        owned, line = [want], mm.group(2)
    line = re.sub(r"^(lead|the lead is|lead is)\s*[:\-]?\s*", "", line.strip(), flags=re.I).strip(" .,\"'")
    if not line or len(line) > 160:
        return {"status": "no_lead_named", "products": owned}
    patch(pid, {f"{p}_lead": line for p in owned}, f"reply:{sender}", source="email_reply")
    row = by_id(pid)
    return {"status": "lead_assigned", "products": owned, "lead": row.get(f"{owned[0]}_lead"),
            "verified": bool(row.get(f"{owned[0]}_lead_verified"))}


def set_staff(staff: list) -> int:
    """Box push of known staff (customers.db resources): replaces the project_staff setting."""
    lines = []
    for x in staff[:500]:
        if isinstance(x, dict) and (_s(x.get("name")) or email_of(x.get("email"))):
            lines.append((_s(x.get("name"), 120) + (f" <{email_of(x.get('email'))}>" if email_of(x.get("email")) else "")).strip())
    set_setting("project_staff", "\n".join(lines))
    return len(lines)


def sync_feed() -> list[dict]:
    """For the box (project_sync): project number, products, AE, leads and their assignment dates. No customer contact data."""
    ensure_schema()
    rows = db.all("SELECT * FROM suite_projects WHERE deleted_at IS NULL ORDER BY id")
    keep = ("id", "project_code", "intake_id", "deal_id", "hubspot_deal_id", "practice_name", "products", "status", "ae_name",
            "consulting_lead", "consulting_lead_assigned_at", "credentialing_lead", "credentialing_lead_assigned_at",
            "rcm_lead", "rcm_lead_assigned_at", "consulting_lead_assigned_by", "credentialing_lead_assigned_by", "rcm_lead_assigned_by",
            "consulting_lead_verified", "credentialing_lead_verified", "rcm_lead_verified", "kickoff_date", "target_go_live", "eta", "first_payment_status", "is_test",
            "created_at", "updated_at", "chs_customer_id", "hubspot_company_id") + COUNT_FIELDS + MONEY_FIELDS + SIGNED_FIELDS + ("project_tier",) + tuple(MANAGER_COL.values())
    return [dict({k: r.get(k) for k in keep}, leads_needed=leads_needed(r), cc_address=cc_address(r["id"])) for r in rows]


def set_team(it: dict, ae_name: str | None, ae_email: str | None) -> None:
    """AE from the HubSpot deal owner (pushed by the box). Fills the intake and an existing project when blank (merge-only)."""
    ensure_schema()
    n, e = _s(ae_name, 200), _s(ae_email, 200)
    if e and not EMAIL_RE.match(e):
        e = ""
    db.execute("UPDATE intake_deals SET ae_name = COALESCE(NULLIF(ae_name, ''), ?), ae_email = COALESCE(NULLIF(ae_email, ''), ?) WHERE id = ?",
               (n or None, e or None, it["id"]))
    row = by_intake(it["id"])
    if row:
        f = {}
        if n and not _s(row.get("ae_name")):
            f["ae_name"] = n
        if e and not _s(row.get("ae_email")):
            f["ae_email"] = e
        if f:
            patch(row["id"], f, "sync:deal_owner")


# ------------------------------------------------------------------ bulk load / reset (sync token only, never from the browser)
def reset_counts() -> dict:
    ensure_schema()
    from . import qb
    qb.ensure_schema()
    one = lambda q: db.one(q)["n"]
    return {"suite_projects": one("SELECT COUNT(*) AS n FROM suite_projects"),
            "suite_project_audit": one("SELECT COUNT(*) AS n FROM suite_project_audit WHERE project_id IS NOT NULL"),
            "suite_project_messages": one("SELECT COUNT(*) AS n FROM suite_project_messages"),
            "suite_project_notifications": one("SELECT COUNT(*) AS n FROM suite_project_notifications WHERE project_id IS NOT NULL"),
            "qb_sync": one("SELECT COUNT(*) AS n FROM qb_sync WHERE project_id IS NOT NULL")}


def reset_all() -> dict:
    """HARD delete of every project and the rows that hang off it (audit, emails, notifications, QuickBooks queue items), in one
    transaction. Intakes, submissions, customers, BAA records and Genesis push rows are NOT touched. Numbering restarts at P-00001."""
    before = reset_counts()
    with db.tx() as c:
        c.execute("DELETE FROM suite_project_messages")
        c.execute("DELETE FROM suite_project_audit WHERE project_id IS NOT NULL")
        c.execute("DELETE FROM suite_project_notifications WHERE project_id IS NOT NULL")
        c.execute("DELETE FROM qb_sync WHERE project_id IS NOT NULL")
        c.execute("DELETE FROM suite_projects")
        c.execute("DELETE FROM sqlite_sequence WHERE name = 'suite_projects'")
    return before


def load_deals(rows: list, actor: str, replace_all: bool = False, dry_run: bool = True) -> dict:
    """Creates grid rows (intake_id NULL, source deal_load) exactly like '+ Add row': no notification, no QuickBooks item and no Genesis
    push is created. Every row is validated before anything changes."""
    ensure_schema()
    clean_rows, problems = [], []
    for i, r in enumerate(rows):
        if not isinstance(r, dict):
            problems.append(f"row {i + 1}: not an object")
            continue
        try:
            f = {k: _clean(k, v) for k, v in r.items() if k in EDITABLE}
            if not _s(f.get("practice_name")):
                raise GridError("Practice name is required.")
            if not _s(f.get("hubspot_deal_id")):
                raise GridError("hubspot_deal_id is required for a loaded row.")
            clean_rows.append(f)
        except GridError as exc:
            problems.append(f"row {i + 1}: {exc}")
    if problems:
        raise GridError("; ".join(problems[:8]))
    seen = {_s(r["hubspot_deal_id"]) for r in clean_rows}
    if len(seen) != len(clean_rows):
        raise GridError("Duplicate hubspot_deal_id in the load.")
    out = {"dry_run": dry_run, "replace_all": replace_all, "would_delete": reset_counts() if replace_all else {}, "rows": len(clean_rows)}
    if dry_run:
        return out
    out["deleted"] = reset_all() if replace_all else {}
    created, skipped = [], []
    for f in clean_rows:
        if db.one("SELECT id FROM suite_projects WHERE hubspot_deal_id = ? AND deleted_at IS NULL", (_s(f["hubspot_deal_id"]),)):
            skipped.append(_s(f["hubspot_deal_id"]))
            continue
        row = add(f, actor, source=LOAD_SOURCE, precleaned=True)   # f is already cleaned above (money is in cents)
        created.append({"id": row["id"], "project_code": row["project_code"], "practice_name": row["practice_name"]})
    out.update(created=created, skipped_existing=skipped)
    return out
