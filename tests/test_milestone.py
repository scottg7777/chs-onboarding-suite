"""Early official-customer milestone: purchase confirm, identity basics, first payment (pay or skip), gate.
Usage: BASE=http://127.0.0.1:8097 .venv/bin/python -m pytest -q --tb=no tests/test_milestone.py
Synthetic data only (is_test); deletes what it creates. Never prints secrets or private links."""
import json
import os
import random
import sys

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cred_app import billing, milestone  # noqa: E402
from tests.test_first_payment import LALL, WILLOW, _recap_from  # noqa: E402
from tests.test_unified_intake import IDENTITY  # noqa: E402

BASE = os.environ.get("BASE", "http://127.0.0.1:8097").rstrip("/")
CRED = dict(l.strip().split("=", 1) for l in open(os.environ.get("CRED_ENV", "/workspace/cred-implementation/.secrets/admin.env")) if "=" in l)
RCM = dict(l.strip().split("=", 1) for l in open(os.environ.get("RCM_ENV", "/workspace/rcm-onboarding/.secrets/admin.env")) if "=" in l)
PW = RCM["ADMIN_PASSWORD"]
WH = os.environ.get("STRIPE_WEBHOOK_SECRET_FOR_TESTS", "")

_ADMINS = {}


def _admin():
    if "cred" not in _ADMINS:
        a = httpx.Client(base_url=BASE, timeout=60)
        assert a.post("/cred/api/admin/login", json={"password": PW}).status_code == 200
        _ADMINS["cred"] = a
    return _ADMINS["cred"]


def _sync():
    return httpx.Client(base_url=f"{BASE}/cred", timeout=60, headers={"Authorization": f"Bearer {CRED['SYNC_TOKEN']}"})


def _provision(products=("credentialing",)):
    d = 980_000_000 + random.randint(0, 999_999)
    body = {"deal_id": d, "hubspot_deal_id": str(random.randint(10**11, 10**12 - 1)), "products": list(products),
            "is_test": True, "source": "pending_cw", "practice_name": "Synthetic Milestone Clinic PLLC",
            "contact_name": "Test Person", "contact_email": "milestone.test@example.com"}
    r = _sync().post("/api/sync/intake", json=body)
    assert r.status_code == 200, r.status_code
    out = r.json()
    return body, out, out["link"].rsplit("/", 1)[1]


def _cleanup(out):
    sid = out.get("host_submission_id") or out.get("id")
    if sid:
        _admin().delete(f"/cred/api/admin/submissions/{sid}", params={"confirm": "DELETE"})


def _basics():
    a = {k: IDENTITY[k] for k in ("contact", "situation", "business", "practice", "locations")}
    a["business"] = dict(a["business"], dba_yn="N")
    # onboarding v2 step 3: a credentialing deal also needs its payers before the project is created
    a["payers"] = {"mode": "know", "selected": {"synthetic_plan": {"name": "Synthetic Health Plan", "group": "Commercial", "states": ["WA"],
                                                                     "stedi_payer_id": "", "in_network": "no"}}}
    return a


def test_basics_minimum_fields():
    assert "Legal business name" in milestone.basics_missing({}, False)
    a = _basics()
    assert milestone.basics_complete(a, True)
    assert not milestone.basics_complete(a, False)  # EIN registered, TIN not on file
    a["situation"]["ein_registered"] = "N"
    assert milestone.basics_complete(a, False)
    a["business"]["dba_yn"] = "Y"
    a["business"]["dba_name"] = ""
    assert "DBA name" in milestone.basics_missing(a, False)
    a["business"]["npi_status"] = "need"
    a["business"]["type2_npi"] = ""
    a["business"]["dba_yn"] = "N"
    assert milestone.basics_complete(a, False)


def test_payment_status_paid_wins_over_skip():
    it = {"payment_skipped_at": "2026-12-01T00:00:00+00:00"}
    paid = {"first_payment": {"paid": True, "paid_at": "2026-12-01T12:00:00+00:00"}}
    st = milestone.payment_status(paid, it)
    assert st["code"] == "paid" and st["done"]
    skip = milestone.payment_status({"first_payment": {"available": True, "reason": "payment_plan"}}, it)
    assert skip["code"] == "skipped" and skip["done"]
    zero = milestone.payment_status({"first_payment": {"reason": "no_setup_due", "available": False}}, {})
    assert zero["code"] == "no_setup_due" and zero["done"]
    due = milestone.payment_status({"first_payment": {"available": True, "reason": "payment_plan"}}, {})
    assert due["code"] == "due" and not due["done"]
    amb = milestone.payment_status({"first_payment": {"ambiguous": True, "available": False}}, {})
    assert amb["code"] == "needs_review" and not amb["done"]


