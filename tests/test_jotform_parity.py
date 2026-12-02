"""Jotform "Provider Questionnaire - Onboarding" parity for Credentialing Kickoff: gender, birth place, encrypted provider home
street, locations seen, CDS, covering physician, midlevel, license/DEA/board/CDS/diploma uploads and the 26 attestation questions.
Usage: BASE=http://127.0.0.1:8097 .venv/bin/python -m pytest -q --tb=no tests/test_jotform_parity.py   (also against the live URL)
Synthetic data only (is_test); deletes what it creates. Secrets are read from the box .secrets files and never printed."""
import io
import os
import random
import sys

import httpx
import pytest
from openpyxl import load_workbook

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cred_app.validation import DISCLOSURE_KEYS, DISCLOSURES  # noqa: E402

BASE = os.environ.get("BASE", "http://127.0.0.1:8097").rstrip("/")
RCM = dict(l.strip().split("=", 1) for l in open(os.environ.get("RCM_ENV", "/workspace/rcm-onboarding/.secrets/admin.env")) if "=" in l)
CRED = dict(l.strip().split("=", 1) for l in open(os.environ.get("CRED_ENV", "/workspace/cred-implementation/.secrets/admin.env")) if "=" in l)
PW = RCM["ADMIN_PASSWORD"]
PDF = b"%PDF-1.4\n% synthetic test file\n"
UID = "tstprv01"


def _npi():
    from cred_app.validation import npi_valid
    x = 1999999990
    while not npi_valid(str(x)):
        x -= 1
    return str(x)


@pytest.fixture()
def form():
    deal = 980_000_000 + random.randint(0, 999_999)
    s = httpx.Client(base_url=f"{BASE}/cred", timeout=60, headers={"Authorization": f"Bearer {CRED['SYNC_TOKEN']}"})
    r = s.post("/api/sync/provision", json={"deal_id": deal, "hubspot_deal_id": str(deal), "source": "pending_cw", "is_test": True,
                                            "credentialing_sold": True, "practice_name": "Synthetic Parity Clinic (TEST)",
                                            "contact_name": "Test Person", "contact_email": "parity.test@example.com"})
    assert r.status_code == 200
    p = r.json()
    a = httpx.Client(base_url=BASE, timeout=60)
    assert a.post("/cred/api/admin/login", json={"password": PW}).status_code == 200
    yield {"id": p["id"], "token": p["link"].rsplit("/", 1)[1], "admin": a}
    a.delete(f"/cred/api/admin/submissions/{p['id']}", params={"confirm": "DELETE"})


def _provider(**kw):
    base = {"uid": UID, "first": "Test", "last": "Provider", "credentials": "PMHNP", "npi": _npi(), "specialty": "Psychiatry (TEST)",
            "email": "provider.test@example.com", "start_date": "2024-01-08",
            "licenses": [{"state": "KY", "number": "TEST-LIC-1", "type": "APRN", "exp": "2027-10-31"}],
            "dea_yn": "Y", "dea_number": "AT1234563", "dea_state": "KY", "dea_exp": "2027-08-31", "board": "Y", "board_name": "ANCC (TEST)",
            "caqh_status": "active", "caqh_id": "1234567", "caqh_access": "Y", "pecos_access": "N", "medicare_ptan": "N/A",
            "mal_carrier": "Example Malpractice (TEST)", "mal_exp": "2027-06-30", "education": "Example University (TEST), MSN 2015",
            "training": "N/A", "hospitals": "N/A", "gaps": "N/A", "existing_enrollments": "N/A",
            "gender": "female", "birth_city": "Testville", "birth_state": "MN", "birth_country": "United States",
            "home_city": "Testville", "home_state": "KY", "home_zip": "40356", "practice_locations": "loc_primary",
            "cds_yn": "NA", "covering_yn": "NA", "midlevel": "Y", "disclosures": {k: "N" for k in DISCLOSURE_KEYS}}
    base.update(kw)
    return base


def _put(c, tok, prov, sensitive=None):
    r = c.get(f"/api/f/{tok}")
    a = r.json()["answers"]
    a["providers"]["list"] = [prov]
    body = {"answers": a, "step": 6}
    if sensitive:
        body["sensitive"] = sensitive
    r = c.put(f"/api/f/{tok}/answers", json=body)
    assert r.status_code == 200
    return r.json()


def _perrs(errs):
    return {k for k in errs if k.startswith("providers.list.0.") or k.startswith("uploads.provider_")}


