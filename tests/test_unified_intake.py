"""Unified onboarding intake (one link + one managed project per deal; identity once, then products sold).
Usage: BASE=http://127.0.0.1:8097 .venv/bin/python -m pytest -q --tb=no tests/test_unified_intake.py
Synthetic data only (is_test); deletes what it creates. Secrets are read from the box .secrets files and never printed."""
import datetime as dt
import os
import random

import httpx

BASE = os.environ.get("BASE", "http://127.0.0.1:8097").rstrip("/")
RCM = dict(l.strip().split("=", 1) for l in open(os.environ.get("RCM_ENV", "/workspace/rcm-onboarding/.secrets/admin.env")) if "=" in l)
CRED = dict(l.strip().split("=", 1) for l in open(os.environ.get("CRED_ENV", "/workspace/cred-implementation/.secrets/admin.env")) if "=" in l)
PW = RCM["ADMIN_PASSWORD"]
NPI_G, NPI_P = "1234567893", "1245319599"     # check-digit-valid synthetic numbers


def _sync(app):
    tok = (CRED if app == "cred" else RCM)["SYNC_TOKEN"]
    return httpx.Client(base_url=f"{BASE}/{app}", timeout=60, headers={"Authorization": f"Bearer {tok}"})


_ADMIN = {}


def _admin(app):
    if app not in _ADMIN:
        a = httpx.Client(base_url=BASE, timeout=60)
        code = a.post(f"/{app}/api/admin/login", json={"password": PW}).status_code
        assert code == 200, "admin login failed"
        _ADMIN[app] = a
    return _ADMIN[app]


def _cleanup(out):
    for sid in [out.get("host_submission_id")]:
        if sid:
            _admin("cred").delete(f"/cred/api/admin/submissions/{sid}", params={"confirm": "DELETE"})
    if out.get("rcm_submission_id"):
        _admin("rcm").delete(f"/rcm/api/admin/submissions/{out['rcm_submission_id']}", params={"confirm": "DELETE"})


def _provision(products, **kw):
    d = 970_000_000 + random.randint(0, 999_999)
    body = {"deal_id": d, "hubspot_deal_id": str(random.randint(10**11, 10**12 - 1)), "products": products, "is_test": True,
            "source": "pending_cw", "practice_name": "Synthetic Unified Clinic PLLC", "contact_name": "Test Person",
            "contact_email": "unified.test@example.com", **kw}
    r = _sync("cred").post("/api/sync/intake", json=body)
    assert r.status_code == 200, r.status_code
    return body, r.json()


def _tok(out):
    return out["link"].rsplit("/", 1)[1]


def _go_live():
    d = dt.date.today() + dt.timedelta(days=40)
    return d.isoformat()


IDENTITY = {
    "contact": {"name": "Test Person", "email": "unified.test@example.com", "phone": "(555) 201-0000"},
    "situation": {"ein_registered": "Y"},
    "business": {"legal_name": "Synthetic Unified Clinic PLLC", "entity_type": "pllc", "dba_yn": "N", "specialty": "Family Medicine",
                 "npi_status": "have", "type2_npi": NPI_G},
    "owners": {"count": "1", "list": [{"uid": "aaaaaa1", "name": "Test Owner", "title": "MD", "pct": "100"}]},
    "signer": {"mode": "0"}, "office_manager": {"name": "N/A"},
    "practice": {"phone": "(555) 201-0001", "fax": "N/A", "email": "office@example.com", "website": "N/A", "location_count": "1",
                 "mailing_same": "Y", "remit_mode": "primary"},
    "locations": [{"street1": "1 Test Way", "city": "Testville", "state": "WA", "zip": "98000", "county": "King", "group_npi": NPI_G}],
    "billing_contacts": {"primary": {"first": "Bill", "last": "Primary", "email": "b1@example.com", "phone": "(555) 201-0002"},
                         "secondary": {"first": "Bea", "last": "Second", "email": "b2@example.com", "phone": "(555) 201-0003"}},
}
RCM_PART = {"group": {"group_type": "established_billing_only", "pps_credentialing": "N", "go_live_date": None, "treats_medicare": "Y", "billing_npi_mode": "group", "bills_facility_charges": "N",
                      "medicare_group_ptan": "N/A"},
            "systems": {"pm_emr_access": "Y", "payer_portal_access": "Y", "uses_clearinghouse": "N"},
            "billing": {"procedure_summary": "Office visits", "billing_rules_engine": "N", "coding_rules_engine": "N", "claims_timing": "daily",
                        "objectives": ["Clean claims", "Faster AR", "Fewer denials"]},
            "payers": {"in_network_text": "Synthetic Health Plan", "fee_schedules": "U"}, "providers": {"over_10": "false"}}


