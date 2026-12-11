"""Early onboarding milestone (t332u): purchase confirmation, identity basics, first payment,
then official customer/deal creation on the box.

The suite records the gate; Render does not write customers.db. The box pulls the feed
via `project_sync.py --intakes` (existing intake status sync) and creates or links the
customer, deal, and deal_projects / phases idempotently.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any

from . import db, intake
from . import billing

PHONE_DIGITS = 10

# Minimum identity to stand up an official customer record. Everything else (owners,
# billing contacts, hours, W-9/EIN letter uploads, extra locations, specialty details)
# can be finished after the gate.
# - Legal name: official customer name (must match IRS / Qwilr / payers).
# - DBA: how the practice is known, if different from the legal name.
# - Primary contact: who we work with.
# - Primary clinic address: physical place of service / billing address seed.
# - TIN/EIN: tax identity for the official customer (encrypted). Required when they
#   already have an EIN; skipped if they say they have not registered yet.
# - Type 2 NPI: organizational identifier in CMS/payer systems, only when they have one.
BASICS_ALWAYS = (
    "contact.name", "contact.email", "contact.phone",
    "business.legal_name", "business.dba_yn",
    "locations.0.street1", "locations.0.city", "locations.0.state", "locations.0.zip",
    "situation.ein_registered", "business.npi_status",
)

def ensure_schema() -> None:
    cols = {
        "intake_deals": {
            "customer_confirmed_at": "TEXT",
            "payment_skipped_at": "TEXT",
            "purchase_flagged_at": "TEXT",
        },
        "cred_deal_recap": {"confirmed_ip": "TEXT"},
    }
    with db.tx() as c:
        for table, add in cols.items():
            have = {r[1] for r in c.execute(f"PRAGMA table_info({table})").fetchall()}
            if not have:
                continue
            for col, typ in add.items():
                if col not in have:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")


def _get(a: dict, path: str) -> Any:
    cur: Any = a
    for part in path.split("."):
        if isinstance(cur, list) and part.isdigit():
            i = int(part)
            cur = cur[i] if i < len(cur) else None
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def _filled(v: Any) -> bool:
    return bool(str(v or "").strip()) and str(v).strip().upper() not in ("N/A", "NA")


def basics_missing(a: dict, tin_on_file: bool) -> list[str]:
    """Human-readable list of identity-basics fields still needed (no values)."""
    missing = []
    labels = {
        "contact.name": "Primary contact name", "contact.email": "Primary contact email",
        "contact.phone": "Primary contact phone", "business.legal_name": "Legal business name",
        "business.dba_yn": "DBA (yes or no)", "business.dba_name": "DBA name",
        "locations.0.street1": "Primary clinic street address", "locations.0.city": "Primary clinic city",
        "locations.0.state": "Primary clinic state", "locations.0.zip": "Primary clinic ZIP",
        "situation.ein_registered": "Whether the business has an EIN / TIN",
        "business.tin": "TIN / EIN", "business.npi_status": "Whether the group has a Type 2 NPI",
        "business.type2_npi": "Group (Type 2) NPI",
    }
    for p in BASICS_ALWAYS:
        if not _filled(_get(a, p)):
            missing.append(labels[p])
    if str(_get(a, "business.dba_yn") or "") == "Y" and not _filled(_get(a, "business.dba_name")):
        missing.append(labels["business.dba_name"])
    if str(_get(a, "situation.ein_registered") or "") == "Y" and not tin_on_file:
        missing.append(labels["business.tin"])
    if str(_get(a, "business.npi_status") or "") == "have" and not _filled(_get(a, "business.type2_npi")):
        missing.append(labels["business.type2_npi"])
    phone = re.sub(r"\D", "", str(_get(a, "contact.phone") or ""))
    if _filled(_get(a, "contact.phone")) and len(phone) < PHONE_DIGITS:
        if labels["contact.phone"] not in missing:
            missing.append(labels["contact.phone"] + " (10 digits)")
    return missing


def basics_complete(a: dict, tin_on_file: bool) -> bool:
    return not basics_missing(a, tin_on_file)


def purchase_status(recap: dict | None) -> dict:
    recap = recap or {}
    yn = (recap.get("confirmed") or "").upper()
    return {
        "confirmed": yn == "Y",
        "flagged": yn == "N",
        "choice": yn if yn in ("Y", "N") else "",
        "confirmed_at": recap.get("confirmed_at"),
        "correction": recap.get("correction") or "",
    }


def payment_status(payments: dict | None, it: dict | None) -> dict:
    """paid | skipped | no_setup_due | due | needs_review | none. Skip and paid are explicit;
    $0 due (no_setup_due) completes the payment step automatically."""
    skipped_at = (it or {}).get("payment_skipped_at")
    p = payments or {}
    fp = p.get("first_payment") or {}
    if fp.get("paid") or (p.get("items") or []) and any(x.get("status") == "paid" for x in p["items"]):
        return {"code": "paid", "label": "Paid", "done": True, "at": fp.get("paid_at"), "skipped": False}
    if skipped_at:
        return {"code": "skipped", "label": "Skipped for now", "done": True, "at": skipped_at, "skipped": True}
    if fp.get("reason") == "no_setup_due":
        return {"code": "no_setup_due", "label": "Nothing due", "done": True, "at": None, "skipped": False}
    if fp.get("ambiguous"):
        return {"code": "needs_review", "label": "Needs review", "done": False, "at": None, "skipped": False}
    if fp.get("available"):
        return {"code": "due", "label": "Due", "done": False, "at": None, "skipped": False}
    if not payments:
        return {"code": "none", "label": "No invoice yet", "done": False, "at": None, "skipped": False}
    return {"code": "none", "label": "No invoice yet", "done": False, "at": None, "skipped": False}


def payer_status(it: dict | None, a: dict, recap: dict | None) -> dict:
    """Onboarding v2 step 3: payers to enroll with, limited to the number purchased in the signed Qwilr agreement.
    Only asked when Credentialing is sold (otherwise not required)."""
    required = bool((it or {}).get("sold_credentialing"))
    py = a.get("payers") if isinstance(a.get("payers"), dict) else {}
    sel = py.get("selected") if isinstance(py.get("selected"), dict) else {}
    other = [x for x in re.split(r"[\n;,]+", str(py.get("other") or "")) if x.strip() and x.strip().upper() not in ("N/A", "NA")]
    n = len(sel) + len(other)
    cap = (recap or {}).get("payer_count")
    cap = int(cap) if isinstance(cap, (int, float)) and cap > 0 else None
    over = bool(cap and n > cap)
    return {"required": required, "selected": n, "cap": cap, "over": over, "done": (not required) or (n > 0 and not over)}


def snapshot(it: dict, a: dict, recap: dict | None, payments: dict | None, tin_on_file: bool) -> dict:
    """Public milestone status (no field values, no tokens)."""
    from . import projects
    ensure_schema()
    it = it or {}
    purch = purchase_status(recap)
    ident_ok = basics_complete(a, tin_on_file)
    pay = payment_status(payments, it)
    payers = payer_status(it, a, recap)
    v2 = projects.flow_v2(it)
    gate = bool(purch["confirmed"] and ident_ok and pay["done"] and (payers["done"] or not v2))
    confirmed_at = it.get("customer_confirmed_at")
    return {
        "purchase_confirmed": purch["confirmed"],
        "purchase_flagged": purch["flagged"],
        "purchase_confirmed_at": purch["confirmed_at"] if purch["confirmed"] else None,
        "purchase_flagged_at": it.get("purchase_flagged_at") if purch["flagged"] else None,
        "identity_basics": ident_ok,
        "identity_basics_missing": basics_missing(a, tin_on_file),
        "payment": {
            "status": pay["code"], "label": pay["label"], "done": pay["done"],
            "at": pay["at"], "skipped": pay["skipped"],
        },
        "payers": payers,
        "flow": "v2" if v2 else "v1",
        "gate_ready": gate,
        "customer_confirmed": bool(confirmed_at),
        "customer_confirmed_at": confirmed_at,
        "products": intake.products(it),
        "practice_name": it.get("practice_name") or "",
    }


def maybe_confirm(it: dict, snap: dict) -> dict:
    """If the gate is newly met, stamp customer_confirmed_at (idempotent). Does not write customers.db."""
    ensure_schema()
    if not it or not snap.get("gate_ready"):
        return snap
    if it.get("customer_confirmed_at"):
        snap["customer_confirmed"] = True
        snap["customer_confirmed_at"] = it["customer_confirmed_at"]
        try:
            from . import projects
            if projects.flow_v2(it):
                projects.refresh_after_payment(it)    # no-op unless the intake already has a v2 project (never backfills)
        except Exception:
            pass
        # Verification runs only: a TEST intake confirmed while GENESIS_FORCE_TEST was off never got an outbox row.
        # With the flag on, re-enqueue it here (idempotent; real intakes are never touched by this branch).
        try:
            from . import genesis
            if it.get("is_test") and genesis.force_test():
                genesis.enqueue(it)
        except Exception:
            pass
        return snap
    ts = intake.iso(intake.now())
    db.execute("UPDATE intake_deals SET customer_confirmed_at = ?, updated_at = ? WHERE id = ? AND customer_confirmed_at IS NULL",
               (ts, ts, it["id"]))
    row = intake.by_id(it["id"])
    snap["customer_confirmed"] = True
    snap["customer_confirmed_at"] = (row or {}).get("customer_confirmed_at") or ts
    # Step 5: the official project (Projects DB row + internal "assign Leads" notification + QuickBooks queue).
    try:
        from . import projects
        if projects.flow_v2():
            projects.create_official(row or it)
    except Exception:
        pass
    # Step 6: hand off to Genesis. Only writes an outbox row (idempotent per intake); the worker thread does the network call.
    try:
        from . import genesis
        genesis.enqueue(row or it)
    except Exception:
        pass
    return snap


def mark_payment_skipped(it: dict) -> None:
    ensure_schema()
    ts = intake.iso(intake.now())
    db.execute("UPDATE intake_deals SET payment_skipped_at = COALESCE(payment_skipped_at, ?), updated_at = ? WHERE id = ?",
               (ts, ts, it["id"]))


def mark_purchase_flagged(it: dict, correction: str = "") -> None:
    ensure_schema()
    ts = intake.iso(intake.now())
    db.execute("UPDATE intake_deals SET purchase_flagged_at = COALESCE(purchase_flagged_at, ?), updated_at = ? WHERE id = ?",
               (ts, ts, it["id"]))
    try:
        from . import projects
        if projects.flow_v2():
            projects.queue_purchase_flag(intake.by_id(it["id"]) or it, correction)   # flags the issue to the AE + PM
    except Exception:
        pass


def feed_fields(it: dict, a: dict, recap: dict | None, payments: dict | None, tin_on_file: bool) -> dict:
    """Extra keys for /api/sync/intakes (no answers, no tokens, no TIN)."""
    snap = snapshot(it, a, recap, payments, tin_on_file)
    snap.pop("identity_basics_missing", None)  # keep feed small; admin still has it
    # Identity snapshot for the box to create/update the customer (non-sensitive only).
    loc = ((a.get("locations") or [{}])[0] if isinstance(a.get("locations"), list) else {}) or {}
    bu = a.get("business") if isinstance(a.get("business"), dict) else {}
    ct = a.get("contact") if isinstance(a.get("contact"), dict) else {}
    snap["identity"] = {
        "legal_name": (bu.get("legal_name") or "").strip(),
        "dba_name": (bu.get("dba_name") or "").strip() if bu.get("dba_yn") == "Y" else "",
        "contact_name": (ct.get("name") or "").strip(),
        "contact_email": (ct.get("email") or "").strip(),
        "contact_phone": (ct.get("phone") or "").strip(),
        "address": {k: (loc.get(k) or "").strip() for k in ("street1", "street2", "city", "state", "zip")},
        "type2_npi": (bu.get("type2_npi") or "").strip() if bu.get("npi_status") == "have" else "",
        "tin_on_file": bool(tin_on_file),
    }
    return snap
