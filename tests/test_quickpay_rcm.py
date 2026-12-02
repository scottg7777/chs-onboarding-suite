"""Quick-pay (pay in full within N business days at the Qwilr/MSA discount) and RCM wizard parity (easiest-first sections,
yes/no answers, lookups, recap + payments through the shared component, billing home across both forms).
Usage: BASE=http://127.0.0.1:8097 .venv/bin/python -m pytest -q tests/test_quickpay_rcm.py   (also against the live URL)
Synthetic data only (is_test); deletes what it creates. Secrets are read from the box .secrets files and never printed."""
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
RCM = dict(l.strip().split("=", 1) for l in open(os.environ.get("RCM_ENV", "/workspace/rcm-onboarding/.secrets/admin.env")) if "=" in l)
CRED = dict(l.strip().split("=", 1) for l in open(os.environ.get("CRED_ENV", "/workspace/cred-implementation/.secrets/admin.env")) if "=" in l)
PW = RCM["ADMIN_PASSWORD"]
WH = os.environ.get("STRIPE_WEBHOOK_SECRET_FOR_TESTS", "")
QP_TEXT = "Quick Pay Discount: Upfront payment of the full annual or project fee within ten (10) business days qualifies for up to a 5% discount"
TERMS = {"items": [
    {"kind": "payment_plan", "text": "50% up front and 50% due in 90 days.",
     "deposits": [{"percent": 50.0, "due": "upon_acceptance"}, {"percent": 50.0, "due": "days_after:90"}]},
    {"kind": "discount", "source": "msa", "text": QP_TEXT}]}
TODAY = dt.datetime.now(dt.timezone(dt.timedelta(hours=-8))).date()


def recap(accepted_at, one_time=4300, monthly=100):
    return {"proposal_name": "Synthetic Clinic", "summary": "Synthetic Test Clinic is opening a new practice.", "goals": ["Launch billing"],
            "special_notes": [], "start_date": accepted_at, "provider_count": 2, "line_items": [], "one_time_total": one_time,
            "recurring_monthly": monthly, "payment_terms": TERMS, "terms_text": [QP_TEXT], "accepted": True, "accepted_at": accepted_at}


# ----------------------------------------------------------------------------- pure functions
def test_business_days_and_quick_pay_terms():
    assert billing.add_business_days(dt.date(2026, 11, 30), 10) == dt.date(2026, 12, 14)
    assert billing.add_business_days(dt.date(2026, 12, 18), 10) == dt.date(2027, 1, 5)        # skips Dec 25 and Jan 1
    assert billing.add_business_days(dt.date(2026, 11, 25), 1) == dt.date(2026, 11, 27)       # Thanksgiving
    assert dt.date(2027, 7, 5) in billing.federal_holidays(2027)                              # July 4 on a Sunday -> Monday
    q = billing.quick_pay_terms(TERMS)
    assert q["percent"] == 5 and q["business_days"] == 10
    assert billing.quick_pay_terms({"items": [{"kind": "discount", "text": "Quick pay: 3% off when paid in full within 15 business days"}]})["percent"] == 3
    assert billing.quick_pay_terms({"items": [{"kind": "late_fee", "text": "10% per annum"}]}) is None
    o = billing.quick_pay_offer(TERMS, 430000, dt.date(2026, 11, 30), dt.date(2026, 12, 14))
    assert (o["discounted_cents"], o["savings_cents"], o["deadline"], o["available"]) == (408500, 21500, "2026-12-14", True)
    assert billing.quick_pay_offer(TERMS, 430000, dt.date(2026, 11, 30), dt.date(2026, 12, 15))["available"] is False


# ----------------------------------------------------------------------------- helpers
def _sync(app):
    return httpx.Client(base_url=f"{BASE}/{app}", timeout=60, headers={"Authorization": f"Bearer {(CRED if app == 'cred' else RCM)['SYNC_TOKEN']}"})


_ADMINS: dict = {}


def _admin(app):
    """One signed-in admin client per app for the whole run (the login endpoint is rate limited)."""
    if app not in _ADMINS:
        a = httpx.Client(base_url=BASE, timeout=60)
        assert a.post(f"/{app}/api/admin/login", json={"password": PW}).status_code == 200
        _ADMINS[app] = a
    return _ADMINS[app]


