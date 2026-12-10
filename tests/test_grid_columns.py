"""New grid columns (user t471u): # Providers, # Payers, TCV $, Project $, First Pmt, MRR Est. $."""
import os
import sys

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.test_milestone import _admin, _sync  # noqa: E402
from tests.test_onboarding_v2 import BASE, STAFF  # noqa: E402

NEW = ("provider_count", "payer_count", "tcv_cents", "project_cents", "first_pmt_cents", "mrr_est_cents")


def _new_project(name="Synthetic Columns Clinic"):
    return _admin().post("/cred/api/admin/projects", json={"fields": {"practice_name": name, "products": "credentialing"}}, headers=STAFF).json()


def test_columns_are_editable_logged_and_exposed_everywhere():
    adm, s = _admin(), _sync()
    p = _new_project()
    try:
        meta = adm.get("/cred/api/admin/projects").json()
        assert all(k in meta["columns"] for k in NEW) and all(k in meta["editable"] for k in NEW)
        r = adm.patch(f"/cred/api/admin/projects/{p['id']}", json={"fields": {"provider_count": "18", "payer_count": 5, "tcv_cents": "$21,060",
                      "project_cents": "8,100", "first_pmt_cents": 8100, "mrr_est_cents": "1080.50"}}, headers=STAFF)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["provider_count"] == 18 and d["payer_count"] == 5
        assert d["tcv_cents"] == 2_106_000 and d["project_cents"] == 810_000 and d["first_pmt_cents"] == 810_000 and d["mrr_est_cents"] == 108_050
        det = adm.get(f"/cred/api/admin/projects/{p['id']}").json()
        edits = {a["field"] for a in det["audit"] if a["action"] == "edit"}
        assert set(NEW) <= edits and all(a["actor"] for a in det["audit"])
        feed = next(x for x in s.get("/api/sync/projects").json()["projects"] if x["id"] == p["id"])
        assert feed["tcv_cents"] == 2_106_000 and feed["provider_count"] == 18
        csv = adm.get("/cred/api/admin/projects.csv").text.splitlines()[0].split(",")
        assert all(k in csv for k in NEW)
        # sync-token per-project update: merge-only, blank clears, audited as sync
        u = s.patch(f"/api/sync/projects/{p['id']}", json={"fields": {"payer_count": ""}})
        assert u.status_code == 200 and u.json()["payer_count"] is None and u.json()["provider_count"] == 18
        det = adm.get(f"/cred/api/admin/projects/{p['id']}").json()
        assert any(a["actor"] == "sync:project-update" and a["field"] == "payer_count" for a in det["audit"])
        assert httpx.patch(f"{BASE}/cred/api/sync/projects/{p['id']}", json={"fields": {"payer_count": 1}}, timeout=30).status_code == 401
    finally:
        adm.delete(f"/cred/api/admin/projects/{p['id']}", params={"confirm": "DELETE"}, headers=STAFF)


def test_bad_values_are_refused_and_money_edits_have_no_side_effects():
    adm, s = _admin(), _sync()
    p = _new_project("Synthetic Columns Clinic 2")
    try:
        for bad in ({"provider_count": "two"}, {"provider_count": "1.5"}, {"tcv_cents": "abc"}, {"mrr_est_cents": "-5"}, {"project_cents": "1.234"}):
            assert adm.patch(f"/cred/api/admin/projects/{p['id']}", json={"fields": bad}, headers=STAFF).status_code == 400, bad
        n_before = len(s.get("/api/sync/project-notifications").json()["notifications"])
        q_before = len(s.get("/api/sync/qb/pending", params={"include_blocked": 1, "include_test": 1}).json()["items"])
        assert s.patch(f"/api/sync/projects/{p['id']}", json={"fields": {"tcv_cents": 1000, "mrr_est_cents": 0}}).status_code == 200
        assert len(s.get("/api/sync/project-notifications").json()["notifications"]) == n_before
        assert len(s.get("/api/sync/qb/pending", params={"include_blocked": 1, "include_test": 1}).json()["items"]) == q_before
        d = s.get("/api/sync/projects").json()["projects"]
        me = next(x for x in d if x["id"] == p["id"])
        assert me["tcv_cents"] == 100_000 and me["mrr_est_cents"] == 0          # 0 is a value, blank is None
    finally:
        adm.delete(f"/cred/api/admin/projects/{p['id']}", params={"confirm": "DELETE"}, headers=STAFF)


def test_load_endpoint_accepts_the_new_columns():
    s = _sync()
    body = {"projects": [{"practice_name": "Synthetic Load Columns", "hubspot_deal_id": "980199999999", "provider_count": 3, "tcv_cents": "$1,000"}]}
    r = s.post("/api/sync/projects/load", json=dict(body, dry_run=False)).json()
    try:
        pid = r["created"][0]["id"]
        me = next(x for x in s.get("/api/sync/projects").json()["projects"] if x["id"] == pid)
        assert me["provider_count"] == 3 and me["tcv_cents"] == 100_000
    finally:
        for c in r.get("created", []):
            _admin().delete(f"/cred/api/admin/projects/{c['id']}", params={"confirm": "DELETE"}, headers=STAFF)
