"""Group NPI Look up & fill shows the registry result and a required Yes/No confirmation.
Yes writes the LOCATION address into the primary practice address (overwriting existing values)
and then runs the regular address check. No stores the correction and an optional note. Skip payment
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


def test_look_up_shows_confirm_prompt_and_yes_fills():
    ui = _src("suite/static/kickoff-ui.js")
    cred = _src("cred_app/static/wizard.js")
    rcm = _src("rcm_app/static/wizard.js")
    assert "function applyNpiPracticeAddress" in ui
    assert "existing values are overwritten" in ui
    assert "function checkFilledAddress" in ui
    assert "function npiReviewPanel" in ui
    assert "Is this information correct?" in ui
    # The empty-only guard that left junk (90210 / asdf / LA) in place is gone.
    assert "if (!l0.street1 && !l0.zip)" not in cred
    assert "if (!l0.street1 && !l0.zip)" not in rcm
    # Look up stores a review snapshot; Yes (not the lookup itself) applies the fill.
    cred_lookup = cred.split("async function npiLookup(btn)")[1].split("async function ")[0]
    rcm_lookup = rcm.split("async function npiLookup(btn)")[1].split("async function ")[0]
    assert "KUI.snapshotNpiFound" in cred_lookup and "KUI.applyNpiPracticeAddress" not in cred_lookup
    assert "KUI.snapshotNpiFound" in rcm_lookup and "KUI.applyNpiPracticeAddress" not in rcm_lookup
    cred_yes = cred.split("async function npiConfirm")[1].split("async function npiLookup")[0]
    rcm_yes = rcm.split("async function npiConfirm")[1].split("async function npiLookup")[0]
    assert "KUI.applyNpiPracticeAddress" in cred_yes and "KUI.checkFilledAddress" in cred_yes
    assert "KUI.applyNpiPracticeAddress" in rcm_yes and "KUI.checkFilledAddress" in rcm_yes
    # Search-picker path uses the same lookup-then-confirm flow.
    assert re.search(r"async function npiPick\(btn\)[\s\S]*npiLookup\(b\)", cred)
    assert re.search(r"async function npiPick\(btn\)[\s\S]*npiLookup\(b\)", rcm)
    # Confirmed / corrected NPI address prefills Locations & addresses (locations.0) without overwriting later edits.
    assert "function syncPrimaryLocationFromNpiReview" in ui
    assert "later customer edits are never overwritten" in ui
    assert "function fillCountyFromZip" in ui
    assert "nameIfBlank" in ui
    assert "syncPrimaryFromNpi()" in cred and "syncPrimaryFromNpi()" in rcm
    assert "maybeFillPrimaryCounty" in cred_yes and "maybeFillPrimaryCounty" in rcm_yes
    assert "Locations & addresses" in cred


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
const filled = applyNpiPracticeAddress(ctx, { street1: "123 Main St", street2: "Ste 4", city: "Portland", state: "OR", zip: "972014123", phone: "5035550100" }, { phonePath: "practice.phone", countPath: "practice.location_count", addressLabel: "practice address", nameIfBlank: "Synthetic Clinic Inc" });
const l0 = store.locations[0];
if (l0.street1 !== "123 Main St" || l0.street2 !== "Ste 4" || l0.city !== "Portland" || l0.state !== "OR" || l0.zip !== "97201-4123") {
  console.error("address not overwritten", l0); process.exit(1);
}
if (l0.name !== "Synthetic Clinic Inc") { console.error("nameIfBlank missing", l0); process.exit(1); }
if (store["practice.phone"] !== "5035550100" || store["practice.location_count"] !== "1") {
  console.error("phone/count missing", store); process.exit(1);
}
if (!filled.includes("practice address") || !filled.includes("phone")) { console.error("labels", filled); process.exit(1); }
console.log("ok");
'''
    r = subprocess.run(["node", "-e", js], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ok" in r.stdout


def test_npi_review_validation_requires_yes_or_no_and_accepts_mismatch_note():
    from cred_app.npi_review import MSG_CONFIRM, MSG_GROUP_ENTERED, MSG_LOOKUP, summary_lines, validate_group
    npi = "1234567893"
    found = {"name": "Synthetic Clinic Inc", "street1": "123 Main St", "city": "Portland", "state": "OR", "zip": "97201", "phone": "5035550100"}
    e = {}
    validate_group(e, {"npi_review": {}}, npi)
    assert e["npi_review.group.correct"] == MSG_LOOKUP
    e = {}
    validate_group(e, {"npi_review": {"group": {"npi": npi, "found": found}}}, npi)
    assert e["npi_review.group.correct"] == MSG_CONFIRM
    e = {}
    validate_group(e, {"npi_review": {"group": {"npi": npi, "found": found, "correct": "Y"}}}, npi)
    assert e == {}
    e = {}
    validate_group(e, {"npi_review": {"group": {"npi": npi, "found": found, "correct": "N", "entered": {}, "note": "wrong street"}}}, npi)
    assert e["npi_review.group.entered"] == MSG_GROUP_ENTERED
    ans = {"npi_review": {"group": {"npi": npi, "found": found, "correct": "N",
                                    "entered": {"name": "Correct Clinic", "street1": "9 Oak St", "city": "Portland", "state": "OR", "zip": "97201"},
                                    "note": "The suite number is wrong"}}}
    e = {}
    validate_group(e, ans, npi)
    assert e == {}
    line = summary_lines(ans)[0][1]
    assert line.startswith("No —") and "The suite number is wrong" in line and "Correct Clinic" in line and "Synthetic Clinic Inc" in line



def test_npi_review_roundtrip_storage():
    from cred_app.npi_review import dump_stored, parse_stored
    raw = {"group": {"npi": "1234567893", "correct": "Y", "found": {"name": "Synthetic Clinic Inc", "street1": "123 Main St", "zip": "97201-4123"}, "note": "", "entered": {}}}
    back = parse_stored(dump_stored(raw))
    assert back["group"]["correct"] == "Y"
    assert back["group"]["npi"] == "1234567893"
    assert back["group"]["found"]["street1"] == "123 Main St"
    assert back["group"]["found"]["zip"] == "97201-4123"


def test_sync_primary_location_fills_blanks_but_keeps_edits():
    """Yes/No confirmed address prefills empty Primary practice location fields only."""
    import shutil
    import subprocess
    if not shutil.which("node"):
        pytest.skip("node not available")
    js = r"""