def _provision(app, deal, hs):
    body = {"deal_id": deal, "hubspot_deal_id": hs, "source": "pending_cw", "is_test": True, "practice_name": "Synthetic Test Clinic LLC",
            "contact_name": "Test Person", "contact_email": "kickoff.test@example.com", "unified": False}   # legacy standalone form
    body.update({"credentialing_sold": True} if app == "cred" else {"rcm_purchased": 1, "rcm_sold": "Yes"})
    r = _sync(app).post("/api/sync/provision", json=body)
    assert r.status_code == 200, r.text
    p = r.json()
    return {"id": p["id"], "token": p["link"].rsplit("/", 1)[1]}


@pytest.fixture()
def deal():
    hs = str(random.randint(10**11, 10**12 - 1))
    d = 980_000_000 + random.randint(0, 999_999)
    made = []
    yield {"deal": d, "hs": hs, "made": made}
    for app, sid in made:
        _admin(app).delete(f"/{app}/api/admin/submissions/{sid}", params={"confirm": "DELETE"})


# ----------------------------------------------------------------------------- quick-pay on the payment page
def test_quick_pay_offer_and_deadline(deal):
    f = _provision("cred", deal["deal"], deal["hs"]); deal["made"].append(("cred", f["id"]))
    s, c, a = _sync("cred"), httpx.Client(base_url=f"{BASE}/cred", timeout=60), _admin("cred")
    out = s.post("/api/sync/deal-recap", json={"deal_id": deal["deal"], "publish": True, "recap": recap(TODAY.isoformat())}).json()
    assert out["quick_pay"]["percent"] == 5 and out["quick_pay"]["discounted_cents"] == 408500 and out["quick_pay"]["available"] is True
    p = c.get(f"/api/f/{f['token']}").json()["payments"]
    qp = p["quick_pay"]
    assert qp["available"] and qp["discounted"] == "$4,085" and qp["savings"] == "$215" and qp["total"] == "$4,300"
    assert qp["deadline"] == billing.add_business_days(TODAY, 10).isoformat()
    assert [x["amount_cents"] for x in p["items"]] == [215000]                         # first payment only (no later installment or monthly)
    assert p["first_payment"]["due_now_cents"] == 215000 and p["first_payment"]["setup_cents"] == 430000
    if not p["stripe_enabled"]:
        r = c.post(f"/api/f/{f['token']}/invoice/create", json={"kind": "quick_pay_full"})
        assert r.status_code == 503 and "will be sent" in r.json()["detail"].lower()
    b = a.get(f"/cred/api/admin/submissions/{f['id']}").json()["billing"]
    assert b["billing"]["payment_option_label"] == "Not chosen yet" and b["quick_pay"]["available"] is True
    assert any("Quick-pay discount: 5%" in n for n in b["recap"]["schedule_notes"])
    # signed 30 days ago: the window has closed, the option is hidden and checkout refuses it
    old = (TODAY - dt.timedelta(days=30)).isoformat()
    s.post("/api/sync/deal-recap", json={"deal_id": deal["deal"], "recap": recap(old)})
    p = c.get(f"/api/f/{f['token']}").json()["payments"]
    assert p["quick_pay"] is None
    assert c.post(f"/api/f/{f['token']}/pay-in-full/checkout").status_code == 409
    # back inside the window; a standard payment first also hides the option
    s.post("/api/sync/deal-recap", json={"deal_id": deal["deal"], "recap": recap(TODAY.isoformat())})
    first = c.get(f"/api/f/{f['token']}").json()["payments"]["items"][0]
    b = a.post(f"/cred/api/admin/payments/{first['id']}/mark-paid", json={"note": "synthetic"}).json()
    assert b["billing"]["payment_option_label"] == "Standard schedule"
    assert c.get(f"/api/f/{f['token']}").json()["payments"]["quick_pay"] is None
    a.post(f"/cred/api/admin/payments/{first['id']}/mark-paid", json={"undo": True})


