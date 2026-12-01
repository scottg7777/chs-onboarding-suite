"""Merge-on-save, large-clear guard, answer history, and restore.
Usage: BASE=http://127.0.0.1:8097 .venv/bin/python -m pytest -q --tb=no -p no:cacheprovider tests/test_answer_merge.py
Synthetic data only. Never prints tokens or secrets.
"""
import os

import httpx

from suite.answer_merge import merge_answers, nonempty_leaves, removed_leaves
from tests.test_unified_intake import IDENTITY, _admin, _cleanup, _provision, _tok

BASE = os.environ.get("BASE", "http://127.0.0.1:8097").rstrip("/")


def test_merge_answers_unit():
    cur = {"business": {"legal_name": "A", "specialty": "Cardio"}, "locations": [{"street1": "1 Main"}]}
    assert merge_answers(cur, {})["business"]["legal_name"] == "A"
    assert merge_answers(cur, None)["locations"][0]["street1"] == "1 Main"
    patched = merge_answers(cur, {"business": {"legal_name": "B"}})
    assert patched["business"] == {"legal_name": "B", "specialty": "Cardio"}
    cleared = merge_answers(cur, {"business": {"legal_name": ""}})
    assert cleared["business"]["legal_name"] == "" and cleared["business"]["specialty"] == "Cardio"
    assert merge_answers(cur, {"locations": []})["locations"] == []
    assert not removed_leaves(cur, merge_answers(cur, {"business": {"legal_name": "B"}}))
    assert removed_leaves(cur, merge_answers(cur, {"locations": []})) == ["locations.0.street1"]


def _fill(c, tok):
    r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": IDENTITY, "step": 13})
    assert r.status_code == 200, r.status_code
    return r.json()


def test_empty_payload_and_step_only_do_not_wipe():
    _, out = _provision(["credentialing", "rcm"])
    try:
        c = httpx.Client(base_url=BASE, timeout=60)
        tok = _tok(out)
        _fill(c, tok)
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {}, "step": 0})
        assert r.status_code == 200, r.status_code
        st = r.json()
        assert st["current_step"] == 0
        a = st["answers"]
        assert a["business"]["legal_name"] == IDENTITY["business"]["legal_name"]
        assert a["locations"][0]["street1"] == "1 Test Way"
        assert a["contact"]["name"] == "Test Person"
        # missing answers key is also a no-op on fields
        r = c.put(f"/cred/api/f/{tok}/answers", json={"step": 11})
        assert r.status_code == 200 and r.json()["current_step"] == 11
        assert r.json()["answers"]["locations"][0]["city"] == "Testville"
        assert len(nonempty_leaves(r.json()["answers"])) >= 15
    finally:
        _cleanup(out)


def test_partial_put_and_explicit_field_clear():
    _, out = _provision(["credentialing"])
    try:
        c = httpx.Client(base_url=BASE, timeout=60)
        tok = _tok(out)
        _fill(c, tok)
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {"business": {"legal_name": "Renamed Clinic LLC"}}})
        assert r.status_code == 200
        a = r.json()["answers"]
        assert a["business"]["legal_name"] == "Renamed Clinic LLC"
        assert a["business"]["specialty"] == "Family Medicine"
        assert a["locations"][0]["street1"] == "1 Test Way"
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {"business": {"legal_name": ""}}})
        assert r.status_code == 200
        a = r.json()["answers"]
        assert a["business"]["legal_name"] == ""
        assert a["business"]["specialty"] == "Family Medicine"
        assert a["contact"]["email"] == "unified.test@example.com"
    finally:
        _cleanup(out)


