"""QuickBooks invoice math from synthetic Qwilr agreements (pure functions; no server, no QuickBooks).
Usage: .venv/bin/python -m pytest -q --tb=no tests/test_qb_invoices.py"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cred_app import billing, qb  # noqa: E402

TODAY = dt.date(2026, 12, 9)
RECEIPT = {"kind": "due_timing", "source": "msa", "text": "Invoices are due upon receipt.", "due": "upon_receipt"}
SPLIT_30_70 = {"kind": "payment_plan", "text": "30% deposit upon signing, balance (70%) due 60 days after signing.",
               "deposits": [{"percent": 30.0, "due": "upon_acceptance"}, {"percent": 70.0, "due": "days_after:60"}]}
QP = {"kind": "discount", "source": "msa", "text": "Quick Pay Discount: Upfront payment of the full annual or project fee within ten (10) business days qualifies for up to a 5% discount"}
SYN = {
    "line_items": [
        # per-provider setup at the signed, discounted price (list $500 -> signed $450 x 3 providers)
        {"name": "Credentialing Implementation per provider ($500 list, 10% discount)", "qty": 3, "unit_price": 500, "line_total": 1350, "billing_type": "one-time"},
        # discount given as a percent, no line_total stored
        {"name": "New Practice Contracting setup", "qty": 1, "unit_price": 2000, "discount_percent": 15, "billing_type": "one-time"},
        # zero-quantity option the customer did not pick
        {"name": "Contract Analysis & Negotiation, Per Contract", "qty": 0, "unit_price": 3000, "line_total": 0, "billing_type": "one-time"},
        # recurring per provider
        {"name": "Monthly Credentialing Maintenance at $60/Provider/Month", "qty": 3, "unit_price": 60, "line_total": 180, "billing_type": "recurring", "billing_frequency": "monthly"},
    ],
    "one_time_total": 3050, "recurring_monthly": 180,
    "payment_terms": {"items": [SPLIT_30_70, RECEIPT, QP]},
}


def _plan(recap=SYN, paid=None, bill=None, done=None):
    return qb.invoice_plan(recap, "P-00042", TODAY, TODAY, paid or [], bill or {}, done)


def test_signed_prices_discounts_and_quantities():
    assert billing.line_amount_cents(SYN["line_items"][0]) == 135000             # signed line_total wins
    assert billing.line_amount_cents(SYN["line_items"][1]) == 170000             # 2000 less 15%
    assert billing.line_amount_cents({"qty": 2, "unit_price": 100, "discount_amount": 25}) == 17500
    p = _plan()
    assert p["one_time_cents"] == 305000                                         # qty-0 line excluded


def test_deposit_split_invoices_now_and_later():
    p = _plan()
    inv1, inv2 = p["invoices"]
    assert (inv1["doc_number"], inv1["total_cents"], inv1["txn_date"], inv1.get("not_before")) == ("P-00042-1", 91500, "2026-12-09", None)
    assert (inv2["doc_number"], inv2["total_cents"], inv2["due_date"], inv2["not_before"]) == ("P-00042-2", 213500, "2027-02-07", "2027-02-07")
    for inv in (inv1, inv2):
        assert round(sum(ln["Amount"] for ln in inv["lines"]), 2) == inv["total_cents"] / 100    # lines add up exactly
    assert [ln["Amount"] for ln in inv1["lines"]] == [405.0, 510.0]              # 30% of 1350 and of 1700
    assert "installment 1 of 2" in inv1["lines"][0]["Description"]
    assert inv1["lines"][0]["SalesItemLineDetail"]["ItemRef"]["name"] == qb.setup_item()


def test_recurring_starts_at_project_completion_per_provider():
    r = _plan()["recurring"]
    assert r["monthly_cents"] == 18000 and r["start_date"] is None              # waits for project completion
    ln = r["lines"][0]
    assert ln["Amount"] == 180.0 and ln["SalesItemLineDetail"]["Qty"] == 3 and ln["SalesItemLineDetail"]["UnitPrice"] == 60.0
    assert _plan(done="2027-03-01")["recurring"]["start_date"] == "2027-03-01"
    assert not any("Maintenance" in ln["Description"] for inv in _plan()["invoices"] for ln in inv["lines"])   # never on setup invoices


def test_stripe_payments_apply_to_matching_invoice():
    paid = [{"seq": 1, "kind": "one_time", "status": "paid", "paid_cents": 91500, "amount_cents": 91500, "paid_at": "2026-12-10T18:00:00+00:00",
             "stripe_payment_intent": "pi_synthetic_1"},
            {"seq": 2, "kind": "one_time", "status": "due", "amount_cents": 213500}]
    pm = _plan(paid=paid)["payments"]
    assert pm == [{"key": "payment:1", "invoice_key": "invoice:1", "amount_cents": 91500, "txn_date": "2026-12-10", "ref": "pi_synthetic_1"}]


def test_quick_pay_in_full_is_one_discounted_invoice_and_payment():
    paid = [{"seq": 1, "kind": "one_time", "status": "paid", "paid_cents": 289750, "paid_at": "2026-12-10", "stripe_session_id": "cs_synthetic"},
            {"seq": 2, "kind": "one_time", "status": "paid", "paid_cents": 0, "paid_at": "2026-12-10"}]
    p = _plan(paid=paid, bill={"payment_option": "quick_pay_full", "quick_pay_percent": 5.0, "quick_pay_cents": 289750})
    assert len(p["invoices"]) == 1
    inv = p["invoices"][0]
    assert inv["total_cents"] == 289750 and inv["lines"][-1]["DetailType"] == "DiscountLineDetail" and inv["lines"][-1]["Amount"] == 152.5
    assert [ln["Amount"] for ln in inv["lines"][:-1]] == [1350.0, 1700.0]
    assert p["payments"][0]["key"] == "payment:full" and p["payments"][0]["amount_cents"] == 289750


def test_full_upfront_and_rcm_minimum():
    one = {"line_items": [{"name": "RCM Implementation setup", "qty": 1, "unit_price": 1500, "line_total": 1500, "billing_type": "one-time"},
                          {"name": "7.5% of total Monthly Collections, or $350.00, whichever is greater", "qty": 1, "unit_price": 350,
                           "line_total": 350, "billing_type": "recurring", "billing_frequency": "monthly"}],
           "payment_terms": {"items": [RECEIPT]}}
    p = _plan(one)
    assert [(i["doc_number"], i["total_cents"]) for i in p["invoices"]] == [("P-00042-1", 150000)]
    assert p["recurring"]["variable"] is True and "minimum" in p["recurring"]["memo"]


def test_payload_shapes_have_no_sensitive_numbers():
    row = {"id": 42, "project_code": "P-00042", "practice_name": "Synthetic Clinic", "legal_name": "Synthetic Clinic PLLC", "hubspot_deal_id": "1", "intake_id": 9}
    ident = {"contact_name": "Jordan Sample", "contact_email": "Jordan@Example.com", "contact_phone": "(555) 201-0000",
             "address": {"street1": "1 Test Way", "city": "Testville", "state": "WA", "zip": "98000"}}
    c = qb.customer_payload(row, ident)
    assert c["match"]["DisplayName"] == "Synthetic Clinic PLLC" and c["match"]["PrimaryEmailAddr"] == "jordan@example.com"
    inv = qb.invoice_payload(row, _plan()["invoices"][0], "jordan@example.com")
    assert inv["match"]["DocNumber"] == "P-00042-1" and inv["Invoice"]["CustomerRef"] == {"value": None, "from": "customer"}
    import json
    blob = json.dumps([c, inv]).lower()
    assert '"tin"' not in blob and "ssn" not in blob and "taxidentifier" not in blob
