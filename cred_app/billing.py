"""Qwilr recap + payment schedule + Stripe (Checkout / Subscriptions) for the Credentialing Kickoff form.

The signed Qwilr proposal is the source of truth. The box pushes a recap per deal (POST /api/sync/deal-recap):
executive summary, goals, start date, provider count, special notes, sold line items and the parsed payment terms.
build_schedule() turns those into installments:
  - one-time fees split by the proposal's payment plan (e.g. 50% upon acceptance + 50% due in 90 days); with no plan,
    100% is due immediately. The first installment is always due immediately.
  - recurring (monthly maintenance) fees start only when the project is marked complete in admin (user rule), even
    when the proposal names a fixed date (e.g. "six months after acceptance"); the discrepancy is recorded as a note.
Stripe is optional: without STRIPE_SECRET_KEY nothing is called and the customer sees "payment setup coming soon".
No Stripe object is created until a customer clicks Pay (Checkout Session) or an admin marks the project complete.
Keys are read from the environment and never logged or returned.
"""
from __future__ import annotations

import calendar
import datetime as dt
import hashlib
import hmac
import os
import re
import time
from typing import Any

import httpx

STRIPE_API = "https://api.stripe.com/v1"


def stripe_secret() -> str:
    return (os.environ.get("STRIPE_SECRET_KEY") or "").strip()


def stripe_publishable() -> str:
    return (os.environ.get("STRIPE_PUBLISHABLE_KEY") or "").strip()


def stripe_webhook_secret() -> str:
    return (os.environ.get("STRIPE_WEBHOOK_SECRET") or "").strip()


def stripe_enabled() -> bool:
    return stripe_secret().startswith(("sk_test_", "sk_live_", "rk_test_", "rk_live_"))


def stripe_mode() -> str:
    k = stripe_secret()
    return "live" if "_live_" in k else "test" if "_test_" in k else "off"


# --------------------------------------------------------------------------- schedule
def _add_months(d: dt.date, n: int) -> dt.date:
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    return dt.date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def due_from_rule(rule: str, anchor: dt.date, today: dt.date) -> tuple[str | None, str]:
    """Returns (ISO due date or None, human label) for a parsed Qwilr due rule."""
    rule = (rule or "").strip().lower()
    m = re.fullmatch(r"days_after(?:_acceptance)?:(\d{1,4})", rule)
    if m:
        n = int(m.group(1))
        return (anchor + dt.timedelta(days=n)).isoformat(), f"Due {n} days after signing"
    m = re.fullmatch(r"months_after(?:_acceptance)?:(\d{1,3})", rule)
    if m:
        n = int(m.group(1))
        return _add_months(anchor, n).isoformat(), f"Due {n} month{'s' if n != 1 else ''} after signing"
    if rule in ("", "upon_acceptance", "upon_signing", "upon_receipt", "immediately", "upfront", "up_front"):
        return today.isoformat(), "Due now"
    return today.isoformat(), "Due now"


def _cents(v: Any) -> int:
    try:
        return int(round(float(v) * 100))
    except (TypeError, ValueError):
        return 0


# --------------------------------------------------------------------------- first payment (customer invoice)
# Recurring / monthly / RCM-percent lines are never part of the first invoice, even when a parser tagged them one-time.
_RECURRING_NAME = re.compile(
    r"per\s+(?:provider\s+)?(?:per\s+)?month|/\s*month|per\s+month|monthly\s+(?:billing|collections|fee|fees|maintenance|package|rcm)|"
    r"%\s*of\s+(?:total\s+)?(?:monthly\s+)?collections|whichever\s+is\s+greater|rcm\s+minimum|minimum\s+of\s*\$",
    re.I)
_SETUP_NAME = re.compile(
    r"implementation|setup|onboarding|audit|contracting|credentialing audit|project fee|professional services|"
    r"contract analysis|negotiation|flat fee|one[\s-]*time",
    re.I)
_DUE_SIGNATURE = re.compile(
    r"(audit|setup|implementation|project|one[\s-]*time|credentialing)\s+(?:charges?|fees?|payment)?[^.]{0,60}"
    r"due upon (?:signature|signing|acceptance)",
    re.I)
_DUE_SIGNATURE_SHORT = re.compile(r"due upon (?:signature|signing)", re.I)


def classify_line(item: dict) -> str:
    """'setup' (one-time project/implementation), 'recurring' (monthly / % of collections), 'zero', or 'unknown'."""
    if not isinstance(item, dict):
        return "unknown"
    try:
        qty = float(item.get("qty") or 0)
    except (TypeError, ValueError):
        qty = 0
    total = _cents(item.get("line_total") if item.get("line_total") is not None else
                   (float(item.get("qty") or 0) * float(item.get("unit_price") or 0) if item.get("unit_price") is not None else 0))
    name = str(item.get("name") or "").strip()
    if qty <= 0:
        return "zero"
    billing = str(item.get("billing_type") or item.get("billing") or "").lower()
    freq = str(item.get("billing_frequency") or "").lower()
    if billing.startswith(("recurring", "monthly")) or freq in ("monthly", "month", "recurring"):
        return "recurring" if (total > 0 or _RECURRING_NAME.search(name)) else "zero"
    if _RECURRING_NAME.search(name):
        return "recurring"
    if total <= 0:
        return "zero"
    if _SETUP_NAME.search(name) or billing.startswith("one"):
        return "setup"
    return "unknown"


