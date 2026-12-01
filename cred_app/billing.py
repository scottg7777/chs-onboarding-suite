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


def build_schedule(recap: dict, anchor: dt.date, today: dt.date) -> tuple[list[dict], list[str]]:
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
            title = "Initial credentialing project" + (f": payment {i + 1} of {n} ({pct:g}%)" if n > 1 else "")
            rows.append({"seq": i + 1, "kind": "one_time", "label": title, "amount_cents": amt, "due_rule": rule or "upon_acceptance",
                         "due_date": due, "due_label": label, "status": "due" if i == 0 else "scheduled"})
    if monthly > 0:
        start_rule = next((x for x in items if x.get("kind") == "billing_start" and (x.get("applies_to") in (None, "", "recurring"))), None)
        if start_rule and start_rule.get("due") and "complet" not in str(start_rule.get("due")):
            notes.append(f"The proposal says: \"{str(start_rule.get('text') or start_rule.get('due'))[:200]}\". Per CHS policy, monthly maintenance "
                         "starts only when the initial project is marked complete, so the schedule uses project completion instead.")
        rows.append({"seq": len(rows) + 1, "kind": "maintenance", "label": "Monthly credentialing maintenance", "amount_cents": monthly,
                     "due_rule": "on_project_complete", "due_date": None, "due_label": "Starts when your credentialing project is complete",
                     "status": "waiting"})
    if not rows:
        notes.append("No priced line items found in the proposal.")
    return rows, notes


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


def checkout_one_time(pay: dict, practice: str, email: str | None, success_url: str, cancel_url: str, sub_id: int) -> dict:
    """Checkout Session (mode=payment) for one installment. The card is saved (setup_future_usage) so the maintenance
    subscription can start on it automatically when the project is complete."""
    data = {"mode": "payment", "success_url": success_url, "cancel_url": cancel_url, "customer_creation": "always",
            "client_reference_id": f"cred-{sub_id}-{pay['id']}",
            "line_items": [{"quantity": 1, "price_data": {"currency": "usd", "unit_amount": pay["amount_cents"],
                                                          "product_data": {"name": pay["label"][:120], "description": f"Continuant Healthcare Solutions · {practice}"[:300]}}}],
            "payment_intent_data": {"setup_future_usage": "off_session", "description": f"{practice}: {pay['label']}"[:300],
                                    "metadata": {"app": "cred", "submission_id": sub_id, "payment_id": pay["id"]}},
            "metadata": {"app": "cred", "submission_id": sub_id, "payment_id": pay["id"], "kind": "one_time"}}
    if email:
        data["customer_email"] = email
    return stripe_call("POST", "/checkout/sessions", data, idempotency_key=f"cred-co-{sub_id}-{pay['id']}-{int(time.time() // 600)}")


def checkout_subscription(pay: dict, practice: str, email: str | None, success_url: str, cancel_url: str, sub_id: int,
                          customer_id: str | None = None) -> dict:
    data = {"mode": "subscription", "success_url": success_url, "cancel_url": cancel_url, "client_reference_id": f"cred-{sub_id}-{pay['id']}",
            "line_items": [{"quantity": 1, "price_data": {"currency": "usd", "unit_amount": pay["amount_cents"], "recurring": {"interval": "month"},
                                                          "product_data": {"name": pay["label"][:120]}}}],
            "subscription_data": {"description": f"{practice}: {pay['label']}"[:300],
                                  "metadata": {"app": "cred", "submission_id": sub_id, "payment_id": pay["id"]}},
            "metadata": {"app": "cred", "submission_id": sub_id, "payment_id": pay["id"], "kind": "maintenance"}}
    if customer_id:
        data["customer"] = customer_id
    elif email:
        data["customer_email"] = email
    return stripe_call("POST", "/checkout/sessions", data, idempotency_key=f"cred-cs-{sub_id}-{pay['id']}-{int(time.time() // 600)}")


def start_subscription(pay: dict, practice: str, customer_id: str, payment_method: str | None, sub_id: int) -> dict:
    """Starts monthly maintenance on the card saved at the first payment (off-session). Subscriptions need a Product id
    for inline price_data, so one Product per form is created here."""
    prod = stripe_call("POST", "/products", {"name": f"Monthly credentialing maintenance · {practice}"[:120],
                                              "metadata": {"app": "cred", "submission_id": sub_id}}, idempotency_key=f"cred-prod-{sub_id}-{pay['id']}")
    data = {"customer": customer_id, "items": [{"price_data": {"currency": "usd", "product": prod["id"], "unit_amount": pay["amount_cents"],
                                                                "recurring": {"interval": "month"}}}],
            "description": f"{practice}: {pay['label']}"[:300], "metadata": {"app": "cred", "submission_id": sub_id, "payment_id": pay["id"]},
            "payment_behavior": "allow_incomplete"}
    if payment_method:
        data["default_payment_method"] = payment_method
    return stripe_call("POST", "/subscriptions", data, idempotency_key=f"cred-sub-{sub_id}-{pay['id']}")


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
