"""First invoice: setup / initial payment only (Qwilr terms), Stripe Invoice (mocked), customer page hides monthly/future rows.
Usage: BASE=http://127.0.0.1:8097 .venv/bin/python -m pytest -q --tb=no tests/test_first_payment.py
Synthetic data only; deletes what it creates. Never prints secrets or private links."""
import datetime as dt
import json
import os
import random
import sys

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cred_app import billing  # noqa: E402

BASE = os.environ.get("BASE", "http://127.0.0.1:8097").rstrip("/")
CRED = dict(l.strip().split("=", 1) for l in open(os.environ.get("CRED_ENV", "/workspace/cred-implementation/.secrets/admin.env")) if "=" in l)
RCM = dict(l.strip().split("=", 1) for l in open(os.environ.get("RCM_ENV", "/workspace/rcm-onboarding/.secrets/admin.env")) if "=" in l)
PW = RCM["ADMIN_PASSWORD"]
WH = os.environ.get("STRIPE_WEBHOOK_SECRET_FOR_TESTS", "")
TODAY = dt.date(2026, 12, 1)

QP = {"kind": "discount", "source": "msa", "text": "Quick Pay Discount: Upfront payment of the full annual or project fee within ten (10) business days qualifies for up to a 5% discount"}
RECEIPT = {"kind": "due_timing", "source": "msa", "text": "Invoices are due upon receipt.", "due": "upon_receipt"}
PLAN50 = {"kind": "payment_plan", "text": "50% up front and 50% due in 90 days.",
          "deposits": [{"percent": 50.0, "due": "upon_acceptance"}, {"percent": 50.0, "due": "days_after:90"}]}
DEPOSIT_RANGE = {"kind": "deposit", "source": "msa", "text": "a non-refundable deposit of 25-30% of the total project fee is due upon engagement.",
                 "percent_min": 25.0, "percent_max": 30.0, "due": "upon_engagement", "refundable": False}

# Frozen Qwilr shapes (qty>0 lines + parsed terms) matching the live deals, with synthetic names only.
TALAMI = {
    "line_items": [
        {"name": "Credentialing Audit & Maintenance Implementation $450.00 per provider before discount", "qty": 18, "unit_price": 450, "line_total": 8100, "billing_type": "one-time"},
        {"name": "Credentialing Maintenance up to 15 payers $60.00 per provider per month", "qty": 18, "unit_price": 60, "line_total": 1080, "billing_type": "one-time"},
    ],
    "one_time_total": 9180, "recurring_monthly": None,
    "payment_terms": {"items": [RECEIPT, DEPOSIT_RANGE, QP]},
    "payment_terms_raw": "Credentialing audit charges are due upon signature. Credentialing Maintenance billing will commence after the audit has been completed.",
    "accepted_at": "2026-12-01T14:22:39.836Z", "start_date": "2026-12-01",
}
LALL = {
    "line_items": [{"name": "New Practice Contracting up to 15 payers", "qty": 1, "unit_price": 4250, "line_total": 4250, "billing_type": "one-time"},
                   {"name": "", "qty": 1, "unit_price": 0, "line_total": 0, "billing_type": "one-time"}],
    "one_time_total": 4250, "recurring_monthly": None,
    "payment_terms": {"items": [PLAN50, RECEIPT, QP]},
    "accepted_at": "2026-12-01", "start_date": "2026-12-01",
}
MADENU = {
    "line_items": [
        {"name": "New Practice Contracting 5 payers | Includes 1 Provider", "qty": 1, "unit_price": 2500, "line_total": 2500, "billing_type": "one-time"},
        {"name": "Add an Additional Provider to the practice with 5 payers", "qty": 1, "unit_price": 1800, "line_total": 1800, "billing_type": "one-time"},
        {"name": "Monthly Credentialing Maintenance at $50/Provider/Month", "qty": 2, "unit_price": 50, "line_total": 100, "billing_type": "recurring", "billing_frequency": "monthly"},
    ],
    "one_time_total": 4300, "recurring_monthly": 100,
    "payment_terms": {"items": [PLAN50, {"kind": "billing_start", "text": "Maintenance billing will start six months after this proposal is accepted.", "due": "months_after_acceptance:6", "applies_to": "recurring"}, RECEIPT, QP]},
    "accepted_at": None, "start_date": "2026-11-30",
}
WILLOW = {
    "line_items": [
        {"name": "7.5% of total Monthly Collections - Revenue cycle management fee calculated as a percentage of monthly collections. Monthly billing will be 7.5% or $350.00, whichever is greater.",
         "qty": 1, "unit_price": 350, "line_total": 350, "billing_type": "recurring", "billing_frequency": "monthly"},
        {"name": "RCM Implementation -", "qty": 1, "unit_price": 0, "line_total": 0, "billing_type": "one-time"},
    ],
    "one_time_total": 0, "recurring_monthly": 350,
    "payment_terms": {"items": [{"kind": "greater_of_percent_or_minimum", "percent": 7.5, "amount": 350, "text": "Monthly billing will be 7.5% or $350.00, whichever is greater."}, RECEIPT, DEPOSIT_RANGE, QP]},
    "accepted_at": "2026-12-01", "start_date": "2026-12-01",
}
TUCSON = {
    "line_items": [{"name": "Contract Analysis & Negotiation, Per Contract - Flat fee consulting", "qty": 2, "unit_price": 3000, "line_total": 6000, "billing_type": "one-time"}],
    "one_time_total": None, "recurring_monthly": None, "payment_terms": {}, "payment_terms_raw": "",
}


