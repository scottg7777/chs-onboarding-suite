"""'Practice opening date' is labeled 'Target Date for Practice to Start:' on the form, review, and admin.
Usage: BASE=http://127.0.0.1:8097 .venv/bin/python -m pytest -q --tb=no tests/test_target_start_date.py"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LABEL = "Target Date for Practice to Start"


def test_opening_date_label_is_prominent_on_form_review_and_admin():
    js = (ROOT / "cred_app/static/wizard.js").read_text()
    css = (ROOT / "cred_app/static/app.css").read_text()
    admin = (ROOT / "cred_app/static/admin.js").read_text()
    assert js.count(f'date("business.opening_date", "{LABEL}:",') == 2
    assert "Practice opening date" not in js
    assert '["Target Date for Practice to Start", fmtDate(b.opening_date)]' in js
    assert js.count('["Target Date for Practice to Start", fmtDate(b.opening_date)]') >= 2  # cred review + unified review
    assert js.count('hint: "The date you opened or plan to open."') == 2
    assert "45 to 65+ business days" not in js
    assert 'cls: "target-start"' in js
    assert ".field.target-start" in css and "font-weight:750" in css
    assert "Practice opening date" not in admin
    assert LABEL in admin
    assert ">Target Date for Practice to Start</th>" in admin