def line_amount_cents(item: dict) -> int:
    if item.get("line_total") is not None:
        return _cents(item["line_total"])
    try:
        return _cents(float(item.get("qty") or 0) * float(item.get("unit_price") or 0))
    except (TypeError, ValueError):
        return 0


def classify_lines(items: list) -> dict:
    """Splits qty>0 Qwilr lines into setup vs recurring. Flags ambiguous / mis-tagged lines."""
    setup, recurring, zero, unknown, flags = [], [], [], [], []
    for x in items or []:
        if not isinstance(x, dict):
            continue
        kind = classify_line(x)
        row = dict(x)
        row["_cents"] = line_amount_cents(x)
        row["_class"] = kind
        if kind == "setup":
            setup.append(row)
        elif kind == "recurring":
            recurring.append(row)
            billing = str(x.get("billing_type") or x.get("billing") or "").lower()
            if not billing.startswith(("recurring", "monthly")):
                flags.append(f"Reclassified as monthly (name says per-month / collections), though it was stored as one-time: {str(x.get('name') or '')[:160]}")
        elif kind == "zero":
            if (x.get("qty") or 0) and str(x.get("name") or "").strip():
                zero.append(row)
        else:
            if row["_cents"] > 0:
                unknown.append(row)
                flags.append(f"Could not classify this line as setup vs monthly; left out of the first invoice: {str(x.get('name') or '')[:160]}")
    return {"setup": setup, "recurring": recurring, "zero": zero, "unknown": unknown, "flags": flags}



_PAYER_NUM = re.compile(r"(?:up\s+to\s+)?(\d{1,3})\s+payers?\b", re.I)
_ADDON_PAYER = re.compile(
    r"\badditional\s+(?:\d{1,3}\s+)?payers?\b|\bextra\s+(?:\d{1,3}\s+)?payers?\b|"
    r"\badded?\s+(?:\d{1,3}\s+)?payers?\b|\bpayers?\s+add(?:-?on)?s?\b|\badd(?:itional)?[- ]payers?\b",
    re.I)
_ADDON_COUNT = re.compile(
    r"(?P<a>\d{1,3})\s+(?:additional|extra|added?)\s+payers?"
    r"|(?:additional|extra|added?)\s+(?P<b>\d{1,3})\s+payers?",
    re.I)
_ADDON_PROVIDER = re.compile(r"\badditional\s+providers?\b", re.I)


def _addon_payer_n(name: str, qty: float, payer_num) -> int | None:
    m = _ADDON_COUNT.search(name)
    if m:
        n = int(m.group("a") or m.group("b"))
        return n if 0 < n < 500 else None
    if payer_num:
        n = int(payer_num.group(1))
        return n if 0 < n < 500 else None
    if qty == int(qty) and 0 < qty < 500:
        return int(qty)
    return None


def purchased_payer_count(items: list) -> dict:
    """Purchased payer cap from qty>0 Qwilr line names (never guessed).

    Package lines such as "New Practice Contracting up to 15 payers" or "5 payers" set the cap.
    Additional-payer lines add to it. Additional-provider lines that only repeat the same package
    size are not added. Conflicting package sizes, or no usable line, leave count unset and set a flag.
    """
    packages, addons = [], []
    for x in items or []:
        if not isinstance(x, dict):
            continue
        try:
            qty = float(x.get("qty") or 0)
        except (TypeError, ValueError):
            qty = 0
        if qty <= 0:
            continue
        name = str(x.get("name") or "").strip()
        if not name:
            continue
        m = _PAYER_NUM.search(name)
        if _ADDON_PAYER.search(name) and not _ADDON_PROVIDER.search(name):
            n = _addon_payer_n(name, qty, m)
            if n:
                addons.append({"name": name, "qty": qty, "payers": n, "role": "addon"})
            continue
        if m:
            n = int(m.group(1))
            if 0 < n < 500:
                packages.append({"name": name, "qty": qty, "payers": n, "role": "package"})
    lines = packages + addons
    if not lines:
        return {"count": None, "lines": [], "source": None,
                "flag": "Purchased payer count could not be determined from the signed Qwilr line items."}
    sizes = {p["payers"] for p in packages}
    if len(sizes) > 1:
        shown = "; ".join(f"{p['name']} ({p['payers']})" for p in packages)
        return {"count": None, "lines": lines, "source": "qwilr_lines",
                "flag": f"Conflicting payer counts on Qwilr line items: {shown}. The form header was left unchanged."}
    base = sizes.pop() if sizes else 0
    total = base + sum(a["payers"] for a in addons)
    if total <= 0 or total >= 500:
        return {"count": None, "lines": lines, "source": "qwilr_lines",
                "flag": "Purchased payer count could not be determined from the signed Qwilr line items."}
    return {"count": total, "lines": lines, "source": "qwilr_lines", "flag": None}