def test_lists_have_the_26_attestation_questions():
    d = httpx.get(f"{BASE}/cred/api/lists", timeout=60).json()
    assert len(DISCLOSURES) == 26 and [q["key"] for q in d["disclosures"]] == DISCLOSURE_KEYS
    for k in ("provider.gender", "provider.cds_yn", "provider.covering_yn", "provider.midlevel", "provider.locations"):
        assert d["choices"][k]
    assert "provider_cds" in d["upload_kinds"] and "provider_diploma" in d["upload_kinds"]


def test_new_provider_fields_validate_store_and_export(form):
    c, tok, a, sid = httpx.Client(base_url=f"{BASE}/cred", timeout=60), form["token"], form["admin"], form["id"]
    # blank new fields -> errors for each Jotform data point
    d = _put(c, tok, _provider(gender="", birth_city="", birth_country="", home_city="", home_zip="", practice_locations="",
                               cds_yn="", covering_yn="", midlevel="", disclosures={}))
    e = _perrs(d["errors"])
    for k in ("gender", "birth_city", "birth_country", "home_street", "home_city", "home_zip", "practice_locations", "cds_yn",
              "covering_yn", "midlevel"):
        assert f"providers.list.0.{k}" in e, k
    assert all(f"providers.list.0.disclosures.{k}" in e for k in DISCLOSURE_KEYS)
    for kind in ("provider_license", "provider_dea", "provider_board", "provider_diploma", "provider_cv", "provider_coi"):
        assert f"uploads.{kind}:{UID}" in e, kind
    # conditional follow-ups: CDS yes, covering yes, some locations, one attestation Yes
    dis = {k: "N" for k in DISCLOSURE_KEYS}
    dis["liability_actions"] = "Y"
    d = _put(c, tok, _provider(cds_yn="Y", covering_yn="Y", practice_locations="loc_some", disclosures=dis))
    e = _perrs(d["errors"])
    for k in ("cds_number", "cds_state", "cds_exp", "covering_name", "practice_locations_detail", "disclosure_explain"):
        assert f"providers.list.0.{k}" in e, k
    assert f"uploads.provider_cds:{UID}" in e
    # fill everything (synthetic) + encrypted home street + uploads -> provider has no errors
    d = _put(c, tok, _provider(cds_yn="Y", cds_number="CDS-TEST-1", cds_state="KY", cds_exp="2027-01-31", covering_yn="Y",
                               covering_name="Dr. Test Cover", practice_locations="loc_some", practice_locations_detail="Main office (TEST)",
                               disclosures=dis, disclosure_explain="Synthetic explanation (TEST)."),
             sensitive={f"providers.{UID}.dob": "1990-02-20", f"providers.{UID}.ssn": "123-45-6791",
                        f"providers.{UID}.home_street": "150 Fake Provider Ln (TEST)"})
    for kind in ("provider_license", "provider_dea", "provider_board", "provider_cds", "provider_diploma", "provider_cv", "provider_coi"):
        r = c.post(f"/api/f/{tok}/uploads", params={"kind": kind, "ref": UID}, files={"file": (f"{kind}.pdf", PDF, "application/pdf")})
        assert r.status_code == 200, kind
    d = c.get(f"/api/f/{tok}").json()
    assert not _perrs(d["errors"])
    assert d["masks"][f"providers.{UID}.home_street"].endswith("EST)") and d["masks"][f"providers.{UID}.home_street"].startswith("X")
    assert "150 Fake" not in str(d)                                          # never echoed back
    # admin view: answers round-trip, home street only as a mask
    b = a.get(f"/cred/api/admin/submissions/{sid}").json()
    p = b["answers"]["providers"]["list"][0]
    assert (p["gender"], p["cds_yn"], p["covering_name"], p["midlevel"], p["practice_locations"]) == ("female", "Y", "Dr. Test Cover", "Y", "loc_some")
    assert p["disclosures"]["liability_actions"] == "Y" and len(p["disclosures"]) == 26
    assert len(b["disclosures"]) == 26 and "150 Fake" not in str(b)
    # export: new columns present, home street masked
    x = a.get(f"/cred/api/admin/submissions/{sid}/submission.xlsx")
    assert x.status_code == 200
    ws = load_workbook(io.BytesIO(x.content))["Providers"]
    head = [c.value for c in ws[4]]
    for col in ("Gender", "Birth place", "Home street", "State CDS", "Covering physician", "Midlevel", "Attestation"):
        assert col in head, col
    row = [c.value for c in ws[5]]
    assert str(row[head.index("Home street")]).endswith("EST)") and str(row[head.index("Home street")]).startswith("X")
    assert row[head.index("Attestation")] == "Yes: liability actions"
    assert "150 Fake" not in str([[c.value for c in r] for r in ws.iter_rows()])
