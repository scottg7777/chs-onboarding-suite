"""Page-one public-record selector: wording, parsing, persistence, admin and export.

Unit tests (parser + static wording) need no server. Integration tests use the local/live suite
(BASE=http://127.0.0.1:8097 by default). Synthetic data only (is_test); deletes what it creates.
Secrets are read from the box .secrets files and never printed. Run with --tb=line.
"""
from __future__ import annotations

import io
import json
import os
import random
from pathlib import Path

import httpx
import pytest
from openpyxl import load_workbook

from cred_app.matched_records import (
    NONE,
    collect_records,
    format_selected,
    is_record_clarification,
    normalize_selected,
    parse_records_from_text,
    parse_selected,
    records_from_clarification,
)

ROOT = Path(__file__).resolve().parents[1]
TALAMI_Q = (
    "We found more than one organization NPI under Talami Health and Wellness Inc: "
    "1790429108 (426 S MAGNOLIA AVE, STE 200, EL CAJON, CA 92020-5217), "
    "1942895065 (505 N MOLLISON AVE STE 103, EL CAJON, CA 92021-0159). Which one is yours?"
)
NEW_HINT = "We matched what you shared with us during the sales process to public records"
OLD_HINT = "We matched what you shared with us during the sale to public records"


def test_wording_is_sales_process_in_both_wizards():
    cred = (ROOT / "cred_app/static/wizard.js").read_text()
    rcm = (ROOT / "rcm_app/static/wizard.js").read_text()
    ui = (ROOT / "suite/static/kickoff-ui.js").read_text()
    assert cred.count(NEW_HINT) == 1
    assert OLD_HINT not in cred and OLD_HINT not in rcm and OLD_HINT not in ui
    assert "Select which record(s) are yours." in ui
    assert "(Select all that apply)" in ui
    assert "None of these are mine" in ui
    assert "data-record=" in ui and 'role="checkbox"' in ui
    assert "matchedRecordsPanel" in rcm  # shared hook, even when no records are present


def test_parse_pick_question_with_two_org_npis():
    recs = parse_records_from_text(TALAMI_Q)
    assert [r["npi"] for r in recs] == ["1790429108", "1942895065"]
    assert recs[0]["name"] == "Talami Health and Wellness Inc"
    assert recs[0]["address"].startswith("426 S MAGNOLIA")
    assert "505 N MOLLISON" in recs[1]["address"]


def test_parse_confirm_question_and_single_is_your_npi():
    q = "We found Example Clinic LLC in the NPI Registry with group NPI 1234567893. Is this your practice's group NPI?"
    ctx = "NPI Registry: Example Clinic LLC, 1 Test Way, Testville, WA 98000, Family Medicine"
    recs = parse_records_from_text(q, ctx)
    assert len(recs) == 1 and recs[0]["npi"] == "1234567893"
    assert recs[0]["name"] == "Example Clinic LLC"
    assert "1 Test Way" in recs[0]["address"] and "Family Medicine" not in recs[0]["address"]
    recs2 = records_from_clarification({"key": "group_npi", "question": "Is 1234567893 your group NPI?",
                                        "context": "Found in the NPI Registry."})
    assert recs2[0]["npi"] == "1234567893" and recs2[0]["address"] == ""


def test_structured_records_win_over_question_text():
    q = {"qkey": "group_npi_pick", "question": TALAMI_Q,
         "records": [{"npi": "1790429108", "name": "Site A", "address": "426 S Magnolia"},
                     {"npi": "1942895065", "name": "Site B", "address": "505 N Mollison"}]}
    recs = records_from_clarification(q)
    assert recs[0]["name"] == "Site A" and recs[1]["name"] == "Site B"
    assert is_record_clarification({"qkey": "group_npi_pick", "question": TALAMI_Q})
    assert is_record_clarification({"key": "group_npi_confirm", "question": "Is this your practice's group NPI? 1234567893"})
    assert not is_record_clarification({"qkey": "group_npi_missing", "question": "Do you already have a group NPI?"})
    assert not is_record_clarification({"qkey": "providers", "question": "Which providers should we credential?"})


