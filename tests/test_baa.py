"""HIPAA Business Associate Agreement section of the unified intake (t314u).
Usage: BASE=http://127.0.0.1:8097 .venv/bin/python -m pytest -q --tb=no tests/test_baa.py   (LOCAL server only: it loads a SYNTHETIC
template, which becomes the active BAA template of that server). The real legal text is never in this repository.
Synthetic data only (is_test); deletes what it creates. Secrets come from the box .secrets files and are never printed."""
import hashlib
import io
import os

import httpx
import pytest

from test_unified_intake import BASE, IDENTITY, _admin, _cleanup, _provision, _sync, _tok

assert "127.0.0.1" in BASE or "localhost" in BASE, "test_baa loads a synthetic template: run it against a local server only"

SYN = {"title": "Synthetic BAA", "source": "tests (synthetic)", "blocks": [
    {"k": "title", "lvl": 0, "t": "SYNTHETIC BUSINESS ASSOCIATE AGREEMENT"},
    {"k": "p", "lvl": 0, "t": "This synthetic agreement dated {{AGREEMENT_DATE}} is between {{COVERED_ENTITY_NAME}} located at {{COVERED_ENTITY_ADDRESS}} (\u201cCovered Entity\u201d) and Example BA, Inc."},
    {"k": "h", "lvl": 0, "t": "TERMS"},
    {"k": "p", "lvl": 1, "t": "A. Synthetic term one \u00a7 164.402."},
    {"k": "p", "lvl": 2, "t": "1) Synthetic sub-term."},
    {"k": "p", "lvl": 0, "t": "IN WITNESS WHEREOF, the Parties hereto have duly executed this Agreement on the day and year below written:"}]}
SIGNER = {"signer_name": "Test Person", "signer_title": "Owner", "signer_email": "unified.test@example.com", "signer_phone": "(555) 201-0000",
          "typed_signature": "Test Person", "agree": True}
def _png():
    import base64
    from PIL import Image, ImageDraw
    im = Image.new("RGBA", (640, 170), (0, 0, 0, 0))
    ImageDraw.Draw(im).line([(20, 120), (200, 40), (380, 130), (600, 50)], fill=(15, 23, 42, 255), width=4)
    b = io.BytesIO(); im.save(b, "PNG")
    return "data:image/png;base64," + base64.b64encode(b.getvalue()).decode()


PNG = _png()


@pytest.fixture(scope="module", autouse=True)
def template():
    r = _sync("cred").post("/api/sync/baa-template", json=SYN)
    assert r.status_code == 200, r.status_code
    _admin("cred").put("/cred/api/admin/settings", json={"baa_required": True})
    yield r.json()


def _pdf_text(data):
    from pypdf import PdfReader
    return "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(data)).pages)


def test_template_validation_rejects_missing_placeholders():
    bad = {"title": "x", "blocks": [{"k": "p", "lvl": 0, "t": "no blanks"}]}
    assert _sync("cred").post("/api/sync/baa-template", json=bad).status_code == 400
    assert httpx.post(f"{BASE}/cred/api/sync/baa-template", json=SYN).status_code in (401, 403)


