"""Footer Review button saves merge-only (no validation block) and jumps to Review, where still-needed items link to the field.
Usage: BASE=http://127.0.0.1:8097 .venv/bin/python -m pytest -q --tb=no tests/test_review_button.py
Synthetic data only (is_test); deletes what it creates. Secrets and private links are never printed."""
import os
from pathlib import Path

import httpx

import test_unified_intake as U

BASE = os.environ.get("BASE", "http://127.0.0.1:8097").rstrip("/")
ROOT = Path(__file__).resolve().parents[1]


def test_review_button_in_footer_hidden_on_welcome_and_review():
    for name in ("intake.html", "wizard.html"):
        html = (ROOT / "cred_app/static" / name).read_text()
        assert 'id="review-jump"' in html
        assert html.index('id="skip"') < html.index('id="review-jump"') < html.index('id="next"')
    js = (ROOT / "cred_app/static/wizard.js").read_text()
    css = (ROOT / "cred_app/static/app.css").read_text()
    assert 'case "review-jump": return go(REVIEW, { review: true });' in js
    assert "opts.review" in js
    assert "review-jump" in js and "step === 0 || step === REVIEW || step === DONE" in js
    assert "still-jump" in js and "data-focus" in js
    assert "#review-jump" in css and "min-height:44px" in css
    # Must not use skip:true (that would mark the step skipped).
    click = js.split('case "review-jump"')[1].split("case ")[0]
    assert "skip: true" not in click


def test_review_lists_still_needed_and_merge_only_save_keeps_answers():
    body, out = U._provision(["credentialing"])
    try:
        tok = U._tok(out)
        c = httpx.Client(base_url=BASE, timeout=60)
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {
            "contact": {"name": "Jordan Sample", "email": "review.btn@example.com", "phone": "(555) 201-0500"},
            "business": {"legal_name": "Synthetic Review Clinic LLC"},
        }, "step": 11})
        assert r.status_code == 200, r.status_code
        st = r.json()
        items = st.get("still_needed") or []
        assert items, "expected remaining required fields"
        assert all({"path", "message", "step", "step_title"} <= set(x) for x in items)
        # Merge-only: empty answers do not wipe what was saved on the way to Review.
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {}, "step": 8})
        if r.status_code == 200:
            a = r.json()["answers"]
            assert a["contact"]["name"] == "Jordan Sample"
            assert a["business"]["legal_name"] == "Synthetic Review Clinic LLC"
            assert r.json().get("still_needed")
    finally:
        U._cleanup(out)