def test_quick_pay_offline_record_marks_all_one_time_paid(deal):
    f = _provision("cred", deal["deal"], deal["hs"]); deal["made"].append(("cred", f["id"]))
    s, c, a = _sync("cred"), httpx.Client(base_url=f"{BASE}/cred", timeout=60), _admin("cred")
    s.post("/api/sync/deal-recap", json={"deal_id": deal["deal"], "publish": True, "recap": recap(TODAY.isoformat())})
    b = a.post(f"/cred/api/admin/submissions/{f['id']}/quick-pay/mark-paid", json={"note": "synthetic check"}).json()
    one = [p for p in b["payments"] if p["kind"] == "one_time"]
    assert all(p["status"] == "paid" and p["paid_option"] == "quick_pay_full" for p in one)
    assert sum(p["paid_cents"] for p in one) == 408500
    assert [p["status"] for p in b["payments"] if p["kind"] == "maintenance"] == ["waiting"]   # maintenance never discounted / untouched
    assert b["billing"]["payment_option"] == "quick_pay_full" and "quick-pay" in b["billing"]["payment_option_label"]
    p = c.get(f"/api/f/{f['token']}").json()["payments"]
    assert p["quick_pay"]["used"] is True and p["payment_option"] == "quick_pay_full" and p["paid_cents"] == 408500


@pytest.mark.skipif(not WH, reason="needs STRIPE_WEBHOOK_SECRET_FOR_TESTS (local server only)")
def test_quick_pay_webhook_marks_all_paid(deal):
    f = _provision("cred", deal["deal"], deal["hs"]); deal["made"].append(("cred", f["id"]))
    s, c, a = _sync("cred"), httpx.Client(base_url=f"{BASE}/cred", timeout=60), _admin("cred")
    s.post("/api/sync/deal-recap", json={"deal_id": deal["deal"], "publish": True, "recap": recap(TODAY.isoformat())})
    ids = [p["id"] for p in a.get(f"/cred/api/admin/submissions/{f['id']}").json()["billing"]["payments"] if p["kind"] == "one_time"]
    ev = {"id": f"evt_test_{random.randint(1, 10**9)}", "type": "checkout.session.completed",
          "data": {"object": {"id": "cs_test_synthetic_full", "mode": "payment", "payment_status": "paid", "status": "complete", "amount_total": 408500,
                              "customer": "cus_test_synthetic", "payment_intent": None,
                              "metadata": {"app": "cred", "submission_id": str(f["id"]), "kind": "pay_in_full", "payment_ids": ",".join(map(str, ids)),
                                           "expected_cents": "408500", "percent": "5"}}}}
    raw = json.dumps(ev).encode()
    r = httpx.post(f"{BASE}/rcm/api/stripe/webhook", content=raw, headers={"stripe-signature": billing.sign_payload(raw, WH)})   # either endpoint routes by app
    assert r.status_code == 200 and r.json()["handled"] is True
    b = a.get(f"/cred/api/admin/submissions/{f['id']}").json()["billing"]
    assert [p["status"] for p in b["payments"]] == ["paid", "paid", "waiting"] and b["billing"]["payment_option"] == "quick_pay_full"
    assert b["billing"]["quick_pay_cents"] == 408500


# ----------------------------------------------------------------------------- RCM parity
def test_rcm_answers_survive_reorder_yes_no_and_county(deal):
    f = _provision("rcm", deal["deal"], deal["hs"]); deal["made"].append(("rcm", f["id"]))
    c = httpx.Client(base_url=f"{BASE}/rcm", timeout=60)
    st = c.get(f"/api/f/{f['token']}").json()
    ans = st["answers"]
    ans["group"].update(group_type="brand_new", pps_credentialing="Y", treats_medicare="Y", medicare_group_ptan="N/A", type2_npi="1234567893", location_count="1")
    ans["billing"]["procedure_summary"] = "N/A"
    ans["payers"]["in_network_text"] = "N/A"
    ans["locations"] = [{"street1": "1 Test Way", "city": "Testville", "state": "WA", "zip": "98000", "county": "Test", "group_npi": "1234567893"}]
    st = c.put(f"/api/f/{f['token']}/answers", json={"answers": ans, "step": 8}).json()
    assert st["current_step"] == 8                                                   # new section id is accepted
    for k in ("group.medicare_group_ptan", "billing.procedure_summary", "payers.in_network_text", "locations.0.group_npi", "group.type2_npi"):
        assert k not in st["errors"], k
    st2 = c.get(f"/api/f/{f['token']}").json()
    assert st2["answers"]["locations"][0]["county"] == "Test" and st2["answers"]["group"]["medicare_group_ptan"] == "N/A"
    by = {int(k): v for k, v in st2["errors_by_step"].items()}
    assert "group.tin" in by.get(8, []) and "uploads.w9" in by.get(8, [])            # moved to "Locations, tax ID & documents"
    assert all(not k.startswith("locations.") for k in by.get(1, []))
    assert st2["recap"] is None and st2["payments"] is None and "lookups" in st2


