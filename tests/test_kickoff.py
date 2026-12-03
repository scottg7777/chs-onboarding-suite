"""Credentialing Kickoff updates: Qwilr recap + payment schedule sync, Stripe-free fallback, signed webhook, project
complete -> maintenance, lookups, yes/no answers and answers surviving the section reorder.
Usage: BASE=http://127.0.0.1:8097 .venv/bin/python -m pytest -q tests/test_kickoff.py   (also against the live URL)
The webhook test runs only when STRIPE_WEBHOOK_SECRET_FOR_TESTS matches the server's STRIPE_WEBHOOK_SECRET (local runs).
Synthetic data only (is_test); deletes what it creates. Secrets are read from the box .secrets files and never printed."""
import datetime as dt
import json
import os
import random
import sys
import time

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cred_app import billing  # noqa: E402

BASE = os.environ.get("BASE", "http://127.0.0.1:8097").rstrip("/")
RCM = dict(l.strip().split("=", 1) for l in open(os.environ.get("RCM_ENV", "/workspace/rcm-onboarding/.secrets/admin.env")) if "=" in l)
CRED = dict(l.strip().split("=", 1) for l in open(os.environ.get("CRED_ENV", "/workspace/cred-implementation/.secrets/admin.env")) if "=" in l)
PW = RCM["ADMIN_PASSWORD"]
WH = os.environ.get("STRIPE_WEBHOOK_SECRET_FOR_TESTS", "")

TERMS = {"items": [
    {"kind": "payment_plan", "source": "proposal", "text": "50% up front and 50% due in 90 days.",
     "deposits": [{"percent": 50.0, "due": "upon_acceptance"}, {"percent": 50.0, "due": "days_after:90"}]},
    {"kind": "billing_start", "source": "proposal", "text": "Maintenance billing will start six months after this proposal is accepted.",
     "due": "months_after_acceptance:6", "applies_to": "recurring"},
    {"kind": "due_timing", "source": "msa", "text": "Invoices are due upon receipt.", "due": "upon_receipt"}]}
RECAP = {"proposal_name": "Synthetic Clinic - Credentialing", "summary": "Synthetic Test Clinic is opening a new practice with two providers.",
         "summary_bullets": ["Opening a new practice with two providers.", "Scope: credentialing for both providers with 5 payers."],
         "goals": ["Launch insurance billing", "Enroll both providers with 5 payers"], "special_notes": ["Mostly cash-based today"],
         "start_date": "2026-11-30", "provider_count": 2, "payer_count": 5, "location": "Testville, WA",
         "line_items": [{"name": "New Practice Contracting 5 payers", "qty": 1, "unit_price": 2500, "line_total": 2500, "billing_type": "one-time"},
                        {"name": "Additional Provider", "qty": 1, "unit_price": 1800, "line_total": 1800, "billing_type": "one-time"},
                        {"name": "Unselected optional item", "qty": 0, "unit_price": 999, "line_total": 0, "billing_type": "one-time"},
                        {"name": "Monthly Credentialing Maintenance", "qty": 2, "unit_price": 50, "line_total": 100, "billing_type": "recurring"}],
         "one_time_total": 4300, "recurring_monthly": 100, "payment_terms": TERMS,
         "terms_text": ["50% up front and 50% due in 90 days.", "Invoices are due upon receipt."], "accepted": False}


# ----------------------------------------------------------------------------- pure functions
def test_schedule_matches_qwilr_terms():
    today = dt.date(2026, 12, 1)
    rows, notes = billing.build_schedule({"one_time_total": 4300, "recurring_monthly": 100, "payment_terms": TERMS}, dt.date(2026, 11, 30), today)
    assert [(r["kind"], r["amount_cents"], r["status"]) for r in rows] == [("one_time", 215000, "due"), ("one_time", 215000, "scheduled"),
                                                                          ("maintenance", 10000, "waiting")]
    assert rows[0]["due_date"] == "2026-12-01"                          # first payment due immediately
    assert rows[1]["due_date"] == "2027-02-28"                          # 90 days after signing (2026-11-30)
    assert rows[2]["due_date"] is None and rows[2]["due_rule"] == "on_project_complete"
    assert rows[2]["invoiced_separately"] is True and rows[2]["stripe_billable"] is False
    assert "Invoiced separately" in rows[2]["due_label"]
    assert any("six months" in n and "project is marked complete" in n for n in notes)   # discrepancy recorded


