"""On-page BAA contract text hides the IN WITNESS WHEREOF signature block; the PDF still includes it.
These checks are source-only (no server, no customer data). PDF/synthetic-form verification lives in test_baa.py."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_on_page_baa_omits_signature_block_keeps_signing_form():
    wiz = (ROOT / "cred_app/static/wizard.js").read_text()
    doc_fn = wiz.split("function baaDoc()")[1].split("function baaView()")[0]
    assert "IN WITNESS WHEREOF" in doc_fn
    assert "filter" in doc_fn
    assert "baa-sig" not in doc_fn
    assert "BAA.signature" not in doc_fn
    view = wiz.split("function baaView()")[1].split("function baaAfterRender()")[0]
    assert "Sign the agreement" in view
    assert 'id="baa-sign"' in view
    assert "typed_signature" in view
    # PDF builder still draws the two-column signature block.
    pdf = (ROOT / "cred_app/baa.py").read_text()
    assert "FOR COVERED ENTITY" in pdf and "FOR BUSINESS ASSOCIATE" in pdf
    assert "def build_pdf" in pdf