def test_first_payment_math_for_known_deal_shapes():
    t = billing.first_payment(TALAMI, TODAY)
    assert t["reason"] == "due_upon_signature" and t["first_cents"] == 810000 and t["setup_cents"] == 810000
    assert t["available"] and not t["ambiguous"]
    assert [ln["due_cents"] for ln in t["lines"]] == [810000]
    assert any("due upon signature" in x.lower() for x in t["terms"])
    assert not any("monthly" in x.lower() and "maintenance billing" in x.lower() for x in t["terms"])
    assert t["quick_pay"]["discounted_cents"] == 769500 and t["quick_pay"]["deadline"] == "2026-12-15"
    assert any("Reclassified as monthly" in f for f in t["flags"])

    l = billing.first_payment(LALL, TODAY)
    assert l["reason"] == "payment_plan" and l["first_cents"] == 212500 and l["percent"] == 50
    assert l["lines"][0]["due_cents"] == 212500
    assert l["quick_pay"]["discounted_cents"] == 403750   # 5% off the $4,250 project fee, not off the first half
    assert any("50%" in x for x in l["terms"])

    m = billing.first_payment(MADENU, TODAY, anchor=dt.date(2026, 11, 30))
    assert m["first_cents"] == 215000 and [ln["due_cents"] for ln in m["lines"]] == [125000, 90000]
    assert m["setup_cents"] == 430000 and m["monthly_cents"] == 10000
    assert m["quick_pay"]["discounted_cents"] == 408500 and m["quick_pay"]["deadline"] == "2026-12-14"
    assert all("maintenance" not in (ln["name"].lower()) for ln in m["lines"])

    w = billing.first_payment(WILLOW, TODAY)
    assert w["reason"] == "no_setup_due" and w["first_cents"] == 0 and w["setup_cents"] == 0 and not w["available"]
    assert w["lines"] == [] and w["quick_pay"] is None and w["terms"] == []

    u = billing.first_payment(TUCSON, TODAY)
    # no stored terms -> full setup fee due on receipt (MSA default, Scott 2026-12-11)
    assert not u["ambiguous"] and u["reason"] == "missing_terms_due_on_receipt" and u["setup_cents"] == 600000 and u["first_cents"] == 600000
    assert u["available"]


