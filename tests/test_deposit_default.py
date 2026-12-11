"""MSA 25-30% deposit range -> 25% default (Scott 2026-12-11); no terms -> due on receipt. Pure unit tests, synthetic data only.
Usage: .venv/bin/python -m pytest -q --tb=no tests/test_deposit_default.py"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cred_app import billing, qb  # noqa: E402

TODAY = dt.date(2026, 12, 11)
RANGE = {"kind": "deposit", "source": "msa", "text": "a non-refundable deposit of 25-30% of the total project fee is due upon engagement.",
         "percent_min": 25.0, "percent_max": 30.0, "due": "upon_engagement"}
RECEIPT = {"kind": "due_timing", "source": "msa", "text": "Invoices are due upon receipt.", "due": "upon_receipt"}
PLAN = {"kind": "payment_plan", "text": "50% up front and 50% due in 90 days.",
        "deposits": [{"percent": 50.0, "due": "upon_acceptance"}, {"percent": 50.0, "due": "days_after:90"}]}


def rec(items, lines=None):
    lines = lines or [{"name": "Synthetic Setup A", "qty": 1, "unit_price": 3000, "line_total": 3000, "billing_type": "one-time"},
                      {"name": "Synthetic Setup B", "qty": 1, "unit_price": 1333, "line_total": 1333, "billing_type": "one-time"}]
    return {"line_items": lines, "one_time_total": sum(x["line_total"] for x in lines), "payment_terms": {"items": items}}


def test_range_only_first_payment_25():
    fp = billing.first_payment(rec([RANGE, RECEIPT]), TODAY)
    assert fp["reason"] == "msa_deposit_default" and fp["available"] and not fp["ambiguous"]
    assert fp["first_cents"] == round(433300 * 0.25) and sum(l["due_cents"] for l in fp["lines"]) == fp["first_cents"]
    assert any("25%" in t for t in fp["terms"])


def test_schedule_and_qb_plan_agree_with_first_payment():
    r = rec([RANGE])
    fp = billing.first_payment(r, TODAY)
    rows, notes = billing.build_schedule(r, TODAY, TODAY)
    one = [x for x in rows if x["kind"] == "one_time"]
    assert [x["amount_cents"] for x in one] == [fp["first_cents"], 433300 - fp["first_cents"]]
    assert one[1]["due_rule"] == "on_project_complete" and one[1]["due_date"] is None
    plan = qb.invoice_plan(r, "P-99999", TODAY, TODAY)
    inv = plan["invoices"]
    assert inv[0]["total_cents"] == fp["first_cents"] and inv[0]["not_before"] is None
    assert inv[1]["on_complete"] and inv[1]["not_before"] is None           # held until the project is complete
    done = qb.invoice_plan(r, "P-99999", TODAY, TODAY, project_complete_on="2027-03-01")
    assert done["invoices"][1]["not_before"] == "2027-03-01"


def test_plan_and_signature_still_win():
    fp = billing.first_payment(rec([RANGE, PLAN]), TODAY)
    assert fp["reason"] == "payment_plan" and fp["percent"] == 50
    sig = rec([RANGE])
    sig["payment_terms_raw"] = "The setup fee is due upon signature of this agreement."
    fp2 = billing.first_payment(sig, TODAY)
    assert fp2["reason"] == "due_upon_signature" and fp2["first_cents"] == 433300


def test_missing_terms_full_due_on_receipt():
    r = rec([])
    fp = billing.first_payment(r, TODAY)
    assert fp["reason"] == "missing_terms_due_on_receipt" and fp["first_cents"] == 433300 and fp["available"]
    rows, _ = billing.build_schedule(r, TODAY, TODAY)
    assert [x["amount_cents"] for x in rows if x["kind"] == "one_time"] == [433300]


def test_equal_min_max_is_not_a_range():
    fixed = dict(RANGE, percent_min=30.0, percent_max=30.0)
    assert billing.deposit_default_percent({"items": [fixed]}) is None