const src = require("fs").readFileSync("suite/static/kickoff-ui.js", "utf8");
const m = src.match(/function formatNpiZip[\s\S]*?function syncPrimaryLocationFromNpiReview[\s\S]*?return changed;\n  }/);
if (!m) { console.error("sync helper not found"); process.exit(2); }
eval(m[0]);
const found = { name: "Synthetic Clinic Inc", street1: "123 Main St", street2: "Ste 4", city: "Portland", state: "OR", zip: "97201-4123" };
function run(store, review, opts) {
  const ctx = { get: (p) => p === "locations" ? store.locations : p === "npi_review.group" ? review : store[p],
               set: (p, v) => { if (p === "locations") store.locations = v; else store[p] = v; } };
  return { changed: syncPrimaryLocationFromNpiReview(ctx, opts || {}), store };
}

let store = { locations: [{}] };
let r = run(store, { correct: "Y", found }, { practiceName: "Synthetic Clinic Inc", countPath: "practice.location_count" });
if (!r.changed) { console.error("expected fill"); process.exit(1); }
const a = store.locations[0];
if (a.street1 !== "123 Main St" || a.street2 !== "Ste 4" || a.city !== "Portland" || a.state !== "OR" || a.zip !== "97201-4123" || a.name !== "Synthetic Clinic Inc") {
  console.error("yes prefill missing", a); process.exit(1);
}
if (store["practice.location_count"] !== "1") { console.error("count", store); process.exit(1); }

store = { locations: [{ street1: "123 Main St", street2: "Ste 200", city: "Portland", state: "OR", zip: "97201-4123" }], "practice.location_count": "1" };
r = run(store, { correct: "Y", found }, { practiceName: "Synthetic Clinic Inc", countPath: "practice.location_count" });
const b = store.locations[0];
if (b.street2 !== "Ste 200") { console.error("overwrite edit", b); process.exit(1); }
if (b.name !== "Synthetic Clinic Inc") { console.error("name backfill", b); process.exit(1); }