def test_deposit_range_defaults_to_25_percent():
    rec = {"line_items": [{"name": "New Practice Contracting", "qty": 1, "unit_price": 4000, "line_total": 4000, "billing_type": "one-time"}],
           "one_time_total": 4000, "payment_terms": {"items": [DEPOSIT_RANGE]}}
    fp = billing.first_payment(rec, TODAY)
    assert not fp["ambiguous"] and fp["available"] and fp["reason"] == "msa_deposit_default"
    assert fp["first_cents"] == 100000 and fp["percent"] == 25
    assert any("25" in f and "30" in f for f in fp["flags"])


def test_create_first_invoice_mocked(monkeypatch):
    calls = []
    def fake(method, path, data=None, idempotency_key=None):
        calls.append((method, path, data))
        if path == "/customers":
            return {"id": "cus_test_synth"}
        if path == "/invoices":
            return {"id": "in_test_synth", "status": "draft", "customer": "cus_test_synth"}
        if path.endswith("/finalize"):
            return {"id": "in_test_synth", "status": "open", "amount_due": 215000, "hosted_invoice_url": "https://invoice.stripe.com/i/test",
                    "customer": "cus_test_synth", "metadata": (data or {})}
        if path == "/invoiceitems":
            return {"id": "ii_test"}
        raise AssertionError(path)
    monkeypatch.setattr(billing, "stripe_invoices_enabled", lambda: True)
    monkeypatch.setattr(billing, "stripe_call", fake)
    lines = [{"name": "Setup A", "due_cents": 125000, "note": "50% due now"}, {"name": "Setup B", "due_cents": 90000, "note": "50% due now"}]
    inv = billing.create_first_invoice(lines, 215000, "Synthetic Clinic", "jordan.sample@example.com", 1, "cred", {"kind": "first_payment"})
    assert inv["hosted_invoice_url"].startswith("https://invoice.stripe.com/")
    assert any(path == "/invoiceitems" and d["amount"] == 125000 for _, path, d in calls if path == "/invoiceitems")
    assert any(path.endswith("/finalize") for _, path, _ in calls)
    assert not any("/send" in path for _, path, _ in calls)   # never emails the customer


def test_build_schedule_reclassifies_mis_tagged_monthly():
    rows, notes = billing.build_schedule(TALAMI, dt.date(2026, 12, 1), TODAY)
    kinds = [(r["kind"], r["amount_cents"]) for r in rows]
    assert ("one_time", 810000) in kinds
    assert ("maintenance", 108000) in kinds
    assert all(r["amount_cents"] != 918000 for r in rows)
    assert any("Reclassified as monthly" in n for n in notes)


# ----------------------------------------------------------------------------- HTTP (running server)
_ADMINS = {}


def _admin():
    if "cred" not in _ADMINS:
        a = httpx.Client(base_url=BASE, timeout=60)
        assert a.post("/cred/api/admin/login", json={"password": PW}).status_code == 200
        _ADMINS["cred"] = a
    return _ADMINS["cred"]


def _sync():
    return httpx.Client(base_url=f"{BASE}/cred", timeout=60, headers={"Authorization": f"Bearer {CRED['SYNC_TOKEN']}"})


@pytest.fixture()
def form():
    deal = 960_000_000 + random.randint(0, 999_999)
    p = _sync().post("/api/sync/provision", json={"deal_id": deal, "hubspot_deal_id": str(random.randint(10**11, 10**12 - 1)),
                                                 "source": "pending_cw", "is_test": True, "credentialing_sold": True,
                                                 "practice_name": "Synthetic First Invoice Clinic LLC", "contact_name": "Test Person",
                                                 "contact_email": "kickoff.test@example.com"}).json()
    try:
        yield {"deal": deal, "id": p["id"], "token": p["link"].rsplit("/", 1)[1]}
    finally:
        _admin().delete(f"/cred/api/admin/submissions/{p['id']}", params={"confirm": "DELETE"})


def _recap_from(shape, publish=True):
    return dict(shape, proposal_name="Synthetic", summary="Synthetic clinic opening.", goals=["Launch"], special_notes=[],
                terms_text=[t.get("text") for t in (shape.get("payment_terms") or {}).get("items") or [] if t.get("text")],
                accepted=bool(shape.get("accepted_at")), provider_count=2)


