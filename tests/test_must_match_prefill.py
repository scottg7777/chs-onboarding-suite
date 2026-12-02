"""Must-match fields (e.g. Name on the account) prefill from the required value when empty, never overwrite, merge-only.
Usage: BASE=http://127.0.0.1:8097 .venv/bin/python -m pytest -q --tb=no tests/test_must_match_prefill.py
Synthetic data only (is_test); deletes what it creates. Secrets and private links are never printed."""
import os
from pathlib import Path

import httpx

import test_unified_intake as U

BASE = os.environ.get("BASE", "http://127.0.0.1:8097").rstrip("/")
ROOT = Path(__file__).resolve().parents[1]
SENSITIVE = ("business.tin", "owners.", ".ssn", "banking.routing", "banking.account")


def test_must_match_prefill_covers_account_name_and_skips_secrets():
    js = (ROOT / "cred_app/static/wizard.js").read_text()
    assert 'MUST_MATCH_FIELDS' in js
    assert '{ path: "banking.account_name", from: "business.legal_name" }' in js
    assert "applyMustMatchPrefill" in js
    assert "mustMatchPendingSave" in js
    assert 'mustMatch: "business.legal_name"' in js
    # Prefill only when empty; never overwrites a typed value.
    block = js.split("function applyMustMatchPrefill")[1].split("function text")[0]
    assert 'if (src && !String(cur || "").trim())' in block
    # No encrypted/sensitive targets.
    listed = js.split("const MUST_MATCH_FIELDS")[1].split("];")[0]
    paths = [m.split('"')[1] for m in listed.split("path:")[1:]]
    assert paths == ["banking.account_name"]
    assert all(not any(s in path and path != "banking.account_name" for s in SENSITIVE) for path in paths)
    for path in paths:
        assert path not in ("business.tin", "banking.routing", "banking.account")
        assert "ssn" not in path
    # Hint and validation stay.
    assert "Must match:" in js
    val = (ROOT / "cred_app/validation.py").read_text()
    assert "must exactly match your legal business name" in val


def test_account_name_stays_editable_and_saves_are_merge_only():
    body, out = U._provision(["credentialing"])
    try:
        tok = U._tok(out)
        c = httpx.Client(base_url=BASE, timeout=60)
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {
            "business": {"legal_name": "Synthetic Clinic LLC"},
            "contact": {"name": "Jordan Sample", "email": "mustmatch.test@example.com", "phone": "(555) 201-0200"},
        }, "step": 5})
        assert r.status_code == 200, r.status_code
        # What the client prefill writes when account_name is empty.
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {"banking": {"account_name": "Synthetic Clinic LLC"}}, "step": 5})
        assert r.status_code == 200, r.status_code
        a = r.json()["answers"]
        assert a["banking"]["account_name"] == "Synthetic Clinic LLC"
        assert a["business"]["legal_name"] == "Synthetic Clinic LLC"
        # Customer-entered different value is kept (never overwritten by later merge-only saves).
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {"banking": {"account_name": "Different Name LLC"}}, "step": 5})
        assert r.status_code == 200, r.status_code
        assert r.json()["answers"]["banking"]["account_name"] == "Different Name LLC"
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {}, "step": 5})
        if r.status_code == 200:
            assert r.json()["answers"]["banking"]["account_name"] == "Different Name LLC"
            assert r.json()["answers"]["business"]["legal_name"] == "Synthetic Clinic LLC"
        # Hint/validation still flags a mismatch; field remains writable.
        # (client keeps the field as a normal data-path input)
        js = (ROOT / "cred_app/static/wizard.js").read_text()
        assert 'data-path="${esc(path)}"' in js
    finally:
        U._cleanup(out)