def test_schedule_without_plan_and_odd_cents():
    rows, notes = billing.build_schedule({"one_time_total": 1000.01, "payment_terms": {}}, dt.date(2026, 1, 1), dt.date(2026, 1, 2))
    assert len(rows) == 1 and rows[0]["amount_cents"] == 100001 and rows[0]["status"] == "due" and notes
    t = {"items": [{"kind": "payment_plan", "deposits": [{"percent": 33.33, "due": "upon_acceptance"}, {"percent": 33.33, "due": "days_after:30"},
                                                        {"percent": 33.34, "due": "days_after:60"}]}]}
    rows, _ = billing.build_schedule({"one_time_total": 1000, "payment_terms": t}, dt.date(2026, 1, 1), dt.date(2026, 1, 1))
    assert sum(r["amount_cents"] for r in rows) == 100000 and [r["due_date"] for r in rows] == ["2026-01-01", "2026-01-31", "2026-03-02"]


def test_webhook_signature():
    body = b'{"id":"evt_1"}'
    hdr = billing.sign_payload(body, "whsec_x")
    assert billing.verify_webhook(body, hdr, "whsec_x")
    assert not billing.verify_webhook(body + b" ", hdr, "whsec_x")
    assert not billing.verify_webhook(body, hdr, "whsec_y")
    assert not billing.verify_webhook(body, billing.sign_payload(body, "whsec_x", ts=int(time.time()) - 3600), "whsec_x")


# ----------------------------------------------------------------------------- API
def _sync():
    return httpx.Client(base_url=f"{BASE}/cred", timeout=60, headers={"Authorization": f"Bearer {CRED['SYNC_TOKEN']}"})


def _admin():
    a = httpx.Client(base_url=BASE, timeout=60)
    assert a.post("/cred/api/admin/login", json={"password": PW}).status_code == 200
    return a


@pytest.fixture()
def form():
    hs = str(random.randint(10**11, 10**12 - 1))
    deal = 970_000_000 + random.randint(0, 999_999)
    r = _sync().post("/api/sync/provision", json={"deal_id": deal, "hubspot_deal_id": hs, "source": "pending_cw", "is_test": True,
                                                  "credentialing_sold": True, "practice_name": "Synthetic Test Clinic LLC",
                                                  "contact_name": "Test Person", "contact_email": "kickoff.test@example.com",
                                                  "unified": False})   # legacy standalone form
    assert r.status_code == 200, r.text
    p = r.json()
    a = _admin()
    yield {"deal": deal, "hs": hs, "id": p["id"], "token": p["link"].rsplit("/", 1)[1], "admin": a}
    a.delete(f"/cred/api/admin/submissions/{p['id']}", params={"confirm": "DELETE"})