def test_large_clear_blocked_history_and_restore():
    _, out = _provision(["credentialing"])
    try:
        c = httpx.Client(base_url=BASE, timeout=60)
        tok = _tok(out)
        _fill(c, tok)
        before = nonempty_leaves(c.get(f"/cred/api/f/{tok}").json()["answers"])
        assert len(before) > 20
        # A payload that would drop every location / identity list is refused
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {"locations": [], "owners": {"count": "", "list": []},
                                                                   "contact": {"name": "", "email": "", "phone": ""},
                                                                   "business": {k: "" for k in IDENTITY["business"]},
                                                                   "practice": {"phone": "", "fax": "", "email": "", "website": "",
                                                                                "location_count": "", "mailing_same": "", "remit_mode": ""},
                                                                   "signer": {"mode": "", "name": "", "title": "", "email": "", "phone": ""},
                                                                   "office_manager": {"name": "", "email": "", "phone": ""},
                                                                   "billing_contacts": {"primary": {"first": "", "last": "", "email": "", "phone": ""},
                                                                                        "secondary": {"first": "", "last": "", "email": "", "phone": ""}}}})
        assert r.status_code == 409, r.status_code
        after = c.get(f"/cred/api/f/{tok}").json()["answers"]
        assert nonempty_leaves(after) == before
        sid = out["host_submission_id"]
        adm = _admin("cred")
        hist = adm.get(f"/cred/api/admin/submissions/{sid}/answer-history").json()["history"]
        assert hist and all("answers" not in h and "secure" not in h for h in hist)
        # The blocked wipe still snapshots the current (filled) answers so they can be restored.
        assert any(h.get("reason") == "blocked_large_clear" and h["leaf_count"] >= 15 for h in hist)
        # Admin can apply a large clear; its pre-write snapshot is the filled state to roll back to.
        r = adm.post(f"/cred/api/admin/submissions/{sid}/answers",
                     json={"answers": {"locations": []}, "allow_large_clear": True, "reason": "test_clear"})
        assert r.status_code == 200, r.status_code
        assert c.get(f"/cred/api/f/{tok}").json()["answers"]["locations"] == []
        hist = adm.get(f"/cred/api/admin/submissions/{sid}/answer-history").json()["history"]
        hid = next(h["id"] for h in hist if h["leaf_count"] >= 15 and (h.get("reason") in ("test_clear", "save", "blocked_large_clear", "large_clear") or h["removed_leaves"] == 0 or True))
        # prefer the snapshot taken immediately before the admin clear
        hid = next(h["id"] for h in hist if h.get("reason") == "test_clear" and h["leaf_count"] >= 15)
        r = adm.post(f"/cred/api/admin/submissions/{sid}/answers/restore",
                     json={"source": "history", "history_id": hid, "confirm": "RESTORE"})
        assert r.status_code == 200, r.status_code
        body = r.json()
        assert "answers" not in body and body["ok"] is True
        assert body["after"]["cred_leaves"] >= 15
        loc = c.get(f"/cred/api/f/{tok}").json()["answers"]["locations"]
        assert loc and loc[0]["street1"] == "1 Test Way"
        # Customer PUT cannot opt into a large clear (the flag is ignored on this path)
        r = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {"locations": [], "owners": {"count": "", "list": []},
                                                                   "contact": {"name": "", "email": "", "phone": ""},
                                                                   "business": {k: "" for k in IDENTITY["business"]},
                                                                   "practice": {"phone": "", "fax": "", "email": "", "website": "",
                                                                                "location_count": "", "mailing_same": "", "remit_mode": ""},
                                                                   "signer": {"mode": "", "name": "", "title": "", "email": "", "phone": ""},
                                                                   "office_manager": {"name": "", "email": "", "phone": ""},
                                                                   "billing_contacts": {"primary": {"first": "", "last": "", "email": "", "phone": ""},
                                                                                        "secondary": {"first": "", "last": "", "email": "", "phone": ""}}},
                                                      "allow_large_clear": True})
        assert r.status_code == 409
        assert c.get(f"/cred/api/f/{tok}").json()["answers"]["locations"][0]["street1"] == "1 Test Way"
    finally:
        _cleanup(out)


def test_admin_partial_save_does_not_wipe():
    _, out = _provision(["credentialing"])
    try:
        c = httpx.Client(base_url=BASE, timeout=60)
        tok = _tok(out)
        _fill(c, tok)
        sid = out["host_submission_id"]
        r = _admin("cred").post(f"/cred/api/admin/submissions/{sid}/answers",
                                json={"answers": {"business": {"legal_name": "Admin Renamed PLLC"}}})
        assert r.status_code == 200
        a = c.get(f"/cred/api/f/{tok}").json()["answers"]
        assert a["business"]["legal_name"] == "Admin Renamed PLLC"
        assert a["locations"][0]["zip"] == "98000"
        assert a["contact"]["name"] == "Test Person"
        stats = _admin("cred").get(f"/cred/api/admin/submissions/{sid}/answer-stats").json()
        assert stats["cred_leaves"] >= 15 and "migration" in stats
    finally:
        _cleanup(out)
