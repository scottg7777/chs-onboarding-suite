"""Scott t477u: Customer Signed Date column, Kim as default Consulting Manager, manager columns only for sold products."""
import os
import random

import httpx

BASE = os.environ.get("BASE", "http://127.0.0.1:8097").rstrip("/")


def _env(path):
    return dict(l.strip().split("=", 1) for l in open(path) if "=" in l)


CRED_ENV = _env(os.environ.get("CRED_ENV", "/workspace/cred-implementation/.secrets/admin.env"))


def _sync():
    return httpx.Client(base_url=BASE + "/cred", headers={"Authorization": "Bearer " + CRED_ENV["SYNC_TOKEN"]}, timeout=30)


def _hs():
    return str(random.randint(10**11, 10**12 - 1))


def _load(s, rows):
    r = s.post("/api/sync/projects/load", json={"projects": rows, "dry_run": False})
    assert r.status_code == 200, r.text
    return r.json()


def _row(s, hs):
    return next(p for p in s.get("/api/sync/projects").json()["projects"] if p.get("hubspot_deal_id") == hs)


def test_load_defaults_consulting_manager_to_kim_and_blanks_unsold_managers():
    s = _sync()
    a, b, c = _hs(), _hs(), _hs()
    _load(s, [
        {"practice_name": "Synthetic Consulting Co", "hubspot_deal_id": a, "products": "consulting"},
        {"practice_name": "Synthetic Cred Co", "hubspot_deal_id": b, "products": "credentialing",
         "consulting_manager_email": "scottg@continuant.com", "rcm_manager_email": "brigette@drcred.com",
         "cred_manager_email": "lindsay@drcred.com"},
        {"practice_name": "Synthetic All Co", "hubspot_deal_id": c, "products": "consulting,credentialing,rcm",
         "consulting_manager_email": "someone@example.com"},
    ])
    ra, rb, rc = _row(s, a), _row(s, b), _row(s, c)
    assert ra["consulting_manager_email"] == "kim@drcred.com"
    assert not ra["cred_manager_email"] and not ra["rcm_manager_email"]
    assert not rb["consulting_manager_email"] and not rb["rcm_manager_email"]
    assert rb["cred_manager_email"] == "lindsay@drcred.com"
    assert rc["consulting_manager_email"] == "someone@example.com"          # an explicit value on a sold product is kept
    assert rc["cred_manager_email"] == "lindsay@drcred.com" and rc["rcm_manager_email"] == "brigette@drcred.com"


def test_patch_products_change_applies_manager_rules_merge_only():
    s = _sync()
    hs = _hs()
    _load(s, [{"practice_name": "Synthetic Switch Co", "hubspot_deal_id": hs, "products": "credentialing", "tcv_cents": 1234}])
    pid = _row(s, hs)["id"]
    r = s.patch(f"/api/sync/projects/{pid}", json={"fields": {"products": "consulting,credentialing"}}).json()
    assert r["consulting_manager_email"] == "kim@drcred.com" and r["cred_manager_email"] == "lindsay@drcred.com"
    r = s.patch(f"/api/sync/projects/{pid}", json={"fields": {"products": "rcm"}}).json()
    assert not r["consulting_manager_email"] and not r["cred_manager_email"] and r["rcm_manager_email"] == "brigette@drcred.com"
    r = s.patch(f"/api/sync/projects/{pid}", json={"fields": {"consulting_manager_email": "kim@drcred.com"}}).json()
    assert not r["consulting_manager_email"]                                  # consulting not sold: stays blank
    assert r["tcv_cents"] == 123400                                           # other values untouched


def test_customer_signed_date_is_editable_date_only():
    s = _sync()
    meta = s.get("/api/sync/projects").json()
    hs = _hs()
    _load(s, [{"practice_name": "Synthetic Signed Co", "hubspot_deal_id": hs, "products": "credentialing",
               "customer_signed_date": "2026-12-03"}])
    row = _row(s, hs)
    assert row["customer_signed_date"] == "2026-12-03"
    bad = s.patch(f"/api/sync/projects/{row['id']}", json={"fields": {"customer_signed_date": "Dec 3"}})
    assert bad.status_code == 400
    r = s.patch(f"/api/sync/projects/{row['id']}", json={"fields": {"customer_signed_date": ""}}).json()
    assert not r["customer_signed_date"]
