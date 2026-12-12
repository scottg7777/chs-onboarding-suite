"""CHS Customer ID (t525u): pushed from the box, merge-only, exposed in the grid and feeds. Synthetic data only."""
import os
import sys

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.test_milestone import _admin, _sync  # noqa: E402
from tests.test_onboarding_v2 import BASE, STAFF  # noqa: E402


def test_chs_ids_merge_only_and_exposed():
    adm, s = _admin(), _sync()
    p = adm.post("/cred/api/admin/projects", json={"fields": {"practice_name": "Synthetic CHS Id Clinic", "products": "credentialing"}}, headers=STAFF).json()
    try:
        meta = adm.get("/cred/api/admin/projects").json()
        assert "chs_customer_id" in meta["columns"] and "chs_customer_id" not in meta.get("editable", [])
        r = s.post("/api/sync/chs-ids", json={"items": [{"project_id": p["id"], "chs_customer_id": "CHS-T09901", "hubspot_company_id": "123"},
                                                        {"project_id": p["id"], "chs_customer_id": "bogus"}]})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["filled"]["suite_projects"] == 1 and d["company_filled"] == 1 and d["invalid"] == 1 and not d["conflicts"]
        again = s.post("/api/sync/chs-ids", json={"items": [{"project_id": p["id"], "chs_customer_id": "CHS-T09902"}]}).json()
        assert again["conflicts"] and again["conflicts"][0]["current"] == "CHS-T09901"        # never overwritten
        feed = next(x for x in s.get("/api/sync/projects").json()["projects"] if x["id"] == p["id"])
        assert feed["chs_customer_id"] == "CHS-T09901" and feed["hubspot_company_id"] == "123"
        row = adm.get(f"/cred/api/admin/projects/{p['id']}").json()
        assert (row.get("project") or row).get("chs_customer_id") == "CHS-T09901"
        nf = s.post("/api/sync/chs-ids", json={"items": [{"project_code": "P-99999", "chs_customer_id": "CHS-T09903"}]}).json()
        assert nf["not_found"] == 1
        assert httpx.post(f"{BASE}/cred/api/sync/chs-ids", json={"items": []}, timeout=30).status_code == 401
    finally:
        adm.delete(f"/cred/api/admin/projects/{p['id']}", params={"confirm": "DELETE"}, headers=STAFF)


def test_company_id_fill_is_merge_only():
    adm, s = _admin(), _sync()
    p = adm.post("/cred/api/admin/projects", json={"fields": {"practice_name": "Synthetic Company Id Clinic", "products": "credentialing"}}, headers=STAFF).json()
    try:
        meta = adm.get("/cred/api/admin/projects").json()
        assert "hubspot_company_id" in meta["columns"]
        r = s.post("/api/sync/chs-ids", json={"items": [{"project_id": p["id"], "chs_customer_id": "CHS-T09911", "hubspot_company_id": "900001"}]}).json()
        assert r["company_filled"] == 1
        r2 = s.post("/api/sync/chs-ids", json={"items": [{"project_id": p["id"], "chs_customer_id": "CHS-T09911", "hubspot_company_id": "900002"}]}).json()
        assert r2["company_filled"] == 0                                                   # never overwritten
        feed = next(x for x in s.get("/api/sync/projects").json()["projects"] if x["id"] == p["id"])
        assert feed["hubspot_company_id"] == "900001"
    finally:
        adm.delete(f"/cred/api/admin/projects/{p['id']}", params={"confirm": "DELETE"}, headers=STAFF)


def test_stripe_md_helper_never_raises():
    from cred_app import billing
    assert billing._chs(10 ** 9) == {} or isinstance(billing._chs(10 ** 9), dict)
    from cred_app import chs_ids
    assert chs_ids.company_for_submission(10 ** 9) is None