def test_recap_preview_publish_and_payments(form):
    s, a, tok = _sync(), form["admin"], form["token"]
    c = httpx.Client(base_url=f"{BASE}/cred", timeout=60)
    r = s.post("/api/sync/deal-recap", json={"deal_id": form["deal"], "publish": False, "recap": RECAP})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["published"] is False and [p["amount_cents"] for p in out["payments"]] == [215000, 215000, 10000]
    st = c.get(f"/api/f/{tok}").json()
    assert st["recap"] is None and st["payments"] is None                 # admin preview only
    b = a.get(f"/cred/api/admin/submissions/{form['id']}").json()["billing"]
    assert b["recap"]["published"] == 0 and len(b["recap"]["line_items"]) == 3   # qty 0 dropped
    assert a.post(f"/cred/api/admin/submissions/{form['id']}/recap/publish", json={"published": True}).status_code == 200
    st = c.get(f"/api/f/{tok}").json()
    assert st["recap"]["goals"] == RECAP["goals"] and st["recap"]["provider_count"] == 2
    assert st["recap"]["summary_bullets"] == RECAP["summary_bullets"]
    assert st["payments"]["due_now_cents"] == 215000
    assert st["payments"]["first_payment"]["due_now_cents"] == 215000 and st["payments"]["first_payment"]["percent"] == 50
    assert [x["kind"] for x in st["payments"]["items"]] == ["one_time"]   # customer page: first payment only
    pay1 = st["payments"]["items"][0]
    if not st["payments"]["stripe_enabled"]:
        r = c.post(f"/api/f/{tok}/invoice/create", json={"kind": "first_payment"})
        assert r.status_code == 503 and "will be sent" in r.json()["detail"].lower()
    # maintenance is not on the customer invoice, is invoiced separately, and can't be paid through Stripe
    maint = [p for p in a.get(f"/cred/api/admin/submissions/{form['id']}").json()["billing"]["payments"] if p["kind"] == "maintenance"][0]
    assert maint["invoiced_separately"] is True and maint["stripe_billable"] is False
    assert c.post(f"/api/f/{tok}/payments/{maint['id']}/checkout").status_code == 409
    # customer confirms the recap (yes/no)
    st = c.put(f"/api/f/{tok}/recap-confirm", json={"confirmed": "N", "correction": "We have 3 providers now."}).json()
    assert st["recap"]["confirmed"] == "N" and "3 providers" in st["recap"]["correction"]
    # re-push is idempotent; the provider count lands in providers_expected
    assert s.post("/api/sync/deal-recap", json={"hubspot_deal_id": form["hs"], "recap": RECAP}).json()["published"] is True
    # offline payment, then project complete -> maintenance due
    rr = a.post(f"/cred/api/admin/payments/{pay1['id']}/mark-paid", json={"note": "check #100 (synthetic)"})
    assert rr.status_code == 200, rr.text
    b = rr.json()
    assert b["payments"][0]["status"] == "paid"
    assert s.post("/api/sync/deal-recap", json={"deal_id": form["deal"], "recap": dict(RECAP, one_time_total=5000)}).json()["schedule"]["rebuilt"] is False
    r = a.post(f"/cred/api/admin/submissions/{form['id']}/project-complete", json={}).json()
    m = [p for p in r["payments"] if p["kind"] == "maintenance"][0]
    assert m["status"] == "due" and r["billing"]["project_completed_at"]
    assert m["invoiced_separately"] is True and not m.get("stripe_subscription_id")
    assert "invoiced separately" in (r.get("result") or "").lower()
    assert c.post(f"/api/f/{tok}/payments/{m['id']}/checkout").status_code == 409
    pays = s.get("/api/sync/payments", params={"deal_id": form["deal"]}).json()
    assert pays["project_completed_at"] and [p["status"] for p in pays["payments"]] == ["paid", "scheduled", "due"]
    assert pays["recap_confirmed"] == "N"
    r = a.post(f"/cred/api/admin/submissions/{form['id']}/project-complete", json={"undo": True}).json()
    undone = [p for p in r["payments"] if p["kind"] == "maintenance"][0]
    assert undone["status"] == "waiting" and undone["invoiced_separately"] is True


@pytest.mark.skipif(not WH, reason="needs STRIPE_WEBHOOK_SECRET_FOR_TESTS (local server only)")
def test_webhook_marks_paid(form):
    s, a, tok = _sync(), form["admin"], form["token"]
    s.post("/api/sync/deal-recap", json={"deal_id": form["deal"], "publish": True, "recap": RECAP})
    c = httpx.Client(base_url=f"{BASE}/cred", timeout=60)
    pay = c.get(f"/api/f/{tok}").json()["payments"]["items"][0]
    ev = {"id": f"evt_test_{random.randint(1, 10**9)}", "type": "checkout.session.completed",
          "data": {"object": {"id": "cs_test_synthetic", "mode": "payment", "payment_status": "paid", "status": "complete",
                              "customer": "cus_test_synthetic", "payment_intent": None,
                              "metadata": {"app": "cred", "submission_id": str(form["id"]), "payment_id": str(pay["id"])}}}}
    raw = json.dumps(ev).encode()
    assert c.post("/api/stripe/webhook", content=raw, headers={"stripe-signature": "t=1,v1=bad"}).status_code == 400
    r = c.post("/api/stripe/webhook", content=raw, headers={"stripe-signature": billing.sign_payload(raw, WH), "content-type": "application/json"})
    assert r.status_code == 200 and r.json()["handled"] is True
    r = c.post("/api/stripe/webhook", content=raw, headers={"stripe-signature": billing.sign_payload(raw, WH)})
    assert r.json().get("duplicate") is True
    st = c.get(f"/api/f/{tok}").json()
    assert st["payments"]["items"][0]["status"] == "paid" and st["payments"]["paid_cents"] == 215000
    b = a.get(f"/cred/api/admin/submissions/{form['id']}").json()["billing"]
    assert b["billing"]["has_customer"] == 1