def test_customer_page_shows_only_first_payment_and_invoice_will_be_sent(form):
    s, c, tok = _sync(), httpx.Client(base_url=f"{BASE}/cred", timeout=60), form["token"]
    rec = _recap_from(MADENU)
    rec["accepted_at"] = None
    rec["start_date"] = "2026-11-30"
    s.post("/api/sync/deal-recap", json={"deal_id": form["deal"], "publish": True, "recap": rec})
    st = c.get(f"/api/f/{tok}").json()
    fp = st["payments"]["first_payment"]
    assert fp["due_now_cents"] == 215000 and fp["setup_cents"] == 430000 and [x["due_cents"] for x in fp["lines"]] == [125000, 90000]
    assert all(x["kind"] != "maintenance" for x in st["payments"]["items"])
    assert len(st["payments"]["items"]) == 1
    js = httpx.get(f"{BASE}/suite-static/kickoff-ui.js").text
    assert "Your first invoice" in js and "Invoice will be sent" in js
    assert "Monthly fees ($" not in js and "do not start until" not in js
    created = c.post(f"/api/f/{tok}/invoice/create", json={"kind": "first_payment"})
    assert created.status_code in (200, 503)   # 503 when Stripe is off; 200 in Stripe TEST mode (never emails)
    if created.status_code == 200:
        assert created.json().get("url") and created.json().get("invoice_id")
    # Talami-like: raw "due upon signature" must be stored so we don't treat the MSA 25-30% range as ambiguous
    s.post("/api/sync/deal-recap", json={"deal_id": form["deal"], "recap": _recap_from(TALAMI)})
    fp = c.get(f"/api/f/{tok}").json()["payments"]["first_payment"]
    assert fp["reason"] == "due_upon_signature" and fp["due_now_cents"] == 810000 and fp["available"]
    # Willow-like: no setup due
    s.post("/api/sync/deal-recap", json={"deal_id": form["deal"], "recap": _recap_from(WILLOW)})
    fp = c.get(f"/api/f/{tok}").json()["payments"]["first_payment"]
    assert fp["reason"] == "no_setup_due" and fp["due_now_cents"] == 0 and not fp["available"]


@pytest.mark.skipif(not WH, reason="needs STRIPE_WEBHOOK_SECRET_FOR_TESTS (local server only)")
def test_invoice_paid_webhook_marks_first_payment(form):
    s, c, a = _sync(), httpx.Client(base_url=f"{BASE}/cred", timeout=60), _admin()
    rec = _recap_from(MADENU)
    rec["start_date"] = "2026-11-30"
    s.post("/api/sync/deal-recap", json={"deal_id": form["deal"], "publish": True, "recap": rec})
    first = c.get(f"/api/f/{tok}").json()["payments"]["items"][0] if False else c.get(f"/api/f/{form['token']}").json()["payments"]["items"][0]
    ev = {"id": f"evt_test_{random.randint(1, 10**9)}", "type": "invoice.paid",
          "data": {"object": {"id": "in_test_synthetic", "status": "paid", "paid": True, "amount_paid": 215000, "customer": "cus_test_synthetic",
                              "hosted_invoice_url": "https://invoice.stripe.com/i/test",
                              "metadata": {"app": "cred", "submission_id": str(form["id"]), "kind": "first_payment",
                                           "payment_id": str(first["id"]), "expected_cents": "215000"}}}}
    raw = json.dumps(ev).encode()
    r = c.post("/api/stripe/webhook", content=raw, headers={"stripe-signature": billing.sign_payload(raw, WH), "content-type": "application/json"})
    assert r.status_code == 200 and r.json()["handled"] is True
    st = c.get(f"/api/f/{form['token']}").json()
    assert st["payments"]["first_payment"]["paid"] is True and st["payments"]["items"][0]["status"] == "paid"
    b = a.get(f"/cred/api/admin/submissions/{form['id']}").json()["billing"]
    assert b["payments"][0]["status"] == "paid" and b["payments"][1]["status"] == "scheduled" and b["payments"][2]["status"] == "waiting"