def test_sign_countersign_pdfs_and_reset():
    body, out = _provision(["credentialing", "rcm"])
    try:
        c = httpx.Client(base_url=BASE, timeout=60)
        tok = _tok(out)
        st = c.get(f"/cred/api/f/{tok}").json()
        ids = [s["id"] for s in st["intake"]["sections"]]
        assert ids[:5] == [11, 12, 13, 14, 15] and ids.index(15) < ids.index(1)      # right after identity, before every product
        assert st["baa"]["status"] == "not_started" and st["errors"]["baa.signed"] and "baa.signed" in st["errors_by_step"]["15"]
        pv = c.get(f"/cred/api/f/{tok}/baa").json()
        assert pv["ready"] is False and any("address" in m for m in pv["missing"])
        assert c.post(f"/cred/api/f/{tok}/baa/sign", json={**SIGNER, "doc_sha256": pv["doc_sha256"]}).status_code == 409   # Section 1 first
        # unsigned draft PDF is available for reading / printing
        d = c.get(f"/cred/api/f/{tok}/baa.pdf")
        assert d.status_code == 200 and d.content[:4] == b"%PDF" and "UNSIGNED DRAFT" in _pdf_text(d.content)
        c.put(f"/cred/api/f/{tok}/answers", json={"answers": {k: IDENTITY[k] for k in ("contact", "business", "practice", "locations")}, "step": 15})
        pv = c.get(f"/cred/api/f/{tok}/baa").json()
        assert pv["ready"] and pv["ce_name"] == "Synthetic Unified Clinic PLLC" and pv["ce_address"] == "1 Test Way, Testville, WA 98000"
        first = pv["blocks"][1]["t"]
        assert "Synthetic Unified Clinic PLLC located at 1 Test Way, Testville, WA 98000" in first and pv["agreement_date"] in first
        assert "{{" not in first and pv["prefill"]["signer_email"] == "unified.test@example.com"
        # validation: typed signature must match, consent required, bad drawing rejected
        bad = c.post(f"/cred/api/f/{tok}/baa/sign", json={**SIGNER, "typed_signature": "Someone Else", "agree": False,
                                                           "drawn_signature": "data:image/png;base64,AAAA", "doc_sha256": pv["doc_sha256"]})
        assert bad.status_code == 422 and {"baa.typed_signature", "baa.agree", "baa.drawn_signature"} <= set(bad.json()["errors"])
        # stale document hash (text changed since it was shown) is refused
        assert c.post(f"/cred/api/f/{tok}/baa/sign", json={**SIGNER, "doc_sha256": "0" * 64}).status_code == 409
        ok = c.post(f"/cred/api/f/{tok}/baa/sign", json={**SIGNER, "drawn_signature": PNG, "doc_sha256": pv["doc_sha256"]},
                    headers={"User-Agent": "baa-test-agent"})
        assert ok.status_code == 200, ok.status_code
        st = ok.json()
        assert st["baa"]["status"] == "signed" and "baa.signed" not in st["errors"]
        assert c.post(f"/cred/api/f/{tok}/baa/sign", json={**SIGNER, "doc_sha256": pv["doc_sha256"]}).status_code == 409   # once
        signed = c.get(f"/cred/api/f/{tok}/baa").json()
        assert signed["record"]["doc_sha256"] == pv["doc_sha256"] and signed["blocks"] == pv["blocks"]   # read-only: exactly what was signed
        txt = _pdf_text(c.get(f"/cred/api/f/{tok}/baa.pdf").content)
        assert "Electronic signature audit trail" in txt and pv["doc_sha256"] in txt.replace("\n", "") and "baa-test-agent" in txt
        assert "Test Person" in txt and "Pending" in txt
        # admin view, countersign, fully executed PDF
        adm = _admin("cred")
        sid = out["host_submission_id"]
        b = adm.get(f"/cred/api/admin/submissions/{sid}/baa").json()
        assert b["status"] == "signed" and b["record"]["signed_ua"] == "baa-test-agent" and b["record"]["drawn"] is True
        assert adm.get(f"/cred/api/admin/submissions/{sid}").json()["summary"]["intake"]["baa"] == "signed"
        assert httpx.get(f"{BASE}/cred/api/admin/submissions/{sid}/baa.pdf").status_code == 401                  # admin only
        r = adm.post(f"/cred/api/admin/submissions/{sid}/baa/countersign", json={"name": "Test Countersigner", "title": "Contracts", "date": "2026-12-01"})
        assert r.status_code == 200 and r.json()["status"] == "countersigned"
        ex = adm.get(f"/cred/api/admin/submissions/{sid}/baa.pdf", params={"which": "executed"})
        et = _pdf_text(ex.content)
        assert ex.status_code == 200 and "Test Countersigner" in et and "December 1, 2026" in et and "Fully executed" in et
        assert "Fully executed" in _pdf_text(c.get(f"/cred/api/f/{tok}/baa.pdf").content)                     # customer gets the executed copy
        feed = [x for x in _sync("cred").get("/api/sync/intakes").json()["intakes"] if x["intake_id"] == out["intake_id"]][0]
        assert feed["baa"]["status"] == "countersigned" and feed["baa"]["countersigned_date"] == "2026-12-01"
        xl = adm.get(f"/cred/api/admin/submissions/{sid}/submission.xlsx")
        assert xl.status_code == 200
        from openpyxl import load_workbook
        ws = load_workbook(io.BytesIO(xl.content))["Deal & phases"]
        vals = [str(c.value) for row in ws.iter_rows() for c in row if c.value is not None]
        assert "BAA status" in vals and any("Countersigned" in v for v in vals)
        # reset (test records only) keeps history
        r = adm.post(f"/cred/api/admin/submissions/{sid}/baa/reset", json={"confirm": "RESET"})
        assert r.status_code == 200 and r.json()["status"] == "not_started" and r.json()["history"][0]["status"] == "voided"
        assert c.get(f"/cred/api/f/{tok}").json()["baa"]["status"] == "not_started"
    finally:
        _cleanup(out)


def test_required_setting_blocks_or_allows_submit():
    body, out = _provision(["consulting"], is_test=True)
    adm = _admin("cred")
    try:
        c = httpx.Client(base_url=BASE, timeout=60)
        tok = _tok(out)
        assert "baa.signed" in c.get(f"/cred/api/f/{tok}").json()["errors"]
        adm.put("/cred/api/admin/settings", json={"baa_required": False})
        assert "baa.signed" not in c.get(f"/cred/api/f/{tok}").json()["errors"]
        assert adm.get("/cred/api/admin/settings").json()["baa_required"] is False
    finally:
        adm.put("/cred/api/admin/settings", json={"baa_required": True})
        _cleanup(out)