def test_multi_product_deal_gets_one_link_ordered_phases_and_no_duplicate_questions():
    body, out = _provision(["rcm", "credentialing", "consulting"])
    try:
        assert out["unified"] is True and "/intake/f/" in out["link"] and out["rcm_submission_id"] and out["host_submission_id"]
        assert out["products"] == ["consulting", "credentialing", "rcm"]
        # idempotent: the same deal returns the same link
        again = _sync("cred").post("/api/sync/intake", json=body).json()
        assert again["link"] == out["link"] and again["existing"] is True
        # legacy Closed/Won provisioners keep working and get the unified link
        assert _sync("cred").post("/api/sync/provision", json={**body, "credentialing_sold": True}).json()["link"] == out["link"]
        assert _sync("rcm").post("/api/sync/provision", json={**body, "rcm_sold": "Yes"}).json()["link"] == out["link"]
        c = httpx.Client(base_url=BASE, timeout=60, follow_redirects=False)
        tok = _tok(out)
        page = c.get(f"/intake/f/{tok}")
        assert page.status_code == 200 and "<title>Onboarding</title>" in page.text
        st = c.get(f"/cred/api/f/{tok}").json()
        im = st["intake"]
        ids = [s["id"] for s in im["sections"] if s["id"] != 15]          # 15 = BAA (when a BAA template is loaded): tests/test_baa.py
        phases = [s["phase"] for s in im["sections"] if s["id"] != 15]
        assert [i for i in ids if i != 15][:8] == [10, 7, 16, 17, 11, 12, 13, 14]                   # onboarding v2: identity, payers, first payment, project created; then project tasks
        prod = [s["phase"] for s in im["sections"] if s["phase"] in ("consulting", "credentialing", "rcm") and s["id"] != 7]  # 7 = payers, shown as step 3 (t380u)
        assert prod == sorted(prod, key=["consulting", "credentialing", "rcm"].index)   # consulting -> cred -> rcm
        full = [s["id"] for s in im["sections"]]
        if 15 in full:
            assert full.index(17) < full.index(15) < full.index(11)     # BAA is the first project task (after Project created)
        assert [p["phase"] for p in im["phases"]] == ["consulting", "credentialing", "rcm"]
        # duplicates: every RCM identity question is answered by Section 1 (no rcm.group.legal_name etc.)
        errs = st["errors"]
        for dup in ("rcm.group.legal_name", "rcm.group.specialty", "rcm.group.tin", "rcm.group.type2_npi", "rcm.group.location_count",
                    "rcm.systems.pm_emr", "rcm.group.pps_credentialing", "rcm.group.group_type", "rcm.contacts.primary.first"):
            assert dup not in errs
        assert "billing_contacts.secondary.first" in errs and "billing_contacts.secondary.first" in st["errors_by_step"]["12"]
        assert "consulting.goals" in errs
        # old per-app links redirect to the single link; old RCM API writes are refused
        rcm_tok = _rcm_token(out["rcm_submission_id"])
        r = c.get(f"/rcm/f/{rcm_tok}")
        assert r.status_code == 307 and r.headers["location"] == f"/intake/f/{tok}"
        assert c.get(f"/cred/f/{tok}").headers["location"] == f"/intake/f/{tok}"
        assert c.put(f"/rcm/api/f/{rcm_tok}/answers", json={"answers": {}}).status_code == 409
    finally:
        _cleanup(out)


def sign_baa(c, tok):
    pv = c.get(f"/cred/api/f/{tok}/baa").json()
    r = c.post(f"/cred/api/f/{tok}/baa/sign", json={"signer_name": "Test Person", "signer_title": "Owner", "signer_email": "unified.test@example.com",
                                                    "signer_phone": "(555) 201-0000", "typed_signature": "Test Person", "agree": True,
                                                    "doc_sha256": pv["doc_sha256"]})
    assert r.status_code == 200, r.status_code


def _rcm_token(rid):
    d = _admin("rcm").get(f"/rcm/api/admin/submissions/{rid}").json()
    return d["summary"]["form_link"].rsplit("/", 1)[-1]


