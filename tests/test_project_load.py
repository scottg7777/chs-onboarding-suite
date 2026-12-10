"""Bulk load / hard reset of the Projects grid (sync token) and adoption of loaded rows by a later intake."""
import os
import random
import sys

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.test_first_payment import MADENU, _recap_from  # noqa: E402
from tests.test_milestone import _admin, _basics, _sync  # noqa: E402
from tests.test_onboarding_v2 import BASE, STAFF, _cleanup, _payers, _provision  # noqa: E402


def _row(n, **kw):
    f = {"practice_name": f"Synthetic Load Clinic {n}", "legal_name": f"Synthetic Load Clinic {n} LLC", "products": "credentialing,rcm",
         "hubspot_deal_id": str(980_100_000_000 + random.randint(0, 99_999_999)), "ae_name": "Alex Example", "ae_email": "alex.ae@example.com",
         "pm_email": "scottg@continuant.com", "notes": "TCV $9,000 (synthetic) - MRR $400"}
    f.update(kw)
    return f


def _grid():
    return _admin().get("/cred/api/admin/projects").json()["rows"]


def test_load_is_dry_run_by_default_and_reset_needs_confirm():
    s, before = _sync(), len(_grid())
    r = s.post("/api/sync/projects/load", json={"projects": [_row(1)], "replace_all": True})
    assert r.status_code == 200 and r.json()["dry_run"] is True and "created" not in r.json()
    assert len(_grid()) == before
    assert s.post("/api/sync/projects/load", json={"projects": [_row(1)], "replace_all": True, "dry_run": False}).status_code == 400
    assert s.post("/api/sync/projects/load", json={"projects": [{"practice_name": "x"}], "dry_run": False}).status_code == 400   # needs hubspot_deal_id
    assert httpx.post(f"{BASE}/cred/api/sync/projects/load", json={}, timeout=30).status_code == 401
    assert len(_grid()) == before


def test_replace_all_hard_deletes_dependents_and_loads_without_side_effects():
    s, adm = _sync(), _admin()
    # something to delete: a manual project with an audit trail, an email and a (cancelled) QuickBooks-free history
    d = adm.post("/cred/api/admin/projects", json={"fields": {"practice_name": "Synthetic Doomed Clinic", "products": "rcm"}}, headers=STAFF).json()
    adm.patch(f"/cred/api/admin/projects/{d['id']}", json={"fields": {"notes": "edit"}}, headers=STAFF)
    s.post("/api/sync/project-messages", json={"messages": [{"message_id": f"<doomed-{d['id']}@example.com>", "from": "a@example.com",
           "to": [f"projects-test+proj-{d['id']}@example.com"], "subject": f"[{d['project_code']}] hi", "snippet": "x"}]})
    q_before = s.get("/api/sync/qb/pending", params={"include_blocked": 1, "include_test": 1}).json()["items"]
    notes_before = [n for n in s.get("/api/sync/project-notifications").json()["notifications"]]
    rows = [_row(1), _row(2, products="consulting", credentialing_lead="")]
    r = s.post("/api/sync/projects/load", json={"projects": rows, "replace_all": True, "dry_run": False, "confirm": "DELETE ALL PROJECTS"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["deleted"]["suite_projects"] >= 1 and out["deleted"]["suite_project_audit"] >= 2 and out["deleted"]["suite_project_messages"] >= 1
    assert [c["project_code"] for c in out["created"]] == ["P-00001", "P-00002"]          # numbering restarts
    grid = _grid()
    assert sorted(x["practice_name"] for x in grid) == ["Synthetic Load Clinic 1", "Synthetic Load Clinic 2"]
    assert all(x["updated_by"] == "sync:deal-load" for x in grid)
    # no side effects: nothing queued for e-mail or QuickBooks, none of the old dependents survive
    assert not [n for n in s.get("/api/sync/project-notifications").json()["notifications"] if n.get("project_id")]
    assert not [i for i in s.get("/api/sync/qb/pending", params={"include_blocked": 1, "include_test": 1}).json()["items"]]
    assert adm.get(f"/cred/api/admin/projects/{d['id']}").status_code in (404, 200)
    det = adm.get(f"/cred/api/admin/projects/{out['created'][0]['id']}").json()
    assert det["message_count"] == 0 and [a["action"] for a in det["audit"]] == ["created"] and det["notifications"] == []
    # loading the same deal again does not duplicate
    again = s.post("/api/sync/projects/load", json={"projects": rows[:1], "dry_run": False}).json()
    assert again["created"] == [] and again["skipped_existing"] == [rows[0]["hubspot_deal_id"]]
    # clean up the synthetic rows
    s.post("/api/sync/projects/load", json={"projects": [], "replace_all": True, "dry_run": False, "confirm": "DELETE ALL PROJECTS"})
    assert _grid() == []


def test_loaded_project_is_adopted_by_its_intake_not_duplicated():
    s, adm = _sync(), _admin()
    body, out, tok = _provision(("credentialing",))
    try:
        row = _row(3, hubspot_deal_id=body["hubspot_deal_id"], deal_id=str(body["hubspot_deal_id"]))
        r = s.post("/api/sync/projects/load", json={"projects": [row], "dry_run": False}).json()
        loaded = r["created"][0]
        n = len(_grid())
        c = httpx.Client(base_url=BASE, timeout=60)
        s.post("/api/sync/deal-recap", json={"deal_id": body["deal_id"], "publish": True, "recap": _recap_from(MADENU)})
        c.put(f"/cred/api/f/{tok}/recap-confirm", json={"confirmed": "Y"})
        a = _basics()
        a["situation"] = dict(a["situation"], ein_registered="N")
        a["payers"] = {"mode": "know", "selected": _payers(2)}
        c.put(f"/cred/api/f/{tok}/answers", json={"answers": a, "step": 7})
        pj = c.post(f"/cred/api/f/{tok}/invoice/skip").json()["project"]
        assert pj["project_code"] == loaded["project_code"]                   # the loaded row became the customer's project
        assert len(_grid()) == n                                              # no duplicate row
        det = adm.get(f"/cred/api/admin/projects/{loaded['id']}").json()
        assert any(x["action"] == "adopted" for x in det["audit"])
        assert any(x["kind"] == "new_project" for x in det["notifications"])  # normal step-5 notification (Scott-only while restricted)
    finally:
        adm.delete(f"/cred/api/admin/projects/{loaded['id']}", params={"confirm": "DELETE"}, headers=STAFF)
        _cleanup(out)
