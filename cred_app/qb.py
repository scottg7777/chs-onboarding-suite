"""QuickBooks Online sync queue (onboarding v2, item 7). Fully automatic, no approval step (Scott, 2026-12-09).

When the official project is created the suite plans, from the signed Qwilr agreement:
  customer            one per project; matched to an existing QBO customer by name + email (never duplicated)
  invoice:<seq>       one per one-time installment of the Qwilr payment terms (setup / one-time fees). Installment 1 is
                      invoiced now; later installments (e.g. "50% due in 90 days") become ready on their due date.
  recurring           monthly / maintenance / RCM lines as a QBO RecurringTransaction template; waits until the project is
                      complete (CHS policy: maintenance starts at project completion), then starts.
  payment:<seq>       each Stripe payment, applied to the matching invoice (LinkedTxn).
Amounts are the qty>0 lines at the signed (discounted) price. The suite never calls QuickBooks: a sync job drains the
queue with the QuickBooks connector (GET pending -> create in QBO -> POST synced with the QBO id, or failed with the error).
Idempotent: one row per (project, item_key); a synced row is never rewritten or re-queued; dependent payloads get the
parent's QBO id filled in when they are read."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from typing import Any

from . import billing, db

KINDS = ("customer", "invoice", "recurring", "payment")
STATUSES = ("pending", "waiting", "synced", "failed", "cancelled")

SCHEMA = """
CREATE TABLE IF NOT EXISTS qb_sync (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id INTEGER NOT NULL, intake_id INTEGER,
  item_key TEXT NOT NULL,                 -- customer | invoice:1 | invoice:2 | recurring | payment:1 | payment:full
  kind TEXT NOT NULL,                     -- customer | invoice | recurring | payment
  depends_on TEXT,                        -- item_key that must be synced first (its QBO id is filled into this payload)
  status TEXT NOT NULL DEFAULT 'pending', -- pending | waiting (date / project completion) | synced | failed | cancelled
  not_before TEXT,                        -- ISO date the item becomes ready (later installments)
  payload_json TEXT NOT NULL,
  qbo_id TEXT, qbo_doc_number TEXT, matched_existing INTEGER NOT NULL DEFAULT 0,
  attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, notes TEXT,
  synced_at TEXT, synced_by TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE (project_id, item_key)
);
CREATE INDEX IF NOT EXISTS ix_qb_status ON qb_sync(status);
"""


def iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


def _s(v: Any, n: int = 300) -> str:
    return str(v if v is not None else "").strip()[:n]


def dollars(c: int) -> float:
    return round(int(c or 0) / 100, 2)


def ensure_schema() -> None:
    with db.tx() as c:
        c.executescript(re.sub(r"--[^\n]*", "", SCHEMA))


def setup_item() -> str:
    return _s(os.environ.get("QUICKBOOKS_SETUP_ITEM")) or "Setup / implementation fee"


def recurring_item() -> str:
    return _s(os.environ.get("QUICKBOOKS_RECURRING_ITEM")) or "Monthly services"


def deposit_account() -> str:
    return _s(os.environ.get("QUICKBOOKS_DEPOSIT_ACCOUNT")) or "Stripe clearing"


# ------------------------------------------------------------------ pure invoice math (unit-tested)
def _split(lines: list[dict], amount: int, total: int) -> list[dict]:
    """Each line gets its share of this installment; the last line absorbs rounding so the lines add up exactly."""
    out, left = [], amount
    for i, x in enumerate(lines):
        due = left if i == len(lines) - 1 else int(round(x["_cents"] * amount / total)) if total else 0
        left -= due
        out.append(dict(x, _due=due))
    return out


def _line_payload(x: dict, cents: int, desc_suffix: str, item: str) -> dict:
    qty = x.get("qty")
    try:
        qty = float(qty)
        qty = int(qty) if qty == int(qty) else qty
    except (TypeError, ValueError):
        qty = 1
    full = x["_cents"] == cents
    unit = round(dollars(cents) / qty, 4) if full and qty else dollars(cents)
    return {"Amount": dollars(cents), "Description": (_s(x.get("name"), 3900) or "Setup") + desc_suffix, "DetailType": "SalesItemLineDetail",
            "SalesItemLineDetail": {"ItemRef": {"name": item}, "Qty": qty if full else 1, "UnitPrice": unit}}


def invoice_plan(recap: dict, project_code: str, anchor: dt.date, today: dt.date, paid_rows: list[dict] | None = None,
                 bill: dict | None = None, project_complete_on: str | None = None) -> dict:
    """What QuickBooks should hold for this agreement. Pure: recap (Qwilr line items + parsed terms), dates and the Stripe
    payment rows in, invoice / recurring / payment specs out (integer cents plus QBO line payloads)."""
    paid_rows = paid_rows or []
    bill = bill or {}
    rows, notes = billing.build_schedule(recap, anchor, today)
    totals = billing.setup_totals(recap)
    setup = totals["classified"]["setup"]
    recurring = totals["classified"]["recurring"]
    one_rows = [r for r in rows if r["kind"] == "one_time"]
    one_total = sum(r["amount_cents"] for r in one_rows)
    invoices: list[dict] = []
    qp_full = bill.get("payment_option") == "quick_pay_full"
    if qp_full and one_rows:
        # Paid in full with the quick-pay discount: one invoice, every setup line in full, minus the discount.
        paid = sum(int(p.get("paid_cents") or 0) for p in paid_rows if p.get("kind") == "one_time" and p.get("status") == "paid")
        paid = paid or int(bill.get("quick_pay_cents") or 0)
        lines = [_line_payload(x, x["_cents"], "", setup_item()) for x in setup] or [
            {"Amount": dollars(one_total), "Description": "Initial project / setup fee", "DetailType": "SalesItemLineDetail",
             "SalesItemLineDetail": {"ItemRef": {"name": setup_item()}, "Qty": 1, "UnitPrice": dollars(one_total)}}]
        disc = max(0, one_total - paid)
        pct = bill.get("quick_pay_percent")
        if disc:
            lines.append({"Amount": dollars(disc), "DetailType": "DiscountLineDetail",
                          "Description": f"Quick-pay discount ({pct:g}%)" if pct else "Quick-pay discount",
                          "DiscountLineDetail": {"PercentBased": False}})
        invoices.append({"key": "invoice:1", "seq": 1, "doc_number": f"{project_code}-1", "txn_date": today.isoformat(),
                         "due_date": today.isoformat(), "total_cents": one_total - disc, "lines": lines,
                         "memo": "Setup / one-time fees from the signed agreement, paid in full with the quick-pay discount."})
    else:
        n = len(one_rows)
        for r in one_rows:
            on_complete = r.get("due_rule") == "on_project_complete" and r["seq"] > 1
            due = (project_complete_on if on_complete else r["due_date"]) or (None if on_complete else today.isoformat())
            parts = _split(setup, r["amount_cents"], one_total) if setup else []
            suffix = f" ({r['amount_cents'] * 100 / one_total:.4g}% installment {r['seq']} of {n})" if n > 1 and one_total else ""
            lines = [_line_payload(x, x["_due"], suffix, setup_item()) for x in parts if x["_due"]] or [
                {"Amount": dollars(r["amount_cents"]), "Description": r["label"], "DetailType": "SalesItemLineDetail",
                 "SalesItemLineDetail": {"ItemRef": {"name": setup_item()}, "Qty": 1, "UnitPrice": dollars(r["amount_cents"])}}]
            invoices.append({"key": f"invoice:{r['seq']}", "seq": r["seq"], "doc_number": f"{project_code}-{r['seq']}",
                             "txn_date": today.isoformat() if r["seq"] == 1 else due, "due_date": due,
                             "not_before": None if r["seq"] == 1 else due, "on_complete": on_complete, "total_cents": r["amount_cents"], "lines": lines,
                             "memo": (f"Payment {r['seq']} of {n} for the setup / one-time fees in your signed agreement ({r['label']})." if n > 1
                                      else "Setup / one-time fees from your signed agreement.")})
    rec = None
    monthly = totals["monthly_cents"]
    if monthly > 0:
        lines = [{"Amount": dollars(x["_cents"]), "Description": _s(x.get("name"), 3900), "DetailType": "SalesItemLineDetail",
                  "SalesItemLineDetail": {"ItemRef": {"name": recurring_item()}, "Qty": x.get("qty") or 1,
                                          "UnitPrice": round(dollars(x["_cents"]) / float(x.get("qty") or 1), 4)}} for x in recurring] or [
            {"Amount": dollars(monthly), "Description": "Monthly services", "DetailType": "SalesItemLineDetail",
             "SalesItemLineDetail": {"ItemRef": {"name": recurring_item()}, "Qty": 1, "UnitPrice": dollars(monthly)}}]
        variable = any(re.search(r"%\s*of|collections|whichever", _s(x.get("name"), 400), re.I) for x in recurring)
        rec = {"key": "recurring", "monthly_cents": monthly, "lines": lines, "start_date": project_complete_on,
               "starts": "when the initial project is marked complete (CHS policy; the Qwilr start rule is noted on the schedule)",
               "variable": variable,
               "memo": "Monthly fees from your signed agreement." + (" Amount shown is the monthly minimum; the percentage of collections is billed when higher." if variable else "")}
    payments = []
    by_seq = {i["seq"]: i for i in invoices}
    if qp_full and invoices:
        paid = [p for p in paid_rows if p.get("kind") == "one_time" and p.get("status") == "paid"]
        if paid or bill.get("quick_pay_paid_at"):
            p0 = paid[0] if paid else {}
            payments.append({"key": "payment:full", "invoice_key": "invoice:1", "amount_cents": invoices[0]["total_cents"],
                             "txn_date": _s(p0.get("paid_at") or bill.get("quick_pay_paid_at"))[:10] or today.isoformat(),
                             "ref": _s(p0.get("stripe_payment_intent") or p0.get("stripe_session_id") or bill.get("quick_pay_session"), 21)})
    else:
        for p in paid_rows:
            if p.get("kind") != "one_time" or p.get("status") != "paid" or p.get("seq") not in by_seq:
                continue
            payments.append({"key": f"payment:{p['seq']}", "invoice_key": f"invoice:{p['seq']}",
                             "amount_cents": int(p.get("paid_cents") or p.get("amount_cents") or 0),
                             "txn_date": _s(p.get("paid_at"))[:10] or today.isoformat(),
                             "ref": _s(p.get("stripe_payment_intent") or p.get("stripe_session_id") or bill.get("first_invoice_id"), 21)})
    return {"invoices": invoices, "recurring": rec, "payments": payments, "one_time_cents": one_total,
            "notes": notes + totals["flags"]}


# ------------------------------------------------------------------ payloads
def customer_payload(row: dict, ident: dict) -> dict:
    name = _s(row.get("legal_name") or row.get("practice_name"), 100)
    addr = ident.get("address") or {}
    cn = _s(ident.get("contact_name"), 200).split(" ")
    email = _s(ident.get("contact_email"), 100).lower()
    return {"match": {"DisplayName": name, "PrimaryEmailAddr": email,
                      "rule": "Before creating, query QBO for a Customer with this DisplayName (case-insensitive) and this email; "
                              "if found, mark synced with its Id and matched_existing=true."},
            "Customer": {"DisplayName": name, "CompanyName": name, "GivenName": cn[0] if cn and cn[0] else "",
                         "FamilyName": " ".join(cn[1:]), "PrimaryEmailAddr": {"Address": email},
                         "PrimaryPhone": {"FreeFormNumber": _s(ident.get("contact_phone"), 30)},
                         "BillAddr": {"Line1": _s(addr.get("street1")), "Line2": _s(addr.get("street2")), "City": _s(addr.get("city")),
                                      "CountrySubDivisionCode": _s(addr.get("state")), "PostalCode": _s(addr.get("zip")), "Country": "USA"},
                         "Notes": f"Continuant Healthcare Solutions project {row['project_code']}"
                                  + (f"; CHS Customer ID {row['chs_customer_id']}" if row.get("chs_customer_id") else "")
                                  + (f"; HubSpot Company ID {row['hubspot_company_id']}" if row.get("hubspot_company_id") else "")}}


def invoice_payload(row: dict, inv: dict, email: str) -> dict:
    return {"match": {"DocNumber": inv["doc_number"],
                      "rule": "Before creating, query QBO for an Invoice with this DocNumber; if found, mark synced with its Id."},
            "Invoice": {"DocNumber": inv["doc_number"], "TxnDate": inv["txn_date"], "DueDate": inv["due_date"],
                        "CustomerRef": {"value": None, "from": "customer"}, "Line": inv["lines"],
                        "BillEmail": {"Address": email} if email else None, "CustomerMemo": {"value": inv["memo"]},
                        "PrivateNote": f"{row['project_code']} | HubSpot deal {row.get('hubspot_deal_id') or 'n/a'} | suite intake {row.get('intake_id') or 'n/a'}"},
            "total_cents": inv["total_cents"], "expected_TotalAmt": dollars(inv["total_cents"])}


def recurring_payload(row: dict, rec: dict, email: str) -> dict:
    return {"RecurringTransaction": {"Invoice": {
        "RecurringInfo": {"Name": f"{row['project_code']} monthly", "RecurType": "Automated", "Active": True,
                          "ScheduleInfo": {"IntervalType": "Monthly", "NumInterval": 1, "StartDate": rec["start_date"]}},
        "CustomerRef": {"value": None, "from": "customer"}, "Line": rec["lines"], "BillEmail": {"Address": email} if email else None,
        "CustomerMemo": {"value": rec["memo"]}, "PrivateNote": f"{row['project_code']} recurring fees"}},
        "monthly_cents": rec["monthly_cents"], "starts": rec["starts"], "variable_amount": rec["variable"]}


def payment_payload(row: dict, pm: dict) -> dict:
    return {"Payment": {"TotalAmt": dollars(pm["amount_cents"]), "TxnDate": pm["txn_date"], "PaymentRefNum": pm["ref"],
                        "CustomerRef": {"value": None, "from": "customer"}, "PaymentMethodRef": {"name": "Stripe"},
                        "DepositToAccountRef": {"name": deposit_account()},
                        "Line": [{"Amount": dollars(pm["amount_cents"]), "LinkedTxn": [{"TxnId": None, "TxnType": "Invoice", "from": pm["invoice_key"]}]}],
                        "PrivateNote": f"{row['project_code']} Stripe payment {pm['ref'] or ''}".strip()},
            "amount_cents": pm["amount_cents"]}


# ------------------------------------------------------------------ queue
def _get(pid: int, key: str) -> dict | None:
    return db.one("SELECT * FROM qb_sync WHERE project_id = ? AND item_key = ?", (pid, key))


def _upsert(pid: int, intake_id: int | None, key: str, kind: str, dep: str | None, payload: dict, status: str,
            not_before: str | None) -> str:
    """Insert once; while unsynced keep the payload current; never touch synced / cancelled rows."""
    ex = _get(pid, key)
    t = iso()
    pj = json.dumps(payload, sort_keys=True)
    if not ex:
        db.execute("INSERT INTO qb_sync (project_id, intake_id, item_key, kind, depends_on, status, not_before, payload_json, created_at, updated_at) "
                   "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT (project_id, item_key) DO NOTHING",
                   (pid, intake_id, key, kind, dep, status, not_before, pj, t, t))
        return "queued"
    if ex["status"] in ("synced", "cancelled"):
        if ex["status"] == "synced" and ex["payload_json"] != pj:
            note = "Agreement / payments changed after this was synced; QuickBooks record left as is. Review in QuickBooks."
            if note != (ex.get("notes") or ""):
                db.execute("UPDATE qb_sync SET notes = ?, updated_at = ? WHERE id = ?", (note, t, ex["id"]))
        return "unchanged"
    new_status = ex["status"] if ex["status"] == "failed" else status
    if ex["payload_json"] != pj or ex["status"] != new_status or (ex.get("not_before") or None) != not_before:
        db.execute("UPDATE qb_sync SET payload_json = ?, status = ?, not_before = ?, updated_at = ? WHERE id = ?",
                   (pj, new_status, not_before, t, ex["id"]))
        return "updated"
    return "unchanged"


def _reuse_customer(pid: int, payload: dict) -> None:
    """A customer already synced for another project with the same name + email is reused (no duplicate in QBO)."""
    me = _get(pid, "customer")
    if not me or me["status"] == "synced":
        return
    m = payload["match"]
    for r in db.all("SELECT * FROM qb_sync WHERE kind = 'customer' AND status = 'synced' AND project_id != ?", (pid,)):
        o = json.loads(r["payload_json"]).get("match") or {}
        if (o.get("DisplayName") or "").lower() == (m["DisplayName"] or "").lower() and (o.get("PrimaryEmailAddr") or "") == m["PrimaryEmailAddr"] and m["PrimaryEmailAddr"]:
            db.execute("UPDATE qb_sync SET status = 'synced', qbo_id = ?, matched_existing = 1, synced_at = ?, synced_by = 'suite:matched', "
                       "notes = ?, updated_at = ? WHERE id = ?", (r["qbo_id"], iso(), f"Same customer as project {r['project_id']}", iso(), me["id"]))
            return


def plan_for(row: dict, it: dict | None) -> tuple[dict, dict]:
    """(plan, identity) from the stored recap, the Stripe payment rows and the intake answers."""
    from . import main as M
    from . import projects
    sid = it["host_submission_id"]
    rc = M.KB.recap_row(sid) or {}
    recap = {"one_time_total": rc.get("one_time_total"), "recurring_monthly": rc.get("recurring_monthly"),
             "payment_terms": json.loads(rc.get("payment_terms_json") or "{}") if rc else {},
             "line_items": json.loads(rc.get("line_items_json") or "[]") if rc else []}
    bill = M.KB.bill(sid)
    today = dt.date.fromisoformat(row["created_at"][:10])
    done = bill.get("project_completed_at") or (row.get("completed_at") if row.get("status") == "Complete" else None)
    plan = invoice_plan(recap, row["project_code"], M.KB.anchor(rc) if rc else today, today, M.KB.payments_rows(sid), bill,
                        (done or "")[:10] or None)
    return plan, projects._identity(it)


def sync_project(row: dict, it: dict | None) -> dict:
    """Queue / refresh every QuickBooks item for a project. Safe to call repeatedly (project creation, Stripe webhook,
    project completion)."""
    ensure_schema()
    if not it or not row:
        return {}
    plan, ident = plan_for(row, it)
    pid, iid = row["id"], it["id"]
    email = _s(ident.get("contact_email"), 100).lower()
    cp = customer_payload(row, ident)
    res = {"customer": _upsert(pid, iid, "customer", "customer", None, cp, "pending", None)}
    _reuse_customer(pid, cp)
    today = dt.date.today().isoformat()
    for inv in plan["invoices"]:
        nb = inv.get("not_before")
        res[inv["key"]] = _upsert(pid, iid, inv["key"], "invoice", "customer", invoice_payload(row, inv, email),
                                  "waiting" if (nb and nb > today) or (inv.get("on_complete") and not nb) else "pending", nb)
    if plan["recurring"]:
        r = plan["recurring"]
        res["recurring"] = _upsert(pid, iid, "recurring", "recurring", "customer", recurring_payload(row, r, email),
                                   "pending" if r["start_date"] else "waiting", r["start_date"])
    for pm in plan["payments"]:
        res[pm["key"]] = _upsert(pid, iid, pm["key"], "payment", pm["invoice_key"], payment_payload(row, pm), "pending", None)
    # an installment the plan no longer has (e.g. paid in full with quick pay) is cancelled unless it was synced
    keep = {i["key"] for i in plan["invoices"]} | {p["key"] for p in plan["payments"]} | {"customer", "recurring"}
    for r in db.all("SELECT id, item_key FROM qb_sync WHERE project_id = ? AND status IN ('pending', 'waiting', 'failed')", (pid,)):
        if r["item_key"] not in keep:
            db.execute("UPDATE qb_sync SET status = 'cancelled', notes = 'No longer in the agreement plan', updated_at = ? WHERE id = ?", (iso(), r["id"]))
            res[r["item_key"]] = "cancelled"
    return res


def _release_waiting() -> None:
    today = dt.date.today().isoformat()
    db.execute("UPDATE qb_sync SET status = 'pending', updated_at = ? WHERE status = 'waiting' AND not_before IS NOT NULL AND not_before <= ?",
               (iso(), today))


def _resolve(r: dict) -> dict:
    """Fills parent QBO ids into the payload (CustomerRef, LinkedTxn) and says whether the item is ready to write."""
    p = json.loads(r["payload_json"] or "{}")
    ready, blocked = r["status"] in ("pending", "failed"), ""
    cust = _get(r["project_id"], "customer")
    cust_id = cust["qbo_id"] if cust and cust["status"] == "synced" else None

    def fill(o: Any) -> None:
        nonlocal ready, blocked
        if isinstance(o, dict):
            src = o.get("from")
            if src == "customer" and "value" in o:
                o["value"] = cust_id
                o.pop("from")
                if not cust_id:
                    ready, blocked = False, "waiting for the customer to sync"
            elif src and "TxnId" in o:
                dep = _get(r["project_id"], src)
                o["TxnId"] = dep["qbo_id"] if dep and dep["status"] == "synced" else None
                o.pop("from")
                if not o["TxnId"]:
                    ready, blocked = False, f"waiting for {src} to sync"
            for v in list(o.values()):
                fill(v)
        elif isinstance(o, list):
            for v in o:
                fill(v)
    fill(p)
    out = {k: r[k] for k in ("id", "project_id", "intake_id", "item_key", "kind", "depends_on", "status", "not_before", "qbo_id",
                             "qbo_doc_number", "matched_existing", "attempts", "last_error", "notes", "synced_at", "created_at", "updated_at")}
    out.update(payload=p, ready=ready, blocked_by=blocked)
    try:
        from . import projects
        pr = projects.by_id(r["project_id"]) or {}
        out["project_code"] = pr.get("project_code")
        out["is_test"] = bool(pr.get("is_test"))
    except Exception:
        pass
    return out


def pending(include_blocked: bool = False, include_test: bool = True) -> list[dict]:
    """Items to write now, in dependency order (customer, invoices, recurring, payments)."""
    ensure_schema()
    _release_waiting()
    order = {"customer": 0, "invoice": 1, "recurring": 2, "payment": 3}
    rows = [_resolve(r) for r in db.all("SELECT * FROM qb_sync WHERE status IN ('pending', 'failed') ORDER BY id")]
    rows = [r for r in rows if (include_blocked or r["ready"]) and (include_test or not r.get("is_test"))]
    return sorted(rows, key=lambda r: (order.get(r["kind"], 9), r["id"]))


def item(qid: int) -> dict | None:
    ensure_schema()
    r = db.one("SELECT * FROM qb_sync WHERE id = ?", (qid,))
    return _resolve(r) if r else None


def for_project(pid: int) -> list[dict]:
    ensure_schema()
    return [_resolve(r) for r in db.all("SELECT * FROM qb_sync WHERE project_id = ? ORDER BY id", (pid,))]


class QBError(ValueError):
    pass


def mark_synced(qid: int, qbo_id: str, doc_number: str = "", matched_existing: bool = False, by: str = "sync") -> dict:
    r = db.one("SELECT * FROM qb_sync WHERE id = ?", (qid,))
    if not r:
        raise KeyError(qid)
    qbo_id = _s(qbo_id, 64)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", qbo_id or ""):
        raise QBError("qbo_id is required (the QuickBooks Id).")
    if r["status"] == "synced":
        if r["qbo_id"] == qbo_id:
            return item(qid)                       # idempotent repeat
        raise QBError(f"Already synced as QBO id {r['qbo_id']}; refusing to overwrite.")
    if r["status"] == "cancelled":
        raise QBError("Item was cancelled.")
    db.execute("UPDATE qb_sync SET status = 'synced', qbo_id = ?, qbo_doc_number = ?, matched_existing = ?, synced_at = ?, synced_by = ?, "
               "last_error = NULL, attempts = attempts + 1, updated_at = ? WHERE id = ?",
               (qbo_id, _s(doc_number, 40) or None, 1 if matched_existing else 0, iso(), _s(by, 80), iso(), qid))
    try:
        from . import projects
        projects.audit(r["project_id"], _s(by, 80), "quickbooks_synced", r["item_key"], None, qbo_id + (" (matched existing)" if matched_existing else ""))
    except Exception:
        pass
    return item(qid)


def mark_failed(qid: int, error: str, by: str = "sync") -> dict:
    r = db.one("SELECT * FROM qb_sync WHERE id = ?", (qid,))
    if not r:
        raise KeyError(qid)
    if r["status"] in ("synced", "cancelled"):
        raise QBError(f"Item is {r['status']}; not marking failed.")
    db.execute("UPDATE qb_sync SET status = 'failed', last_error = ?, attempts = attempts + 1, updated_at = ? WHERE id = ?",
               (_s(error, 1000) or "unknown error", iso(), qid))
    try:
        from . import projects
        projects.audit(r["project_id"], _s(by, 80), "quickbooks_failed", r["item_key"], None, _s(error, 200))
    except Exception:
        pass
    return item(qid)


def cancel_project(pid: int) -> None:
    ensure_schema()
    db.execute("UPDATE qb_sync SET status = 'cancelled', notes = 'Project deleted', updated_at = ? WHERE project_id = ? AND status IN ('pending', 'waiting', 'failed')",
               (iso(), pid))


def summary(pid: int) -> dict:
    ensure_schema()
    rows = db.all("SELECT id, item_key, kind, status, not_before, qbo_id, matched_existing, last_error, notes, synced_at "
                  "FROM qb_sync WHERE project_id = ? ORDER BY id", (pid,))
    return {"items": rows, "synced": sum(1 for r in rows if r["status"] == "synced"), "total": len(rows)}
