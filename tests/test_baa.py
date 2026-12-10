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


def test_doc_hash_excludes_ba_signature_fill():
    """The document SHA-256 keeps By:/Date: blank; cursive name and date are display-only."""
    from cred_app import baa
    blocks = [{"k": "p", "lvl": 0, "t": "Hello {{AGREEMENT_DATE}} {{COVERED_ENTITY_NAME}} at {{COVERED_ENTITY_ADDRESS}}"}]
    hashed = baa.doc_text(blocks, "Acme Clinic")
    assert "By:" in hashed and "Date:" in hashed
    assert "By: Samuel Mosier" not in hashed
    assert "12/01/2026" not in hashed
    preview_sb = baa.sig_block("Acme Clinic", ba_signature_preview=True)
    assert dict(preview_sb["business_associate"])["By:"] == "Samuel Mosier"
    assert dict(preview_sb["business_associate"])["Date:"] == ""
    signed_sb = baa.sig_block("Acme Clinic", cs={"cs_name": "Samuel Mosier", "cs_title": "Corporate Contracts Manager",
                                                  "cs_date": "2026-12-01"})
    assert dict(signed_sb["business_associate"])["By:"] == "Samuel Mosier"
    assert dict(signed_sb["business_associate"])["Date:"] == "12/01/2026"
    # same hashed text whether or not we would display the signature
    assert baa.doc_text(blocks, "Acme Clinic") == hashed


