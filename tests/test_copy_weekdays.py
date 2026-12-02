"""Copy to weekdays copies one weekday's office hours to Mon–Fri only (never Sat/Sun).
Usage: BASE=http://127.0.0.1:8097 .venv/bin/python -m pytest -q --tb=no tests/test_copy_weekdays.py
Synthetic data only (is_test); deletes what it creates. Secrets and private links are never printed."""
import os
import subprocess
from pathlib import Path

import httpx

import test_unified_intake as U

BASE = os.environ.get("BASE", "http://127.0.0.1:8097").rstrip("/")
ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "cred_app/static/copy-weekdays.js"


def test_helper_copies_weekdays_only_and_undo_restores():
    script = r"""
    const fs = require("fs");
    const vm = require("vm");
    const ctx = {}; ctx.globalThis = ctx;
    vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), ctx);
    const C = ctx.CopyWeekdays;
    const assert = (c, m) => { if (!c) { console.error(m); process.exit(1); } };
    const hours = { mon: { open: "09:00", close: "17:00" }, tue: { open: "10:00", close: "16:00" },
                    wed: { closed: true }, sat: { open: "09:00", close: "12:00" }, sun: { closed: true } };
    const r = C.copyWeekdays(hours, "mon");
    assert(r.ok && C.WEEKDAYS.every((d) => r.hours[d].open === "09:00" && r.hours[d].close === "17:00" && !r.hours[d].closed), "weekdays");
    assert(r.hours.sat.open === "09:00" && r.hours.sun.closed === true, "weekend");
    const u = C.applyUndo(r.hours, r.prev);
    assert(u.tue.open === "10:00" && u.wed.closed === true && u.sat.open === "09:00", "undo");
    assert(!C.copyWeekdays({}, "mon").ok, "empty");
    assert(!C.copyWeekdays(hours, "sat").ok, "not from saturday");
    const c = C.copyWeekdays({ mon: { closed: true }, sat: { open: "08:00", close: "11:00" } }, "mon");
    assert(c.ok && c.hours.fri.closed && c.hours.fri.open === "" && c.hours.sat.open === "08:00", "closed");
    console.log("ok");
    """
    r = subprocess.run(["node", "-e", script, "--", str(HELPER)], capture_output=True, text=True, cwd=str(ROOT))
    assert r.returncode == 0, (r.stdout + r.stderr).strip() or "node helper failed"


def test_wizard_has_per_row_copy_on_weekdays_in_both_hours_tables():
    js = (ROOT / "cred_app/static/wizard.js").read_text()
    html = (ROOT / "cred_app/static/intake.html").read_text()
    cred_html = (ROOT / "cred_app/static/wizard.html").read_text()
    css = (ROOT / "cred_app/static/app.css").read_text()
    assert 'src="/cred/static/copy-weekdays.js"' in html and 'src="/cred/static/copy-weekdays.js"' in cred_html
    assert js.count("${hoursTable()}") == 2
    assert 'data-copy-weekdays="${d}"' in js
    assert "Copy to weekdays" in js
    assert "Copied to Mon–Fri." in js and "data-undo-weekdays" in js
    assert "dataset.copyWeekdays" in js and "saveNow()" in js
    click = js.split("if (t.dataset.copyWeekdays)")[1].split("if (t.dataset.undoWeekdays)")[0]
    assert "answers: {}" not in click and "answers:{}" not in click
    assert "copy-weekdays" in css and "hours-copied" in css
    # Weekend rows have no copy control: the button is only rendered for WEEKDAYS.
    assert "CW.WEEKDAYS.includes(d)" in js


def test_served_assets_include_copy_to_weekdays():
    c = httpx.Client(base_url=BASE, timeout=30)
    assert "CopyWeekdays" in c.get("/cred/static/copy-weekdays.js").text
    js = c.get("/cred/static/wizard.js").text
    assert "Copy to weekdays" in js and "hoursTable()" in js


def test_copied_weekday_hours_merge_and_leave_weekend_alone():
    body, out = U._provision(["credentialing"])
    try:
        tok = U._tok(out)
        c = httpx.Client(base_url=BASE, timeout=60)
        ident = {
            "contact": {"name": "Jordan Sample", "email": "hours.test@example.com", "phone": "(555) 201-0100"},
            "practice": {
                "hours": {
                    "mon": {"open": "09:00", "close": "17:00", "closed": False},
                    "tue": {"open": "10:00", "close": "16:00", "closed": False},
                    "sat": {"open": "09:00", "close": "12:00", "closed": False},
                    "sun": {"closed": True, "open": "", "close": ""},
                }
            },
        }
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": ident, "step": 4})
        assert r.status_code == 200, r.status_code
        # What the button writes: Mon–Fri match Monday; Sat/Sun unchanged.
        copied = {
            "mon": {"open": "09:00", "close": "17:00", "closed": False},
            "tue": {"open": "09:00", "close": "17:00", "closed": False},
            "wed": {"open": "09:00", "close": "17:00", "closed": False},
            "thu": {"open": "09:00", "close": "17:00", "closed": False},
            "fri": {"open": "09:00", "close": "17:00", "closed": False},
            "sat": {"open": "09:00", "close": "12:00", "closed": False},
            "sun": {"closed": True, "open": "", "close": ""},
        }
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {"practice": {"hours": copied}}, "step": 4})
        assert r.status_code == 200, r.status_code
        hours = r.json()["answers"]["practice"]["hours"]
        for d in ("mon", "tue", "wed", "thu", "fri"):
            assert hours[d]["open"] == "09:00" and hours[d]["close"] == "17:00" and not hours[d].get("closed")
        assert hours["sat"]["open"] == "09:00" and hours["sat"]["close"] == "12:00"
        assert hours["sun"].get("closed") in (True, "true", 1)
        assert r.json()["answers"]["contact"]["name"] == "Jordan Sample"
        # Merge-only: empty answers do not wipe hours.
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {}, "step": 4})
        if r.status_code == 200:
            hours = r.json()["answers"]["practice"]["hours"]
            assert hours["fri"]["open"] == "09:00" and hours["sat"]["close"] == "12:00"
        # Still editable: change Tuesday only.
        r = c.put(f"/cred/api/f/{tok}/answers",
                  json={"answers": {"practice": {"hours": {"tue": {"open": "08:00", "close": "12:00", "closed": False}}}}, "step": 4})
        assert r.status_code == 200, r.status_code
        hours = r.json()["answers"]["practice"]["hours"]
        assert hours["tue"]["open"] == "08:00" and hours["tue"]["close"] == "12:00"
        assert hours["wed"]["open"] == "09:00" and hours["sat"]["close"] == "12:00"
    finally:
        U._cleanup(out)
