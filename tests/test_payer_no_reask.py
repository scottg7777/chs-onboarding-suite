"""Don't re-ask provider/RCM enrollment questions when payer data is already on file.
Usage: BASE=http://127.0.0.1:8097 .venv/bin/python -m pytest -q --tb=no tests/test_payer_no_reask.py
Synthetic data only (is_test); deletes what it creates. Secrets and private links are never printed."""
import os
from pathlib import Path

import httpx

import test_unified_intake as U
from cred_app.intake import unified_errors
from cred_app.validation import enrollment_names_on_file, validate

BASE = os.environ.get("BASE", "http://127.0.0.1:8097").rstrip("/")
ROOT = Path(__file__).resolve().parents[1]


def test_names_come_from_in_network_provider_answers_and_known_lists():
    answers = {
        "payers": {"selected": {
            "aetna": {"name": "Aetna", "in_network": "yes"},
            "bcbs": {"name": "BCBS", "in_network": "no"},
            "cigna": {"name": "Cigna", "in_network": "unsure"},
        }},
        "providers": {"list": [{"existing_enrollments": "UnitedHealthcare\nHumana"}]},
        "rcm": {"payers": {"in_network_text": ""}},
    }
    names = enrollment_names_on_file(answers)
    assert names == ["Aetna", "UnitedHealthcare", "Humana"]
    # Jotform-style N/A is an answer (not a plan name) and does not invent plans.
    assert "N/A" not in enrollment_names_on_file({"providers": {"list": [{"existing_enrollments": "N/A"}]}})
    assert enrollment_names_on_file({}, known=["Stedi Plan X"]) == ["Stedi Plan X"]


def test_wizard_hides_question_behind_on_file_summary_with_edit():
    js = (ROOT / "cred_app/static/wizard.js").read_text()
    assert "function enrollmentOnFileBlock" in js
    assert "On file: enrolled with" in js
    assert "data-edit-enroll" in js
    assert 'enrollmentOnFileBlock(p, r, "provider")' in js
    assert 'enrollmentOnFileBlock("rcm.payers"' in js
    # The raw question is only used when nothing is on file (or Edit was clicked).
    assert js.count("Is this provider already enrolled with any insurance plans?") == 2  # ask path only inside the helper


def test_unified_does_not_require_rcm_in_network_text_when_cred_payers_on_file():
    body, out = U._provision(["credentialing", "rcm"])
    try:
        tok = U._tok(out)
        c = httpx.Client(base_url=BASE, timeout=60)
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {
            "payers": {"selected": {"aetna": {"name": "Aetna PPO", "in_network": "yes", "group": "Commercial"}}},
            "contact": {"name": "Jordan Sample", "email": "noreask.test@example.com", "phone": "(555) 201-0400"},
        }, "step": 7})
        assert r.status_code == 200, r.status_code
        needed = [x["path"] for x in r.json().get("still_needed") or []]
        assert "rcm.payers.in_network_text" not in needed
    finally:
        U._cleanup(out)
