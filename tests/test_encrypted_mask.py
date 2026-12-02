"""Encrypted fields show a formatted last-4 mask (DOB is year-only). The input stays empty so a blank save keeps ciphertext.
Usage: BASE=http://127.0.0.1:8097 .venv/bin/python -m pytest -q --tb=no tests/test_encrypted_mask.py
Synthetic data only (is_test); deletes what it creates. Secrets, plaintext, and private links are never printed."""
import os
from pathlib import Path

import httpx

import test_unified_intake as U
from cred_app.main import _mask

BASE = os.environ.get("BASE", "http://127.0.0.1:8097").rstrip("/")
ROOT = Path(__file__).resolve().parents[1]


def test_mask_formats_last_four_and_dob_is_year_only():
    assert _mask("ssn", "123-45-6789") == "XXX-XX-6789"
    assert _mask("tin", "12-3456789") == "XX-XXX6789"
    assert _mask("routing", "123456789") == "XXXXX6789"
    assert _mask("account", "000123456789") == "XXXXXXXX6789"
    assert _mask("dob", "1985-03-15") == "XX/XX/1985"
    assert "03" not in _mask("dob", "1985-03-15") and "15" not in _mask("dob", "1985-03-15")
    assert _mask("home_street", "150 Fake Provider Ln (TEST)").endswith("EST)")
    assert "150 Fake" not in _mask("home_street", "150 Fake Provider Ln (TEST)")
    assert _mask("home_street", "Main") == "On file (encrypted)"  # too short to show last 4 without revealing all


def test_wizard_shows_mask_and_stored_message_in_empty_field():
    js = (ROOT / "cred_app/static/wizard.js").read_text()
    assert "STORED_ENC_MSG" in js
    assert "Encrypted data is already stored and is not displayed. Only edit this field if you need to change it." in js
    assert 'value=""' in js.split("function secure(")[1].split("function updateMask")[0]
    assert "On file: " + "m" not in js.split("function secure(")[1].split("function updateMask")[0] or 'placeholder="${esc(m || o.ph || "")}"' in js
    # Review lists masks, not plaintext paths into answers
    assert "m[`owners.${o.uid}.ssn`]" in js and "m[`owners.${o.uid}.dob`]" in js
    assert "m[`providers.${p.uid}.ssn`]" in js and "m[\"banking.routing\"]" in js


def test_blank_resave_keeps_ciphertext_and_returns_only_masks():
    body, out = U._provision(["credentialing"])
    try:
        tok = U._tok(out)
        c = httpx.Client(base_url=BASE, timeout=60)
        r = c.put(f"/cred/api/f/{tok}/answers", json={
            "answers": {"business": {"legal_name": "Synthetic Mask Clinic LLC"},
                        "contact": {"name": "Jordan Sample", "email": "mask.test@example.com", "phone": "(555) 201-0300"},
                        "situation": {"ein_registered": "Y"}},
            "sensitive": {"business.tin": "98-7654321", "banking.routing": "021000021", "banking.account": "123456789012"},
            "step": 5,
        })
        assert r.status_code == 200, r.status_code
        st = r.json()
        blob = str(st)
        assert "987654321" not in blob.replace("-", "") and "123456789012" not in blob
        assert st["masks"]["business.tin"] == "XX-XXX4321"
        assert st["masks"]["banking.routing"].endswith("0021") and st["masks"]["banking.routing"].startswith("X")
        assert st["masks"]["banking.account"].endswith("9012") and st["masks"]["banking.account"].startswith("X")
        # Empty / omitted sensitive does not overwrite stored values (merge-only).
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {}, "step": 5, "sensitive": {}})
        assert r.status_code == 200, r.status_code
        st = r.json()
        assert st["masks"]["business.tin"] == "XX-XXX4321"
        assert st["masks"]["banking.account"].endswith("9012")
        # Replacing with a new value updates only the mask.
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {}, "step": 5, "sensitive": {"business.tin": "12-3456789"}})
        assert r.status_code == 200, r.status_code
        assert r.json()["masks"]["business.tin"] == "XX-XXX6789"
        assert "123456789" not in str(r.json()).replace("-", "")
    finally:
        U._cleanup(out)