store = { locations: [{}] };
r = run(store, { correct: "N", found, entered: { name: "Correct Clinic PLLC", street1: "9 Oak St", street2: "", city: "Portland", state: "OR", zip: "97201" } }, { practiceName: "Correct Clinic PLLC", countPath: "practice.location_count" });
const c = store.locations[0];
if (c.street1 !== "9 Oak St" || c.city !== "Portland" || c.zip !== "97201" || c.name !== "Correct Clinic PLLC") {
  console.error("no prefill missing", c); process.exit(1);
}
if (c.street1 === found.street1) { console.error("used registry on No"); process.exit(1); }
console.log("ok");
"""
    r = subprocess.run(["node", "-e", js], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ok" in r.stdout


def test_npi_review_persists_on_synthetic_form():
    """Create a synthetic unified form, require confirmation, save a No + note, and check admin can see it."""
    import os
    import httpx
    from test_unified_intake import IDENTITY, NPI_G, _admin, _cleanup, _provision, _tok
    base = os.environ.get("BASE", "").rstrip("/")
    if not base or not any(h in base for h in ("127.0.0.1", "localhost")):
        pytest.skip("synthetic form test runs against a local server only")
    body, out = _provision(["credentialing"])
    try:
        tok = _tok(out)
        c = httpx.Client(base_url=base, timeout=60)
        ans = {k: IDENTITY[k] for k in ("contact", "situation", "business", "practice", "locations")}
        # junk already in the address, NPI present, no confirmation yet
        ans["locations"] = [{"street1": "asdf", "city": "LA", "state": "CA", "zip": "90210"}]
        st = c.put(f"/cred/api/f/{tok}/answers", json={"answers": ans, "step": 10}).json()
        assert "npi_review.group.correct" in st["errors"]
        found = {"name": "SYNTHETIC CLINIC INC", "taxonomy": "2084N0400X Psychiatry & Neurology, Neurology",
                 "street1": "123 Main St", "street2": "Ste 4", "city": "Portland", "state": "OR", "zip": "97201-4123",
                 "phone": "5035550100"}
        ans["npi_review"] = {"group": {"npi": NPI_G, "found": found, "correct": "N",
                                       "entered": {"name": "Correct Clinic PLLC", "street1": "9 Oak St", "street2": "",
                                                   "city": "Portland", "state": "OR", "zip": "97201", "phone": "5035550199"},
                                       "note": "Registry suite number is wrong"}}
        st = c.put(f"/cred/api/f/{tok}/answers", json={"answers": ans, "step": 10}).json()
        assert "npi_review.group.correct" not in st["errors"] and "npi_review.group.entered" not in st["errors"]
        saved = st["answers"]["npi_review"]["group"]
        assert saved["correct"] == "N" and saved["note"] == "Registry suite number is wrong"
        assert saved["entered"]["name"] == "Correct Clinic PLLC"
        # Client copies the corrected address into the same locations.0 fields used by Locations & addresses.
        ans["locations"] = [{"street1": "9 Oak St", "street2": "", "city": "Portland", "state": "OR", "zip": "97201",
                             "name": "Correct Clinic PLLC"}]
        ans["practice"] = {**(ans.get("practice") or {}), "location_count": "1", "phone": "5035550199"}
        st = c.put(f"/cred/api/f/{tok}/answers", json={"answers": ans, "step": 13}).json()
        loc = (st["answers"].get("locations") or [{}])[0]
        assert loc.get("street1") == "9 Oak St" and loc.get("city") == "Portland" and loc.get("zip") == "97201"
        assert loc.get("name") == "Correct Clinic PLLC"
        # Later edit of the suite is kept (merge-only; confirmed data does not overwrite).
        ans["locations"] = [{**loc, "street2": "Ste 200"}]
        st = c.put(f"/cred/api/f/{tok}/answers", json={"answers": ans, "step": 13}).json()
        loc2 = (st["answers"].get("locations") or [{}])[0]
        assert loc2.get("street2") == "Ste 200" and loc2.get("street1") == "9 Oak St" and loc2.get("name") == "Correct Clinic PLLC"
        assert st["answers"]["npi_review"]["group"]["correct"] == "N"
        adm = _admin("cred").get(f"/cred/api/admin/submissions/{out['host_submission_id']}").json()
        review = ((adm.get("answers") or {}).get("npi_review") or {}).get("group") or {}
        assert review.get("correct") == "N" and "Registry suite number is wrong" in (review.get("note") or "")
        aloc = ((adm.get("answers") or {}).get("locations") or [{}])[0]
        assert aloc.get("street2") == "Ste 200" and aloc.get("street1") == "9 Oak St"
        js = httpx.get(f"{base}/suite-static/kickoff-ui.js").text
        assert "Is this information correct?" in js and "function npiReviewPanel" in js
        wiz = httpx.get(f"{base}/cred/static/wizard.js").text
        assert "<b>Your project has been created.</b>" in wiz
        assert "Finish the rest anytime — your answers save automatically" not in wiz
    finally:
        _cleanup(out)