def test_section_order_and_no_auto_confirm_on_get():
    body, out, tok = _provision()
    try:
        c = httpx.Client(base_url=BASE, timeout=60)
        st = c.get(f"/cred/api/f/{tok}").json()
        ids = [s["id"] for s in st["intake"]["sections"] if s["id"] != 15]
        assert [i for i in ids if i != 15][:8] == [10, 7, 16, 17, 11, 12, 13, 14]       # onboarding v2 steps, then project tasks
        assert st["milestone"]["customer_confirmed"] is False
        assert st["milestone"]["purchase_confirmed"] is False
        # Existing identity answers count toward the gate but do not stamp confirmation on GET.
        c.put(f"/cred/api/f/{tok}/answers", json={"answers": _basics(), "step": 10, "sensitive": {"business.tin": "12-3456789"}})
        rec = _recap_from(LALL)
        _sync().post("/api/sync/deal-recap", json={"deal_id": body["deal_id"], "publish": True, "recap": rec})
        st = c.get(f"/cred/api/f/{tok}").json()
        assert st["milestone"]["identity_basics"] is True
        assert st["milestone"]["customer_confirmed"] is False
        assert st["milestone"]["customer_confirmed_at"] is None
        # Recap exists, purchase not yet confirmed
        assert st["recap"] and st["recap"]["confirmed"] in ("", None)
    finally:
        _cleanup(out)


def test_flag_does_not_meet_gate_and_does_not_block():
    body, out, tok = _provision()
    try:
        c = httpx.Client(base_url=BASE, timeout=60)
        rec = _recap_from(LALL)
        _sync().post("/api/sync/deal-recap", json={"deal_id": body["deal_id"], "publish": True, "recap": rec})
        r = c.put(f"/cred/api/f/{tok}/recap-confirm", json={"confirmed": "N", "correction": "Qty looks high"})
        assert r.status_code == 200
        st = r.json()
        assert st["recap"]["confirmed"] == "N"
        assert st["milestone"]["purchase_flagged"] is True
        assert st["milestone"]["purchase_confirmed"] is False
        assert st["milestone"]["gate_ready"] is False
    finally:
        _cleanup(out)


def test_skip_path_stamps_official_customer():
    body, out, tok = _provision()
    try:
        c = httpx.Client(base_url=BASE, timeout=60)
        rec = _recap_from(LALL)
        _sync().post("/api/sync/deal-recap", json={"deal_id": body["deal_id"], "publish": True, "recap": rec})
        c.put(f"/cred/api/f/{tok}/answers", json={"answers": _basics(), "step": 10, "sensitive": {"business.tin": "12-3456789"}})
        assert c.put(f"/cred/api/f/{tok}/recap-confirm", json={"confirmed": "Y"}).status_code == 200
        st = c.post(f"/cred/api/f/{tok}/invoice/skip").json()
        assert st["milestone"]["payment"]["status"] == "skipped"
        assert st["milestone"]["gate_ready"] is True
        assert st["milestone"]["customer_confirmed"] is True and st["milestone"]["customer_confirmed_at"]
        # Idempotent
        again = c.post(f"/cred/api/f/{tok}/invoice/skip").json()
        assert again["milestone"]["customer_confirmed_at"] == st["milestone"]["customer_confirmed_at"]
        # Admin
        adm = _admin().get(f"/cred/api/admin/submissions/{out['host_submission_id']}").json()
        ms = adm["intake"]["milestone"]
        assert ms["purchase_confirmed"] and ms["identity_basics"] and ms["payment"]["status"] == "skipped"
        assert ms["customer_confirmed"]
        # Sync feed has identity but never a TIN
        feed = _sync().get("/api/sync/intakes").json()
        row = next(x for x in feed["intakes"] if x["intake_id"] == out.get("intake_id") or x["host_submission_id"] == out["host_submission_id"])
        assert row["milestone"]["customer_confirmed"]
        assert "12-3456789" not in json.dumps(row)
        assert "987654321" not in json.dumps(row)
        assert row["milestone"]["identity"]["legal_name"] == "Synthetic Unified Clinic PLLC"
        # UI copy
        js = httpx.get(f"{BASE}/suite-static/kickoff-ui.js").text
        assert "Skip payment for now" in js and "Confirm purchase" in js and "Something looks wrong" in js
        wiz = httpx.get(f"{BASE}/cred/static/wizard.js").text
        assert "<b>Your project has been created.</b>" in wiz and "Please continue to complete the required data as soon as possible." in wiz
        assert "the sooner we can fully complete ${projectWord}." in wiz
        assert 'credSold() ? "your credentialing project" : "your project"' in wiz
        assert "Finish the rest anytime — your answers save automatically" not in wiz
        assert "Identity basics" in wiz
        skip_fn = wiz.split('case "skip-payment"')[1].split('case "')[0]
        assert "/invoice/skip" in skip_fn and "go(nextOf(step))" in skip_fn
    finally:
        _cleanup(out)


