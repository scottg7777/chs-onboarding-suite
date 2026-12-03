"""Stripe charges only one-time project fees. Recurring maintenance / RCM fees are invoiced separately
and must not create Stripe invoices, subscriptions, or charges.
Usage: .venv/bin/python -m pytest -q --tb=no tests/test_stripe_one_time_only.py
HTTP cases need BASE=http://127.0.0.1:8097 (or the live URL). Synthetic data only; deletes what it creates.
Secrets are never printed."""
import datetime as dt
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cred_app import billing  # noqa: E402

TERMS = {"items": [
    {"kind": "payment_plan", "source": "proposal", "text": "50% up front and 50% due in 90 days.",
     "deposits": [{"percent": 50.0, "due": "upon_acceptance"}, {"percent": 50.0, "due": "days_after:90"}]},
    {"kind": "billing_start", "source": "proposal", "text": "Maintenance billing will start six months after this proposal is accepted.",
     "due": "months_after_acceptance:6", "applies_to": "recurring"},
]}


def test_only_one_time_fees_are_stripe_billable():
    assert billing.is_stripe_billable("one_time") is True
    assert billing.is_stripe_billable("maintenance") is False
    assert billing.is_stripe_billable("recurring") is False
    assert billing.is_stripe_billable(None) is False
    rec = billing.annotate_payment({"kind": "maintenance", "status": "waiting"})
    assert rec["invoiced_separately"] is True and rec["stripe_billable"] is False
    one = billing.annotate_payment({"kind": "one_time", "status": "scheduled"})
    assert one["invoiced_separately"] is False and one["stripe_billable"] is True
    assert billing.invoiced_separately_label("starts when complete").startswith("Invoiced separately")
    assert billing.invoiced_separately_label("Invoiced separately · already") == "Invoiced separately · already"


def test_schedule_marks_maintenance_invoiced_separately():
    rows, _ = billing.build_schedule(
        {"one_time_total": 4300, "recurring_monthly": 100, "payment_terms": TERMS},
        dt.date(2026, 11, 30), dt.date(2026, 12, 1),
    )
    one_time, later, maint = rows
    assert one_time["kind"] == "one_time" and one_time["status"] == "due"
    assert later["kind"] == "one_time" and later["status"] == "scheduled" and later["due_date"] == "2027-02-28"
    assert "invoiced_separately" not in one_time or one_time.get("invoiced_separately") is not True
    assert maint["kind"] == "maintenance" and maint["invoiced_separately"] is True and maint["stripe_billable"] is False
    assert "Invoiced separately" in maint["due_label"]


def test_subscription_helpers_never_call_stripe():
    """These used to create Stripe Subscriptions / Checkout mode=subscription. They must fail closed
    without making an HTTP request (even when a test-mode key is present)."""
    pay = {"id": 1, "kind": "maintenance", "label": "Monthly credentialing maintenance", "amount_cents": 10000}
    with pytest.raises(billing.StripeError, match="invoiced separately"):
        billing.checkout_subscription(pay, "Synthetic Clinic", "synth@example.com", "https://example/ok", "https://example/cancel", 1)
    with pytest.raises(billing.StripeError, match="invoiced separately"):
        billing.start_subscription(pay, "Synthetic Clinic", "cus_test_synthetic", "pm_test_synthetic", 1)
    with pytest.raises(billing.StripeError, match="invoiced separately"):
        billing.checkout_one_time({"id": 2, "kind": "maintenance", "label": "Monthly", "amount_cents": 10000},
                                  "Synthetic Clinic", "synth@example.com", "https://example/ok", "https://example/cancel", 1)


# ----------------------------------------------------------------------------- HTTP (needs a running suite at BASE)
import random

import httpx

