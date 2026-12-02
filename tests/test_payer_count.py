"""Purchased payer count from qty>0 Qwilr lines, shown as 'Select X Payers' with categories kept open.
Usage: BASE=http://127.0.0.1:8097 .venv/bin/python -m pytest -q --tb=no tests/test_payer_count.py
Synthetic data only (is_test); deletes what it creates. Secrets and private links are never printed."""
import os
from pathlib import Path

import httpx
import pytest

import test_kickoff as K

form = K.form
from cred_app.billing import purchased_payer_count

BASE = os.environ.get("BASE", "http://127.0.0.1:8097").rstrip("/")
ROOT = Path(__file__).resolve().parents[1]


def test_derives_package_cap_and_does_not_guess():
    madenu = [
        {"name": "New Practice Contracting 5 payers | Includes 1 Provider", "qty": 1},
        {"name": "Add an Additional Provider to the practice with 5 payers", "qty": 1},
        {"name": "Monthly Credentialing Maintenance at $50/Provider/Month", "qty": 2},
    ]
    talami = [
        {"name": "Credentialing Audit & Maintenance Implementation $450.00 per provider before discount", "qty": 18},
        {"name": "Credentialing Maintenance up to 15 payers $60.00 per provider per month", "qty": 18},
    ]
    lall = [{"name": "New Practice Contracting up to 15 payers", "qty": 1}, {"name": "", "qty": 1}]
    willow = [
        {"name": "7.5% of total Monthly Collections - Revenue cycle management fee calculated as a percentage of monthly collections. Monthly billing will be 7.5% or $350.00, whichever is greater. Includes Eligibility & Benefit Verification and Prior Authorization and CPT Coding.", "qty": 1},
        {"name": "RCM Implementation -", "qty": 1},
    ]
    assert purchased_payer_count(madenu)["count"] == 5
    assert purchased_payer_count(talami)["count"] == 15
    assert purchased_payer_count(lall)["count"] == 15
    w = purchased_payer_count(willow)
    assert w["count"] is None and "could not be determined" in w["flag"]
    assert purchased_payer_count([
        {"name": "New Practice Contracting up to 15 payers", "qty": 1},
        {"name": "Additional payers", "qty": 3},
    ])["count"] == 18
    assert purchased_payer_count([
        {"name": "New Practice Contracting 5 payers", "qty": 1},
        {"name": "Add 2 additional payers", "qty": 1},
    ])["count"] == 7
    conflict = purchased_payer_count([
        {"name": "New Practice Contracting 5 payers", "qty": 1},
        {"name": "New Practice Contracting up to 15 payers", "qty": 1},
    ])
    assert conflict["count"] is None and "Conflicting" in conflict["flag"]
    assert purchased_payer_count([
        {"name": "Contract Analysis & Negotiation, Per Contract - payer contract analysis", "qty": 2},
    ])["count"] is None
    assert purchased_payer_count([
        {"name": "New Practice Contracting 5 payers", "qty": 0},
        {"name": "New Practice Contracting up to 15 payers", "qty": 1},
    ])["count"] == 15


def test_wizard_select_x_header_keeps_categories_open():
    js = (ROOT / "cred_app/static/wizard.js").read_text()
    css = (ROOT / "cred_app/static/app.css").read_text()
    admin = (ROOT / "suite/static/kickoff-admin.js").read_text()
    assert "Select ${cap} Payers" in js
    assert "Insurance plans (payers)" in js  # fallback when X is unknown
    assert "Selected ${nSel} of ${cap}" in js
    assert "payer-over" in js and "don't block" not in js.lower() or "You can keep these" in js
    assert 'section class="pgroup"' in js
    assert 'g.group === "Government" ? "open"' not in js
    assert "<details" not in js.split("7() {")[1].split("8() {")[0]
    assert ".pgroup" in css and "payer-progress" in css
    assert "Payer count not determined" in admin or "payer_count_flag" in admin
    assert "Purchased payers" in admin


def test_recap_stores_derived_count_and_flags_when_unknown(form):
    s, a, tok = K._sync(), form["admin"], form["token"]
    c = httpx.Client(base_url=f"{BASE}/cred", timeout=60)
    rec = dict(K.RECAP, payer_count=99)  # pushed number must not be used as a guess over the lines
    r = s.post("/api/sync/deal-recap", json={"deal_id": form["deal"], "publish": True, "recap": rec})
    assert r.status_code == 200, r.status_code
    st = c.get(f"/api/f/{tok}").json()
    assert st["recap"]["payer_count"] == 5
    assert st["recap"]["payer_count_source"] == "qwilr_lines"
    assert any("5 payers" in (x.get("name") or "") for x in st["recap"]["payer_count_lines"])
    b = a.get(f"/cred/api/admin/submissions/{form['id']}").json()["billing"]["recap"]
    assert b["payer_count"] == 5 and not b.get("payer_count_flag")

    empty = dict(K.RECAP, payer_count=12, line_items=[
        {"name": "RCM Implementation -", "qty": 1, "unit_price": 0, "line_total": 0, "billing_type": "one-time"},
        {"name": "7.5% of total Monthly Collections", "qty": 1, "unit_price": 350, "line_total": 350, "billing_type": "recurring"},
    ])
    r = s.post("/api/sync/deal-recap", json={"deal_id": form["deal"], "publish": True, "recap": empty})
    assert r.status_code == 200, r.status_code
    st = c.get(f"/api/f/{tok}").json()
    assert st["recap"]["payer_count"] is None
    assert "could not be determined" in (st["recap"].get("payer_count_flag") or "")
    b = a.get(f"/cred/api/admin/submissions/{form['id']}").json()["billing"]["recap"]
    assert b["payer_count"] is None and b.get("payer_count_flag")