def test_zero_due_stamps_when_purchase_confirmed():
    """$0 / no_setup_due completes the payment step. GET never stamps; confirming the purchase
    after identity is complete (or acknowledging the payment step) does."""
    body, out, tok = _provision()
    try:
        c = httpx.Client(base_url=BASE, timeout=60)
        rec = _recap_from(WILLOW)
        _sync().post("/api/sync/deal-recap", json={"deal_id": body["deal_id"], "publish": True, "recap": rec})
        c.put(f"/cred/api/f/{tok}/answers", json={"answers": _basics(), "step": 10, "sensitive": {"business.tin": "12-3456789"}})
        st = c.get(f"/cred/api/f/{tok}").json()
        assert st["payments"]["first_payment"]["reason"] == "no_setup_due"
        assert st["milestone"]["payment"]["status"] == "no_setup_due"
        assert st["milestone"]["customer_confirmed_at"] is None
        st = c.put(f"/cred/api/f/{tok}/recap-confirm", json={"confirmed": "Y"}).json()
        assert st["milestone"]["gate_ready"] is True
        assert st["milestone"]["customer_confirmed_at"]
        # acknowledge is idempotent
        again = c.post(f"/cred/api/f/{tok}/milestone/acknowledge").json()
        assert again["milestone"]["customer_confirmed_at"] == st["milestone"]["customer_confirmed_at"]
    finally:
        _cleanup(out)


@pytest.mark.skipif(not WH, reason="needs STRIPE_WEBHOOK_SECRET_FOR_TESTS (local server only)")
def test_paid_webhook_stamps_official_customer():
    body, out, tok = _provision()
    try:
        c = httpx.Client(base_url=f"{BASE}/cred", timeout=60)
        rec = _recap_from(LALL)
        _sync().post("/api/sync/deal-recap", json={"deal_id": body["deal_id"], "publish": True, "recap": rec})
        httpx.Client(base_url=BASE, timeout=60).put(
            f"/cred/api/f/{tok}/answers", json={"answers": _basics(), "step": 10, "sensitive": {"business.tin": "12-3456789"}})
        httpx.Client(base_url=BASE, timeout=60).put(f"/cred/api/f/{tok}/recap-confirm", json={"confirmed": "Y"})
        st = c.get(f"/api/f/{tok}").json()
        items = st["payments"]["items"]
        first = items[0]
        ev = {"id": f"evt_ms_{random.randint(1, 10**9)}", "type": "invoice.paid",
              "data": {"object": {"id": "in_test_milestone", "status": "paid", "paid": True,
                                  "amount_paid": first.get("amount_cents") or 212500, "customer": "cus_test_milestone",
                                  "hosted_invoice_url": "https://invoice.stripe.com/i/test",
                                  "metadata": {"app": "cred", "submission_id": str(out["host_submission_id"]),
                                               "kind": "first_payment", "payment_id": str(first["id"]),
                                               "expected_cents": str(first.get("amount_cents") or 212500)}}}}
        raw = json.dumps(ev).encode()
        r = c.post("/api/stripe/webhook", content=raw, headers={"stripe-signature": billing.sign_payload(raw, WH),
                                                                "content-type": "application/json"})
        assert r.status_code == 200 and r.json()["handled"] is True
        st = httpx.Client(base_url=BASE, timeout=60).get(f"/cred/api/f/{tok}").json()
        assert st["payments"]["first_payment"]["paid"] is True
        assert st["milestone"]["payment"]["status"] == "paid"
        assert st["milestone"]["customer_confirmed_at"]
    finally:
        _cleanup(out)
