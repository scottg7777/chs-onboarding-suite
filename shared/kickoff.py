"""Shared Qwilr recap + payment schedule + quick-pay + Stripe store and routes for both onboarding wizards
(Credentialing Kickoff /cred and RCM Onboarding /rcm). One implementation, one set of tables per app ({P}_deal_recap,
{P}_payments, {P}_billing, {P}_stripe_events), installed into each FastAPI app with install_routes().

Billing home: a signed Qwilr proposal is billed once. When a deal has both forms, the box pushes the recap to both and
marks the RCM copy billing_home='cred': the RCM form shows the recap and points to the Credentialing Kickoff form for
payment; no RCM payment rows exist for that deal.

Stripe metadata carries app=<cred|rcm>; either app's webhook / return page routes a session to the right store
(REGISTRY), so one webhook endpoint in Stripe is enough. Keys come from the environment and are never logged or returned.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from types import SimpleNamespace
from typing import Any, Callable

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse

from cred_app import billing

REGISTRY: dict[str, "Kickoff"] = {}


def _s(v: Any, n: int = 300) -> str:
    return str(v if v is not None else "").replace("\x00", "").strip()[:n]


def _dstr(v: Any) -> str:
    v = _s(v, 10)
    try:
        dt.date.fromisoformat(v)
        return v
    except ValueError:
        return ""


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


def money(c: int | float | None) -> str:
    return f"${(c or 0) / 100:,.2f}".replace(".00", "")


def _strs(v: Any, n: int = 8, ln: int = 300) -> list[str]:
    return [_s(x, ln) for x in (v if isinstance(v, list) else []) if isinstance(x, (str, int, float)) and _s(x, ln)][:n]


def schema(P: str, sub_table: str) -> str:
    return f"""