def setup_totals(recap: dict) -> dict:
    """Setup (one-time project) and recurring cents from qty>0 line items, falling back to stored totals when there are no lines."""
    items = recap.get("line_items") if isinstance(recap.get("line_items"), list) else []
    classified = classify_lines(items)
    flags = list(classified["flags"])
    setup_cents = sum(x["_cents"] for x in classified["setup"])
    monthly_cents = sum(x["_cents"] for x in classified["recurring"])
    stored_one = _cents(recap.get("one_time_total")) if recap.get("one_time_total") is not None else None
    stored_mo = _cents(recap.get("recurring_monthly")) if recap.get("recurring_monthly") is not None else None
    if classified["setup"] or classified["recurring"] or classified["unknown"]:
        if stored_one is not None and stored_one != setup_cents:
            flags.append(f"Stored one-time total {stored_one / 100:.2f} differs from classified setup {setup_cents / 100:.2f}; using the classified setup lines.")
        if stored_mo is not None and monthly_cents and stored_mo != monthly_cents:
            flags.append(f"Stored monthly total {stored_mo / 100:.2f} differs from classified monthly {monthly_cents / 100:.2f}; monthly is not invoiced on this page.")
    elif stored_one is not None or stored_mo is not None:
        setup_cents = stored_one or 0
        monthly_cents = stored_mo or 0
        if not items:
            flags.append("No qty>0 line items on the recap; first payment uses the stored one-time total.")
    return {"setup_cents": setup_cents, "monthly_cents": monthly_cents, "classified": classified, "flags": flags}


def _terms_blob(terms: dict, recap: dict | None = None) -> str:
    bits = []
    for it in (terms or {}).get("items") or []:
        if isinstance(it, dict) and it.get("text"):
            bits.append(str(it["text"]))
    for t in (recap or {}).get("terms_text") or []:
        bits.append(str(t))
    if recap and recap.get("payment_terms_raw"):
        bits.append(str(recap["payment_terms_raw"]))
    return "\n".join(bits)


def _first_deposit(terms: dict) -> tuple[float | None, str, dict | None]:
    """Returns (percent or None, reason, payment_plan item). None percent means no explicit plan."""
    items = [x for x in (terms or {}).get("items") or [] if isinstance(x, dict)]
    plan = next((x for x in items if x.get("kind") == "payment_plan" and isinstance(x.get("deposits"), list) and x["deposits"]), None)
    if plan:
        try:
            pct = float((plan["deposits"][0] or {}).get("percent"))
        except (TypeError, ValueError, IndexError):
            pct = 0
        if 0 < pct <= 100:
            return pct, "payment_plan", plan
    return None, "none", None