def test_script_font_embedded_in_draft_and_executed_pdf():
    from cred_app import baa
    blocks = [{"k": "title", "lvl": 0, "t": "SYNTHETIC BAA"},
              {"k": "p", "lvl": 0, "t": "Body text."}]
    draft = baa.build_pdf("Synthetic BAA", blocks, {"ce_name": "Acme Clinic"}, draft=True)
    assert draft[:4] == b"%PDF" and b"DancingScript" in draft
    assert "Samuel Mosier" in _pdf_text(draft) and "UNSIGNED DRAFT" in _pdf_text(draft)
    rec = {"ce_name": "Acme Clinic", "agreement_date": "December 1, 2026", "signed_at": "2026-12-01T20:00:00+00:00",
           "signer_name": "Test Person", "signer_title": "Owner", "signer_email": "unified.test@example.com",
           "signer_phone": "(555) 201-0000", "typed_signature": "Test Person",
           "cs_name": "Samuel Mosier", "cs_title": "Corporate Contracts Manager", "cs_date": "2026-12-01",
           "cs_at": "2026-12-01T20:00:00+00:00", "doc_sha256": "ab" * 32, "template_version": "vtest",
           "record_sha256": "cd" * 32, "cs_record_sha256": "ef" * 32, "signed_ip": "127.0.0.1",
           "signed_ua": "baa-test-agent", "ce_address": "1 Test Way"}
    executed = baa.build_pdf("Synthetic BAA", blocks, rec, executed=True)
    txt = _pdf_text(executed)
    assert b"DancingScript" in executed and "Samuel Mosier" in txt and "12/01/2026" in txt
    assert "Fully executed" in txt and "Applied automatically at customer signing" in txt
    assert "Pending" not in txt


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
        assert ids[:5] == [10, 7, 16, 17, 15] and ids.index(15) < ids.index(11) and ids.index(15) < ids.index(1)  # payer step 3 (t380u), then BAA after the payment gate, before remaining identity and products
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
        ba_sig = dict(pv["signature"]["business_associate"])
        assert ba_sig["By:"] == "Samuel Mosier" and ba_sig["Date:"] == ""
        # document hash is unchanged by the displayed BA signature (By:/Date: blank in the hashed text)
        assert "By: Samuel Mosier" not in (pv.get("doc_text") or "")
        # unsigned draft already shows the cursive BA name and a blank Date, including the signature block
        draft_txt = _pdf_text(c.get(f"/cred/api/f/{tok}/baa.pdf").content)
        assert "Samuel Mosier" in draft_txt and "UNSIGNED DRAFT" in draft_txt
        assert "IN WITNESS WHEREOF" in draft_txt and "FOR COVERED ENTITY" in draft_txt and "FOR BUSINESS ASSOCIATE" in draft_txt
        # the on-page contract text omits that block; the signing form remains
        wiz = httpx.get(f"{BASE}/cred/static/wizard.js").text
        doc_fn = wiz.split("function baaDoc()")[1].split("function baaView()")[0]
        assert "baa-sig" not in doc_fn and "BAA.signature" not in doc_fn
        assert "Sign the agreement" in wiz and 'id="baa-sign"' in wiz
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
        rec = st["baa"]["record"]
        assert st["baa"]["status"] == "countersigned" and "baa.signed" not in st["errors"]
        assert rec["cs_name"] == "Samuel Mosier" and rec["cs_title"] == "Corporate Contracts Manager"
        assert rec["cs_at"] == rec["signed_at"]
        from datetime import datetime
        from zoneinfo import ZoneInfo
        pacific_day = datetime.fromisoformat(rec["signed_at"]).astimezone(ZoneInfo("America/Los_Angeles")).strftime("%m/%d/%Y")
        iso_day = datetime.fromisoformat(rec["signed_at"]).astimezone(ZoneInfo("America/Los_Angeles")).date().isoformat()
        assert rec["cs_date"] == iso_day
        assert c.post(f"/cred/api/f/{tok}/baa/sign", json={**SIGNER, "doc_sha256": pv["doc_sha256"]}).status_code == 409   # once
        signed = c.get(f"/cred/api/f/{tok}/baa").json()
        assert signed["record"]["doc_sha256"] == pv["doc_sha256"] and signed["blocks"] == pv["blocks"]   # read-only: exactly what was signed
        assert dict(signed["signature"]["business_associate"])["By:"] == "Samuel Mosier"
        assert dict(signed["signature"]["business_associate"])["Date:"] == pacific_day
        # customer download is the fully executed copy
        customer_pdf = c.get(f"/cred/api/f/{tok}/baa.pdf").content
        txt = _pdf_text(customer_pdf)
        assert "Electronic signature audit trail" in txt and pv["doc_sha256"] in txt.replace("\n", "") and "baa-test-agent" in txt
        assert "Test Person" in txt and "Samuel Mosier" in txt and pacific_day in txt
        assert "IN WITNESS WHEREOF" in txt and "FOR COVERED ENTITY" in txt and "FOR BUSINESS ASSOCIATE" in txt
        assert "Fully executed" in txt and "Applied automatically at customer signing" in txt and "Pending" not in txt
        assert customer_pdf[:4] == b"%PDF" and b"DancingScript" in customer_pdf
        # admin view: already executed; further countersign is refused
        adm = _admin("cred")
        sid = out["host_submission_id"]
        b = adm.get(f"/cred/api/admin/submissions/{sid}/baa").json()
        assert b["status"] == "countersigned" and b["record"]["signed_ua"] == "baa-test-agent" and b["record"]["drawn"] is True
        assert b["record"]["cs_name"] == "Samuel Mosier" and b["record"]["cs_at"] == b["record"]["signed_at"]
        assert adm.get(f"/cred/api/admin/submissions/{sid}").json()["summary"]["intake"]["baa"] == "countersigned"
        assert httpx.get(f"{BASE}/cred/api/admin/submissions/{sid}/baa.pdf").status_code == 401                  # admin only
        assert adm.post(f"/cred/api/admin/submissions/{sid}/baa/countersign",
                        json={"name": "Test Countersigner", "title": "Contracts", "date": "2026-12-01"}).status_code == 409
        ex = adm.get(f"/cred/api/admin/submissions/{sid}/baa.pdf", params={"which": "executed"})
        et = _pdf_text(ex.content)
        assert ex.status_code == 200 and "Samuel Mosier" in et and pacific_day in et and "Fully executed" in et
        signed_only = adm.get(f"/cred/api/admin/submissions/{sid}/baa.pdf", params={"which": "signed"})
        stxt = _pdf_text(signed_only.content)
        assert signed_only.status_code == 200 and "Samuel Mosier" in stxt and pacific_day in stxt and b"DancingScript" in signed_only.content
        assert "Fully executed" in _pdf_text(c.get(f"/cred/api/f/{tok}/baa.pdf").content)                     # customer gets the executed copy
        feed = [x for x in _sync("cred").get("/api/sync/intakes").json()["intakes"] if x["intake_id"] == out["intake_id"]][0]
        assert feed["baa"]["status"] == "countersigned" and feed["baa"]["countersigned_date"] == iso_day
        xl = adm.get(f"/cred/api/admin/submissions/{sid}/submission.xlsx")
        assert xl.status_code == 200
        from openpyxl import load_workbook
        ws = load_workbook(io.BytesIO(xl.content))["Deal & phases"]
        vals = [str(c.value) for row in ws.iter_rows() for c in row if c.value is not None]
        assert "BAA status" in vals and any("Countersigned" in v for v in vals)

        # legacy path: a pre-existing signed-but-not-countersigned record can still be admin-countersigned
        import sqlite3
        dbp = os.environ.get("CRED_DB_PATH") or os.path.join(os.path.dirname(__file__), "..", "var", "cred_implementation.db")
        with sqlite3.connect(dbp) as cx:
            cx.execute("UPDATE baa_records SET status='signed', cs_name=NULL, cs_title=NULL, cs_date=NULL, cs_at=NULL, "
                       "cs_ip=NULL, cs_record_sha256=NULL, executed_pdf_enc=NULL, updated_at=updated_at "
                       "WHERE host_submission_id=? AND status='countersigned'", (sid,))
            cx.commit()
        b2 = adm.get(f"/cred/api/admin/submissions/{sid}/baa").json()
        assert b2["status"] == "signed" and not b2["record"]["countersigned"]
        r = adm.post(f"/cred/api/admin/submissions/{sid}/baa/countersign", json={"name": "Test Countersigner", "title": "Contracts", "date": "2026-12-01"})
        assert r.status_code == 200 and r.json()["status"] == "countersigned"
        et2 = _pdf_text(adm.get(f"/cred/api/admin/submissions/{sid}/baa.pdf", params={"which": "executed"}).content)
        assert "Test Countersigner" in et2 and "12/01/2026" in et2 and "Fully executed" in et2
        assert "Recorded by administrator" in et2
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
