"""CHS Customer ID (Scott t525u, 2026-12-11): one stable customer id, minted on the box (customers.db chs_customers registry)
when the Qwilr deal is signed (Pending CW) or at Closed/Won intake, whichever comes first, and carried into the suite.

Format: CHS-000123 (6-digit zero-padded sequence, never reused); synthetic/test records use CHS-T00123.
The suite never mints ids. The box pushes them (POST /api/sync/chs-ids, merge-only: a blank is filled, a different existing value is
reported as a conflict and left alone). SQLite triggers copy an intake's id onto its project row (and the reverse) so every new
project created from an intake inherits it without touching the create paths.
"""
from __future__ import annotations

import re

from . import db

ID_RE = re.compile(r"^CHS-(T?)\d{5,6}$")
TABLES = ("suite_projects", "intake_deals", "cred_customer_directory")
TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS trg_chs_project_from_intake AFTER INSERT ON suite_projects
WHEN NEW.chs_customer_id IS NULL AND NEW.intake_id IS NOT NULL BEGIN
  UPDATE suite_projects SET chs_customer_id = (SELECT chs_customer_id FROM intake_deals WHERE id = NEW.intake_id),
                            hubspot_company_id = COALESCE(hubspot_company_id, (SELECT hubspot_company_id FROM intake_deals WHERE id = NEW.intake_id))
  WHERE id = NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS trg_chs_project_from_hs AFTER INSERT ON suite_projects
WHEN NEW.chs_customer_id IS NULL AND COALESCE(NEW.hubspot_deal_id, '') != '' BEGIN
  UPDATE suite_projects SET chs_customer_id = (SELECT chs_customer_id FROM intake_deals WHERE hubspot_deal_id = NEW.hubspot_deal_id
                                                 AND chs_customer_id IS NOT NULL ORDER BY id LIMIT 1)
  WHERE id = NEW.id AND chs_customer_id IS NULL;
END;
CREATE TRIGGER IF NOT EXISTS trg_chs_company_intake_to_project AFTER UPDATE OF hubspot_company_id ON intake_deals
WHEN NEW.hubspot_company_id IS NOT NULL BEGIN
  UPDATE suite_projects SET hubspot_company_id = NEW.hubspot_company_id WHERE intake_id = NEW.id AND hubspot_company_id IS NULL;
END;
CREATE TRIGGER IF NOT EXISTS trg_chs_company_project_from_hs AFTER INSERT ON suite_projects
WHEN NEW.hubspot_company_id IS NULL AND COALESCE(NEW.hubspot_deal_id, '') != '' BEGIN
  UPDATE suite_projects SET hubspot_company_id = (SELECT hubspot_company_id FROM intake_deals WHERE hubspot_deal_id = NEW.hubspot_deal_id
                                                    AND hubspot_company_id IS NOT NULL ORDER BY id LIMIT 1)
  WHERE id = NEW.id AND hubspot_company_id IS NULL;
END;
CREATE TRIGGER IF NOT EXISTS trg_chs_intake_to_project AFTER UPDATE OF chs_customer_id ON intake_deals
WHEN NEW.chs_customer_id IS NOT NULL BEGIN
  UPDATE suite_projects SET chs_customer_id = NEW.chs_customer_id WHERE intake_id = NEW.id AND chs_customer_id IS NULL;
END;
"""
_ready = False


def ensure_schema() -> None:
    global _ready
    if _ready:
        return
    with db.tx() as c:
        for t in TABLES:
            have = {r[1] for r in c.execute(f"PRAGMA table_info({t})").fetchall()}
            if not have:
                continue
            for col in ("chs_customer_id", "hubspot_company_id"):
                if col not in have:
                    c.execute(f"ALTER TABLE {t} ADD COLUMN {col} TEXT")
        c.executescript(TRIGGERS)
    _ready = True


def valid(v) -> bool:
    return isinstance(v, str) and bool(ID_RE.match(v))


def for_submission(sub_id) -> str | None:
    """CHS id for a cred or RCM submission (host form or RCM-only answers) through its intake."""
    try:
        ensure_schema()
        r = db.one("SELECT chs_customer_id FROM intake_deals WHERE host_submission_id = ? OR rcm_submission_id = ? ORDER BY id LIMIT 1",
                   (int(sub_id), int(sub_id)))
        return (r or {}).get("chs_customer_id") or None
    except Exception:
        return None


def company_for_submission(sub_id) -> str | None:
    """HubSpot Company ID (pt555u: original HubSpot company record id) for a submission through its intake."""
    try:
        ensure_schema()
        r = db.one("SELECT hubspot_company_id FROM intake_deals WHERE host_submission_id = ? OR rcm_submission_id = ? ORDER BY id LIMIT 1",
                   (int(sub_id), int(sub_id)))
        return (r or {}).get("hubspot_company_id") or None
    except Exception:
        return None


def stripe_md(sub_id) -> dict:
    """Stripe metadata: chs_customer_id + hubspot_company_id when known (never raises)."""
    v, comp = for_submission(sub_id), company_for_submission(sub_id)
    return {**({"chs_customer_id": v} if v else {}), **({"hubspot_company_id": comp} if comp else {})}


def set_ids(items: list, actor: str = "sync:chs-ids") -> dict:
    """items: [{chs_customer_id, hubspot_company_id?, project_code? | project_id? | intake_id? | hubspot_deal_id? | customer_id?}].
    Merge-only. Returns counts + conflicts (never overwrites a different id)."""
    ensure_schema()
    out = {"filled": {"suite_projects": 0, "intake_deals": 0, "cred_customer_directory": 0}, "company_filled": 0,
           "unchanged": 0, "conflicts": [], "invalid": 0, "not_found": 0}
    with db.tx() as c:
        for it in items or []:
            if not isinstance(it, dict) or not valid(it.get("chs_customer_id")):
                out["invalid"] += 1
                continue
            cid, comp = it["chs_customer_id"], str(it.get("hubspot_company_id") or "").strip() or None
            if comp and not comp.isdigit():
                comp = None
            targets = []
            if it.get("project_code"):
                targets += [("suite_projects", "project_code", it["project_code"])]
            if it.get("project_id"):
                targets += [("suite_projects", "id", int(it["project_id"]))]
            if it.get("intake_id"):
                targets += [("intake_deals", "id", int(it["intake_id"])), ("suite_projects", "intake_id", int(it["intake_id"]))]
            if it.get("hubspot_deal_id"):
                hs = str(it["hubspot_deal_id"])
                targets += [("intake_deals", "hubspot_deal_id", hs), ("suite_projects", "hubspot_deal_id", hs)]
            if it.get("customer_id"):
                targets += [("cred_customer_directory", "customer_id", int(it["customer_id"]))]
            hit = False
            for t, k, v in targets:
                rows = c.execute(f"SELECT rowid, chs_customer_id, hubspot_company_id FROM {t} WHERE {k} = ?", (v,)).fetchall()
                for rid, cur, curc in rows:
                    hit = True
                    if cur and cur != cid:
                        out["conflicts"].append({"table": t, "key": f"{k}={v}", "current": cur, "pushed": cid})
                        continue
                    if not cur:
                        c.execute(f"UPDATE {t} SET chs_customer_id = ? WHERE rowid = ?", (cid, rid))
                        out["filled"][t] += 1
                    else:
                        out["unchanged"] += 1
                    if comp and not curc:
                        c.execute(f"UPDATE {t} SET hubspot_company_id = ? WHERE rowid = ?", (comp, rid))
                        out["company_filled"] += 1
            if not hit:
                out["not_found"] += 1
    return out