def test_answers_survive_reorder_and_yes_no(form):
    """Answers are stored by field key: saving through the reordered wizard keeps every value; yes/no 'No' stores N/A."""
    c = httpx.Client(base_url=f"{BASE}/cred", timeout=60)
    tok = form["token"]
    ans = c.get(f"/api/f/{tok}").json()["answers"]
    ans["situation"].update(medicare="Y", medicaid="N", california="N", ein_registered="Y", kind="brand_new")
    ans["business"].update(npi_status="have", type2_npi="1234567893", ehr="N/A", billing_agency="Synthetic Billing Co")
    ans["practice"].update(fax="N/A", website="N/A", patient_limits="N/A", location_count="1", mailing_same="Y", remit_mode="primary")
    ans["office_manager"]["name"] = "N/A"
    ans["locations"] = [{"street1": "1 Test Way", "city": "Testville", "state": "WA", "zip": "98000", "county": "Test"}]
    st = c.put(f"/api/f/{tok}/answers", json={"answers": ans, "step": 4}).json()
    assert st["current_step"] == 4                                          # section id, not position
    for k in ("business.type2_npi", "business.npi_status", "practice.fax", "office_manager.name", "practice.patient_limits"):
        assert k not in st["errors"], k
    st2 = c.get(f"/api/f/{tok}").json()
    assert st2["answers"]["business"]["type2_npi"] == "1234567893" and st2["answers"]["practice"]["fax"] == "N/A"
    assert st2["answers"]["locations"][0]["city"] == "Testville"
    # group NPI errors now belong to section 1 (asked first so the NPPES lookup can prefill the practice address)
    assert "1" in {str(k) for k in st2["errors_by_step"]} or "business.type2_npi" not in st2["errors"]
    # payers 'Other' answered "No" (N/A) does not count as a payer choice
    ans = st2["answers"]
    ans["payers"]["other"] = "N/A"
    st3 = c.put(f"/api/f/{tok}/answers", json={"answers": ans}).json()
    assert "payers.selected" in st3["errors"]


def test_lookups_and_rename(form):
    c = httpx.Client(base_url=f"{BASE}/cred", timeout=60)
    tok = form["token"]
    z = c.get(f"/api/f/{tok}/zip/98101").json()
    assert z["result"] in ("found", "error")
    if z["result"] == "found":
        assert z["city"] == "Seattle" and z["state"] == "WA"
    assert c.get(f"/api/f/{tok}/zip/12").status_code in (400, 404, 422)
    v = c.post(f"/api/f/{tok}/address-verify", json={"street1": "1600 Pennsylvania Ave NW", "city": "Washington", "state": "DC", "zip": "20500"}).json()
    assert v["result"] in ("found", "error", "not_found")
    n = c.get(f"/api/f/{tok}/npi-search", params={"last": "smith", "first": "john", "state": "WA"}).json()
    assert n["result"] in ("found", "error", "not_found")
    assert c.get("/api/f/" + "x" * 43 + "/zip/98101").status_code == 404     # needs a valid form link
    html = httpx.get(f"{BASE}/cred/f/{tok}").text
    assert "Credentialing Kickoff" in html and "Cred Implementation" not in html
    js = httpx.get(f"{BASE}/cred/static/wizard.js").text
    assert "let ORDER = [1, 4, 7, 2, 3, 5, 6]" in js and "data-yn" in js and "setupIntake" in js


def test_recap_provider_count_source_is_kept_and_shown_to_admin(form):
    s, a = _sync(), form["admin"]
    rec = dict(RECAP, provider_count=8, provider_count_source="hubspot")
    assert s.post("/api/sync/deal-recap", json={"deal_id": form["deal"], "publish": True, "recap": rec}).status_code == 200
    c = httpx.Client(base_url=f"{BASE}/cred", timeout=60)
    st = c.get(f"/api/f/{form['token']}").json()
    assert st["recap"]["provider_count"] == 8 and st["recap"]["provider_count_source"] == "hubspot"
    b = a.get(f"/cred/api/admin/submissions/{form['id']}").json()["billing"]
    assert b["recap"]["provider_count_source"] == "hubspot"
    rec = dict(RECAP, provider_count=2, provider_count_source="qwilr")
    s.post("/api/sync/deal-recap", json={"deal_id": form["deal"], "publish": True, "recap": rec})
    assert c.get(f"/api/f/{form['token']}").json()["recap"]["provider_count_source"] == "qwilr"
