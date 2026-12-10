"""SQLite storage for Credentialing Kickoff (var/cred_implementation.db; /var/data on Render).

Normalized schema. Field values are never written to logs. No password of any kind has a column.
Highly sensitive values (TIN, SSNs, DOBs, owner and provider home street, bank routing/account numbers) live only in
cred_secure, Fernet-encrypted, keyed by a stable path, with a masked display value (last 4).
Uploaded files are Fernet-encrypted in cred_upload_blobs and are never served publicly.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SQLITE_PATH = os.environ.get("CRED_DB_PATH", os.path.join(ROOT, "var", "cred_implementation.db"))
CUSTOMERS_DB = os.environ.get("CUSTOMERS_DB", "/workspace/customer-sat/customers.db")
_lock = threading.Lock()

SCHEMA = """
-- One row per Credentialing Kickoff form (group questionnaire). Single-value answers + internal scope fields.
CREATE TABLE IF NOT EXISTS cred_submissions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  token TEXT UNIQUE NOT NULL,                  -- private save/resume link secret (256-bit), never logged
  status TEXT NOT NULL DEFAULT 'draft',        -- draft | submitted | editing | verified | cancelled
  source TEXT NOT NULL DEFAULT 'invite',       -- invite | self | closed_won
  invited_practice TEXT, invited_contact_name TEXT, invited_contact_email TEXT, created_by TEXT,
  current_step INTEGER NOT NULL DEFAULT 0, is_test INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, expires_at TEXT NOT NULL,
  opened_at TEXT, submitted_at TEXT, first_submitted_at TEXT, verified_at TEXT, verified_by TEXT,
  edit_count INTEGER NOT NULL DEFAULT 0, snapshot_json TEXT,   -- answers at last submit (no sensitive values) for change history
  completeness_pct INTEGER NOT NULL DEFAULT 0,
  -- 1 About you & situation
  contact_name TEXT, contact_email TEXT, contact_phone TEXT,
  situation TEXT, situation_other TEXT,
  enroll_medicare TEXT, enroll_medicaid TEXT, any_location_ca TEXT, ein_registered TEXT,
  -- 2 Business identity (TIN is in cred_secure)
  legal_name TEXT, entity_type TEXT, dba_yn TEXT, dba_name TEXT,
  business_license TEXT, business_license_number TEXT, business_license_state TEXT, business_license_exp TEXT,
  specialty TEXT, opening_date TEXT, npi_status TEXT, type2_npi TEXT, ehr_system TEXT, billing_agency TEXT,
  -- 3 Owners & officials (owners in cred_owners)
  owner_count TEXT, signer_mode TEXT, signer_name TEXT, signer_title TEXT, signer_email TEXT, signer_phone TEXT,
  office_manager_name TEXT, office_manager_email TEXT, office_manager_phone TEXT,
  -- 4 Practice (locations in cred_locations, hours in cred_hours)
  practice_phone TEXT, practice_fax TEXT, practice_email TEXT, website TEXT, location_count TEXT,
  hours_same_all TEXT, hours_notes TEXT, patient_limits TEXT,
  mailing_same TEXT, mailing_street1 TEXT, mailing_street2 TEXT, mailing_city TEXT, mailing_state TEXT, mailing_zip TEXT,
  remit_mode TEXT, remit_street1 TEXT, remit_street2 TEXT, remit_city TEXT, remit_state TEXT, remit_zip TEXT,
  -- 5 Coverage & banking (routing/account numbers are in cred_secure)
  clia TEXT, clia_number TEXT,
  gl_coverage TEXT, gl_carrier TEXT, gl_policy TEXT, gl_effective TEXT, gl_expiration TEXT,
  wc_coverage TEXT, wc_carrier TEXT, wc_policy TEXT, wc_effective TEXT, wc_expiration TEXT,
  eft_doc_type TEXT, bank_name TEXT, bank_account_name TEXT, bank_account_type TEXT,
  -- 6/7 providers + payers (child tables); free text
  providers_roster INTEGER NOT NULL DEFAULT 0, payers_other TEXT, workers_comp_text TEXT,
  -- Internal scope (PPS "Onboarding Notes" sheet; admin only)
  scope_rec_group INTEGER, scope_rec_providers INTEGER, providers_expected INTEGER, payer_target_count INTEGER,
  excluded_programs TEXT, scope_narrative TEXT, account_manager TEXT, rcm_also_sold INTEGER NOT NULL DEFAULT 0,
  -- Page-one public-record matches the customer selected (JSON list of NPIs, or ["none"])
  matched_records_selected TEXT,
  -- Generated
  opening_risk INTEGER NOT NULL DEFAULT 0, earliest_all_effective TEXT, earliest_medicare_effective TEXT
);