def first_payment(recap: dict, today: dt.date | None = None, raw_terms: str = "", anchor: dt.date | None = None) -> dict:
    """Customer-facing first invoice: setup / initial installment only. Never includes monthly maintenance or RCM minimums.

    The signed Qwilr proposal (qty>0 line items + parsed payment terms) is the source of truth.
    A 50/50 plan invoices the upfront half only; 'due upon signature/receipt' for a setup fee invoices that fee in full.
    Ambiguous terms (for example a 25-30% MSA deposit range with no proposal plan) are flagged and not guessed.
    """
    recap = recap or {}
    today = today or dt.date.today()
    terms = recap.get("payment_terms") if isinstance(recap.get("payment_terms"), dict) else {}
    if raw_terms and not recap.get("payment_terms_raw"):
        recap = dict(recap, payment_terms_raw=raw_terms)
    totals = setup_totals(recap)
    flags = list(totals["flags"])
    setup = totals["classified"]["setup"]
    setup_cents = totals["setup_cents"]
    blob = _terms_blob(terms, recap)
    pct, plan_src, plan = _first_deposit(terms)
    due_upon_signature = bool(_DUE_SIGNATURE.search(blob) or (setup_cents and _DUE_SIGNATURE_SHORT.search(blob) and "audit" in blob.lower()))
    deposit = next((x for x in (terms.get("items") or []) if isinstance(x, dict) and x.get("kind") == "deposit"
                    and x.get("percent_min") and x.get("percent_max") and x.get("percent_min") != x.get("percent_max")), None)
    ambiguous = False
    reason = ""
    if setup_cents <= 0:
        first_cents, reason = 0, "no_setup_due"
        pct_used = 0.0
        # no first invoice; monthly-only agreements are valid and must not invent a fee
    elif due_upon_signature:
        first_cents, pct_used, reason = setup_cents, 100.0, "due_upon_signature"
    elif plan_src == "payment_plan" and pct is not None:
        first_cents, pct_used, reason = int(round(setup_cents * pct / 100)), pct, "payment_plan"
        if abs(pct - 100) < 0.05:
            first_cents, pct_used = setup_cents, 100.0
    elif deposit and not due_upon_signature:
        # MSA "25-30% upon engagement" is a range, not a number we can invoice
        first_cents, pct_used, reason = 0, 0.0, "ambiguous_deposit_range"
        ambiguous = True
        flags.append("Payment terms only name a 25–30% deposit range (MSA default), with no proposal-specific plan or "
                     "'due upon signature' clause. First-payment amount was not guessed.")
    elif any(x.get("kind") == "due_timing" and x.get("due") in ("upon_receipt", "upon_acceptance", "upon_signing") for x in (terms.get("items") or []) if isinstance(x, dict)):
        first_cents, pct_used, reason = setup_cents, 100.0, "due_upon_receipt"
    elif not terms.get("items") and not blob.strip():
        first_cents, pct_used, reason = 0, 0.0, "missing_terms"
        ambiguous = True
        flags.append("No Qwilr payment terms are stored for this deal; first-payment due date/amount was not guessed.")
    else:
        # Default from MSA: invoices are due upon receipt → the full setup fee is the first invoice.
        first_cents, pct_used, reason = setup_cents, 100.0, "due_upon_receipt_default"
        flags.append("No proposal-specific payment plan; first invoice is the full setup fee (invoices are due upon receipt).")

    # Itemize: each setup line is shown at the same percent as the first installment; last line absorbs rounding.
    lines = []
    if setup and first_cents > 0:
        left = first_cents
        n = len(setup)
        for i, x in enumerate(setup):
            due = left if i == n - 1 else int(round(x["_cents"] * (pct_used / 100 if pct_used else 0)))
            left -= due
            qty = x.get("qty")
            unit = x.get("unit_price")
            lines.append({
                "name": str(x.get("name") or "Setup").strip()[:200],
                "qty": qty, "unit_price_cents": _cents(unit) if unit is not None else None,
                "line_total_cents": x["_cents"], "due_cents": due,
                "note": (f"{pct_used:g}% due now" if pct_used and pct_used < 100 else "Due now"),
            })
    elif not setup and first_cents > 0:
        lines.append({"name": "Initial project / setup fee", "qty": 1, "unit_price_cents": first_cents,
                      "line_total_cents": setup_cents, "due_cents": first_cents, "note": "Due now"})

    terms_out = first_payment_terms(terms, recap, reason, pct_used if setup_cents else 0) if first_cents > 0 and not ambiguous else []
    qp = None
    if setup_cents > 0 and not ambiguous:
        # accepted_at else start_date else today, matching quick_pay_offer's caller
        if anchor is None:
            acc = recap.get("accepted_at") or recap.get("start_date")
            try:
                anchor = dt.date.fromisoformat(str(acc)[:10]) if acc else today
            except ValueError:
                anchor = today
        qp = quick_pay_offer(terms, setup_cents, anchor, today)

    return {
        "setup_cents": setup_cents,
        "first_cents": first_cents,
        "percent": pct_used if setup_cents else 0,
        "reason": reason,
        "ambiguous": ambiguous,
        "available": first_cents > 0 and not ambiguous,
        "lines": lines,
        "terms": terms_out,
        "flags": flags,
        "quick_pay": qp,
        "monthly_cents": totals["monthly_cents"],  # never shown to the customer; kept for admin / tests
    }


def first_payment_terms(terms: dict, recap: dict, reason: str, percent: float) -> list[str]:
    """Only the payment-term bullets that apply to this first invoice (no monthly / RCM / late-fee / future-start)."""
    out: list[str] = []
    blob = _terms_blob(terms, recap)
    m = _DUE_SIGNATURE.search(blob)
    if m:
        sent = re.search(r"([^\n.]*" + re.escape(m.group(0)[:40]) + r"[^\n.]*\.?)", blob)
        out.append(re.sub(r"^\s*[-•]\s*", "", (sent.group(1) if sent else m.group(0)).strip()))
    for it in (terms.get("items") or []):
        if not isinstance(it, dict):
            continue
        t = re.sub(r"^\s*[-•]\s*", "", str(it.get("text") or "")).strip()
        k = it.get("kind")
        if k == "payment_plan" and t and reason == "payment_plan":
            out.append(t)
        elif k == "due_timing" and t and "upon receipt" in t.lower():
            out.append(t)
        elif k in ("discount", "quick_pay") and t and re.search(r"quick[\s-]*pay", t, re.I):
            out.append(t)
    seen, res = set(), []
    for t in out:
        key = t.lower()
        if key not in seen:
            seen.add(key)
            res.append(t[:400])
    return res[:6]