def test_selected_normalization_and_format():
    allowed = {"1790429108", "1942895065"}
    assert normalize_selected(["1942895065", "nope", "1790429108", "1942895065"], allowed) == ["1942895065", "1790429108"]
    assert normalize_selected(["none", "1790429108"], allowed) == [NONE]
    assert parse_selected('["none"]') == [NONE]
    recs = [{"npi": "1790429108", "name": "Site A", "address": "426 S Magnolia"}]
    assert "NPI 1790429108 (Site A, 426 S Magnolia)" in format_selected(["1790429108"], recs)
    assert format_selected(["none"]) == "None of these are mine"
    assert format_selected([]) == ""
    assert collect_records([{"qkey": "group_npi_pick", "question": TALAMI_Q},
                            {"qkey": "providers", "question": "Who?"}])[0]["npi"] == "1790429108"


def test_confirm_context_address_does_not_eat_name_only():
    recs = parse_records_from_text("Is 1234567893 your group NPI?", "Found in the NPI Registry.")
    assert recs[0]["npi"] == "1234567893"
    # "Found in the NPI Registry." is context, not a street address — acceptable if blank or left as context.
    assert recs[0]["address"] == ""


# --------------------------------------------------------------------------- integration (needs running suite)
BASE = os.environ.get("BASE", "http://127.0.0.1:8097").rstrip("/")
_SECRETS_OK = os.path.exists(os.environ.get("RCM_ENV", "/workspace/rcm-onboarding/.secrets/admin.env"))
pytestmark = pytest.mark.skipif(not _SECRETS_OK, reason="admin secrets not available on this machine")


def _sync():
    cred = dict(l.strip().split("=", 1) for l in open(os.environ.get("CRED_ENV", "/workspace/cred-implementation/.secrets/admin.env")) if "=" in l)
    return httpx.Client(base_url=f"{BASE}/cred", timeout=60, headers={"Authorization": f"Bearer {cred['SYNC_TOKEN']}"})


def _admin():
    rcm = dict(l.strip().split("=", 1) for l in open(os.environ.get("RCM_ENV", "/workspace/rcm-onboarding/.secrets/admin.env")) if "=" in l)
    a = httpx.Client(base_url=BASE, timeout=60)
    assert a.post("/cred/api/admin/login", json={"password": rcm["ADMIN_PASSWORD"]}).status_code == 200
    return a


