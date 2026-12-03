"""Group NPI Look up & fill writes the NPI Registry LOCATION address into the primary practice
address (overwriting existing values) and then runs the regular address check. Skip payment
advances to the next section. Pure unit + static-source checks; no live customer data."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from cred_app.lookups import format_npi_zip, npi_detail
import cred_app.lookups as lookups

ROOT = Path(__file__).resolve().parents[1]


def test_format_npi_zip_keeps_zip4_when_present():
    assert format_npi_zip("972014123") == "97201-4123"
    assert format_npi_zip("97201-4123") == "97201-4123"
    assert format_npi_zip("90210") == "90210"
    assert format_npi_zip("90210-0000") == "90210-0000"
    assert format_npi_zip("") == ""
    assert format_npi_zip("12") == "12"


def test_npi_detail_uses_location_not_mailing_and_keeps_zip4(monkeypatch):
    payload = {"results": [{
        "enumeration_type": "NPI-2",
        "basic": {"organization_name": "SYNTHETIC CLINIC INC", "status": "A"},
        "taxonomies": [{"code": "2084N0400X", "desc": "Psychiatry & Neurology, Neurology", "primary": True}],
        "addresses": [
            {"address_purpose": "MAILING", "address_1": "PO BOX 1", "city": "MAILTOWN", "state": "CA",
             "postal_code": "90210", "telephone_number": "1111111111"},
            {"address_purpose": "LOCATION", "address_1": "123 MAIN ST", "address_2": "STE 4", "city": "PORTLAND",
             "state": "OR", "postal_code": "972014123", "telephone_number": "5035550100"},
        ],
    }]}

    class _R:
        def json(self):
            return payload

    class _C:
        def __init__(self, *a, **k):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def get(self, *a, **k):
            return _R()

    monkeypatch.setattr(lookups.httpx, "Client", _C)
    lookups._cache.clear()
    d = npi_detail("1234567893")
    assert d["result"] == "found"
    assert d["location"]["street1"] == "123 Main St"
    assert d["location"]["street2"] == "Ste 4"
    assert d["location"]["city"] == "Portland"
    assert d["location"]["state"] == "OR"
    assert d["location"]["zip"] == "97201-4123"
    assert d["location"]["phone"] == "5035550100"
    assert d["mailing"]["street1"] == "PO Box 1"
    assert d["mailing"]["zip"] == "90210"


def _src(rel: str) -> str:
    return (ROOT / rel).read_text()


def test_look_up_and_fill_overwrites_address_and_runs_check():
    ui = _src("suite/static/kickoff-ui.js")
    cred = _src("cred_app/static/wizard.js")
    rcm = _src("rcm_app/static/wizard.js")
    assert "function applyNpiPracticeAddress" in ui
    assert "existing values are overwritten" in ui
    assert "function checkFilledAddress" in ui
    # The empty-only guard that left junk (90210 / asdf / LA) in place is gone.
    assert "if (!l0.street1 && !l0.zip)" not in cred
    assert "if (!l0.street1 && !l0.zip)" not in rcm
    assert "KUI.applyNpiPracticeAddress" in cred and "KUI.checkFilledAddress" in cred
    assert "KUI.applyNpiPracticeAddress" in rcm and "KUI.checkFilledAddress" in rcm
    # Search-picker path uses the same fill (sets the NPI, then Look up & fill).
    assert re.search(r"async function npiPick\(btn\)[\s\S]*npiLookup\(b\)", cred)
    assert re.search(r"async function npiPick\(btn\)[\s\S]*npiLookup\(b\)", rcm)


def test_skip_payment_advances_like_next():
    cred = _src("cred_app/static/wizard.js")
    rcm = _src("rcm_app/static/wizard.js")
    cred_skip = cred.split('case "skip-payment"')[1].split('case "')[0]
    assert "/invoice/skip" in cred_skip and "go(nextOf(step))" in cred_skip
    rcm_skip = rcm.split('case "skip-payment"')[1].split('case "')[0]
    assert "/invoice/skip" in rcm_skip and "go(nextOf(step)" in rcm_skip


def test_apply_npi_practice_address_overwrites_junk_in_node():
    """Exercise the shared helper the same way Look up & fill does, including junk already in the fields."""
    import shutil
    import subprocess
    if not shutil.which("node"):
        pytest.skip("node not available")
    js = r'''
const src = require("fs").readFileSync("suite/static/kickoff-ui.js", "utf8");
const m = src.match(/function formatNpiZip[\s\S]*?function applyNpiPracticeAddress[\s\S]*?return filled;\n  }/);
if (!m) { console.error("helpers not found"); process.exit(2); }
eval(m[0]);
const store = { locations: [{ street1: "asdf", city: "LA", state: "CA", zip: "90210", street2: "xx" }] };
const ctx = { get: (p) => p === "locations" ? store.locations : store[p], set: (p, v) => { if (p === "locations") store.locations = v; else store[p] = v; } };
const filled = applyNpiPracticeAddress(ctx, { street1: "123 Main St", street2: "Ste 4", city: "Portland", state: "OR", zip: "972014123", phone: "5035550100" }, { phonePath: "practice.phone", countPath: "practice.location_count", addressLabel: "practice address" });
const l0 = store.locations[0];
if (l0.street1 !== "123 Main St" || l0.street2 !== "Ste 4" || l0.city !== "Portland" || l0.state !== "OR" || l0.zip !== "97201-4123") {
  console.error("address not overwritten", l0); process.exit(1);
}
if (store["practice.phone"] !== "5035550100" || store["practice.location_count"] !== "1") {
  console.error("phone/count missing", store); process.exit(1);
}
if (!filled.includes("practice address") || !filled.includes("phone")) { console.error("labels", filled); process.exit(1); }
console.log("ok");
'''
    r = subprocess.run(["node", "-e", js], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ok" in r.stdout
