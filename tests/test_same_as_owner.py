"""Same as Owner copies owner name (and matching contact email/phone) into billing contacts.
Usage: BASE=http://127.0.0.1:8097 .venv/bin/python -m pytest -q --tb=no tests/test_same_as_owner.py
Synthetic data only (is_test); deletes what it creates. Secrets are never printed."""
import json
import os
import subprocess
from pathlib import Path

import httpx

import test_unified_intake as U

BASE = os.environ.get("BASE", "http://127.0.0.1:8097").rstrip("/")
ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "cred_app/static/same-as-owner.js"


def test_helper_split_and_copy_contract():
    """Node unit tests of the shared helper (name split, partial copy, contact match)."""
    script = r"""
    const fs = require("fs");
    const vm = require("vm");
    const ctx = {};
    ctx.globalThis = ctx;
    vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), ctx);
    const S = ctx.SameAsOwner;
    const assert = (c, m) => { if (!c) { console.error(m); process.exit(1); } };
    assert(JSON.stringify(S.splitFullName("  Jean-Luc  Picard  ")) === JSON.stringify({first:"Jean-Luc", last:"Picard"}), "split");
    assert(JSON.stringify(S.splitFullName("Madonna")) === JSON.stringify({first:"Madonna", last:""}), "one token");
    assert(JSON.stringify(S.splitFullName("")) === JSON.stringify({first:"", last:""}), "empty");
    const matched = S.ownerBillingFields({name:"Test Owner"}, {name:"Test Owner", email:"a@example.com", phone:"(555) 201-0000"});
    assert(matched.first === "Test" && matched.last === "Owner" && matched.email === "a@example.com" && matched.phone === "(555) 201-0000", "match");
    const miss = S.ownerBillingFields({name:"Test Owner"}, {name:"Office Manager", email:"om@example.com", phone:"1"});
    assert(miss.first === "Test" && miss.last === "Owner" && miss.email === "" && miss.phone === "", "mismatch");
    const partial = S.ownerBillingFields({name:"Ada"}, {});
    assert(partial.first === "Ada" && partial.last === "" && S.hasCopyableFields(partial), "partial");
    assert(!S.hasCopyableFields(S.ownerBillingFields({}, {})), "empty not copyable");
    console.log("ok");
    """
    r = subprocess.run(["node", "-e", script, "--", str(HELPER)], capture_output=True, text=True, cwd=str(ROOT))
    assert r.returncode == 0, (r.stdout + r.stderr).strip() or "node helper failed"


def test_wizard_has_same_as_owner_on_both_cards_and_saves_through_saveNow():
    js = (ROOT / "cred_app/static/wizard.js").read_text()
    html = (ROOT / "cred_app/static/intake.html").read_text()
    css = (ROOT / "cred_app/static/app.css").read_text()
    assert 'src="/cred/static/same-as-owner.js"' in html
    assert "Same as Owner" in js
    assert 'data-same-owner="${role}"' in js
    assert "bc(\"primary\", \"Primary billing contact\")" in js
    assert "bc(\"secondary\", \"Secondary billing contact\")" in js
    assert "Add an owner's name above first." in js
    assert "data-same-owner-src" in js
    assert "dataset.sameOwner" in js
    assert "ownerBillingFields" in js and "saveNow()" in js
    # Click path sets individual billing_contacts fields then saveNow; it must not post an empty answers object.
    click = js.split("if (t.dataset.sameOwner)")[1].split("if (t.dataset.choice)")[0]
    assert "answers: {}" not in click and "answers:{}" not in click
    assert "saveNow()" in click
    assert "billing_contacts.${role}" in click
    assert ".same-owner-head" in css and "@media (max-width:520px)" in css


def test_served_assets_include_the_button():
    c = httpx.Client(base_url=BASE, timeout=30)
    js = c.get("/cred/static/wizard.js").text
    helper = c.get("/cred/static/same-as-owner.js")
    page = c.get("/intake/static-check-skip", follow_redirects=False)
    assert helper.status_code == 200 and "ownerBillingFields" in helper.text
    assert "Same as Owner" in js
    intake = c.get("/cred/static/intake.html").text
    assert "/cred/static/same-as-owner.js" in intake


def test_copied_billing_contacts_merge_and_stay_editable():
    """Server merge-only save of the fields the button writes; leftover fields stay, edits still save."""
    body, out = U._provision(["rcm", "credentialing"])
    try:
        tok = U._tok(out)
        c = httpx.Client(base_url=BASE, timeout=60)
        ident = {
            "contact": {"name": "Test Owner", "email": "owner.test@example.com", "phone": "(555) 201-0099"},
            "owners": {"count": "1", "list": [{"uid": "sao0001", "name": "Test Owner", "title": "MD", "pct": "100"}]},
            "billing_contacts": {"primary": {"first": "", "last": "", "email": "keep@example.com", "phone": ""},
                                 "secondary": {"first": "Bea", "last": "Second", "email": "b2@example.com", "phone": "(555) 201-0003"}},
        }
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": ident, "step": 12})
        assert r.status_code == 200, r.status_code
        # What the button copies for a matching contact: first/last/email/phone, leaving unmatched empty fields untouched.
        copied = {"first": "Test", "last": "Owner", "email": "owner.test@example.com", "phone": "(555) 201-0099"}
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {"billing_contacts": {"primary": copied}}, "step": 12})
        assert r.status_code == 200, r.status_code
        a = r.json()["answers"]
        assert a["billing_contacts"]["primary"] == copied
        assert a["billing_contacts"]["secondary"]["first"] == "Bea"
        assert a["owners"]["list"][0]["name"] == "Test Owner"
        assert a["contact"]["email"] == "owner.test@example.com"
        # Still editable: change email only, other copied fields remain.
        r = c.put(f"/cred/api/f/{tok}/answers",
                  json={"answers": {"billing_contacts": {"primary": {"email": "billing.edit@example.com"}}}, "step": 12})
        assert r.status_code == 200, r.status_code
        primary = r.json()["answers"]["billing_contacts"]["primary"]
        assert primary["email"] == "billing.edit@example.com"
        assert primary["first"] == "Test" and primary["last"] == "Owner" and primary["phone"] == "(555) 201-0099"
        # Empty answers object is refused / does not wipe (merge-only contract).
        before = r.json()["answers"]
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {}, "step": 12})
        assert r.status_code in (200, 400, 422)
        if r.status_code == 200:
            after = r.json()["answers"]
            assert after["billing_contacts"]["primary"]["first"] == "Test"
            assert after["owners"]["list"][0]["name"] == "Test Owner"
        else:
            st = c.get(f"/cred/api/f/{tok}").json()["answers"]
            assert st["billing_contacts"]["primary"]["first"] == "Test"
        _ = before
    finally:
        U._cleanup(out)