CREATE TABLE IF NOT EXISTS cred_secure (           -- encrypted sensitive values; never logged, masked everywhere
  submission_id INTEGER NOT NULL REFERENCES cred_submissions(id) ON DELETE CASCADE,
  path TEXT NOT NULL,                              -- business.tin | owners.<uid>.ssn|dob|home_street | providers.<uid>.ssn|dob | banking.routing|account
  kind TEXT NOT NULL,                              -- tin | ssn | dob | home_street | routing | account
  value_enc TEXT NOT NULL, masked TEXT NOT NULL, updated_at TEXT NOT NULL,
  PRIMARY KEY (submission_id, path)
);

CREATE TABLE IF NOT EXISTS cred_owners (           -- owners (5%+); DOB/SSN/home street in cred_secure
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES cred_submissions(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL, uid TEXT NOT NULL,
  name TEXT, title TEXT, pct TEXT, birth_city TEXT, birth_state TEXT, birth_country TEXT,
  home_city TEXT, home_state TEXT, home_zip TEXT,
  UNIQUE (submission_id, seq)
);

CREATE TABLE IF NOT EXISTS cred_locations (        -- practice locations (1 = primary) + proof of location (lease)
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES cred_submissions(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL,
  name TEXT, street1 TEXT, street2 TEXT, city TEXT, state TEXT, zip TEXT, county TEXT, phone TEXT,
  landlord TEXT, lease_start TEXT, lease_end TEXT,
  UNIQUE (submission_id, seq)
);

CREATE TABLE IF NOT EXISTS cred_hours (            -- hours of operation (primary location; hours_notes covers others)
  submission_id INTEGER NOT NULL REFERENCES cred_submissions(id) ON DELETE CASCADE,
  day TEXT NOT NULL, open_time TEXT, close_time TEXT, closed INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (submission_id, day)
);

CREATE TABLE IF NOT EXISTS cred_providers (        -- provider questionnaire (Rec Prov); DOB/SSN in cred_secure
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES cred_submissions(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL, uid TEXT NOT NULL,
  first_name TEXT, last_name TEXT, credentials TEXT, npi TEXT, specialty TEXT, taxonomy TEXT, email TEXT, phone TEXT,
  start_date TEXT,
  dea_yn TEXT, dea_number TEXT, dea_state TEXT, dea_exp TEXT,
  board TEXT, board_name TEXT, board_exp TEXT,
  caqh_status TEXT, caqh_id TEXT, caqh_access TEXT, caqh_login_holder TEXT,   -- no CAQH password is ever collected
  medicare_ptan TEXT, pecos_access TEXT,                                       -- no PECOS password is ever collected
  mal_carrier TEXT, mal_policy TEXT, mal_limits TEXT, mal_exp TEXT,
  education TEXT, training TEXT, hospitals TEXT, gaps TEXT, existing_enrollments TEXT,
  UNIQUE (submission_id, seq)
);

CREATE TABLE IF NOT EXISTS cred_provider_licenses (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  provider_id INTEGER NOT NULL REFERENCES cred_providers(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL, state TEXT, number TEXT, license_type TEXT, exp TEXT
);

CREATE TABLE IF NOT EXISTS cred_payers (           -- target payers picked in the wizard (Stedi payer IDs where known)
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES cred_submissions(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL, payer_key TEXT NOT NULL, payer_name TEXT NOT NULL,
  payer_group TEXT,                                -- Government | Medicaid managed care | Commercial | Workers' compensation | Added by you
  program TEXT NOT NULL,                           -- medicare | medicaid | medicaid_mco | tricare | commercial | workers_comp
  states TEXT, stedi_payer_id TEXT, in_network TEXT,
  UNIQUE (submission_id, payer_key)
);

CREATE TABLE IF NOT EXISTS cred_uploads (          -- metadata; bytes in cred_upload_blobs
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES cred_submissions(id) ON DELETE CASCADE,
  kind TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '',   -- ref = location index or provider uid for per-row documents
  original_name TEXT NOT NULL, stored_name TEXT NOT NULL, content_type TEXT,
  size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, uploaded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cred_upload_blobs (
  upload_id INTEGER PRIMARY KEY REFERENCES cred_uploads(id) ON DELETE CASCADE,
  data_enc BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS cred_npi_checks (       -- public NPPES registry lookups (directory data, not PHI)
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES cred_submissions(id) ON DELETE CASCADE,
  npi TEXT NOT NULL, used_for TEXT NOT NULL, result TEXT NOT NULL, nppes_name TEXT, enumeration_type TEXT,
  taxonomy TEXT, checked_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cred_tasks (            -- generated credentialing task list (M4 -> M7)
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES cred_submissions(id) ON DELETE CASCADE,
  task_code TEXT NOT NULL, sort INTEGER NOT NULL,
  title TEXT NOT NULL, phase TEXT NOT NULL, milestone TEXT NOT NULL,
  checklist_key TEXT,                              -- rolls up into customers.db project_checklist (cred_*)
  kickoff_ref TEXT,                                -- matching ID in Kickoff_Project_Timeline_Template.xlsx (CR-xx / CM-01)
  owner_role TEXT NOT NULL, named_owner TEXT, depends_on TEXT,
  lag_bd INTEGER NOT NULL DEFAULT 0, duration_bd INTEGER NOT NULL DEFAULT 0,
  start_date TEXT, due_date TEXT,
  status TEXT NOT NULL DEFAULT 'Not Started',      -- Not Started | In Progress | Blocked | Complete | N/A
  rule TEXT, notes TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE (submission_id, task_code)
);

CREATE TABLE IF NOT EXISTS cred_enrollments (      -- provider x payer enrollment matrix (deliverable)
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES cred_submissions(id) ON DELETE CASCADE,
  payer_key TEXT NOT NULL, payer_name TEXT NOT NULL, program TEXT NOT NULL,
  enrollee TEXT NOT NULL,                          -- 'group' or provider uid
  enrollee_name TEXT, kind TEXT,                   -- group | individual | reassignment | add_to_contract
  status TEXT NOT NULL DEFAULT 'Not Started',      -- Not Started | Submitted | In Process | Approved | Denied | Closed | N/A
  submitted_date TEXT, last_follow_up TEXT, effective_date TEXT, payer_provider_id TEXT, notes TEXT, updated_at TEXT,
  UNIQUE (submission_id, payer_key, enrollee)
);

CREATE TABLE IF NOT EXISTS cred_notes (            -- internal project notes log (dated, initials) - admin only
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES cred_submissions(id) ON DELETE CASCADE,
  at TEXT NOT NULL, initials TEXT NOT NULL, note TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cred_changes (          -- edit-after-submit change history (sensitive values never stored)
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES cred_submissions(id) ON DELETE CASCADE,
  edit_no INTEGER NOT NULL, at TEXT NOT NULL, actor TEXT NOT NULL,
  path TEXT NOT NULL, change TEXT NOT NULL, old_value TEXT, new_value TEXT
);

CREATE TABLE IF NOT EXISTS cred_customer_links (   -- link to customers.db customer / deal / Credentialing project
  submission_id INTEGER PRIMARY KEY REFERENCES cred_submissions(id) ON DELETE CASCADE,
  customer_id INTEGER, deal_id INTEGER, project_id INTEGER,
  customer_practice_name TEXT, match_method TEXT, linked_at TEXT NOT NULL, linked_by TEXT
);

CREATE TABLE IF NOT EXISTS cred_provisions (       -- one draft per HubSpot deal (Closed/Won auto-provision); idempotent on deal_id
  deal_id INTEGER PRIMARY KEY,
  submission_id INTEGER NOT NULL REFERENCES cred_submissions(id) ON DELETE CASCADE,
  customer_id INTEGER, project_id INTEGER, created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cred_audit (            -- who did what, when. Never holds field values.
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER, at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT
);

CREATE TABLE IF NOT EXISTS cred_customer_directory ( -- customer list pushed from the box (customers.db) by the sync script
  customer_id INTEGER PRIMARY KEY,
  practice_name TEXT NOT NULL, services TEXT, status TEXT, deal_id INTEGER, projects_json TEXT, pushed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cred_clarifications (   -- questions for the customer to confirm (HubSpot vs reference-data matching); Pending CW onboarding
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES cred_submissions(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL DEFAULT 0, qkey TEXT NOT NULL, topic TEXT, question TEXT NOT NULL, context TEXT,
  audience TEXT NOT NULL DEFAULT 'customer',   -- customer (shown in the form) | internal (admin only)
  status TEXT NOT NULL DEFAULT 'open',          -- open | answered | resolved | dismissed
  answer TEXT, answered_at TEXT, source TEXT, created_at TEXT NOT NULL,
  records_json TEXT,                   -- optional structured matches [{npi, name, address, taxonomy}]
  UNIQUE (submission_id, qkey)
);

CREATE TABLE IF NOT EXISTS cred_hubspot_deals (    -- HubSpot deal id -> form, so Pending CW and Notify Closed/Won never create two forms
  hubspot_deal_id TEXT PRIMARY KEY,
  submission_id INTEGER NOT NULL REFERENCES cred_submissions(id) ON DELETE CASCADE,
  deal_id INTEGER, source TEXT, created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cred_deal_recap (       -- signed Qwilr proposal recap pushed from the box (POST /api/sync/deal-recap)
  submission_id INTEGER PRIMARY KEY REFERENCES cred_submissions(id) ON DELETE CASCADE,
  deal_id INTEGER, hubspot_deal_id TEXT, proposal_name TEXT,
  summary TEXT,                                    -- concise executive summary (customer-facing)
  goals_json TEXT, special_notes_json TEXT,        -- lists of short strings (customer-facing)
  start_date TEXT, provider_count INTEGER, payer_count INTEGER, location TEXT,
  line_items_json TEXT,                            -- [{name, qty, unit_price, line_total, billing}] sold items only (qty > 0)
  one_time_total REAL, recurring_monthly REAL,
  payment_terms_json TEXT, terms_text_json TEXT,   -- parsed Qwilr terms; customer-facing term sentences
  accepted INTEGER NOT NULL DEFAULT 0, accepted_at TEXT,
  published INTEGER NOT NULL DEFAULT 0,            -- 1 = recap + payments visible to the customer; 0 = admin preview only
  schedule_notes_json TEXT,
  customer_confirmed TEXT, customer_correction TEXT, confirmed_at TEXT,   -- "Did we get this right?" (Y/N + note)
  source TEXT, pushed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cred_payments (         -- invoice schedule built from the Qwilr terms; Stripe ids only, never card data
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES cred_submissions(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL, kind TEXT NOT NULL,        -- one_time | maintenance
  label TEXT NOT NULL, amount_cents INTEGER NOT NULL, currency TEXT NOT NULL DEFAULT 'usd',
  due_rule TEXT, due_date TEXT, due_label TEXT,
  status TEXT NOT NULL,                            -- due | scheduled | pending | paid | waiting | active | cancelled
  stripe_session_id TEXT, stripe_payment_intent TEXT, stripe_subscription_id TEXT,
  paid_at TEXT, paid_via TEXT, note TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cred_billing (          -- per-form billing state
  submission_id INTEGER PRIMARY KEY REFERENCES cred_submissions(id) ON DELETE CASCADE,
  project_completed_at TEXT, project_completed_by TEXT,
  stripe_customer_id TEXT, stripe_payment_method TEXT, updated_at TEXT
);

CREATE TABLE IF NOT EXISTS cred_stripe_events (    -- webhook idempotency (event ids only)
  event_id TEXT PRIMARY KEY, type TEXT, received_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cred_meta (key TEXT PRIMARY KEY, value TEXT);


CREATE TABLE IF NOT EXISTS cred_answer_history (   -- snapshot of answers (and still-encrypted secure blobs) before each write
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES cred_submissions(id) ON DELETE CASCADE,
  written_at TEXT NOT NULL,
  actor TEXT,                                      -- customer | admin | sync | system
  reason TEXT,                                     -- save | step | restore | large_clear
  step INTEGER,
  leaf_count INTEGER,
  removed_leaves INTEGER,
  answers_json TEXT NOT NULL,                      -- non-sensitive answers only
  secure_json TEXT                                 -- {path: ciphertext}; never decrypted in this table
);
CREATE INDEX IF NOT EXISTS ix_cahist_sub ON cred_answer_history(submission_id, id);

CREATE INDEX IF NOT EXISTS ix_ctasks_sub ON cred_tasks(submission_id);
CREATE INDEX IF NOT EXISTS ix_caudit_sub ON cred_audit(submission_id);
CREATE INDEX IF NOT EXISTS ix_cenr_sub ON cred_enrollments(submission_id);
CREATE INDEX IF NOT EXISTS ix_clinks_deal ON cred_customer_links(deal_id);
CREATE INDEX IF NOT EXISTS ix_cpay_sub ON cred_payments(submission_id);
"""


def _connect():
    os.makedirs(os.path.dirname(SQLITE_PATH), exist_ok=True)
    conn = sqlite3.connect(SQLITE_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    with _lock:
        conn = _connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


# Columns added after the first release (ALTER TABLE ... ADD COLUMN on existing databases; data is never rewritten).
EXTRA_COLS = {
    "cred_submissions": ["matched_records_selected", "practice_locations_selected", "practice_locations_other",
                         "cred_sold", "billing_contacts_json",  # unified intake: cred_sold '0' = host of a deal without Credentialing
                         "skipped_steps_json", "followups_json",  # Skip for now / outstanding required fields at submit
                         "npi_review_json",  # NPI Registry Yes/No confirmation + mismatch note
                         "payer_recs_json"],  # payer step: I know / Analyze top N + saved recommendation (public aggregate data only)
    "cred_locations": ["group_npi"],
    "cred_clarifications": ["records_json", "locations_json"],
    # Jotform "Provider Questionnaire - Onboarding" parity (provider home street is encrypted in cred_secure)
    "cred_providers": ["gender", "birth_city", "birth_state", "birth_country", "home_city", "home_state", "home_zip",
                       "practice_locations", "practice_locations_detail", "cds_yn", "cds_number", "cds_state", "cds_exp",
                       "covering_yn", "covering_name", "midlevel", "supervising_physician", "disclosures_json", "disclosure_explain"],
}


def init() -> None:
    with tx() as c:
        c.executescript(re.sub(r"--[^\n]*", "", SCHEMA))
        from .intake import SCHEMA as INTAKE_SCHEMA
        c.executescript(re.sub(r"--[^\n]*", "", INTAKE_SCHEMA))
        from .baa import SCHEMA as BAA_SCHEMA
        c.executescript(re.sub(r"--[^\n]*", "", BAA_SCHEMA))
        from .genesis import SCHEMA as GENESIS_SCHEMA
        c.executescript(re.sub(r"--[^\n]*", "", GENESIS_SCHEMA))
        from .projects import SCHEMA as PROJECTS_SCHEMA
        c.executescript(re.sub(r"--[^\n]*", "", PROJECTS_SCHEMA))
        for t, cols in EXTRA_COLS.items():
            have = {r[1] for r in c.execute(f"PRAGMA table_info({t})").fetchall()}
            for col in cols:
                if col not in have:
                    c.execute(f"ALTER TABLE {t} ADD COLUMN {col} TEXT")
    from . import milestone as milestone_mod
    milestone_mod.ensure_schema()
    from . import projects as projects_mod
    projects_mod.ensure_schema()
    try:
        os.chmod(SQLITE_PATH, 0o600)
    except OSError:
        pass


def all(sql: str, params: tuple = ()) -> list[dict]:
    with tx() as c:
        cur = c.execute(sql, params)
        return [dict(r) for r in (cur.fetchall() if cur.description else [])]


def one(sql: str, params: tuple = ()) -> dict | None:
    rows = all(sql, params)
    return rows[0] if rows else None


def execute(sql: str, params: tuple = ()) -> int | None:
    with tx() as c:
        return c.execute(sql, params).lastrowid


def customers(q: str = "") -> list[dict]:
    """Customer list for linking. On the box: customers.db read-only. In the cloud: the directory the box sync pushes."""
    if not os.path.exists(CUSTOMERS_DB):
        rows = all("SELECT * FROM cred_customer_directory ORDER BY practice_name")
        ql = q.lower()
        return [{"id": r["customer_id"], "practice_name": r["practice_name"], "services": r["services"],
                 "status_as_stated": r["status"], "deal_id": r["deal_id"], "projects": json.loads(r["projects_json"] or "[]")}
                for r in rows if ql in (r["practice_name"] or "").lower()][:400]
    conn = sqlite3.connect(f"file:{CUSTOMERS_DB}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        out = [dict(r) for r in conn.execute(
            "SELECT id, practice_name, services, status_as_stated, deal_id FROM existing_customers "
            "WHERE practice_name LIKE ? ORDER BY practice_name LIMIT 400", (f"%{q}%",))]
        by: dict[int, list] = {}
        for p in conn.execute("SELECT project_id, customer_id, project_type, status FROM projects"):
            by.setdefault(p["customer_id"], []).append(dict(p))
        for r in out:
            r["projects"] = by.get(r["id"], [])
        return out
    finally:
        conn.close()
