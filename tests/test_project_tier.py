"""Project tier (user t483u, 2026-12-10): Platinum (TCV >= $10,000, any mix) / Gold ($5,000-$9,999 TCV or any RCM) / Silver (< $5,000, no RCM).
Run against the throwaway local test server. Synthetic data only."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.test_milestone import _admin, _sync  # noqa: E402
from tests.test_onboarding_v2 import STAFF  # noqa: E402


def test_tier_rule_boundaries():
    from cred_app.projects import tier_of
    assert tier_of(1_000_000, "credentialing") == "Platinum"          # exactly $10,000
    assert tier_of(999_999, "credentialing") == "Gold"                # $9,999.99
    assert tier_of(500_000, "credentialing") == "Gold"                # exactly $5,000
    assert tier_of(499_999, "credentialing") == "Silver"
    assert tier_of(1_500_000, "consulting,credentialing,rcm") == "Platinum"   # Platinum wins even when RCM was sold
    assert tier_of(100_000, "rcm") == "Gold" and tier_of(0, "credentialing,rcm") == "Gold"   # any RCM is Gold
    assert tier_of(None, "rcm") == "Gold"
    assert tier_of(None, "credentialing") is None and tier_of("", "") is None   # unknown TCV, no RCM: not tiered yet
    assert tier_of(0, "consulting") == "Silver"


def test_tier_is_derived_on_add_patch_load_and_not_editable():
    adm, s = _admin(), _sync()
    p = adm.post("/cred/api/admin/projects", json={"fields": {"practice_name": "Synthetic Tier Clinic", "products": "credentialing"}}, headers=STAFF).json()
    try:
        assert p["project_tier"] is None                                # no TCV yet
        meta = adm.get("/cred/api/admin/projects").json()
        assert "project_tier" in meta["columns"] and "project_tier" not in meta["editable"]
        assert adm.patch(f"/cred/api/admin/projects/{p['id']}", json={"fields": {"project_tier": "Platinum"}}, headers=STAFF).status_code == 400
        steps = [({"tcv_cents": "$4,999"}, "Silver"), ({"tcv_cents": "$5,000"}, "Gold"), ({"tcv_cents": "$9,999.99"}, "Gold"),
                 ({"tcv_cents": "$10,000"}, "Platinum"), ({"tcv_cents": "$3,000"}, "Silver"), ({"products": "credentialing,rcm"}, "Gold"),
                 ({"tcv_cents": "$12,000"}, "Platinum")]
        for f, want in steps:
            r = adm.patch(f"/cred/api/admin/projects/{p['id']}", json={"fields": f}, headers=STAFF)
            assert r.status_code == 200 and r.json()["project_tier"] == want, (f, r.text[:200])
        det = adm.get(f"/cred/api/admin/projects/{p['id']}").json()
        assert any(a["field"] == "project_tier" and a["new_value"] == "Platinum" for a in det["audit"])
        feed = next(x for x in s.get("/api/sync/projects").json()["projects"] if x["id"] == p["id"])
        assert feed["project_tier"] == "Platinum"
        assert "project_tier" in adm.get("/cred/api/admin/projects.csv").text.splitlines()[0].split(",")
        # sync PATCH of a blank TCV on a non-RCM project clears the tier again
        u = s.patch(f"/api/sync/projects/{p['id']}", json={"fields": {"products": "credentialing", "tcv_cents": ""}})
        assert u.status_code == 200 and u.json()["project_tier"] is None
    finally:
        adm.delete(f"/cred/api/admin/projects/{p['id']}", params={"confirm": "DELETE"}, headers=STAFF)


def test_loaded_rows_are_tiered_and_rcm_gold_below_platinum():
    import random
    adm, s = _admin(), _sync()
    rows = [{"practice_name": f"Synthetic Tier Load {n}", "products": prod, "tcv_cents": tcv,
             "hubspot_deal_id": str(970_000_000_000 + random.randint(0, 99_999_999))}
            for n, (prod, tcv, _want) in enumerate([("credentialing", "$450", "Silver"), ("credentialing", "$6,102", "Gold"),
                                                    ("credentialing,rcm", "$8,993", "Gold"), ("rcm", "$21,060", "Platinum")])]
    wants = ["Silver", "Gold", "Gold", "Platinum"]
    r = s.post("/api/sync/projects/load", json={"projects": rows, "dry_run": False})
    assert r.status_code == 200, r.text
    try:
        ids = [c["id"] for c in r.json()["created"]]
        by = {x["id"]: x for x in adm.get("/cred/api/admin/projects").json()["rows"]}
        assert [by[i]["project_tier"] for i in ids] == wants
    finally:
        for i in [c["id"] for c in r.json().get("created", [])]:
            adm.delete(f"/cred/api/admin/projects/{i}", params={"confirm": "DELETE"}, headers=STAFF)

def test_commission_tier_rules():
    from cred_app.projects import tier_of
    assert tier_of(70_000, "commission") == "Commission" and tier_of(None, "commission") == "Commission"
    assert tier_of(2_000_000, "commission") == "Commission"                    # commission-only wins over any TCV
    assert tier_of(70_000, "commission,credentialing") == "Silver"             # a SPIF bundled with other services is tiered normally
    assert tier_of(1_200_000, "commission,rcm") == "Platinum" and tier_of(10_000, "commission,rcm") == "Gold"


def test_commission_project_has_no_managers_leads_or_tasks_and_follows_tier():
    import random
    adm, s = _admin(), _sync()
    r = s.post("/api/sync/projects/load", json={"projects": [{"practice_name": "Synthetic SPIF Clinic", "products": "spiff", "tcv_cents": "700",
         "consulting_manager_email": "kim@example.com", "hubspot_deal_id": str(960_000_000_000 + random.randint(0, 99_999_999))}], "dry_run": False})
    assert r.status_code == 200, r.text
    pid = r.json()["created"][0]["id"]
    try:
        row = next(x for x in adm.get("/cred/api/admin/projects").json()["rows"] if x["id"] == pid)
        assert row["products"] == "commission" and row["project_tier"] == "Commission" and row["status"] == "No action required"
        assert row["leads_needed"] == [] and not row["consulting_manager_email"] and not row["cred_manager_email"] and not row["rcm_manager_email"]
        # becomes a real deal (credentialing added): tiered by TCV, resources needed again, status back to New
        u = s.patch(f"/api/sync/projects/{pid}", json={"fields": {"products": "commission,credentialing"}})
        assert u.status_code == 200 and u.json()["products"] == "credentialing" and u.json()["project_tier"] == "Silver"
        assert u.json()["status"] == "New" and u.json()["leads_needed"] == ["credentialing"] and u.json()["cred_manager_email"]
    finally:
        adm.delete(f"/cred/api/admin/projects/{pid}", params={"confirm": "DELETE"}, headers=STAFF)


def test_default_grid_view_is_platinum_and_gold():
    import httpx
    from tests.test_onboarding_v2 import BASE
    html = httpx.get(f"{BASE}/cred/static/projects.html", timeout=30).text
    assert '<option value="__pg" selected>Platinum + Gold (default)</option>' in html and 'value="Commission"' in html
    js = httpx.get(f"{BASE}/cred/static/projects.js", timeout=30).text
    assert 'tr === "__pg"' in js and "No action required" in js



def test_counts_accept_na_text_and_keep_numbers():
    adm, s = _admin(), _sync()
    p = adm.post("/cred/api/admin/projects", json={"fields": {"practice_name": "Synthetic NA Clinic", "products": "consulting"}}, headers=STAFF).json()
    try:
        r = s.patch(f"/api/sync/projects/{p['id']}", json={"fields": {"provider_count": "N/A", "payer_count": "n/a"}})
        assert r.status_code == 200 and r.json()["provider_count"] == "N/A" and r.json()["payer_count"] == "N/A"
        r = s.patch(f"/api/sync/projects/{p['id']}", json={"fields": {"provider_count": "3"}})
        assert r.json()["provider_count"] == 3 and r.json()["payer_count"] == "N/A"
        assert s.patch(f"/api/sync/projects/{p['id']}", json={"fields": {"payer_count": "two"}}).status_code == 400
        feed = next(x for x in s.get("/api/sync/projects").json()["projects"] if x["id"] == p["id"])
        assert feed["payer_count"] == "N/A" and feed["provider_count"] == 3
    finally:
        adm.delete(f"/cred/api/admin/projects/{p['id']}", params={"confirm": "DELETE"}, headers=STAFF)