CREATE TABLE IF NOT EXISTS {P}_deal_recap (
  submission_id INTEGER PRIMARY KEY REFERENCES {sub_table}(id) ON DELETE CASCADE,
  deal_id INTEGER, hubspot_deal_id TEXT, proposal_name TEXT, summary TEXT, goals_json TEXT, special_notes_json TEXT,
  start_date TEXT, provider_count INTEGER, payer_count INTEGER, location TEXT, line_items_json TEXT,
  one_time_total REAL, recurring_monthly REAL, payment_terms_json TEXT, terms_text_json TEXT,
  accepted INTEGER NOT NULL DEFAULT 0, accepted_at TEXT, published INTEGER NOT NULL DEFAULT 0, schedule_notes_json TEXT,
  customer_confirmed TEXT, customer_correction TEXT, confirmed_at TEXT, source TEXT, pushed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS {P}_payments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL REFERENCES {sub_table}(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL, kind TEXT NOT NULL, label TEXT NOT NULL, amount_cents INTEGER NOT NULL, currency TEXT NOT NULL DEFAULT 'usd',
  due_rule TEXT, due_date TEXT, due_label TEXT, status TEXT NOT NULL,
  stripe_session_id TEXT, stripe_payment_intent TEXT, stripe_subscription_id TEXT,
  paid_at TEXT, paid_via TEXT, note TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS {P}_billing (
  submission_id INTEGER PRIMARY KEY REFERENCES {sub_table}(id) ON DELETE CASCADE,
  project_completed_at TEXT, project_completed_by TEXT, stripe_customer_id TEXT, stripe_payment_method TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS {P}_stripe_events (event_id TEXT PRIMARY KEY, type TEXT, received_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_{P}pay_sub ON {P}_payments(submission_id)
"""


# Columns added after the first release (ALTER TABLE ... ADD COLUMN on existing databases; data is never rewritten).
EXTRA_COLS = {
    "deal_recap": {"billing_home": "TEXT", "summary_bullets_json": "TEXT", "provider_count_source": "TEXT", "payment_terms_raw": "TEXT", "payer_count_source": "TEXT", "payer_count_lines_json": "TEXT", "payer_count_flag": "TEXT"},
    "payments": {"paid_cents": "INTEGER", "paid_option": "TEXT"},
    "billing": {"payment_option": "TEXT", "payment_option_at": "TEXT", "quick_pay_percent": "REAL", "quick_pay_deadline": "TEXT",
                "quick_pay_cents": "INTEGER", "quick_pay_session": "TEXT", "quick_pay_paid_at": "TEXT",
                "first_invoice_id": "TEXT", "first_invoice_url": "TEXT", "first_invoice_cents": "INTEGER",
                "first_invoice_kind": "TEXT", "first_invoice_at": "TEXT", "first_invoice_paid_at": "TEXT"},
}


class Kickoff:
    def __init__(self, app: str, db, sub_table: str, audit: Callable, now: Callable, iso: Callable, today: Callable,
                 project_label: str, maint_label: str, maint_wait: str, product: str):
        self.app, self.db, self.P, self.sub_table = app, db, app, sub_table
        self.audit, self.now, self.iso, self.today = audit, now, iso, today
        self.project_label, self.maint_label, self.maint_wait, self.product = project_label, maint_label, maint_wait, product
        REGISTRY[app] = self

    # ------------------------------------------------------------------ schema
    def init(self) -> None:
        with self.db.tx() as c:
            for stmt in schema(self.P, self.sub_table).split(";"):
                if stmt.strip():
                    c.execute(stmt)
            for t, cols in EXTRA_COLS.items():
                have = {r[1] for r in c.execute(f"PRAGMA table_info({self.P}_{t})").fetchall()}
                for col, typ in cols.items():
                    if col not in have:
                        c.execute(f"ALTER TABLE {self.P}_{t} ADD COLUMN {col} {typ}")

    def t(self, name: str) -> str:
        return f"{self.P}_{name}"

    # ------------------------------------------------------------------ reads
    def recap_row(self, sub_id: int) -> dict | None:
        return self.db.one(f"SELECT * FROM {self.t('deal_recap')} WHERE submission_id = ?", (sub_id,))

    def bill(self, sub_id: int) -> dict:
        return self.db.one(f"SELECT * FROM {self.t('billing')} WHERE submission_id = ?", (sub_id,)) or {}

    def payments_rows(self, sub_id: int) -> list[dict]:
        today = self.today().isoformat()
        out = []
        for p in self.db.all(f"SELECT * FROM {self.t('payments')} WHERE submission_id = ? ORDER BY seq, id", (sub_id,)):
            if p["status"] == "scheduled" and p["due_date"] and p["due_date"] <= today:
                p["status"] = "due"
            p["amount"] = money(p["amount_cents"])
            out.append(p)
        return out

    def anchor(self, rc: dict) -> dt.date:
        for k in ("accepted_at", "start_date"):
            v = (rc.get(k) or "")[:10]
            try:
                return dt.date.fromisoformat(v)
            except ValueError:
                continue
        return self.today()

    def billing_upsert(self, sub_id: int, **kw) -> None:
        t = self.iso(self.now())
        self.db.execute(f"INSERT INTO {self.t('billing')} (submission_id, updated_at) VALUES (?, ?) ON CONFLICT (submission_id) DO NOTHING", (sub_id, t))
        if kw:
            self.db.execute(f"UPDATE {self.t('billing')} SET " + ", ".join(f"{k} = ?" for k in kw) + ", updated_at = ? WHERE submission_id = ?",
                            (*kw.values(), t, sub_id))

    # ------------------------------------------------------------------ schedule
    def rebuild_schedule(self, sub_id: int, force: bool = False) -> dict:
        """(Re)builds unpaid installments from the stored recap. Never touches a paid installment or an active subscription:
        once anything is paid the schedule is locked unless an admin forces a rebuild (paid rows are kept either way)."""
        rc = self.recap_row(sub_id)
        if not rc:
            return {"rebuilt": False, "reason": "no recap"}
        T = self.t("payments")
        if (rc.get("billing_home") or self.app) != self.app:
            # Billed in the other form: keep no payment rows here (unless something was already paid here).
            self.db.execute(f"DELETE FROM {T} WHERE submission_id = ? AND status NOT IN ('paid', 'active') AND stripe_session_id IS NULL", (sub_id,))
            self.db.execute(f"UPDATE {self.t('deal_recap')} SET schedule_notes_json = ? WHERE submission_id = ?",
                            (json.dumps([f"Billed in the {rc['billing_home']} form for this deal."]), sub_id))
            return {"rebuilt": False, "reason": f"billed in the {rc['billing_home']} form"}
        paid = self.db.all(f"SELECT * FROM {T} WHERE submission_id = ? AND status IN ('paid', 'active')", (sub_id,))
        if paid and not force:
            return {"rebuilt": False, "reason": "locked (a payment was already made)"}
        recap = {"one_time_total": rc["one_time_total"], "recurring_monthly": rc["recurring_monthly"],
                "payment_terms": _jd(rc["payment_terms_json"]), "line_items": _jl(rc.get("line_items_json"))}
        rows, notes = billing.build_schedule(recap, self.anchor(rc), self.today(), self.project_label, self.maint_label, self.maint_wait)
        qp = billing.quick_pay_terms(recap["payment_terms"])
        if qp:
            notes.append(f"Quick-pay discount: {qp['percent']:g}% off the one-time balance when paid in full within {qp['business_days']} business days "
                         f"of signing (offered on the payment page until the deadline).")
        t = self.iso(self.now())
        bill = self.bill(sub_id)
        with self.db.tx() as conn:
            open_rows = {(x["kind"], x["seq"]): dict(x) for x in conn.execute(
                f"SELECT * FROM {T} WHERE submission_id = ? AND status NOT IN ('paid', 'active')", (sub_id,)).fetchall()}
            paid_kinds = [(p["kind"], p["amount_cents"]) for p in paid]
            for r in rows:
                if (r["kind"], r["amount_cents"]) in paid_kinds:
                    paid_kinds.remove((r["kind"], r["amount_cents"]))
                    continue
                if r["kind"] == "maintenance" and bill.get("project_completed_at"):
                    r["status"], r["due_date"], r["due_label"] = "due", bill["project_completed_at"][:10], "Starts now: your project is complete"
                ex = open_rows.pop((r["kind"], r["seq"]), None)
                if ex:
                    conn.execute(f"UPDATE {T} SET label = ?, amount_cents = ?, due_rule = ?, due_date = ?, due_label = ?, status = ?, updated_at = ? "
                                 "WHERE id = ?", (r["label"], r["amount_cents"], r["due_rule"], r["due_date"], r["due_label"], r["status"], t, ex["id"]))
                else:
                    conn.execute(f"INSERT INTO {T} (submission_id, seq, kind, label, amount_cents, due_rule, due_date, due_label, status, created_at, updated_at) "
                                 "VALUES (?,?,?,?,?,?,?,?,?,?,?)", (sub_id, r["seq"], r["kind"], r["label"], r["amount_cents"], r["due_rule"], r["due_date"],
                                                                    r["due_label"], r["status"], t, t))
            for ex in open_rows.values():
                if ex["stripe_session_id"]:
                    conn.execute(f"UPDATE {T} SET status = 'cancelled', note = 'Removed from the Qwilr schedule', updated_at = ? WHERE id = ?", (t, ex["id"]))
                else:
                    conn.execute(f"DELETE FROM {T} WHERE id = ?", (ex["id"],))
            conn.execute(f"UPDATE {self.t('deal_recap')} SET schedule_notes_json = ? WHERE submission_id = ?", (json.dumps(notes), sub_id))
        self.audit(sub_id, "system", "payment_schedule_built", f"{len(rows)} installment(s)")
        return {"rebuilt": True, "installments": len(rows), "notes": notes}

    # ------------------------------------------------------------------ quick pay
    def quick_pay(self, sub_id: int, rows: list[dict] | None = None) -> dict | None:
        """Pay-in-full offer for the unpaid one-time balance. Only while nothing one-time has been paid, and until the deadline
        (N business days after signing). Never includes monthly maintenance."""
        rc = self.recap_row(sub_id)
        if not rc:
            return None
        rows = rows if rows is not None else self.payments_rows(sub_id)
        one = [p for p in rows if p["kind"] == "one_time" and p["status"] != "cancelled"]
        if not one:
            return None
        offer = billing.quick_pay_offer(_jd(rc["payment_terms_json"]), sum(p["amount_cents"] for p in one), self.anchor(rc), self.today())
        if not offer:
            return None
        bill = self.bill(sub_id)
        offer["used"] = bill.get("payment_option") == "quick_pay_full"
        offer["blocked_reason"] = ""
        if any(p["status"] == "paid" for p in one) and not offer["used"]:
            offer["available"], offer["blocked_reason"] = False, "a scheduled payment was already made"
        if offer["used"]:
            offer["available"] = False
            offer["paid_cents"] = bill.get("quick_pay_cents")
        offer["payment_ids"] = [p["id"] for p in one if p["status"] != "paid"]
        for k in ("total_cents", "discounted_cents", "savings_cents"):
            offer[k.replace("_cents", "")] = money(offer[k])
        return offer

    def first_payment_view(self, sub_id: int, rows: list[dict] | None = None) -> dict | None:
        """Customer first invoice from the stored Qwilr recap (setup / initial installment only)."""
        rc = self.recap_row(sub_id)
        if not rc:
            return None
        recap = {"one_time_total": rc["one_time_total"], "recurring_monthly": rc["recurring_monthly"],
                 "payment_terms": _jd(rc["payment_terms_json"]), "line_items": _jl(rc.get("line_items_json")),
                 "terms_text": _jl(rc.get("terms_text_json")), "accepted_at": rc.get("accepted_at"), "start_date": rc.get("start_date"),
                 "payment_terms_raw": rc.get("payment_terms_raw") or ""}
        fp = billing.first_payment(recap, self.today(), anchor=self.anchor(rc))
        rows = rows if rows is not None else self.payments_rows(sub_id)
        first = next((p for p in rows if p["kind"] == "one_time" and p.get("seq") == 1), None)
        paid = first and first["status"] == "paid"
        bill = self.bill(sub_id)
        qp = fp.get("quick_pay")
        qp_pub = None
        if qp:
            used = bill.get("payment_option") == "quick_pay_full"
            blocked = bool(any(p["status"] == "paid" for p in rows if p["kind"] == "one_time") and not used)
            available = bool(qp.get("available") and not used and not blocked and fp.get("available"))
            qp_pub = {k: qp[k] for k in ("percent", "business_days", "anchor", "deadline", "total_cents", "discounted_cents", "savings_cents", "available") if k in qp}
            qp_pub["available"] = available
            qp_pub["used"] = used
            for k in ("total_cents", "discounted_cents", "savings_cents"):
                qp_pub[k.replace("_cents", "")] = money(qp[k])
        return {
            "setup_cents": fp["setup_cents"], "due_now_cents": 0 if paid else fp["first_cents"], "first_cents": fp["first_cents"],
            "percent": fp["percent"], "reason": fp["reason"], "ambiguous": fp["ambiguous"], "available": bool(fp["available"] and not paid),
            "paid": bool(paid), "paid_at": first.get("paid_at") if first else bill.get("first_invoice_paid_at"),
            "paid_option": (first or {}).get("paid_option") or bill.get("payment_option"),
            "lines": [{**ln, "amount": money(ln["due_cents"]), "line_total": money(ln["line_total_cents"])} for ln in fp["lines"]],
            "terms": fp["terms"], "flags": fp["flags"], "quick_pay": qp_pub,
            "setup": money(fp["setup_cents"]), "due_now": money(0 if paid else fp["first_cents"]),
        }

    # ------------------------------------------------------------------ customer-facing views
    def _persist_payer_count(self, rc: dict, derived: dict) -> None:
        """Store the derived purchased-payer audit on the recap when it is missing or stale (merge-only)."""
        sid = rc.get("submission_id")
        if not sid:
            return
        if (rc.get("payer_count") == derived["count"] and rc.get("payer_count_source") == derived["source"]
                and (rc.get("payer_count_flag") or None) == (derived["flag"] or None)
                and rc.get("payer_count_lines_json")):
            return
        self.db.execute(
            f"UPDATE {self.t('deal_recap')} SET payer_count = ?, payer_count_source = ?, payer_count_lines_json = ?, payer_count_flag = ? WHERE submission_id = ?",
            (derived["count"], derived["source"], json.dumps(derived["lines"]), derived["flag"], sid))
        rc["payer_count"] = derived["count"]
        rc["payer_count_source"] = derived["source"]
        rc["payer_count_lines_json"] = json.dumps(derived["lines"])
        rc["payer_count_flag"] = derived["flag"]

    def recap_public(self, sub_id: int) -> dict | None:

        rc = self.recap_row(sub_id)
        if not rc or not rc["published"]:
            return None
        items = _jl(rc["line_items_json"])
        derived = billing.purchased_payer_count(items)
        self._persist_payer_count(rc, derived)
        return {"summary": rc["summary"] or "", "summary_bullets": _jl(rc.get("summary_bullets_json")), "goals": _jl(rc["goals_json"]), "special_notes": _jl(rc["special_notes_json"]),
                "start_date": rc["start_date"], "provider_count": rc["provider_count"], "provider_count_source": rc.get("provider_count_source") or "",
                "payer_count": derived["count"], "payer_count_source": derived["source"] or "",
                "payer_count_lines": derived["lines"], "payer_count_flag": derived["flag"] or "",
                "location": rc["location"] or "",
                "line_items": items, "one_time_total": rc["one_time_total"], "recurring_monthly": rc["recurring_monthly"],
                "terms": _jl(rc["terms_text_json"]), "confirmed": rc["customer_confirmed"] or "", "correction": rc["customer_correction"] or "",
                "confirmed_at": rc.get("confirmed_at"), "billing_home": rc.get("billing_home") or self.app}

    def payments_public(self, sub_id: int) -> dict | None:
        rc = self.recap_row(sub_id)
        if not rc or not rc["published"]:
            return None
        if (rc.get("billing_home") or self.app) != self.app:
            return {"billed_elsewhere": rc["billing_home"], "items": [], "stripe_enabled": billing.stripe_enabled()}
        rows = self.payments_rows(sub_id)
        fp = self.first_payment_view(sub_id, rows)
        if not rows and not (fp and (fp.get("lines") or fp.get("reason") == "no_setup_due")):
            return None
        keep = ("id", "seq", "kind", "label", "amount_cents", "amount", "due_date", "due_label", "status", "paid_at", "paid_option")
        # Customer page: only the first-payment (due now) installment, never monthly or future installments.
        first_rows = [p for p in rows if p["kind"] == "one_time" and p["status"] in ("due", "paid") and p.get("seq") == 1]
        if not first_rows:
            first_rows = [p for p in rows if p["kind"] == "one_time" and p["status"] == "due"][:1]
        qp = self.quick_pay(sub_id, rows)
        if qp:
            qp = {k: qp[k] for k in ("percent", "business_days", "deadline", "total_cents", "discounted_cents", "savings_cents", "total", "discounted",
                                     "savings", "available", "used") if k in qp}
            if not (qp["available"] or qp["used"]):
                qp = None
            elif fp and not fp.get("available") and not (qp and qp.get("used")):
                qp = None
        bill = self.bill(sub_id)
        # Prefer classified first-payment amount when present
        due_now = (fp or {}).get("due_now_cents")
        if due_now is None:
            due_now = sum(p["amount_cents"] for p in first_rows if p["status"] == "due")
        return {"stripe_enabled": billing.stripe_invoices_enabled(), "stripe_mode": billing.stripe_mode(),
                "items": [{k: p.get(k) for k in keep} for p in first_rows],
                "due_now_cents": due_now,
                "paid_cents": sum((p.get("paid_cents") or p["amount_cents"]) for p in rows if p["status"] == "paid" and p["kind"] == "one_time"),
                "quick_pay": qp, "payment_option": bill.get("payment_option"),
                "project_complete": bool(bill.get("project_completed_at")),
                "first_payment": fp,
                "invoice_url": bill.get("first_invoice_url") if bill.get("first_invoice_id") else None,
                "invoice_kind": bill.get("first_invoice_kind"),
                "invoice_will_be_sent": not billing.stripe_invoices_enabled()}

    # ------------------------------------------------------------------ sync
    def apply_recap(self, sub_id: int, b: dict, deal_id: int | None, hs_id: str, on_published: Callable | None = None) -> dict:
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
            items.append({"name": _s(x.get("name"), 200), "qty": qty, "unit_price": num("unit_price"), "line_total": num("line_total"),
                          "billing": "monthly" if str(x.get("billing_type") or x.get("billing") or "").lower().startswith(("recurring", "monthly")) else "one-time"})
        terms = rc.get("payment_terms") if isinstance(rc.get("payment_terms"), dict) else {}
        num = lambda k: float(rc[k]) if isinstance(rc.get(k), (int, float)) and rc[k] >= 0 else None
        pc = rc.get("provider_count")
        pub = b.get("publish")
        prev = self.recap_row(sub_id)
        published = (1 if pub in (True, 1, "1") else 0) if pub is not None else (prev["published"] if prev else 0)
        home = _s(b.get("billing_home"), 10).lower()
        home = home if home in ("cred", "rcm") else (prev.get("billing_home") if prev and prev.get("billing_home") else self.app)
        vals = {"deal_id": deal_id, "hubspot_deal_id": hs_id or None, "proposal_name": _s(rc.get("proposal_name"), 200),
                "summary": _s(rc.get("summary"), 2400), "summary_bullets_json": json.dumps(_strs(rc.get("summary_bullets"), 8, 400)),
                "goals_json": json.dumps(_strs(rc.get("goals"))),
                "special_notes_json": json.dumps(_strs(rc.get("special_notes"))), "start_date": _dstr(rc.get("start_date")) or None,
                "provider_count": pc if isinstance(pc, int) and 0 < pc < 1000 else None,
                "provider_count_source": (_s(rc.get("provider_count_source"), 20).lower() if _s(rc.get("provider_count_source"), 20).lower() in ("qwilr", "hubspot") else None),
                "payer_count": None,
                "location": _s(rc.get("location"), 120), "line_items_json": json.dumps(items),
                "one_time_total": num("one_time_total"), "recurring_monthly": num("recurring_monthly"),
                "payment_terms_json": json.dumps(terms)[:20000], "terms_text_json": json.dumps(_strs(rc.get("terms_text"), 10, 400)),
                "payment_terms_raw": _s(rc.get("payment_terms_raw"), 8000) or None,
                "accepted": 1 if rc.get("accepted") in (True, 1, "1") else 0, "accepted_at": _s(rc.get("accepted_at"), 40) or None,
                "published": published, "billing_home": home, "source": _s(b.get("source"), 40) or "qwilr", "pushed_at": self.iso(self.now())}
        derived = billing.purchased_payer_count(items)
        vals["payer_count"] = derived["count"]
        vals["payer_count_source"] = derived["source"]
        vals["payer_count_lines_json"] = json.dumps(derived["lines"])
        vals["payer_count_flag"] = derived["flag"]
        cols = ", ".join(vals)
        self.db.execute(f"INSERT INTO {self.t('deal_recap')} (submission_id, {cols}) VALUES (?{', ?' * len(vals)}) ON CONFLICT (submission_id) DO UPDATE SET " +
                        ", ".join(f"{k} = excluded.{k}" for k in vals), (sub_id, *vals.values()))
        if published and on_published:
            on_published(sub_id, vals)               # app-specific scope fields (admin-only previews never touch the form)
        self.audit(sub_id, "sync", "recap_pushed", f"{len(items)} line item(s); published={published}; billing={home}")
        res = self.rebuild_schedule(sub_id)
        qp = self.quick_pay(sub_id)
        return {"submission_id": sub_id, "published": bool(published), "billing_home": home, "schedule": res,
                "quick_pay": {k: qp[k] for k in ("percent", "business_days", "anchor", "deadline", "total_cents", "discounted_cents", "savings_cents", "available")}
                if qp else None,
                "payments": [{k: p[k] for k in ("seq", "kind", "label", "amount_cents", "due_date", "due_label", "status")} for p in self.payments_rows(sub_id)]}

    def sync_payments(self, sid: int, deal_id: int) -> dict:
        bill = self.bill(sid)
        rc = self.recap_row(sid) or {}
        return {"deal_id": deal_id, "submission_id": sid, "published": bool(rc.get("published")), "billing_home": rc.get("billing_home") or self.app,
                "project_completed_at": bill.get("project_completed_at"), "payment_option": bill.get("payment_option"),
                "recap_confirmed": rc.get("customer_confirmed"), "recap_correction": rc.get("customer_correction"),
                "payments": [{k: p.get(k) for k in ("seq", "kind", "label", "amount_cents", "paid_cents", "due_date", "status", "paid_at", "paid_via", "paid_option")}
                             for p in self.payments_rows(sid)],
                "first_payment": self.first_payment_view(sid)}

    # ------------------------------------------------------------------ Stripe results
    def session_paid(self, cs: dict, via: str) -> bool:
        """Marks what a completed Checkout Session paid for: one installment, all one-time installments (pay in full with the
        quick-pay discount) or the maintenance subscription. Idempotent."""
        md = cs.get("metadata") or {}
        try:
            sid = int(md.get("submission_id"))
        except (TypeError, ValueError):
            return False
        T = self.t("payments")
        t = self.iso(self.now())
        cust = cs.get("customer") if isinstance(cs.get("customer"), str) else None
        pi = cs.get("payment_intent") if isinstance(cs.get("payment_intent"), str) else None
        if md.get("kind") == "pay_in_full":
            if cs.get("payment_status") != "paid":
                return False
            ids = [int(x) for x in str(md.get("payment_ids") or "").split(",") if x.strip().isdigit()]
            rows = [p for p in (self.db.one(f"SELECT * FROM {T} WHERE id = ? AND submission_id = ? AND kind = 'one_time'", (i, sid)) for i in ids) if p]
            if not rows:
                return False
            amt = cs.get("amount_total") if isinstance(cs.get("amount_total"), int) else None
            try:
                expected = int(md.get("expected_cents"))
            except (TypeError, ValueError):
                expected = None
            pct = _s(md.get("percent"), 6)
            charged = amt if amt is not None else (expected or 0)
            base = sum(p["amount_cents"] for p in rows) or 1
            left = charged
            note = f"Paid in full with the {pct}% quick-pay discount ({money(charged)} total)"
            if expected is not None and amt is not None and amt != expected:
                note += f"; expected {money(expected)}: please review"
            for i, p in enumerate(rows):
                share = left if i == len(rows) - 1 else int(round(charged * p["amount_cents"] / base))
                left -= share
                if p["status"] == "paid":
                    continue
                self.db.execute(f"UPDATE {T} SET status = 'paid', stripe_session_id = ?, stripe_payment_intent = ?, paid_at = ?, paid_via = ?, "
                                "paid_cents = ?, paid_option = 'quick_pay_full', note = ?, updated_at = ? WHERE id = ?",
                                (cs.get("id"), pi, t, via, share, note, t, p["id"]))
            self.billing_upsert(sid, payment_option="quick_pay_full", payment_option_at=t, quick_pay_percent=float(pct or 0) or None,
                                quick_pay_cents=charged, quick_pay_paid_at=t, quick_pay_session=cs.get("id"))
            self._save_card(sid, cust, pi)
            self.audit(sid, "stripe", "paid_in_full_quick_pay", f"{len(rows)} installment(s) via {via}")
            return True
        try:
            pid = int(md.get("payment_id"))
        except (TypeError, ValueError):
            return False
        p = self.db.one(f"SELECT * FROM {T} WHERE id = ? AND submission_id = ?", (pid, sid))
        if not p:
            return False
        if cs.get("mode") == "subscription":
            if cs.get("status") != "complete":
                return False
            self.db.execute(f"UPDATE {T} SET status = 'active', stripe_subscription_id = ?, stripe_session_id = ?, paid_at = COALESCE(paid_at, ?), "
                            "paid_via = ?, updated_at = ? WHERE id = ?", (cs.get("subscription"), cs.get("id"), t, via, t, pid))
        else:
            if cs.get("payment_status") != "paid":
                return False
            if p["status"] == "paid":
                return True
            amt = cs.get("amount_total")
            note = (f"Stripe charged {money(amt)}, schedule says {money(p['amount_cents'])}: please review"
                    if isinstance(amt, int) and amt != p["amount_cents"] else None)
            self.db.execute(f"UPDATE {T} SET status = 'paid', stripe_session_id = ?, stripe_payment_intent = ?, paid_at = ?, paid_via = ?, note = ?, "
                            "paid_cents = ?, paid_option = 'standard', updated_at = ? WHERE id = ?",
                            (cs.get("id"), pi, t, via, note, amt if isinstance(amt, int) else p["amount_cents"], t, pid))
            if not self.bill(sid).get("payment_option"):
                self.billing_upsert(sid, payment_option="standard", payment_option_at=t)
            self._save_card(sid, cust, pi)
        self.audit(sid, "stripe", "payment_received", f"payment {pid} via {via}")
        return True

    def _save_card(self, sid: int, cust: str | None, pi: str | None) -> None:
        pm = None
        try:
            if pi and billing.stripe_enabled():
                pm = billing.stripe_call("GET", f"/payment_intents/{pi}").get("payment_method")
        except billing.StripeError:
            pm = None
        upd = {}
        if cust:
            upd["stripe_customer_id"] = cust
        if isinstance(pm, str):
            upd["stripe_payment_method"] = pm
        self.billing_upsert(sid, **upd)

    def invoice_paid(self, inv: dict, via: str) -> bool:
        """Marks the first payment (or quick-pay) paid from a Stripe Invoice object. Idempotent."""
        md = inv.get("metadata") or {}
        if (inv.get("status") or "") != "paid" and inv.get("paid") not in (True, 1, "true"):
            return False
        try:
            sid = int(md.get("submission_id"))
        except (TypeError, ValueError):
            return False
        kind = md.get("kind") or "first_payment"
        charged = inv.get("amount_paid") if isinstance(inv.get("amount_paid"), int) else None
        if charged is None:
            charged = inv.get("total") if isinstance(inv.get("total"), int) else 0
        t = self.iso(self.now())
        cust = inv.get("customer") if isinstance(inv.get("customer"), str) else None
        pi = inv.get("payment_intent") if isinstance(inv.get("payment_intent"), str) else None
        # Reuse session_paid shape so one-time rows and billing.payment_option are updated consistently.
        if kind == "quick_pay_full":
            one = [p for p in self.payments_rows(sid) if p["kind"] == "one_time" and p["status"] != "cancelled"]
            cs = {"id": inv.get("id"), "payment_status": "paid", "amount_total": charged, "customer": cust, "payment_intent": pi,
                  "metadata": {"app": self.app, "submission_id": str(sid), "kind": "pay_in_full",
                               "payment_ids": ",".join(str(p["id"]) for p in one if p["status"] != "paid"),
                               "expected_cents": md.get("expected_cents") or "", "percent": md.get("percent") or ""}}
            ok = self.session_paid(cs, via)
        else:
            first = next((p for p in self.payments_rows(sid) if p["kind"] == "one_time" and p.get("seq") == 1), None)
            if not first:
                return False
            cs = {"id": inv.get("id"), "payment_status": "paid", "amount_total": charged, "customer": cust, "payment_intent": pi,
                  "metadata": {"app": self.app, "submission_id": str(sid), "payment_id": str(first["id"])}}
            ok = self.session_paid(cs, via)
        if ok:
            self.billing_upsert(sid, first_invoice_id=inv.get("id"), first_invoice_url=inv.get("hosted_invoice_url") or None,
                                first_invoice_cents=charged, first_invoice_kind=kind, first_invoice_paid_at=t)
            try:
                from cred_app import intake, milestone
                from cred_app.main import recap_public, payments_public, load_answers, secure_map
                it = intake.by_host(sid)
                if it:
                    a, _ = load_answers(sid)
                    a = intake.enrich_answers(it, a)
                    tin = "business.tin" in set(secure_map(sid))
                    before = it.get("customer_confirmed_at")
                    snap = milestone.snapshot(it, a, recap_public(sid), payments_public(sid), tin)
                    milestone.maybe_confirm(it, snap)
                    row = intake.by_host(sid)
                    if row and row.get("customer_confirmed_at") and not before:
                        self.audit(sid, "system", "customer_confirmed", "official customer milestone reached")
            except Exception:
                pass
        return ok

    # ------------------------------------------------------------------ admin view
    def billing_admin(self, sub_id: int) -> dict:
        rc = self.recap_row(sub_id)
        bill = self.bill(sub_id)
        b_out = {"project_completed_at": bill.get("project_completed_at"), "project_completed_by": bill.get("project_completed_by"),
                 "has_customer": bool(bill.get("stripe_customer_id")), "has_card": bool(bill.get("stripe_payment_method")),
                 "payment_option": bill.get("payment_option"), "payment_option_at": bill.get("payment_option_at"),
                 "quick_pay_percent": bill.get("quick_pay_percent"), "quick_pay_cents": bill.get("quick_pay_cents"),
                 "quick_pay_paid_at": bill.get("quick_pay_paid_at")}
        opt = bill.get("payment_option")
        b_out["payment_option_label"] = ("Pay in full with the quick-pay discount" + (f" ({bill['quick_pay_percent']:g}%, {money(bill.get('quick_pay_cents'))})"
                                         if bill.get("quick_pay_percent") else "")) if opt == "quick_pay_full" else \
            "Standard schedule" if opt == "standard" else "Not chosen yet"
        out = {"app": self.app, "stripe_mode": billing.stripe_mode(), "webhook_configured": bool(billing.stripe_webhook_secret()), "billing": b_out,
               "recap": None, "payments": self.payments_rows(sub_id), "quick_pay": self.quick_pay(sub_id),
               "first_payment": self.first_payment_view(sub_id),
               "stripe_invoices_enabled": billing.stripe_invoices_enabled()}
        if rc:
            derived = billing.purchased_payer_count(_jl(rc["line_items_json"]))
            self._persist_payer_count(rc, derived)
            out["recap"] = {k: rc.get(k) for k in ("deal_id", "hubspot_deal_id", "proposal_name", "summary", "start_date", "provider_count", "provider_count_source", "payer_count", "payer_count_source", "payer_count_flag",
                                                   "location", "one_time_total", "recurring_monthly", "accepted", "accepted_at", "published",
                                                   "customer_confirmed", "customer_correction", "confirmed_at", "source", "pushed_at", "billing_home")}
            out["recap"]["billing_home"] = out["recap"]["billing_home"] or self.app
            out["recap"].update(summary_bullets=_jl(rc.get("summary_bullets_json")), goals=_jl(rc["goals_json"]), special_notes=_jl(rc["special_notes_json"]),
                                line_items=_jl(rc["line_items_json"]),
                                terms=_jl(rc["terms_text_json"]), payment_terms=_jd(rc["payment_terms_json"]), schedule_notes=_jl(rc["schedule_notes_json"]),
                                payer_count=derived["count"], payer_count_source=derived["source"], payer_count_lines=derived["lines"], payer_count_flag=derived["flag"])
        return out


def route_session(cs: dict, via: str) -> bool:
    app = (cs.get("metadata") or {}).get("app")
    k = REGISTRY.get(app)
    return k.session_paid(cs, via) if k else False


# ---------------------------------------------------------------------------------------------- routes
def install_routes(app, K: Kickoff, H: SimpleNamespace) -> None:
    """H: limit, sub_by_token, row(sub_id), public_state(row, request), require_admin, require_sync, sub(sub_id),
    json(request), base_url(request), mount, practice(row), email(row), sub_for_deal(deal_id, hs_id), on_published, title."""

    @app.put("/api/f/{token}/recap-confirm")
    async def recap_confirm(request: Request, token: str):
        """Customer's 'Did we get this right?' answer (Y/N + optional correction)."""
        H.limit(request, "wizard")
        row = H.sub_by_token(request, token)
        if not K.recap_public(row["id"]):
            raise HTTPException(404, "Nothing to confirm.")
        b = await H.json(request)
        yn = _s(b.get("confirmed"), 1).upper()
        yn = yn if yn in ("Y", "N") else ""
        ip = (getattr(H, "fwd_ip", None) or (lambda _r: ""))(request)
        K.db.execute(f"UPDATE {K.t('deal_recap')} SET customer_confirmed = ?, customer_correction = ?, confirmed_at = ?, confirmed_ip = ? WHERE submission_id = ?",
                     (yn or None, _s(b.get("correction"), 2000) or None, K.iso(K.now()) if yn else None, ip or None if yn else None, row["id"]))
        K.audit(row["id"], "customer", "recap_confirmed", (yn or "cleared") + (f" ip={ip}" if ip else ""))
        if yn == "N":
            try:
                from cred_app import intake, milestone
                it = intake.by_host(row["id"])
                if it:
                    milestone.mark_purchase_flagged(it)
            except Exception:
                pass
        if yn == "Y":
            _stamp_milestone(row["id"], request)
        return H.public_state(H.row(row["id"]), request)

    def pay_urls(request: Request) -> tuple[str, str]:
        base = H.base_url(request)
        return f"{base}/pay/return?session_id={{CHECKOUT_SESSION_ID}}", f"{base}/pay/return?cancelled=1"

    @app.post("/api/f/{token}/invoice/create")
    async def create_first_invoice(request: Request, token: str):
        """Creates (or reuses) a Stripe Invoice for the first payment, or the quick-pay discounted project fee.
        Test mode only; never emails the customer. Returns the hosted invoice URL."""
        H.limit(request, "wizard")
        row = H.sub_by_token(request, token)
        pp = K.payments_public(row["id"])
        if not pp or not pp.get("first_payment"):
            raise HTTPException(404, "No invoice yet.")
        fp = pp["first_payment"]
        b = await H.json(request)
        kind = _s(b.get("kind"), 20) or "first_payment"
        if kind not in ("first_payment", "quick_pay_full"):
            kind = "first_payment"
        if kind == "quick_pay_full":
            qp = fp.get("quick_pay") or {}
            if not qp or not qp.get("available"):
                raise HTTPException(409, "The pay-in-full discount is not available.")
            lines = list(fp.get("lines") or [])
            # Full setup lines, then a discount line so the invoice totals the discounted amount.
            full_lines = [{"name": ln["name"], "due_cents": ln["line_total_cents"], "note": "Project fee"} for ln in lines]
            full_lines.append({"name": f"Quick-pay discount ({qp['percent']:g}%)", "due_cents": -(int(qp["savings_cents"])), "note": "If paid in full now"})
            total = int(qp["discounted_cents"])
            memo = f"Pay in full with {qp['percent']:g}% quick-pay discount"
            md = {"kind": "quick_pay_full", "percent": qp["percent"], "payment_ids": ",".join(str(p["id"]) for p in K.payments_rows(row["id"]) if p["kind"]=="one_time" and p["status"]!="paid")}
        else:
            if not fp.get("available") or not fp.get("due_now_cents"):
                raise HTTPException(409, "Nothing is due on this first invoice." if not fp.get("ambiguous") else
                                    "This agreement's first payment needs a review before an invoice can be issued.")
            if fp.get("paid"):
                raise HTTPException(409, "This invoice is already paid. Thank you!")
            lines = fp.get("lines") or []
            total = int(fp["due_now_cents"])
            memo = "First payment · setup / initial installment"
            first = next((p for p in K.payments_rows(row["id"]) if p["kind"]=="one_time" and p.get("seq")==1), None)
            md = {"kind": "first_payment", "payment_id": first["id"] if first else ""}
        if not billing.stripe_invoices_enabled():
            raise HTTPException(503, "Invoice will be sent. Your Continuant Healthcare Solutions team will send this invoice to you.")
        bill = K.bill(row["id"])
        try:
            inv = billing.create_first_invoice(lines if kind=="quick_pay_full" else lines, total, H.practice(row), H.email(row),
                                               row["id"], K.app, md, existing_customer=bill.get("stripe_customer_id"),
                                               existing_invoice=bill.get("first_invoice_id") if bill.get("first_invoice_kind")==kind else None,
                                               memo=memo)
        except billing.StripeError as exc:
            K.audit(row["id"], "customer", "invoice_failed", str(exc)[:120])
            raise HTTPException(502, "We couldn't open the invoice right now. Please try again in a few minutes.")
        url = inv.get("hosted_invoice_url") or inv.get("invoice_pdf")
        K.billing_upsert(row["id"], first_invoice_id=inv.get("id"), first_invoice_url=url, first_invoice_cents=total,
                         first_invoice_kind=kind, first_invoice_at=K.iso(K.now()),
                         stripe_customer_id=inv.get("customer") if isinstance(inv.get("customer"), str) else bill.get("stripe_customer_id"))
        K.audit(row["id"], "customer", "invoice_created", kind)
        return {"url": url, "invoice_id": inv.get("id"), "amount_due": inv.get("amount_due") or total, "kind": kind}

    def _stamp_milestone(sub_id: int, request: Request):
        """If purchase + identity basics + payment step are done, stamp customer_confirmed_at (idempotent)."""
        try:
            from cred_app import intake, milestone
            from cred_app.main import recap_public, payments_public, load_answers, secure_map
        except Exception:
            return
        it = intake.by_host(sub_id)
        if not it:
            return
        a, _ = load_answers(sub_id)
        a = intake.enrich_answers(it, a)
        tin = "business.tin" in set(secure_map(sub_id))
        snap = milestone.snapshot(it, a, recap_public(sub_id), payments_public(sub_id), tin)
        before = it.get("customer_confirmed_at")
        milestone.maybe_confirm(it, snap)
        row = intake.by_host(sub_id)
        if row and row.get("customer_confirmed_at") and not before:
            K.audit(sub_id, "system", "customer_confirmed", "official customer milestone reached")

    @app.post("/api/f/{token}/invoice/skip")
    async def skip_first_invoice(request: Request, token: str):
        """Customer chose not to pay the first invoice now (forgoes the early-pay discount). The team sends the invoice later."""
        H.limit(request, "wizard")
        row = H.sub_by_token(request, token)
        from cred_app import intake, milestone
        it = intake.by_host(row["id"])
        if not it:
            raise HTTPException(404, "This form has no first-payment step.")
        milestone.mark_payment_skipped(it)
        K.audit(row["id"], "customer", "invoice_skipped", "skip payment for now")
        _stamp_milestone(row["id"], request)
        return H.public_state(H.row(row["id"]), request)

    @app.post("/api/f/{token}/milestone/acknowledge")
    async def acknowledge_milestone(request: Request, token: str):
        """Called when the customer continues from the first-payment step (paid, skipped, or nothing due)."""
        H.limit(request, "wizard")
        row = H.sub_by_token(request, token)
        _stamp_milestone(row["id"], request)
        return H.public_state(H.row(row["id"]), request)

    @app.post("/api/f/{token}/pay-in-full/checkout")

    def pay_in_full(request: Request, token: str):
        """Stripe Checkout for the whole one-time balance at the quick-pay discount (until the deadline)."""
        H.limit(request, "wizard")
        row = H.sub_by_token(request, token)
        pp = K.payments_public(row["id"])
        if not pp or not pp.get("items"):
            raise HTTPException(404, "No invoice yet.")
        qp = K.quick_pay(row["id"])
        if not qp or qp.get("used"):
            raise HTTPException(409, "Your one-time balance is already paid. Thank you!" if qp and qp.get("used") else "No pay-in-full discount for this agreement.")
        if not qp["available"]:
            raise HTTPException(409, "The pay-in-full discount window has closed. You can still pay on the regular schedule.")
        if not billing.stripe_enabled():
            raise HTTPException(503, "Online payment is coming soon. Your Continuant Healthcare Solutions team will send payment instructions.")
        rows = [p for p in K.payments_rows(row["id"]) if p["id"] in qp["payment_ids"]]
        ok, cancel = pay_urls(request)
        try:
            cs = billing.checkout_pay_in_full(rows, qp, H.practice(row), H.email(row), ok, cancel, row["id"], K.app, K.project_label)
        except billing.StripeError as exc:
            K.audit(row["id"], "customer", "checkout_failed", str(exc)[:120])
            raise HTTPException(502, "We couldn't open the payment page right now. Please try again in a few minutes.")
        K.billing_upsert(row["id"], quick_pay_session=cs.get("id"), quick_pay_deadline=qp["deadline"])
        K.audit(row["id"], "customer", "checkout_started", "pay in full (quick-pay)")
        return {"url": cs.get("url")}

    @app.post("/api/f/{token}/payments/{pay_id}/checkout")
    def pay_checkout(request: Request, token: str, pay_id: int):
        """Stripe Checkout for one installment (opened in a new tab). The private form token is never sent to Stripe."""
        H.limit(request, "wizard")
        row = H.sub_by_token(request, token)
        pp = K.payments_public(row["id"])
        if not pp or not pp.get("items"):
            raise HTTPException(404, "No invoice yet.")
        p = next((x for x in K.payments_rows(row["id"]) if x["id"] == pay_id), None)
        if not p:
            raise HTTPException(404, "Invoice not found.")
        if p["status"] in ("paid", "active"):
            raise HTTPException(409, "This invoice is already paid. Thank you!")
        if p["kind"] == "maintenance" and p["status"] != "due":
            raise HTTPException(409, "Monthly maintenance starts when your initial project is complete.")
        if not billing.stripe_enabled():
            raise HTTPException(503, "Online payment is coming soon. Your Continuant Healthcare Solutions team will send payment instructions.")
        ok, cancel = pay_urls(request)
        bill = K.bill(row["id"])
        try:
            if p["kind"] == "maintenance":
                cs = billing.checkout_subscription(p, H.practice(row), H.email(row), ok, cancel, row["id"], bill.get("stripe_customer_id"), app=K.app)
            else:
                cs = billing.checkout_one_time(p, H.practice(row), H.email(row), ok, cancel, row["id"], app=K.app)
        except billing.StripeError as exc:
            K.audit(row["id"], "customer", "checkout_failed", str(exc)[:120])
            raise HTTPException(502, "We couldn't open the payment page right now. Please try again in a few minutes.")
        K.db.execute(f"UPDATE {K.t('payments')} SET stripe_session_id = ?, updated_at = ? WHERE id = ?", (cs.get("id"), K.iso(K.now()), p["id"]))
        K.audit(row["id"], "customer", "checkout_started", f"payment {p['id']}")
        return {"url": cs.get("url")}

    @app.get("/pay/return")
    def pay_return(request: Request, session_id: str = "", cancelled: str = ""):
        """Where Stripe Checkout sends the customer back. Confirms the session with Stripe server-side. Shows no form data."""
        H.limit(request, "page")
        msg, ok = "Payment cancelled. Nothing was charged. You can close this tab and return to your form.", False
        if session_id and re.fullmatch(r"cs_(test|live)_[A-Za-z0-9]{10,200}", session_id) and billing.stripe_enabled():
            try:
                cs = billing.stripe_call("GET", f"/checkout/sessions/{session_id}")
                ok = route_session(cs, "checkout_return")
                msg = ("Thank you! Your payment was received. You can close this tab and return to your form."
                       if ok else "We're confirming your payment with the bank. You can close this tab; your form will update shortly.")
            except billing.StripeError:
                msg = "We're confirming your payment. You can close this tab; your form will update shortly."
        elif not cancelled:
            msg = "You can close this tab and return to your form."
        return HTMLResponse(f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>Payment · Continuant Healthcare Solutions</title><link rel="stylesheet" href="{H.mount}/static/base.css"><link rel="stylesheet" href="{H.mount}/static/app.css"><link rel="icon" type="image/svg+xml" href="/suite-static/brand/favicon.svg"><link rel="stylesheet" href="/suite-static/brand/brand.css"></head>
<body><main><div class="card center"><div class="emoji">{'✅' if ok else '💳'}</div><h1>{'Payment received' if ok else 'Payment'}</h1><p class="lead">{msg}</p>
<p class="hint">Continuant Healthcare Solutions · {H.title}</p></div></main></body></html>""")

    @app.post("/api/stripe/webhook")
    async def stripe_webhook(request: Request):
        """Stripe webhook (signature-verified with STRIPE_WEBHOOK_SECRET). Routes by metadata.app, so either
        /cred/api/stripe/webhook or /rcm/api/stripe/webhook can be registered in Stripe (one is enough)."""
        H.limit(request, "sync")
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
        eid, typ = _s(ev.get("id"), 80), _s(ev.get("type"), 80)
        if eid and K.db.one(f"SELECT 1 AS x FROM {K.t('stripe_events')} WHERE event_id = ?", (eid,)):
            return {"received": True, "duplicate": True}
        obj = ((ev.get("data") or {}).get("object") or {})
        handled = False
        if typ in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
            handled = route_session(obj, "webhook")
        elif typ in ("customer.subscription.deleted", "customer.subscription.updated"):
            md = obj.get("metadata") or {}
            k = REGISTRY.get(md.get("app"))
            if k and str(md.get("payment_id") or "").isdigit():
                st = obj.get("status")
                new = "cancelled" if typ.endswith("deleted") or st in ("canceled", "incomplete_expired") else "active" if st in ("active", "trialing", "past_due") else None
                if new:
                    k.db.execute(f"UPDATE {k.t('payments')} SET status = ?, stripe_subscription_id = ?, note = ?, updated_at = ? WHERE id = ? AND kind = 'maintenance'",
                                 (new, obj.get("id"), f"Stripe subscription {st}", k.iso(k.now()), int(md["payment_id"])))
                    handled = True
        elif typ in ("invoice.paid", "invoice.payment_succeeded", "invoice.payment_failed", "invoice.voided"):
            md = obj.get("metadata") or {}
            if typ in ("invoice.paid", "invoice.payment_succeeded") and md.get("kind") in ("first_payment", "quick_pay_full"):
                k = REGISTRY.get(md.get("app"))
                handled = bool(k and k.invoice_paid(obj, "webhook"))
            sub_id = obj.get("subscription") if isinstance(obj.get("subscription"), str) else None
            if sub_id and typ in ("invoice.paid", "invoice.payment_failed"):
                for k in REGISTRY.values():
                    p = k.db.one(f"SELECT id, submission_id FROM {k.t('payments')} WHERE stripe_subscription_id = ?", (sub_id,))
                    if p:
                        note = (f"Last monthly invoice paid {k.today().isoformat()}" if typ == "invoice.paid"
                                else f"Monthly invoice payment failed {k.today().isoformat()}")
                        k.db.execute(f"UPDATE {k.t('payments')} SET note = ?, updated_at = ? WHERE id = ?", (note, k.iso(k.now()), p["id"]))
                        k.audit(p["submission_id"], "stripe", typ.replace(".", "_"))
                        handled = True
        if eid:
            K.db.execute(f"INSERT OR IGNORE INTO {K.t('stripe_events')} (event_id, type, received_at) VALUES (?,?,?)", (eid, typ, K.iso(K.now())))
        return {"received": True, "handled": handled}

    # ---------------------------------------------------------------- sync (bearer token)
    @app.post("/api/sync/deal-recap")
    async def sync_deal_recap(request: Request):
        """Box pushes the signed Qwilr proposal recap for a provisioned deal. Idempotent.
        Body: {deal_id, hubspot_deal_id?, publish?, billing_home?: 'cred'|'rcm', recap: {...}}"""
        H.require_sync(request)
        b = await H.json(request)
        deal_id = b.get("deal_id") if isinstance(b.get("deal_id"), int) else None
        hs_id = str(b.get("hubspot_deal_id") or "").strip()
        hs_id = hs_id if re.fullmatch(r"\d{3,20}", hs_id) else ""
        sid = H.sub_for_deal(deal_id, hs_id)
        if not sid:
            raise HTTPException(404, "not provisioned")
        return K.apply_recap(sid, b, deal_id, hs_id, H.on_published)

    @app.get("/api/sync/payments")
    def sync_payments(request: Request, deal_id: int):
        H.require_sync(request)
        sid = H.sub_for_deal(deal_id, "")
        if not sid:
            raise HTTPException(404, "not provisioned")
        return K.sync_payments(sid, deal_id)

    # ---------------------------------------------------------------- admin
    @app.get("/api/admin/submissions/{sub_id}/billing")
    def admin_billing(request: Request, sub_id: int):
        H.require_admin(request)
        H.sub(sub_id)
        return K.billing_admin(sub_id)

    @app.post("/api/admin/submissions/{sub_id}/recap/publish")
    async def admin_recap_publish(request: Request, sub_id: int):
        H.require_admin(request)
        H.sub(sub_id)
        b = await H.json(request)
        if not K.recap_row(sub_id):
            raise HTTPException(404, "No Qwilr recap pushed for this form yet.")
        v = 1 if b.get("published") in (True, 1, "1") else 0
        K.db.execute(f"UPDATE {K.t('deal_recap')} SET published = ? WHERE submission_id = ?", (v, sub_id))
        K.audit(sub_id, "admin", "recap_published" if v else "recap_unpublished")
        return K.billing_admin(sub_id)

    @app.post("/api/admin/submissions/{sub_id}/schedule/rebuild")
    def admin_schedule_rebuild(request: Request, sub_id: int):
        H.require_admin(request)
        H.sub(sub_id)
        res = K.rebuild_schedule(sub_id, force=True)
        return dict(K.billing_admin(sub_id), result=res)

    @app.post("/api/admin/payments/{pay_id}/mark-paid")
    async def admin_mark_paid(request: Request, pay_id: int):
        """Records an offline payment (check / ACH outside Stripe)."""
        H.require_admin(request)
        T = K.t("payments")
        p = K.db.one(f"SELECT * FROM {T} WHERE id = ?", (pay_id,))
        if not p:
            raise HTTPException(404, "Not found.")
        b = await H.json(request)
        undo = b.get("undo") in (True, 1, "1")
        t = K.iso(K.now())
        if undo:
            if p["paid_via"] not in ("offline", None):
                raise HTTPException(409, "Only offline payments can be undone here; refund Stripe payments in Stripe.")
            K.db.execute(f"UPDATE {T} SET status = CASE WHEN kind = 'maintenance' THEN 'waiting' ELSE 'scheduled' END, paid_at = NULL, paid_via = NULL, "
                         "paid_cents = NULL, paid_option = NULL, note = NULL, updated_at = ? WHERE id = ?", (t, pay_id))
            if p.get("paid_option") == "quick_pay_full":
                left = K.db.one(f"SELECT COUNT(*) AS n FROM {T} WHERE submission_id = ? AND paid_option = 'quick_pay_full'", (p["submission_id"],))
                if not left["n"]:
                    K.billing_upsert(p["submission_id"], payment_option=None, payment_option_at=None, quick_pay_cents=None, quick_pay_paid_at=None)
        else:
            K.db.execute(f"UPDATE {T} SET status = ?, paid_at = ?, paid_via = 'offline', paid_cents = ?, paid_option = ?, note = ?, updated_at = ? WHERE id = ?",
                         ("active" if p["kind"] == "maintenance" else "paid", t, p["amount_cents"], None if p["kind"] == "maintenance" else "standard",
                          _s(b.get("note"), 200) or None, t, pay_id))
            if p["kind"] == "one_time" and not K.bill(p["submission_id"]).get("payment_option"):
                K.billing_upsert(p["submission_id"], payment_option="standard", payment_option_at=t)
        K.audit(p["submission_id"], "admin", "payment_unmarked" if undo else "payment_marked_paid", f"payment {pay_id}")
        return K.billing_admin(p["submission_id"])

    @app.post("/api/admin/submissions/{sub_id}/quick-pay/mark-paid")
    async def admin_quick_pay_paid(request: Request, sub_id: int):
        """Records an offline pay-in-full at the quick-pay discount (marks every unpaid one-time installment paid)."""
        H.require_admin(request)
        H.sub(sub_id)
        b = await H.json(request)
        qp = K.quick_pay(sub_id)
        if not qp or qp.get("used"):
            raise HTTPException(409, "No quick-pay offer to record for this form.")
        if not qp["available"] and not b.get("override_deadline"):
            raise HTTPException(409, f"The quick-pay deadline ({qp['deadline']}) has passed or a scheduled payment was already made.")
        rows = [p for p in K.payments_rows(sub_id) if p["id"] in qp["payment_ids"]]
        K.session_paid({"id": None, "payment_status": "paid", "amount_total": qp["discounted_cents"], "metadata": {
            "app": K.app, "submission_id": sub_id, "kind": "pay_in_full", "payment_ids": ",".join(str(r["id"]) for r in rows),
            "expected_cents": qp["discounted_cents"], "percent": f"{qp['percent']:g}"}}, "offline")
        K.audit(sub_id, "admin", "quick_pay_recorded_offline", _s(b.get("note"), 120))
        return K.billing_admin(sub_id)

    @app.post("/api/admin/submissions/{sub_id}/project-complete")
    async def admin_project_complete(request: Request, sub_id: int):
        """Marks the initial project complete, which starts monthly maintenance (Stripe subscription on the saved card, or a
        'Start monthly plan' Checkout in the customer's form)."""
        H.require_admin(request)
        r = H.sub(sub_id)
        b = await H.json(request)
        undo = b.get("undo") in (True, 1, "1")
        t = K.iso(K.now())
        T = K.t("payments")
        maint = K.db.one(f"SELECT * FROM {T} WHERE submission_id = ? AND kind = 'maintenance' ORDER BY id LIMIT 1", (sub_id,))
        if undo:
            if maint and maint["status"] == "active" and maint["paid_via"] != "offline":
                raise HTTPException(409, "Maintenance is already active in Stripe; cancel the subscription in Stripe first.")
            K.billing_upsert(sub_id, project_completed_at=None, project_completed_by=None)
            if maint:
                K.db.execute(f"UPDATE {T} SET status = 'waiting', due_date = NULL, due_label = ?, paid_at = NULL, paid_via = NULL, updated_at = ? WHERE id = ?",
                             (K.maint_wait, t, maint["id"]))
            K.audit(sub_id, "admin", "project_complete_undone")
            return K.billing_admin(sub_id)
        K.billing_upsert(sub_id, project_completed_at=t, project_completed_by=_s(b.get("by"), 60) or "admin")
        result = "no maintenance in the proposal"
        if maint and maint["status"] in ("waiting", "due"):
            K.db.execute(f"UPDATE {T} SET status = 'due', due_date = ?, due_label = ?, updated_at = ? WHERE id = ?",
                         (K.today().isoformat(), "Starts now: your project is complete", t, maint["id"]))
            result = "maintenance due: customer can start it from the form"
            bill = K.bill(sub_id)
            if billing.stripe_enabled() and bill.get("stripe_customer_id"):
                try:
                    sub = billing.start_subscription(dict(maint), H.practice(r), bill["stripe_customer_id"], bill.get("stripe_payment_method"), sub_id, app=K.app)
                    K.db.execute(f"UPDATE {T} SET status = 'active', stripe_subscription_id = ?, paid_at = ?, paid_via = 'stripe_subscription', "
                                 "note = ?, updated_at = ? WHERE id = ?", (sub.get("id"), t, f"Stripe subscription {sub.get('status')}", t, maint["id"]))
                    result = f"maintenance subscription started ({sub.get('status')})"
                except billing.StripeError as exc:
                    result = f"maintenance due; automatic start failed ({str(exc)[:80]}), customer can start it from the form"
        K.audit(sub_id, "admin", "project_complete", result)
        return dict(K.billing_admin(sub_id), result=result)


def install_lookups(app, H: SimpleNamespace, lookups) -> None:
    """ZIP -> city/state/county, address check (USPS when configured, else US Census) and NPPES NPI lookup / search."""
    import asyncio

    @app.get("/api/f/{token}/zip/{zipcode}")
    async def zip_lookup(request: Request, token: str, zipcode: str):
        H.limit(request, "wizard")
        H.sub_by_token(request, token)
        if not re.fullmatch(r"\d{5}", zipcode or ""):
            raise HTTPException(400, "ZIP must be 5 digits.")
        return await asyncio.to_thread(lookups.zip_lookup, zipcode)

    @app.post("/api/f/{token}/address-verify")
    async def address_verify(request: Request, token: str):
        H.limit(request, "wizard")
        H.sub_by_token(request, token)
        b = await H.json(request)
        st = _s(b.get("state"), 2).upper()
        return await asyncio.to_thread(lookups.verify_address, _s(b.get("street1"), 120), _s(b.get("street2"), 60), _s(b.get("city"), 80),
                                       st if re.fullmatch(r"[A-Z]{2}", st) else "", _s(b.get("zip"), 10))

    @app.get("/api/f/{token}/npi-search")
    async def npi_search(request: Request, token: str, first: str = "", last: str = "", state: str = "", org: str = ""):
        H.limit(request, "wizard")
        H.sub_by_token(request, token)
        return await asyncio.to_thread(lookups.npi_search, first, last, state, org)

    @app.get("/api/f/{token}/npi/{npi}")
    async def npi_detail(request: Request, token: str, npi: str):
        H.limit(request, "wizard")
        H.sub_by_token(request, token)
        if not re.fullmatch(r"\d{10}", npi or ""):
            raise HTTPException(400, "NPI must be 10 digits.")
        return await asyncio.to_thread(lookups.npi_detail, npi)