def test_matched_records_persist_in_answers_admin_and_export():
    s = _sync()
    hs = str(random.randint(10**11, 10**12 - 1))
    deal = 990_000_000 + random.randint(0, 999_999)
    q_pick = (
        "We found more than one organization NPI under Synthetic Match Clinic LLC: "
        "1234567893 (1 Test Way, Testville, WA 98000), "
        "1245319599 (2 Test Way, Testville, WA 98000). Which one is yours?"
    )
    body = {"deal_id": deal, "hubspot_deal_id": hs, "source": "pending_cw", "is_test": True, "credentialing_sold": True,
            "practice_name": "Synthetic Match Clinic LLC", "contact_name": "Test Person", "contact_email": "records.test@example.com",
            "clarifications": [
                {"key": "group_npi_pick", "topic": "Group NPI", "question": q_pick,
                 "records": [{"npi": "1234567893", "name": "Synthetic Match Clinic LLC", "address": "1 Test Way, Testville, WA 98000"},
                             {"npi": "1245319599", "name": "Synthetic Match Clinic LLC", "address": "2 Test Way, Testville, WA 98000"}]},
                {"key": "providers", "question": "Which providers should we credential?"},
            ]}
    r = s.post("/api/sync/provision", json=body)
    assert r.status_code == 200, r.text
    p = r.json()
    token = p["link"].rsplit("/", 1)[1]
    sid = p["id"]
    a = _admin()
    c = httpx.Client(base_url=f"{BASE}/cred", timeout=60)
    try:
        st = c.get(f"/api/f/{token}").json()
        assert [x["npi"] for x in st["matched_records"]] == ["1234567893", "1245319599"]
        assert st["answers"]["matched_records_selected"] == []
        rec_q = [q for q in st["clarifications"] if q.get("input") == "records"]
        text_q = [q for q in st["clarifications"] if q.get("input") != "records"]
        assert len(rec_q) == 1 and rec_q[0]["question"].startswith("We found more than one")
        assert [q["question"] for q in text_q] == ["Which providers should we credential?"]
        # select both, then reload
        ans = st["answers"]
        ans["matched_records_selected"] = ["1234567893", "1245319599"]
        st2 = c.put(f"/api/f/{token}/answers", json={"answers": ans, "step": 0}).json()
        assert st2["answers"]["matched_records_selected"] == ["1234567893", "1245319599"]
        st3 = c.get(f"/api/f/{token}").json()
        assert st3["answers"]["matched_records_selected"] == ["1234567893", "1245319599"]
        detail = a.get(f"/cred/api/admin/submissions/{sid}").json()
        assert detail["answers"]["matched_records_selected"] == ["1234567893", "1245319599"]
        pick = next(q for q in detail["clarifications"] if q["qkey"] == "group_npi_pick")
        assert pick["status"] == "answered" and "1234567893" in pick["answer"] and "1245319599" in pick["answer"]
        x = a.get(f"/cred/api/admin/submissions/{sid}/submission.xlsx")
        assert x.status_code == 200, x.text[:200]
        wb = load_workbook(io.BytesIO(x.content), data_only=True)
        group = {ws.value: wb["Group"].cell(ws.row, 2).value for ws in wb["Group"]["A"] if ws.value}
        assert "1234567893" in (group.get("Matched public records selected") or "")
        assert "1245319599" in (group.get("Matched public records selected") or "")
        # "None of these" clears the NPIs
        ans["matched_records_selected"] = ["none"]
        st4 = c.put(f"/api/f/{token}/answers", json={"answers": ans, "step": 0}).json()
        assert st4["answers"]["matched_records_selected"] == ["none"]
        pick = a.get(f"/cred/api/admin/submissions/{sid}").json()
        ans_q = next(q for q in pick["clarifications"] if q["qkey"] == "group_npi_pick")
        assert ans_q["answer"] == "None of these are mine"
        # unknown NPIs are dropped
        ans["matched_records_selected"] = ["0000000000", "1234567893"]
        st5 = c.put(f"/api/f/{token}/answers", json={"answers": ans, "step": 0}).json()
        assert st5["answers"]["matched_records_selected"] == ["1234567893"]
    finally:
        a.delete(f"/cred/api/admin/submissions/{sid}", params={"confirm": "DELETE"})


def test_single_matched_record_is_still_selectable():
    s = _sync()
    hs = str(random.randint(10**11, 10**12 - 1))
    deal = 980_000_000 + random.randint(0, 999_999)
    r = s.post("/api/sync/provision", json={
        "deal_id": deal, "hubspot_deal_id": hs, "source": "pending_cw", "is_test": True, "credentialing_sold": True,
        "practice_name": "Synthetic One Record LLC", "contact_name": "Test Person", "contact_email": "one.record@example.com",
        "clarifications": [{"key": "group_npi_confirm", "topic": "Group NPI",
                            "question": "We found Synthetic One Record LLC in the NPI Registry with group NPI 1234567893. Is this your practice's group NPI?",
                            "context": "NPI Registry: Synthetic One Record LLC, 1 Test Way, Testville, WA 98000, Family Medicine"}]})
    assert r.status_code == 200, r.text
    p = r.json()
    token = p["link"].rsplit("/", 1)[1]
    a = _admin()
    c = httpx.Client(base_url=f"{BASE}/cred", timeout=60)
    try:
        st = c.get(f"/api/f/{token}").json()
        assert len(st["matched_records"]) == 1 and st["matched_records"][0]["npi"] == "1234567893"
        assert st["matched_records"][0]["name"] == "Synthetic One Record LLC"
        ans = st["answers"]
        ans["matched_records_selected"] = ["1234567893"]
        st2 = c.put(f"/api/f/{token}/answers", json={"answers": ans, "step": 0}).json()
        assert st2["answers"]["matched_records_selected"] == ["1234567893"]
    finally:
        a.delete(f"/cred/api/admin/submissions/{p['id']}", params={"confirm": "DELETE"})
