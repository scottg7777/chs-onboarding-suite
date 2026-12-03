"""Payer step: 'I know which payers I want' vs 'Analyze the top N payers for your specialty in your area'.

Unit tests run on the cached public dataset (cred_app/data/payer_market.json). The synthetic test creates a
Louisiana neurology form (ZIP 70112, Orleans Parish), runs Make Recommendations, accepts them, checks the
saved analysis in answers and admin, then deletes the form. No real customer data is read or written."""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

import pytest

from cred_app import payer_recs as R
from cred_app.validation import validate

ROOT = Path(__file__).resolve().parents[1]
CAT = json.load(open(ROOT / "cred_app/data/payers_by_state.json"))["states"]
IDX = json.load(open(ROOT / "cred_app/data/payer_index.json"))
LA_NEURO = {"locations": [{"street1": "1 Synthetic Way", "city": "New Orleans", "state": "LA", "zip": "70112", "county": "Orleans"}],
            "business": {"specialty": "Neurology"}}


def _run(a, n=10, st="LA"):
    return R.analyze(a, n, state_catalog=CAT.get(st), payer_index=IDX)


def test_dataset_is_public_aggregate_with_sources():
    d = R.data()
    src = d["meta"]["sources"]
    for k in ("medicare_county", "ma_county", "medicaid_plans", "acs", "mlr", "tricare"):
        assert src[k]["url"].startswith("https://") and src[k]["period"]
    c = d["counties"]["22071"]
    assert c["name"] == "Orleans Parish" and c["st"] == "LA"
    assert c["medicare"]["original_part_b"] > 0 and c["ma"] and c["acs"]["medicaid"]["u19"] > 0
    assert d["states"]["LA"]["tricare_region"] == "West"
    assert d["states"]["LA"]["medicaid"]["plans"] and d["states"]["LA"]["commercial"]["insurers"]


def test_la_neurology_top10_is_ranked_sourced_and_labelled():
    r = _run(LA_NEURO)
    assert r["ok"] and len(r["results"]) == 10
    assert r["inputs"]["county_fips"] == "22071" and r["inputs"]["profile"] == "medicare_heavy"
    scores = [x["score"] for x in r["results"]]
    assert scores == sorted(scores, reverse=True)
    for x in r["results"]:
        assert x["lives"] > 0 and x["source"] and x["year"] and x["reason"] and x["key"]
        if x["program"] in ("medicaid", "commercial"):
            assert x["estimate"] and x["basis"].startswith("estimate:")
        if x["program"] in ("medicare", "ma"):
            assert not x["estimate"] and "1.5x" in x["reason"]
    types = {x["type"] for x in r["results"]}
    assert "Original Medicare (Part B MAC)" in types and "Medicare Advantage" in types
    assert any(x["type"] == "Medicaid fee-for-service" for x in r["results"])
    names = [x["name"] for x in r["results"]]
    assert "Medicare Louisiana Part B" in names
    assert len(set(x["key"] for x in r["results"])) == 10
    print("\nTOP 10 (synthetic LA neurology, Orleans Parish 70112):")
    for x in r["results"]:
        print(f"{x['rank']:>2}. {x['name']} | {x['type']} | {x['lives']:,}{' (estimate)' if x['estimate'] else ''} | {x['year']}")


def test_pediatrics_raises_medicaid_and_drops_medicare():
    a = json.loads(json.dumps(LA_NEURO)); a["business"]["specialty"] = "Pediatrics"
    r = _run(a)
    assert r["inputs"]["profile"] == "pediatric"
    assert not any(x["program"] in ("medicare", "ma") for x in r["results"])
    assert r["results"][0]["program"] in ("medicaid", "commercial")
    assert any(x["program"] == "medicaid" for x in r["results"][:3])


def test_top_n_follows_payers_sold_and_missing_location_errors():
    assert len(_run(LA_NEURO, n=5)["results"]) == 5
    bad = _run({"locations": [{}], "business": {"specialty": "Neurology"}})
    assert not bad["ok"] and "practice location" in bad["error"]


def test_store_roundtrip_is_bounded():
    r = _run(LA_NEURO)
    back = R.parse(R.dump({"mode": "analyze", "recommendation": r}))
    assert back["mode"] == "analyze" and len(back["recommendation"]["results"]) == 10
    assert back["recommendation"]["results"][0]["name"] == r["results"][0]["name"]
    assert R.parse("") == {"mode": "", "recommendation": {}}