def test_identity_saved_once_flows_to_rcm_record_and_submit_completes_phases():
    body, out = _provision(["rcm"])
    try:
        c = httpx.Client(base_url=BASE, timeout=60)
        tok = _tok(out)
        st = c.get(f"/cred/api/f/{tok}").json()
        assert [s["id"] for s in st["intake"]["sections"] if s["id"] != 15] == [10, 16, 17, 11, 12, 13, 14, 31, 32, 33, 34, 6]
        a = dict(IDENTITY)
        a["providers"] = {"list": [{"uid": "bbbbbb1", "first": "Pat", "last": "Provider", "npi": NPI_P, "medicare_ptan": "N/A"}]}
        rp = {k: dict(v) for k, v in RCM_PART.items()}
        rp["group"]["go_live_date"] = _go_live()
        a["rcm"] = rp
        a["business"] = dict(a["business"], ehr="Synthetic EHR")
        # Yes on "Is this information correct?" for the group and provider NPI Registry results (required since the NPI review step)
        a["npi_review"] = {"group": {"npi": NPI_G, "correct": "Y", "found": {"name": "Synthetic Unified Clinic PLLC", "street1": "1 Test Way"}},
                           "providers": [{"npi": NPI_P, "correct": "Y", "found": {"first": "PAT", "last": "PROVIDER"}}]}
        st = c.put(f"/cred/api/f/{tok}/answers", json={"answers": a, "step": 31, "sensitive": {"business.tin": "98-7654321"}}).json()
        left = set(st["errors"]) - {"baa.signed"}
        assert not any(k.startswith("rcm.npi_review") for k in st["errors"])
        assert left <= {"uploads.w9", "uploads.ein_letter"}, sorted(left)
        assert st["masks"]["business.tin"].endswith("4321") and st["current_step"] == 31
        # the RCM record got Section 1 written through (legal name, TIN, location group NPI, billing contacts, provider PTAN)
        rd = _admin("rcm").get(f"/rcm/api/admin/submissions/{out['rcm_submission_id']}").json()
        flat = str(rd)
        assert "Synthetic Unified Clinic PLLC" in flat and "b1@example.com" in flat and "Pat Provider" in flat
        assert "987654321" not in flat                            # TIN never returned in clear
        for kind in ("w9", "ein_letter"):
            r = c.post(f"/cred/api/f/{tok}/uploads", params={"kind": kind}, files={"file": ("t.pdf", b"%PDF-1.4 synthetic", "application/pdf")})
            assert r.status_code == 200, r.status_code
        st = c.get(f"/cred/api/f/{tok}").json()
        if "baa.signed" in st["errors"]:
            sign_baa(c, tok)
            st = c.get(f"/cred/api/f/{tok}").json()
        assert st["errors"] == {}, sorted(st["errors"])
        r = c.post(f"/cred/api/f/{tok}/submit")
        assert r.status_code == 200, r.status_code
        st = r.json()
        assert st["status"] == "submitted" and st["intake"]["status"] == "submitted"
        assert all(p["status"] == "data_complete" for p in st["intake"]["phases"])
        rd = _admin("rcm").get(f"/rcm/api/admin/submissions/{out['rcm_submission_id']}").json()
        assert '"submitted"' in str(rd).replace("'", '"')
        feed = _sync("cred").get("/api/sync/intakes").json()["intakes"]
        mine = [x for x in feed if x["intake_id"] == out["intake_id"]][0]
        assert mine["products"] == ["rcm"] and mine["phases"][0]["phase"] == "rcm" and mine["identity_verified_at"]
        # an RCM-only host never appears in the credentialing status feed (no credentialing project)
        linked = _sync("cred").get("/api/sync/linked").json()["submissions"]
        assert out["host_submission_id"] not in [x["submission_id"] for x in linked]
    finally:
        _cleanup(out)


def test_identity_reused_for_a_later_deal_of_the_same_customer():
    cid = 9_900_000 + random.randint(0, 99_999)
    b1, o1 = _provision(["credentialing"], customer_id=cid)
    o2 = {}
    try:
        c = httpx.Client(base_url=BASE, timeout=60)
        c.put(f"/cred/api/f/{_tok(o1)}/answers", json={"answers": IDENTITY, "step": 13, "sensitive": {"business.tin": "98-7654321"}})
        _, o2 = _provision(["rcm"], customer_id=cid)
        st = c.get(f"/cred/api/f/{_tok(o2)}").json()
        assert st["answers"]["business"]["legal_name"] == "Synthetic Unified Clinic PLLC"
        assert st["answers"]["locations"][0]["street1"] == "1 Test Way"
        assert st["masks"].get("business.tin", "").endswith("4321")
    finally:
        _cleanup(o1)
        if o2:
            _cleanup(o2)


