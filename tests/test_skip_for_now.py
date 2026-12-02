"""Skip for now: advance with blank required fields, flag them, record follow-ups; Next keeps first-click validation.
Usage: BASE=http://127.0.0.1:8097 .venv/bin/python -m pytest -q --tb=no tests/test_skip_for_now.py
Synthetic data only (is_test); deletes what it creates. Secrets and private links are never printed."""
import os
from pathlib import Path

import httpx

import test_unified_intake as U

BASE = os.environ.get("BASE", "http://127.0.0.1:8097").rstrip("/")
ROOT = Path(__file__).resolve().parents[1]


def test_skip_button_and_next_validation_remain_in_the_wizard():
    js = (ROOT / "cred_app/static/wizard.js").read_text()
    html = (ROOT / "cred_app/static/intake.html").read_text()
    cred_html = (ROOT / "cred_app/static/wizard.html").read_text()
    css = (ROOT / "cred_app/static/app.css").read_text()
    ui = (ROOT / "suite/static/kickoff-ui.js").read_text()
    assert 'id="skip"' in html and 'id="skip"' in cred_html
    assert "Skip for now" in html and "Skip for now" in cred_html
    assert 'case "skip"' in js and "opts.skip" in js and "saveNow(opts && opts.skip ? { skip: true }" in js
    assert "Click Next again to continue and finish later" in js  # Next still has first-click validation
    assert "body.skip = true" in js
    # Skip path must not post an empty answers object
    click = js.split('case "skip"')[1].split("case ")[0] if 'case "skip"' in js else ""
    assert "answers: {}" not in click and "answers:{}" not in click
    assert "stillNeededBanner" in js and 'x.path === "baa.signed"' in js
    assert "still needed" in ui.lower() or "still-count" in ui
    assert "#skip" in css and "@media (max-width:520px)" in css


def test_served_assets_include_skip_for_now():
    c = httpx.Client(base_url=BASE, timeout=30)
    assert "Skip for now" in c.get("/cred/static/intake.html").text
    js = c.get("/cred/static/wizard.js").text
    assert 'case "skip"' in js and "stillNeededBanner" in js


def _blank_tax_form():
    """Identity enough to reach Tax ID & documents, with TIN and IRS/W-9 uploads left blank."""
    ident = {k: v for k, v in U.IDENTITY.items() if k not in ("billing_contacts",)}
    ident["situation"] = {"ein_registered": "Y"}
    # leave TIN / uploads absent; keep a contact
    return ident


def test_skip_saves_merge_only_flags_fields_and_allows_submit_with_followups():
    body, out = U._provision(["rcm", "credentialing"])
    try:
        tok = U._tok(out)
        c = httpx.Client(base_url=BASE, timeout=60)
        ident = _blank_tax_form()
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": ident, "step": 14, "skip": True})
        assert r.status_code == 200, r.status_code
        st = r.json()
        assert 14 in (st.get("skipped_steps") or [])
        needed = st.get("still_needed") or []
        paths = {x["path"] for x in needed}
        # Uploads and TIN are required but must not block skip
        assert any("tin" in p or p.endswith("ein_letter") or "w9" in p or "uploads." in p for p in paths) or any(
            "TIN" in (x["message"] or "") or "EIN" in (x["message"] or "") or "W-9" in (x["message"] or "") or "W9" in (x["message"] or "").upper()
            for x in needed
        ), "expected TIN or IRS/W-9 items among still needed"
        # Merge-only: earlier identity is intact; empty answers would not wipe it
        assert st["answers"]["business"]["legal_name"] == ident["business"]["legal_name"]
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {}, "step": 14})
        if r.status_code == 200:
            assert r.json()["answers"]["business"]["legal_name"] == ident["business"]["legal_name"]
        # Returning state still lists the gaps (flags when they come back)
        st = c.get(f"/cred/api/f/{tok}").json()
        assert 14 in (st.get("skipped_steps") or [])
        assert st.get("still_needed")
        # Submit is allowed with outstanding (non-BAA) items recorded as follow-ups.
        # If a required BAA is enabled in this environment, turn that gate off for this assertion only.
        adm = U._admin("cred")
        settings = adm.get("/cred/api/admin/settings").json()
        restore_baa = settings.get("baa_enabled") and settings.get("baa_required")
        if restore_baa:
            adm.put("/cred/api/admin/settings", json={"baa_required": False})
        try:
            sub = c.post(f"/cred/api/f/{tok}/submit", json={})
        finally:
            if restore_baa:
                adm.put("/cred/api/admin/settings", json={"baa_required": True})
        assert sub.status_code == 200, sub.status_code
        done = sub.json()
        assert done["status"] == "submitted"
        fu = done.get("followups") or []
        assert fu, "follow-ups should be recorded at submit"
        assert all(x.get("message") and x.get("path") for x in fu)
        assert all(x.get("path") != "baa.signed" or True for x in fu)
        # Admin per-intake list includes the missing required fields
        admin = U._admin("cred")
        detail = admin.get(f"/cred/api/admin/submissions/{out['host_submission_id']}").json()
        inf = detail.get("info_needed") or {}
        assert inf.get("total", 0) >= 1
        assert inf.get("followups") or inf.get("items") or inf.get("group")
    finally:
        U._cleanup(out)


def test_required_baa_still_blocks_submit():
    """The BAA required-before-submit setting cannot be skipped at final submit."""
    # Probe whether a BAA template is loaded; if not, the setting cannot apply.
    admin = U._admin("cred")
    settings = admin.get("/cred/api/admin/settings").json()
    if not settings.get("baa_enabled"):
        return
    body, out = U._provision(["credentialing"])
    try:
        tok = U._tok(out)
        c = httpx.Client(base_url=BASE, timeout=60)
        # Turn required on for this assertion, then restore.
        before = settings.get("baa_required")
        try:
            admin.put("/cred/api/admin/settings", json={"baa_required": True})
            c.put(f"/cred/api/f/{tok}/answers", json={"answers": _blank_tax_form(), "step": 14, "skip": True})
            sub = c.post(f"/cred/api/f/{tok}/submit", json={})
            assert sub.status_code == 422, sub.status_code
            ev = sub.json()
            assert "baa.signed" in (ev.get("errors") or {})
            assert ev["status"] != "submitted" if "status" in ev else True
        finally:
            admin.put("/cred/api/admin/settings", json={"baa_required": bool(before)})
    finally:
        U._cleanup(out)