def test_mode_is_required_first_choice():
    e = validate({"payers": {}}, {}, set(), dt.date(2026, 12, 3))
    assert "payers.mode" in e
    e = validate({"payers": {"mode": "analyze"}}, {}, set(), dt.date(2026, 12, 3))
    assert "payers.mode" not in e and "payers.recommendation" in e
    e = validate({"payers": {"mode": "know", "selected": {"KMQTZ": {"name": "UnitedHealthcare", "in_network": "no"}}}}, {}, set(), dt.date(2026, 12, 3))
    assert "payers.mode" not in e and "payers.recommendation" not in e and "payers.selected" not in e


def test_wizard_has_prompt_button_and_flows_into_selected_plans():
    js = (ROOT / "cred_app/static/wizard.js").read_text()
    assert "I know which payers I want" in js and "Analyze the top ${topN} payers for your specialty in your area" in js
    assert "Make Recommendations" in js and '"/payer-recommendations"' in js
    assert "data-payerrecs-all" in js and 'data-pgroup="${esc("Recommended · " + r.type)}"' in js
    assert '["yes", "Already in network"], ["no", "Not yet"], ["unsure", "Not sure"]' in js
    admin = (ROOT / "cred_app/static/admin.js").read_text()
    assert "function payerRecAdmin" in admin


def test_synthetic_louisiana_neurology_form_end_to_end():
    import httpx
    base = os.environ.get("BASE", "").rstrip("/")
    if not base or not any(h in base for h in ("127.0.0.1", "localhost")):
        pytest.skip("synthetic form test runs against a local server only")
    from test_unified_intake import _admin, _cleanup, _provision, _tok
    body, out = _provision(["credentialing"], practice_name="Synthetic Louisiana Neurology PLLC")
    try:
        assert out.get("host_submission_id") != 52
        tok = _tok(out)
        c = httpx.Client(base_url=base, timeout=60)
        st = c.put(f"/cred/api/f/{tok}/answers", json={"answers": LA_NEURO, "step": 7}).json()
        assert "payers.mode" in st["errors"]
        r = c.post(f"/cred/api/f/{tok}/payer-recommendations", json={"n": 10})
        assert r.status_code == 200, r.text
        d = r.json()
        rec = d["recommendation"]
        assert rec["inputs"]["county"] == "Orleans Parish" and len(rec["results"]) == 10
        saved = d["answers"]["payers"]
        assert saved["mode"] == "analyze" and len(saved["recommendation"]["results"]) == 10
        assert "payers.mode" not in d["errors"]
        # accept all but the last, mark network status, then reload
        sel = {x["key"]: {"name": x["name"], "group": "Recommended · " + x["type"], "states": ["LA"],
                          "stedi_payer_id": x["stedi_payer_id"], "in_network": "unsure"} for x in rec["results"][:9]}
        st = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {"payers": {"selected": sel}}, "step": 7}).json()
        assert len(st["answers"]["payers"]["selected"]) == 9
        assert st["answers"]["payers"]["recommendation"]["results"][0]["name"] == rec["results"][0]["name"]   # merge-only kept it
        assert not any(k.startswith("payers.in_network") for k in st["errors"])
        g = c.get(f"/cred/api/f/{tok}").json()
        assert g["answers"]["payers"]["mode"] == "analyze" and len(g["answers"]["payers"]["selected"]) == 9
        adm = _admin("cred").get(f"/cred/api/admin/submissions/{out['host_submission_id']}").json()
        ap = adm["answers"]["payers"]
        assert ap["recommendation"]["inputs"]["zip"] == "70112" and len(ap["recommendation"]["results"]) == 10
        assert len(adm["payers"]) >= 9
        print("\nSYNTHETIC FORM TOP 10:")
        for x in rec["results"]:
            print(f"{x['rank']:>2}. {x['name']} | {x['type']} | {x['lives']:,}{' (estimate)' if x['estimate'] else ''} | {x['source']} ({x['year']})")
    finally:
        _cleanup(out)
    gone = _admin("cred").get(f"/cred/api/admin/submissions/{out['host_submission_id']}")
    assert gone.status_code == 404