def build_schedule(recap: dict, anchor: dt.date, today: dt.date, project_label: str = "Initial credentialing project",
                   maint_label: str = "Monthly credentialing maintenance",
                   maint_wait: str = "Starts when your credentialing project is complete") -> tuple[list[dict], list[str]]:
    """Installments from the Qwilr recap. Returns (rows, notes). Amounts are integer cents."""
    notes: list[str] = []
    totals = setup_totals(recap)
    one_time = totals["setup_cents"]
    monthly = totals["monthly_cents"]
    notes.extend(totals["flags"])
    terms = recap.get("payment_terms") if isinstance(recap.get("payment_terms"), dict) else {}
    items = [x for x in (terms.get("items") or []) if isinstance(x, dict)]
    plan = next((x for x in items if x.get("kind") == "payment_plan" and isinstance(x.get("deposits"), list) and x["deposits"]), None)
    rows: list[dict] = []
    if one_time > 0:
        deps = []
        if plan:
            for d in plan["deposits"][:12]:
                try:
                    pct = float(d.get("percent"))
                except (TypeError, ValueError):
                    continue
                if 0 < pct <= 100:
                    deps.append((pct, str(d.get("due") or "")))
            if abs(sum(p for p, _ in deps) - 100) > 0.5:
                notes.append(f"Payment plan percentages add up to {sum(p for p, _ in deps):g}%, not 100%; the schedule uses 100% due now. Please review.")
                deps = []
        if not deps:
            deps = [(100.0, "upon_acceptance")]
            if not plan:
                notes.append("No payment plan found in the proposal: the full one-time amount is due now (MSA: invoices are due upon receipt).")
        n = len(deps)
        left = one_time
        for i, (pct, rule) in enumerate(deps):
            amt = left if i == n - 1 else int(round(one_time * pct / 100))
            left -= amt
            due, label = due_from_rule(rule, anchor, today)
            if i == 0:
                due, label = today.isoformat(), "Due now"           # user rule: first payment is due immediately
            elif due and due < today.isoformat():
                due = today.isoformat()
            title = project_label + (f": payment {i + 1} of {n} ({pct:g}%)" if n > 1 else "")
            rows.append({"seq": i + 1, "kind": "one_time", "label": title, "amount_cents": amt, "due_rule": rule or "upon_acceptance",
                         "due_date": due, "due_label": label, "status": "due" if i == 0 else "scheduled"})
    if monthly > 0:
        start_rule = next((x for x in items if x.get("kind") == "billing_start" and (x.get("applies_to") in (None, "", "recurring"))), None)
        if start_rule and start_rule.get("due") and "complet" not in str(start_rule.get("due")):
            notes.append(f"The proposal says: \"{str(start_rule.get('text') or start_rule.get('due'))[:200]}\". Per Continuant Healthcare Solutions policy, monthly maintenance "
                         "starts only when the initial project is marked complete, so the schedule uses project completion instead.")
        rows.append({"seq": len(rows) + 1, "kind": "maintenance", "label": maint_label, "amount_cents": monthly,
                     "due_rule": "on_project_complete", "due_date": None, "due_label": maint_wait,
                     "status": "waiting"})
    if not rows:
        notes.append("No priced line items found in the proposal.")
    return rows, notes


# --------------------------------------------------------------------------- quick-pay discount (MSA)
def _nth_weekday(y: int, m: int, wd: int, n: int) -> dt.date:
    """n-th weekday (0=Mon) of a month; n = -1 for the last one."""
    if n > 0:
        d = dt.date(y, m, 1)
        d += dt.timedelta(days=(wd - d.weekday()) % 7)
        return d + dt.timedelta(weeks=n - 1)
    d = dt.date(y, m, calendar.monthrange(y, m)[1])
    return d - dt.timedelta(days=(d.weekday() - wd) % 7)


def _observed(d: dt.date) -> dt.date:
    return d - dt.timedelta(days=1) if d.weekday() == 5 else d + dt.timedelta(days=1) if d.weekday() == 6 else d


def federal_holidays(y: int) -> set[dt.date]:
    """US federal holidays (observed dates) for any year."""
    fixed = [dt.date(y, 1, 1), dt.date(y, 6, 19), dt.date(y, 7, 4), dt.date(y, 11, 11), dt.date(y, 12, 25)]
    out = {_observed(d) for d in fixed}
    nxt = dt.date(y + 1, 1, 1)
    if nxt.weekday() == 5:                       # New Year's Day on a Saturday is observed on Dec 31
        out.add(dt.date(y, 12, 31))
    out |= {_nth_weekday(y, 1, 0, 3), _nth_weekday(y, 2, 0, 3), _nth_weekday(y, 5, 0, -1), _nth_weekday(y, 9, 0, 1),
            _nth_weekday(y, 10, 0, 2), _nth_weekday(y, 11, 3, 4)}
    return out