def test_rcm_lookups_and_ui(deal):
    f = _provision("rcm", deal["deal"], deal["hs"]); deal["made"].append(("rcm", f["id"]))
    c = httpx.Client(base_url=f"{BASE}/rcm", timeout=60)
    z = c.get(f"/api/f/{f['token']}/zip/98101").json()
    assert z["result"] in ("found", "error")
    if z["result"] == "found":
        assert z["city"] == "Seattle" and z["state"] == "WA"
    assert c.post(f"/api/f/{f['token']}/address-verify", json={"street1": "1600 Pennsylvania Ave NW", "city": "Washington", "state": "DC", "zip": "20500"}).json()["result"] in ("found", "error", "not_found")
    assert c.get(f"/api/f/{f['token']}/npi-search", params={"last": "smith", "state": "WA"}).json()["result"] in ("found", "error", "not_found")
    assert c.get(f"/api/f/{f['token']}/npi/123").status_code == 400
    assert c.get("/api/f/" + "x" * 43 + "/zip/98101").status_code == 404
    html = httpx.get(f"{BASE}/rcm/f/{f['token']}").text
    assert "kickoff-ui.js" in html and 'id="pct"' in html and "kickoff.css" in html
    js = httpx.get(f"{BASE}/rcm/static/wizard.js").text
    assert "const ORDER = [1, 4, 3, 5, 2, 8]" in js and "data-yn" in js and "zipAutofill" in js
    assert httpx.get(f"{BASE}/suite-static/kickoff-ui.js").status_code == 200


def test_rcm_recap_payments_and_billing_home(deal):
    s = _sync("rcm")
    f = _provision("rcm", deal["deal"], deal["hs"]); deal["made"].append(("rcm", f["id"]))
    c = httpx.Client(base_url=f"{BASE}/rcm", timeout=60)
    # deal with a Credentialing form too: billed there, RCM shows the recap and points to it
    out = s.post("/api/sync/deal-recap", json={"deal_id": deal["deal"], "publish": True, "billing_home": "cred", "recap": recap(TODAY.isoformat())}).json()
    assert out["billing_home"] == "cred" and out["payments"] == []
    st = c.get(f"/api/f/{f['token']}").json()
    assert st["recap"]["summary"] and st["payments"]["billed_elsewhere"] == "cred" and st["payments"]["items"] == []
    # RCM-only deal: billed in the RCM form with the same schedule + quick-pay
    out = s.post("/api/sync/deal-recap", json={"deal_id": deal["deal"], "billing_home": "rcm", "recap": recap(TODAY.isoformat())}).json()
    assert [p["amount_cents"] for p in out["payments"]] == [215000, 215000, 10000] and out["payments"][0]["kind"] == "one_time"
    st = c.get(f"/api/f/{f['token']}").json()
    assert st["payments"]["quick_pay"]["discounted_cents"] == 408500 and st["payments"]["items"][0]["label"].startswith("Initial RCM setup")
    a = _admin("rcm")
    b = a.get(f"/rcm/api/admin/submissions/{f['id']}").json()["billing"]
    assert b["app"] == "rcm" and b["recap"]["billing_home"] == "rcm" and b["quick_pay"]["available"] is True
    assert c.put(f"/api/f/{f['token']}/recap-confirm", json={"confirmed": "Y"}).json()["recap"]["confirmed"] == "Y"
    pays = s.get("/api/sync/payments", params={"deal_id": deal["deal"]}).json()
    assert pays["billing_home"] == "rcm" and pays["recap_confirmed"] == "Y"