BASE = os.environ.get("BASE", "http://127.0.0.1:8097").rstrip("/")
CRED_ENV = os.environ.get("CRED_ENV", "/workspace/cred-implementation/.secrets/admin.env")
RCM_ENV = os.environ.get("RCM_ENV", "/workspace/rcm-onboarding/.secrets/admin.env")
RECAP = {
    "proposal_name": "Synthetic Clinic - Credentialing", "summary": "Synthetic Test Clinic is opening a new practice.",
    "summary_bullets": ["Opening a new practice."], "goals": ["Launch insurance billing"], "special_notes": [],
    "start_date": "2026-11-30", "provider_count": 2, "payer_count": 5, "location": "Testville, WA",
    "line_items": [
        {"name": "New Practice Contracting 5 payers", "qty": 1, "unit_price": 2500, "line_total": 2500, "billing_type": "one-time"},
        {"name": "Additional Provider", "qty": 1, "unit_price": 1800, "line_total": 1800, "billing_type": "one-time"},
        {"name": "Monthly Credentialing Maintenance", "qty": 2, "unit_price": 50, "line_total": 100, "billing_type": "recurring"},
    ],
    "one_time_total": 4300, "recurring_monthly": 100, "payment_terms": TERMS,
    "terms_text": ["50% up front and 50% due in 90 days."], "accepted": False,
}


def _env(path):
    return dict(l.strip().split("=", 1) for l in open(path) if "=" in l)


def _sync():
    cred = _env(CRED_ENV)
    return httpx.Client(base_url=f"{BASE}/cred", timeout=60, headers={"Authorization": f"Bearer {cred['SYNC_TOKEN']}"})


def _admin():
    rcm = _env(RCM_ENV)
    a = httpx.Client(base_url=BASE, timeout=60)
    assert a.post("/cred/api/admin/login", json={"password": rcm["ADMIN_PASSWORD"]}).status_code == 200
    return a


@pytest.fixture()
def form():
    hs = str(random.randint(10**11, 10**12 - 1))
    deal = 950_000_000 + random.randint(0, 999_999)
    r = _sync().post("/api/sync/provision", json={"deal_id": deal, "hubspot_deal_id": hs, "source": "pending_cw", "is_test": True,
                                                  "credentialing_sold": True, "practice_name": "Synthetic One-Time Clinic LLC",
                                                  "contact_name": "Test Person", "contact_email": "kickoff.test@example.com",
                                                  "unified": False})
    assert r.status_code == 200, r.text
    p = r.json()
    a = _admin()
    yield {"deal": deal, "hs": hs, "id": p["id"], "token": p["link"].rsplit("/", 1)[1], "admin": a}
    a.delete(f"/cred/api/admin/submissions/{p['id']}", params={"confirm": "DELETE"})


def test_project_complete_does_not_start_stripe_and_checkout_refused(form):
    """Marking a project complete leaves maintenance invoiced separately; checkout is refused both before and after."""
    s, a, tok = _sync(), form["admin"], form["token"]
    r = s.post("/api/sync/deal-recap", json={"deal_id": form["deal"], "publish": True, "recap": RECAP})
    assert r.status_code == 200, r.text
    c = httpx.Client(base_url=f"{BASE}/cred", timeout=60)
    maint = [p for p in a.get(f"/cred/api/admin/submissions/{form['id']}").json()["billing"]["payments"] if p["kind"] == "maintenance"][0]
    assert maint["invoiced_separately"] is True and maint["stripe_billable"] is False
    assert "Invoiced separately" in (maint.get("due_label") or "")
    denied = c.post(f"/api/f/{tok}/payments/{maint['id']}/checkout")
    assert denied.status_code == 409
    assert "invoiced separately" in denied.json()["detail"].lower()
    complete = a.post(f"/cred/api/admin/submissions/{form['id']}/project-complete", json={}).json()
    assert "invoiced separately" in (complete.get("result") or "").lower()
    m = [p for p in complete["payments"] if p["kind"] == "maintenance"][0]
    assert m["status"] == "due" and m["invoiced_separately"] is True
    assert not m.get("stripe_subscription_id")
    assert (m.get("paid_via") or "") != "stripe_subscription"
    still = c.post(f"/api/f/{tok}/payments/{m['id']}/checkout")
    assert still.status_code == 409
    later = [p for p in complete["payments"] if p["kind"] == "one_time" and p.get("seq") == 2]
    assert later and later[0]["stripe_billable"] is True and later[0]["invoiced_separately"] is False