def is_business_day(d: dt.date) -> bool:
    return d.weekday() < 5 and d not in federal_holidays(d.year)


def add_business_days(d: dt.date, n: int) -> dt.date:
    """The n-th business day after d (weekends and US federal holidays skipped). d itself is never counted."""
    while n > 0:
        d += dt.timedelta(days=1)
        if is_business_day(d):
            n -= 1
    return d


_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
          "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20, "thirty": 30}


def quick_pay_terms(terms: dict) -> dict | None:
    """Reads the quick-pay discount from the parsed Qwilr / MSA terms, e.g. "Quick Pay Discount: Upfront payment of the full
    annual or project fee within ten (10) business days qualifies for up to a 5% discount" -> {percent: 5, business_days: 10}.
    "up to N%" is applied as N% (CHS policy). Defaults: 5% / 10 business days when the clause names no number."""
    items = [x for x in ((terms or {}).get("items") or []) if isinstance(x, dict)]
    for it in items:
        t = str(it.get("text") or "")
        if not (it.get("kind") in ("discount", "quick_pay") or re.search(r"quick[\s-]*pay", t, re.I)):
            continue
        if not re.search(r"quick[\s-]*pay|early[\s-]*pay|prompt[\s-]*pay|upfront|up front|in full", t, re.I):
            continue
        pct = it.get("percent") if isinstance(it.get("percent"), (int, float)) else None
        if pct is None:
            m = re.search(r"(\d{1,2}(?:\.\d+)?)\s*%", t)
            pct = float(m.group(1)) if m else 5.0
        days = it.get("business_days") if isinstance(it.get("business_days"), int) else None
        if days is None:
            m = re.search(r"\((\d{1,2})\)\s*business\s+days", t, re.I) or re.search(r"(\d{1,2})\s*business\s+days", t, re.I)
            if m:
                days = int(m.group(1))
            else:
                m = re.search(r"\b(" + "|".join(_WORDS) + r")\s+business\s+days", t, re.I)
                days = _WORDS[m.group(1).lower()] if m else 10
        if 0 < pct <= 50 and 0 < days <= 60:
            return {"percent": float(pct), "business_days": int(days), "text": t.strip()[:400]}
    return None


def quick_pay_offer(terms: dict, one_time_cents: int, anchor: dt.date, today: dt.date) -> dict | None:
    """Pay-in-full offer for the one-time balance (never the monthly maintenance). None when the terms have no quick-pay clause.
    available is False once the deadline (N business days after signing) has passed."""
    q = quick_pay_terms(terms)
    if not q or one_time_cents <= 0:
        return None
    deadline = add_business_days(anchor, q["business_days"])
    disc = int(round(one_time_cents * (100 - q["percent"]) / 100))
    return {"percent": q["percent"], "business_days": q["business_days"], "anchor": anchor.isoformat(), "deadline": deadline.isoformat(),
            "total_cents": one_time_cents, "discounted_cents": disc, "savings_cents": one_time_cents - disc,
            "available": today <= deadline, "text": q["text"]}


# --------------------------------------------------------------------------- Stripe (form-encoded REST; no SDK)
def _flatten(d: Any, prefix: str = "") -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if isinstance(d, dict):
        for k, v in d.items():
            out += _flatten(v, f"{prefix}[{k}]" if prefix else str(k))
    elif isinstance(d, (list, tuple)):
        for i, v in enumerate(d):
            out += _flatten(v, f"{prefix}[{i}]")
    elif isinstance(d, bool):
        out.append((prefix, "true" if d else "false"))
    elif d is not None:
        out.append((prefix, str(d)))
    return out


class StripeError(Exception):
    pass


