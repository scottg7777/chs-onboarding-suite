"""Pending CW onboarding support (HubSpot deal id dedupe, prefill, customer 'please confirm' questions).
Usage: BASE=http://127.0.0.1:8097 .venv/bin/python -m pytest -q tests/test_pending_cw.py   (works against the live URL too)
Synthetic data only (is_test); deletes what it creates. Secrets are read from the box .secrets files and never printed."""
import os
import random

import httpx

BASE = os.environ.get("BASE", "http://127.0.0.1:8097").rstrip("/")
RCM = dict(l.strip().split("=", 1) for l in open(os.environ.get("RCM_ENV", "/workspace/rcm-onboarding/.secrets/admin.env")) if "=" in l)
CRED = dict(l.strip().split("=", 1) for l in open(os.environ.get("CRED_ENV", "/workspace/cred-implementation/.secrets/admin.env")) if "=" in l)
PW = RCM["ADMIN_PASSWORD"]


def _sync(app):
    tok = (CRED if app == "cred" else RCM)["SYNC_TOKEN"]
    return httpx.Client(base_url=f"{BASE}/{app}", timeout=60, headers={"Authorization": f"Bearer {tok}"})


def _admin(app):
    a = httpx.Client(base_url=BASE, timeout=60)
    assert a.post(f"/{app}/api/admin/login", json={"password": PW}).status_code == 200
    return a


def test_cred_pending_cw_prefill_questions_and_hubspot_dedupe():
    hs = str(random.randint(10**11, 10**12 - 1))
    d1, d2 = 990_000_000 + random.randint(0, 999_999), 980_000_000 + random.randint(0, 999_999)
    s = _sync("cred")
    body = {"deal_id": d1, "hubspot_deal_id": hs, "source": "pending_cw", "is_test": True, "credentialing_sold": True, "unified": False,
            "practice_name": "Synthetic Test Clinic LLC", "contact_name": "Test Person", "contact_email": "pending.cw.test@example.com",
            "prefill": {"business": {"npi_status": "have", "type2_npi": "1234567893", "specialty": "Family Medicine", "ssn": "no"},
                        "practice": {"phone": "(555) 010-0000", "mailing": {"street1": "1 Test Way", "city": "Testville", "state": "WA", "zip": "98000"}},
                        "banking": {"bank_name": "must be ignored"}},
            "clarifications": [{"key": "group_npi", "topic": "Group NPI", "question": "Is 1234567893 your group NPI?", "context": "Found in the NPI Registry."},
                               {"key": "stage", "question": "Internal: HubSpot stage", "audience": "internal"}]}
    r1 = s.post("/api/sync/provision", json=body)
    assert r1.status_code == 200, r1.text
    p1 = r1.json()
    assert p1["existing"] is False and "/cred/f/" in p1["link"]
    sid = p1["id"]
    a = _admin("cred")
    try:
        # Same HubSpot deal arriving through the other flow (Notify Closed/Won, different local deal id) reuses the form.
        r2 = s.post("/api/sync/provision", json={"deal_id": d2, "hubspot_deal_id": hs, "practice_name": "Synthetic Test Clinic LLC",
                                                 "is_test": True, "credentialing_sold": True, "unified": False,
                                                 "clarifications": [{"key": "group_npi", "question": "changed text must not duplicate"},
                                                                    {"key": "providers", "question": "Which providers should we credential?"}]})
        assert r2.status_code == 200 and r2.json()["existing"] is True and r2.json()["id"] == sid and r2.json()["link"] == p1["link"]
        # Re-running the Pending flow is idempotent too.
        assert s.post("/api/sync/provision", json=body).json()["id"] == sid
        token = p1["link"].rsplit("/", 1)[1]
        c = httpx.Client(base_url=f"{BASE}/cred", timeout=60)
        st = c.get(f"/api/f/{token}").json()
        assert st["answers"]["business"]["type2_npi"] == "1234567893" and st["answers"]["business"]["npi_status"] == "have"
        assert st["answers"]["practice"]["mailing"]["city"] == "Testville"
        assert st["answers"]["banking"]["bank_name"] == ""          # not in the prefill allow-list
        qs = st["clarifications"]
        assert [q["question"] for q in qs] == ["Is 1234567893 your group NPI?", "Which providers should we credential?"]   # internal hidden
        st2 = c.put(f"/api/f/{token}/clarifications", json={"answers": {str(qs[0]["id"]): "Yes, that's us."}}).json()
        assert st2["clarifications"][0]["status"] == "answered" and st2["clarifications"][1]["status"] == "open"
        items = s.get("/api/sync/clarifications", params={"deal_id": d1}).json()["items"]
        assert len(items) == 3 and any(i["audience"] == "internal" for i in items)
        assert a.get(f"/cred/api/admin/submissions/{sid}").json()["clarifications"][0]["answer"] == "Yes, that's us."
    finally:
        a.delete(f"/cred/api/admin/submissions/{sid}", params={"confirm": "DELETE"})


def test_rcm_hubspot_dedupe():
    hs = str(random.randint(10**11, 10**12 - 1))
    d1, d2 = 990_000_000 + random.randint(0, 999_999), 980_000_000 + random.randint(0, 999_999)
    s = _sync("rcm")
    p1 = s.post("/api/sync/provision", json={"deal_id": d1, "hubspot_deal_id": hs, "source": "pending_cw", "rcm_sold": "Yes",
                                             "practice_name": "Synthetic RCM Test LLC", "is_test": True}).json()
    a = _admin("rcm")
    try:
        p2 = s.post("/api/sync/provision", json={"deal_id": d2, "hubspot_deal_id": hs, "rcm_sold": "Yes",
                                                 "practice_name": "Synthetic RCM Test LLC", "is_test": True}).json()
        assert p1["existing"] is False and p2["existing"] is True and p2["id"] == p1["id"] and p2["link"] == p1["link"]
    finally:
        a.delete(f"/rcm/api/admin/submissions/{p1['id']}", params={"confirm": "DELETE"})