def test_consulting_only_deal():
    _, out = _provision(["consulting"])
    try:
        c = httpx.Client(base_url=BASE, timeout=60)
        tok = _tok(out)
        st = c.get(f"/cred/api/f/{tok}").json()
        assert [s["id"] for s in st["intake"]["sections"] if s["id"] != 15] == [10, 16, 17, 11, 12, 13, 14, 21]
        st = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {"consulting": {"focus": "revenue", "goals": "Grow", "timeline": "90 days",
                                                                                   "stakeholders": "Owner"}}, "step": 21}).json()
        assert st["answers"]["consulting"]["focus"] == "revenue" and not [k for k in st["errors"] if k.startswith("consulting.")]
        assert not out.get("rcm_submission_id")
    finally:
        _cleanup(out)


def test_migrate_legacy_pair_keeps_every_answer():
    """An in-flight Credentialing form + RCM form (old two-link flow) become ONE intake; no answer is lost; old links redirect."""
    d = 970_000_000 + random.randint(0, 999_999)
    base = {"deal_id": d, "hubspot_deal_id": str(random.randint(10**11, 10**12 - 1)), "is_test": True, "source": "pending_cw",
            "practice_name": "Synthetic Legacy Clinic PLLC", "contact_name": "Test Person", "contact_email": "legacy.test@example.com",
            "unified": False}
    cr = _sync("cred").post("/api/sync/provision", json={**base, "credentialing_sold": True}).json()
    rr = _sync("rcm").post("/api/sync/provision", json={**base, "rcm_sold": "Yes"}).json()
    assert "/intake/" not in cr["link"] and "/intake/" not in rr["link"]
    ctok, rtok = cr["link"].rsplit("/", 1)[1], rr["link"].rsplit("/", 1)[1]
    out = {"host_submission_id": cr["id"], "rcm_submission_id": rr["id"]}
    c = httpx.Client(base_url=BASE, timeout=60, follow_redirects=False)
    try:
        ca = {k: IDENTITY[k] for k in ("contact", "business", "practice", "locations")}
        assert c.put(f"/cred/api/f/{ctok}/answers", json={"answers": ca, "step": 4}).status_code == 200
        ra = {"group": {**RCM_PART["group"], "legal_name": IDENTITY["business"]["legal_name"], "specialty": "Family Medicine",
                        "type2_npi": NPI_G, "location_count": "1", "go_live_date": _go_live()},
              "contacts": IDENTITY["billing_contacts"], "systems": {**RCM_PART["systems"], "pm_emr": "Synthetic EHR"},
              "billing": RCM_PART["billing"], "payers": RCM_PART["payers"],
              "locations": [{"street1": "1 Test Way", "city": "Testville", "state": "WA", "zip": "98000", "county": "King"}],
              "providers": {"over_10": False, "list": [{"name": "Rcm Only Provider", "npi": NPI_P, "ptan": "N/A"}]}}
        assert c.put(f"/rcm/api/f/{rtok}/answers", json={"answers": ra, "step": 2}).status_code == 200
        m = _sync("cred").post("/api/sync/intake/migrate", json={"cred_submission_id": cr["id"], "rcm_submission_id": rr["id"],
                                                                 "deal_id": d, "is_test": True, "note": "test"})
        assert m.status_code == 200, m.status_code
        j = m.json()
        assert j["products"] == ["credentialing", "rcm"] and j["host_submission_id"] == cr["id"]
        assert j["old_answers"]["total"] > 20
        assert j["archived_only_paths"] == [], j["archived_only_paths"]       # every old value is still live somewhere
        assert j["preserved_value_present"] == j["old_answers"]["total"]
        # idempotent
        assert _sync("cred").post("/api/sync/intake/migrate", json={"cred_submission_id": cr["id"], "rcm_submission_id": rr["id"]}).json()["intake_id"] == j["intake_id"]
        # both old links now open the one unified form; RCM writes are closed
        assert c.get(f"/cred/f/{ctok}").status_code == 307 and c.get(f"/rcm/f/{rtok}").status_code == 307
        assert c.put(f"/rcm/api/f/{rtok}/answers", json={"answers": {}}).status_code == 409
        st = c.get(f"/cred/api/f/{ctok}").json()
        names = [f"{p.get('first')} {p.get('last')}" for p in st["answers"]["providers"]["list"]]
        assert "Rcm Only Provider" in names                                   # RCM roster folded into the shared roster
        assert st["answers"]["rcm"]["billing"]["procedure_summary"] == "Office visits"
        assert st["intake"]["products"] == ["credentialing", "rcm"]
    finally:
        _cleanup(out)
