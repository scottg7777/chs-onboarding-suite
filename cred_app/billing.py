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


def build_schedule(recap: dict, anchor: dt.date, today: dt.date, project_label: str = "Initial credentialing project",
                   maint_label: str = "Monthly credentialing maintenance",
                   maint_wait: str = "Starts when your credentialing project is complete") -> tuple[list[dict], list[str]]:
    """Installments from the Qwilr recap. Returns (rows, notes). Amounts are integer cents."""
    notes: list[str] = []
    one_time = _cents(recap.get("one_time_total"))
    monthly = _cents(recap.get("recurring_monthly"))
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
