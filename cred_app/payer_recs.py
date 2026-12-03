"""'Analyze the top N payers for your specialty in your area' (credentialing payer step).

Ranks payers by the number of covered people in the practice's county, using cached public aggregate data
(cred_app/data/payer_market.json, built by scripts/build_payer_market.py). No PHI is read or stored.

Figures are either direct counts from a public dataset (estimate=False) or a labelled estimate whose
basis is spelled out (estimate=True), e.g. county Medicaid enrollment x a plan's statewide share.
Specialty relevance only changes the ranking (a documented multiplier and, for pediatrics/geriatrics,
which age bands count); the displayed covered-lives figure is never weighted.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from typing import Any, Callable

HERE = os.path.dirname(os.path.abspath(__file__))
_DATA: dict | None = None
VERSION = 1
MAX_N = 40

COUNTY_SUFFIX = re.compile(r"\s+(county|parish|borough|census area|city and borough|municipality|municipio|city)$", re.I)
SKIP_MA = re.compile(r"limited income net", re.I)

PROFILES = [
    # key, regex over specialty/taxonomy text, label, {program: weight}, ages for ACS-based counts
    ("pediatric", r"pediatr|neonat|adolescent|child", "Pediatrics",
     {"medicare": 0.0, "ma": 0.0, "medicaid": 1.25, "commercial": 1.0, "tricare": 1.0}, ("u19",)),
    ("geriatric", r"geriatr|gerontol", "Geriatrics",
     {"medicare": 1.5, "ma": 1.5, "medicaid": 1.0, "commercial": 1.0, "tricare": 1.0}, ("a65",)),
    ("obgyn", r"obstet|gynec|ob/?gyn|midwi|maternal", "OB/GYN",
     {"medicare": 0.3, "ma": 0.3, "medicaid": 1.3, "commercial": 1.0, "tricare": 1.0}, ("u19", "a19_64")),
    ("medicare_heavy", r"neurolog|cardiol|cardiovascular|oncolog|hematolog|ophthalm|optomet|urolog|nephrol|rheumat|pulmon|"
                       r"orthop|physical medicine|podiat|dermatol|endocrin|gastroent|sleep|pain|vascular|otolaryng|audiol",
     "Specialty with a large Medicare population",
     {"medicare": 1.5, "ma": 1.5, "medicaid": 1.0, "commercial": 1.0, "tricare": 1.0}, ("u19", "a19_64", "a65")),
    ("behavioral", r"psychiat|psycholog|counsel|social work|behavior|mental|addiction|substance|marriage|family therap",
     "Behavioral health",
     {"medicare": 1.0, "ma": 1.0, "medicaid": 1.2, "commercial": 1.0, "tricare": 1.0}, ("u19", "a19_64", "a65")),
]
DEFAULT_PROFILE = ("general", "", "General / primary care",
                   {"medicare": 1.0, "ma": 1.0, "medicaid": 1.0, "commercial": 1.0, "tricare": 1.0}, ("u19", "a19_64", "a65"))
AGE_LABEL = {"u19": "under 19", "a19_64": "19-64", "a65": "65+"}


def data() -> dict:
    global _DATA
    if _DATA is None:
        with open(os.path.join(HERE, "data", "payer_market.json")) as fh:
            _DATA = json.load(fh)
    return _DATA


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", COUNTY_SUFFIX.sub("", (s or "").strip()).lower().replace("saint ", "st ").replace("st. ", "st ")).strip()


def find_county(state: str, county: str) -> tuple[str, dict] | None:
    st, want = (state or "").upper()[:2], _norm(county)
    if not st or not want:
        return None
    for f, c in data()["counties"].items():
        if c["st"] == st and _norm(c["name"]) == want:
            return f, c
    return None


def specialty_text(a: dict) -> str:
    bits = [((a.get("business") or {}).get("specialty") or "")]
    f = (((a.get("npi_review") or {}).get("group") or {}).get("found") or {})
    bits += [f.get("taxonomy_desc") or "", f.get("taxonomy") or ""]
    for p in ((a.get("providers") or {}).get("list") or [])[:20]:
        if isinstance(p, dict):
            bits += [p.get("specialty") or "", p.get("taxonomy") or ""]
    return "; ".join(dict.fromkeys(b.strip() for b in bits if b and b.strip()))[:400]


def profile_for(text: str):
    t = (text or "").lower()
    for p in PROFILES:
        if re.search(p[1], t):
            return p
    return DEFAULT_PROFILE


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def _match_catalog(name: str, st: str, index: list, state_cat: dict) -> tuple[str, str]:
    """Return (payer key, stedi id) from the existing payer catalog when the name matches exactly; else a rec- key."""
    n = name.strip().lower()
    for g in (state_cat or {}).get("groups", []):
        for p in g.get("payers", []):
            if p.get("name", "").strip().lower() == n:
                return p["key"], p.get("stedi_payer_id") or ""
    for x in index:
        if isinstance(x, list) and len(x) >= 3 and str(x[1]).strip().lower() == n and (st in (x[2] or []) or "NATIONAL" in (x[2] or [])):
            return x[0], x[0]
    return ("rec-" + _slug(name))[:40], ""


def _gov(state_cat: dict, pred: Callable[[str], bool]) -> dict | None:
    for g in (state_cat or {}).get("groups", []):
        for p in g.get("payers", []):
            if pred(p.get("name", "")):
                return p
    return None


def analyze(answers: dict, n: int, *, state_catalog: dict | None = None, payer_index: list | None = None,
            county_from_zip: Callable[[str], str] | None = None) -> dict:
    a = answers if isinstance(answers, dict) else {}
    loc = ((a.get("locations") or [{}]) or [{}])[0] or {}
    st = (loc.get("state") or "").upper()[:2]
    zip5 = re.sub(r"\D", "", loc.get("zip") or "")[:5]
    county = (loc.get("county") or "").strip()
    if (not county or not st) and zip5 and county_from_zip:
        try:
            z = county_from_zip(zip5) or {}
            county = county or (z.get("county") or "")
            st = st or (z.get("state") or "").upper()[:2]
        except Exception:
            pass
    hit = find_county(st, county)
    if not hit:
        return {"ok": False, "error": "Add the primary practice location (ZIP, state and county) in Locations so we can analyze your area."}
    fips, c = hit
    D = data()
    S = D["states"].get(st, {})
    src = D["meta"]["sources"]
    n = max(1, min(int(n or 10), MAX_N))
    spec = specialty_text(a)
    pkey, _, plabel, W, ages = profile_for(spec)
    index = payer_index or []
    cat = state_catalog or {}
    area = f"{c['name']}, {st}"
    acs = c.get("acs") or {}
    sum_ages = lambda d, ag: sum(int((d or {}).get(k) or 0) for k in ag)
    age_note = "" if set(ages) == {"u19", "a19_64", "a65"} else f" (ages {', '.join(AGE_LABEL[x] for x in ages)} only, for {plabel.lower()})"
    cands: list[dict] = []

    def add(name, typ, prog, lives, estimate, basis, source_keys, reason, key=None, stedi=""):
        if lives <= 0:
            return
        if key is None:
            key, stedi = _match_catalog(name, st, index, cat)
        ks = [source_keys] if isinstance(source_keys, str) else list(source_keys)
        year = "; ".join(YEAR(k) for k in ks)
        cands.append({"key": key, "name": name, "type": typ, "program": prog, "lives": int(round(lives)), "estimate": bool(estimate),
                      "basis": basis, "source": "; ".join(SHORT[k] for k in ks), "source_url": src[ks[0]]["url"],
                      "year": year, "source_keys": ks, "reason": reason, "stedi_payer_id": stedi, "score": lives * W.get(prog, 1.0)})

    SHORT = {"medicare_county": "CMS Medicare Monthly Enrollment", "ma_county": "CMS MA State/County/Contract", "acs": "Census ACS 5-yr",
             "medicaid_plans": "CMS Medicaid Managed Care Enrollment", "mlr": "CMS MLR PUF", "tricare": "TRICARE T-5 regions"}
    YEAR = lambda k: (str((S.get("medicaid") or {}).get("year") or "") if k == "medicaid_plans" else src[k]["period"])

    # Original Medicare (Part B, state MAC)
    med = c.get("medicare") or {}
    mac = _gov(cat, lambda nm: "medicare" in nm.lower() and "part b" in nm.lower())
    mac_name = mac["name"] if mac else f"Medicare {S.get('name', st)} Part B"
    add(mac_name, "Original Medicare (Part B MAC)", "medicare", med.get("original_part_b") or med.get("original") or 0, False,
        f"Original Medicare Part B beneficiaries in {area}", "medicare_county",
        f"Original Medicare covers {int(med.get('original_part_b') or 0):,} Part B beneficiaries in {c['name']}; enrolled through PECOS"
        + (f" ({mac.get('note')})" if mac and mac.get("note") else "") + ".",
        key=(mac or {}).get("key"), stedi=(mac or {}).get("stedi_payer_id") or "")
    if mac is None:
        cands[-1]["key"], cands[-1]["stedi_payer_id"] = _match_catalog(mac_name, st, index, cat)

    # Medicare Advantage organizations in the county
    for brand, parent, enrolled in c.get("ma") or []:
        if SKIP_MA.search(brand):
            continue
        nm = brand if re.search(r"medicare|advantage", brand, re.I) else f"{brand} Medicare Advantage"
        add(nm, "Medicare Advantage", "ma", enrolled, False, f"MA enrollment in {area} (contracts with 11+ enrollees)", "ma_county",
            f"{enrolled:,} Medicare Advantage members in {c['name']} ({parent or brand}).")

    # Medicaid: FFS + comprehensive MCOs (county = ACS Medicaid count x statewide shares)
    md = S.get("medicaid") or {}
    county_mcd = sum_ages(acs.get("medicaid"), ages)
    if county_mcd and md.get("total"):
        mc_share = min(1.0, (md.get("comprehensive_mc") or 0) / md["total"])
        ffs = _gov(cat, lambda nm: "medicaid" in nm.lower())
        ffs_name = ffs["name"] if ffs else f"Medicaid {S.get('name', st)}"
        add(ffs_name, "Medicaid fee-for-service", "medicaid", county_mcd * (1 - mc_share), True,
            f"estimate: ACS Medicaid/means-tested coverage in {area}{age_note} ({county_mcd:,}) x share of {st} Medicaid not in comprehensive "
            f"managed care ({(1 - mc_share):.0%}, CMS Medicaid Managed Care Enrollment Report {md.get('year')})",
            ("acs", "medicaid_plans"), "State Medicaid enrollment is required before Medicaid managed-care plans, and covers people not in an MCO.",
            key=(ffs or {}).get("key"), stedi=(ffs or {}).get("stedi_payer_id") or "")
        if ffs is None:
            cands[-1]["key"], cands[-1]["stedi_payer_id"] = _match_catalog(ffs_name, st, index, cat)
        tot_plans = sum(p[2] for p in md.get("plans") or []) or 0
        for name, parent, enr in md.get("plans") or []:
            if not tot_plans:
                break
            share = enr / tot_plans
            add(name, "Medicaid managed care", "medicaid", county_mcd * mc_share * share, True,
                f"estimate: ACS Medicaid in {area}{age_note} ({county_mcd:,}) x {mc_share:.0%} in comprehensive managed care x plan's "
                f"{share:.1%} statewide share ({enr:,} enrollees, CMS Medicaid Managed Care Enrollment Report {md.get('year')})",
                ("acs", "medicaid_plans"), f"Medicaid managed-care plan with {enr:,} enrollees statewide in {st} ({md.get('year')})."
                + (" Pediatric patients are largely covered by Medicaid/CHIP." if pkey == "pediatric" else ""))

    # TRICARE region
    tri = sum_ages(acs.get("tricare"), ages)
    region = S.get("tricare_region") or ""
    if tri and region:
        tp = _gov(cat, lambda nm: "tricare" in nm.lower() and region.lower() in nm.lower())
        tname = tp["name"] if tp else f"TRICARE {region}"
        add(tname, f"TRICARE ({region} Region)", "tricare", tri, False,
            f"ACS TRICARE/military coverage in {area}{age_note}", ("acs", "tricare"),
            f"{st} is in the TRICARE {region} Region ({'TriWest' if region == 'West' else 'Humana Military'}) since Jan 1, 2025.",
            key=(tp or {}).get("key"), stedi=(tp or {}).get("stedi_payer_id") or "")
        if tp is None:
            cands[-1]["key"], cands[-1]["stedi_payer_id"] = _match_catalog(tname, st, index, cat)

    # Commercial insurers (county employer + direct-purchase, under 65, x statewide fully-insured share)
    cm = S.get("commercial") or {}
    com_ages = tuple(x for x in ages if x != "a65") or ("u19", "a19_64")
    county_com = sum_ages(acs.get("employer"), com_ages) + sum_ages(acs.get("direct"), com_ages)
    if county_com and cm.get("total"):
        for brand, lives in cm.get("insurers") or []:
            share = lives / cm["total"]
            add(brand, "Commercial", "commercial", county_com * share, True,
                f"estimate: ACS employer + direct-purchase coverage in {area} (ages {', '.join(AGE_LABEL[x] for x in com_ages)}; {county_com:,}) x "
                f"insurer's {share:.1%} share of {st} fully insured covered lives (CMS MLR {cm.get('year')}; self-funded plans not reported)",
                ("acs", "mlr"), f"{share:.0%} of {st} fully insured commercial members ({lives:,} covered lives, CMS MLR {cm.get('year')}).")

    # rank (dedupe by key, keep highest score)
    best: dict[str, dict] = {}
    for x in cands:
        if x["key"] not in best or x["score"] > best[x["key"]]["score"]:
            best[x["key"]] = x
    ranked = sorted(best.values(), key=lambda x: (-x["score"], x["name"]))
    total_cands = len(ranked)
    top = ranked[:n]
    weighted = {k: v for k, v in W.items() if v != 1.0}
    for i, x in enumerate(top, 1):
        x["rank"] = i
        x["score"] = int(round(x["score"]))
        if W.get(x["program"], 1.0) != 1.0:
            x["reason"] += f" Ranked with a {W[x['program']]:g}x {plabel.lower()} weighting."
    used = {k for x in top for k in x.pop("source_keys", [])}
    for x in ranked[n:]:
        x.pop("source_keys", None)
    return {
        "ok": True, "version": VERSION, "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "inputs": {"state": st, "county": c["name"], "county_fips": fips, "zip": zip5, "specialty": spec, "profile": pkey,
                   "profile_label": plabel, "weights": weighted, "ages": list(ages), "n": n},
        "results": top, "candidates_considered": total_cands,
        "sources": [{"name": src[k]["name"], "period": YEAR(k), "url": src[k]["url"]} for k in src if k in used],
        "method": ("Covered lives are counted for the practice's county. Medicare and Medicare Advantage are direct CMS counts; TRICARE is an ACS "
                   "survey count; Medicaid plans and commercial insurers are labelled estimates (county coverage x statewide plan share). "
                   "Specialty weighting changes the ranking only."),
    }


def clean_stored(v: Any) -> dict:
    """Bounded copy of a stored analysis for the answers JSON column."""
    if not isinstance(v, dict) or not v.get("ok"):
        return {}
    keep_r = ("rank", "key", "name", "type", "program", "lives", "estimate", "basis", "source", "source_url", "year", "reason", "stedi_payer_id", "score")
    res = []
    for r in (v.get("results") or [])[:MAX_N]:
        if isinstance(r, dict):
            res.append({k: (r.get(k) if isinstance(r.get(k), (int, float, bool)) else str(r.get(k) or "")[:600]) for k in keep_r})
    inp = v.get("inputs") if isinstance(v.get("inputs"), dict) else {}
    return {"ok": True, "version": v.get("version") or VERSION, "generated_at": str(v.get("generated_at") or "")[:30],
            "inputs": {k: inp.get(k) for k in ("state", "county", "county_fips", "zip", "specialty", "profile", "profile_label", "weights", "ages", "n")},
            "results": res, "candidates_considered": int(v.get("candidates_considered") or 0),
            "sources": [{k: str(s.get(k) or "")[:300] for k in ("name", "period", "url")} for s in (v.get("sources") or [])[:12] if isinstance(s, dict)],
            "method": str(v.get("method") or "")[:800]}


def dump(payers: dict) -> str:
    p = payers if isinstance(payers, dict) else {}
    mode = p.get("mode") if p.get("mode") in ("know", "analyze") else ""
    return json.dumps({"mode": mode, "recommendation": clean_stored(p.get("recommendation"))}, separators=(",", ":"))


def parse(raw: Any) -> dict:
    try:
        d = json.loads(raw) if isinstance(raw, str) and raw else {}
    except ValueError:
        d = {}
    d = d if isinstance(d, dict) else {}
    return {"mode": d.get("mode") if d.get("mode") in ("know", "analyze") else "", "recommendation": clean_stored(d.get("recommendation"))}