def stripe_call(method: str, path: str, data: dict | None = None, idempotency_key: str | None = None) -> dict:
    key = stripe_secret()
    if not stripe_enabled():
        raise StripeError("Stripe is not configured.")
    headers = {"Authorization": f"Bearer {key}", "Stripe-Version": "2024-06-20"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    try:
        with httpx.Client(timeout=20) as c:
            if method == "GET":
                r = c.get(STRIPE_API + path, params=_flatten(data or {}), headers=headers)
            else:
                r = c.request(method, STRIPE_API + path, data=dict(_flatten(data or {})), headers=headers)
    except httpx.HTTPError as exc:
        raise StripeError(f"Stripe unreachable ({type(exc).__name__})") from None
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code >= 400:
        msg = ((body.get("error") or {}).get("message") or f"HTTP {r.status_code}")[:200]
        raise StripeError(msg)
    return body


def checkout_one_time(pay: dict, practice: str, email: str | None, success_url: str, cancel_url: str, sub_id: int, app: str = "cred") -> dict:
    """Checkout Session (mode=payment) for one installment. The card is saved (setup_future_usage) so the maintenance
    subscription can start on it automatically when the project is complete."""
    data = {"mode": "payment", "success_url": success_url, "cancel_url": cancel_url, "customer_creation": "always",
            "client_reference_id": f"{app}-{sub_id}-{pay['id']}",
            "line_items": [{"quantity": 1, "price_data": {"currency": "usd", "unit_amount": pay["amount_cents"],
                                                          "product_data": {"name": pay["label"][:120], "description": f"Continuant Healthcare Solutions · {practice}"[:300]}}}],
            "payment_intent_data": {"setup_future_usage": "off_session", "description": f"{practice}: {pay['label']}"[:300],
                                    "metadata": {"app": app, "submission_id": sub_id, "payment_id": pay["id"]}},
            "metadata": {"app": app, "submission_id": sub_id, "payment_id": pay["id"], "kind": "one_time"}}
    if email:
        data["customer_email"] = email
    return stripe_call("POST", "/checkout/sessions", data, idempotency_key=f"{app}-co-{sub_id}-{pay['id']}-{int(time.time() // 600)}")


def checkout_subscription(pay: dict, practice: str, email: str | None, success_url: str, cancel_url: str, sub_id: int,
                          customer_id: str | None = None, app: str = "cred") -> dict:
    data = {"mode": "subscription", "success_url": success_url, "cancel_url": cancel_url, "client_reference_id": f"{app}-{sub_id}-{pay['id']}",
            "line_items": [{"quantity": 1, "price_data": {"currency": "usd", "unit_amount": pay["amount_cents"], "recurring": {"interval": "month"},
                                                          "product_data": {"name": pay["label"][:120]}}}],
            "subscription_data": {"description": f"{practice}: {pay['label']}"[:300],
                                  "metadata": {"app": app, "submission_id": sub_id, "payment_id": pay["id"]}},
            "metadata": {"app": app, "submission_id": sub_id, "payment_id": pay["id"], "kind": "maintenance"}}
    if customer_id:
        data["customer"] = customer_id
    elif email:
        data["customer_email"] = email
    return stripe_call("POST", "/checkout/sessions", data, idempotency_key=f"{app}-cs-{sub_id}-{pay['id']}-{int(time.time() // 600)}")


def start_subscription(pay: dict, practice: str, customer_id: str, payment_method: str | None, sub_id: int, app: str = "cred") -> dict:
    """Starts monthly maintenance on the card saved at the first payment (off-session). Subscriptions need a Product id
    for inline price_data, so one Product per form is created here."""
    prod = stripe_call("POST", "/products", {"name": f"Continuant Healthcare Solutions monthly credentialing maintenance · {practice}"[:120],
                                              "metadata": {"app": app, "submission_id": sub_id}}, idempotency_key=f"{app}-prod-{sub_id}-{pay['id']}")
    data = {"customer": customer_id, "items": [{"price_data": {"currency": "usd", "product": prod["id"], "unit_amount": pay["amount_cents"],
                                                                "recurring": {"interval": "month"}}}],
            "description": f"{practice}: {pay['label']}"[:300], "metadata": {"app": app, "submission_id": sub_id, "payment_id": pay["id"]},
            "payment_behavior": "allow_incomplete"}
    if payment_method:
        data["default_payment_method"] = payment_method
    return stripe_call("POST", "/subscriptions", data, idempotency_key=f"{app}-sub-{sub_id}-{pay['id']}")


def checkout_pay_in_full(rows: list[dict], qp: dict, practice: str, email: str | None, success_url: str, cancel_url: str,
                         sub_id: int, app: str = "cred", project_label: str = "Initial project") -> dict:
    """One Checkout Session for the whole one-time balance at the quick-pay discount. The webhook / return page marks
    every listed one-time installment paid. Card saved for the later maintenance subscription, as with single payments."""
    ids = ",".join(str(r["id"]) for r in rows)
    name = f"{project_label}: paid in full ({qp['percent']:g}% quick-pay discount)"
    md = {"app": app, "submission_id": sub_id, "kind": "pay_in_full", "payment_ids": ids, "expected_cents": qp["discounted_cents"],
          "percent": f"{qp['percent']:g}"}
    data = {"mode": "payment", "success_url": success_url, "cancel_url": cancel_url, "customer_creation": "always",
            "client_reference_id": f"{app}-{sub_id}-full",
            "line_items": [{"quantity": 1, "price_data": {"currency": "usd", "unit_amount": qp["discounted_cents"],
                                                          "product_data": {"name": name[:120],
                                                                           "description": f"Continuant Healthcare Solutions · {practice} · regular price "
                                                                                          f"${qp['total_cents'] / 100:,.2f}"[:300]}}}],
            "payment_intent_data": {"setup_future_usage": "off_session", "description": f"{practice}: {name}"[:300], "metadata": md},
            "metadata": md}
    if email:
        data["customer_email"] = email
    return stripe_call("POST", "/checkout/sessions", data, idempotency_key=f"{app}-full-{sub_id}-{ids}-{qp['discounted_cents']}-{int(time.time() // 600)}")


def stripe_invoices_enabled() -> bool:
    """Customer invoices are created only in Stripe test mode. Live keys never create invoices or charges from this app."""
    return stripe_enabled() and stripe_mode() == "test"


def ensure_customer(practice: str, email: str, existing_id: str | None, metadata: dict) -> dict:
    if existing_id and re.fullmatch(r"cus_[A-Za-z0-9]{8,80}", existing_id or ""):
        try:
            return stripe_call("GET", f"/customers/{existing_id}")
        except StripeError:
            pass
    data = {"name": (practice or "Customer")[:200], "metadata": metadata, "description": f"Continuant Healthcare Solutions · {practice}"[:300]}
    if email and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        data["email"] = email
    return stripe_call("POST", "/customers", data, idempotency_key=f"cus-{metadata.get('app')}-{metadata.get('submission_id')}-{hashlib.sha256((email or practice or '').encode()).hexdigest()[:12]}")


def create_first_invoice(lines: list[dict], total_cents: int, practice: str, email: str, sub_id: int, app: str,
                         metadata: dict, existing_customer: str | None = None, existing_invoice: str | None = None,
                         memo: str = "First payment · setup / initial installment") -> dict:
    """Creates and finalizes a Stripe Invoice (test mode only) for the first payment. Never emails the customer
    (we do not call /invoices/:id/send). Returns the finalized invoice (hosted_invoice_url, id, amount_due)."""
    if not stripe_invoices_enabled():
        raise StripeError("Stripe invoices are only created in test mode.")
    if total_cents <= 0:
        raise StripeError("Nothing is due.")
    md = {"app": app, "submission_id": str(sub_id), "expected_cents": str(total_cents), **{k: str(v) for k, v in metadata.items() if v is not None}}
    if existing_invoice and re.fullmatch(r"in_[A-Za-z0-9]{8,80}", existing_invoice):
        try:
            inv = stripe_call("GET", f"/invoices/{existing_invoice}")
            if inv.get("status") in ("open", "draft") and inv.get("amount_due") == total_cents and (inv.get("metadata") or {}).get("kind") == md.get("kind"):
                if inv.get("status") == "draft":
                    inv = stripe_call("POST", f"/invoices/{existing_invoice}/finalize", {"auto_advance": False})
                return inv
            if inv.get("status") in ("open", "draft"):
                stripe_call("POST", f"/invoices/{existing_invoice}/void")
        except StripeError:
            pass
    cust = ensure_customer(practice, email, existing_customer, {"app": app, "submission_id": str(sub_id)})
    inv = stripe_call("POST", "/invoices", {
        "customer": cust["id"], "currency": "usd", "collection_method": "send_invoice", "days_until_due": 0,
        "auto_advance": False, "pending_invoice_items_behavior": "exclude",
        "description": f"Continuant Healthcare Solutions · {practice} · {memo}"[:300],
        "footer": "Continuant Healthcare Solutions. This invoice is for the initial setup / first payment in your signed agreement. Monthly fees, if any, are billed separately later.",
        "metadata": md,
    }, idempotency_key=f"inv-{app}-{sub_id}-{md.get('kind')}-{total_cents}-{int(time.time() // 600)}")
    iid = inv["id"]
    for i, line in enumerate(lines):
        amt = int(line.get("due_cents") or 0)
        if amt == 0:
            continue
        desc = line.get("name") or "Setup"
        if line.get("note") and line["note"] not in desc:
            desc = f"{desc} ({line['note']})"
        stripe_call("POST", "/invoiceitems", {
            "customer": cust["id"], "invoice": iid, "currency": "usd", "amount": amt, "description": desc[:250],
            "metadata": {"app": app, "submission_id": str(sub_id), "seq": str(i)},
        })
    inv = stripe_call("POST", f"/invoices/{iid}/finalize", {"auto_advance": False},
                      idempotency_key=f"fin-{iid}")
    return inv


def verify_webhook(payload: bytes, sig_header: str, secret: str, tolerance: int = 300, now: float | None = None) -> bool:
    """Stripe-Signature check (t=..., v1=HMAC-SHA256(secret, f"{t}.{payload}")), with replay tolerance."""
    if not secret or not sig_header:
        return False
    parts: dict[str, list[str]] = {}
    for item in sig_header.split(","):
        k, _, v = item.strip().partition("=")
        parts.setdefault(k, []).append(v)
    try:
        ts = int((parts.get("t") or ["0"])[0])
    except ValueError:
        return False
    if abs((now or time.time()) - ts) > tolerance:
        return False
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, v) for v in parts.get("v1", []))


def sign_payload(payload: bytes, secret: str, ts: int | None = None) -> str:
    """For tests: builds a Stripe-Signature header."""
    ts = ts or int(time.time())
    return f"t={ts},v1=" + hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
