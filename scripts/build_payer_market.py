"""Build cred_app/data/payer_market.json from public datasets (no PHI, aggregate counts only).

Raw inputs (download into RAW_DIR, default /workspace/payer-data-raw):
  - CMS Medicare Monthly Enrollment, county level (data.cms.gov API, fetched here)
  - CMS MA State/County/Contract enrollment (abridged), SCC_Enrollment_MA_Alt_YYYY_MM.csv
  - CMS MA Contract Directory, MA_Contract_directory_YYYY_MM.csv (marketing name / parent org)
  - CMS Medicaid Managed Care Enrollment by Program and Plan + Summary (data.medicaid.gov), JSON dumps
  - Census ACS 5-year table-based summary file: C27004, C27005, C27007, C27008 (.dat)
  - CMS Medical Loss Ratio Public Use File (Part1_2 + template header)

Run: python scripts/build_payer_market.py [RAW_DIR]
"""
from __future__ import annotations

import collections
import csv
import glob
import json
import os
import re
import sys
import urllib.parse
import urllib.request

RAW = sys.argv[1] if len(sys.argv) > 1 else "/workspace/payer-data-raw"
OUT = os.path.join(os.path.dirname(__file__), "..", "cred_app", "data", "payer_market.json")

MEDICARE_DS = "d7fabe1e-d19b-4333-9eff-e80e0643f2fd"
MEDICARE_YEAR, MEDICARE_MONTH = "2026", "August"
MA_MONTH = "2026-11"
ACS_VINTAGE = "2020-2024"
MLR_YEAR = "2024"

TRICARE_WEST = {"AK", "AZ", "AR", "CA", "CO", "HI", "ID", "IL", "IA", "KS", "LA", "MN", "MO", "MT", "NE", "NV",
                "NM", "ND", "OK", "OR", "SD", "TX", "UT", "WA", "WI", "WY"}

ST_FIPS = {"01": "AL", "02": "AK", "04": "AZ", "05": "AR", "06": "CA", "08": "CO", "09": "CT", "10": "DE", "11": "DC",
           "12": "FL", "13": "GA", "15": "HI", "16": "ID", "17": "IL", "18": "IN", "19": "IA", "20": "KS", "21": "KY",
           "22": "LA", "23": "ME", "24": "MD", "25": "MA", "26": "MI", "27": "MN", "28": "MS", "29": "MO", "30": "MT",
           "31": "NE", "32": "NV", "33": "NH", "34": "NJ", "35": "NM", "36": "NY", "37": "NC", "38": "ND", "39": "OH",
           "40": "OK", "41": "OR", "42": "PA", "44": "RI", "45": "SC", "46": "SD", "47": "TN", "48": "TX", "49": "UT",
           "50": "VT", "51": "VA", "53": "WA", "54": "WV", "55": "WI", "56": "WY", "72": "PR"}
ST_NAME = {}

# MLR insurer group -> brand customers recognise when credentialing (only well-known national/regional groups)
MLR_BRAND = [
    (r"UNITEDHEALTH", "UnitedHealthcare"), (r"CVS HEALTH|AETNA", "Aetna"), (r"CIGNA", "Cigna"),
    (r"ELEVANCE|ANTHEM", "Anthem (Elevance Health)"), (r"HUMANA", "Humana"), (r"CENTENE|AMBETTER", "Ambetter (Centene)"),
    (r"MOLINA", "Molina Healthcare"), (r"OSCAR", "Oscar Health"), (r"KAISER", "Kaiser Permanente"),
    (r"HEALTH CARE SERVICE CORP|HCSC", "Blue Cross Blue Shield (HCSC)"), (r"HIGHMARK", "Highmark"),
    (r"LOUISIANA HLTH SERV|LOUISIANA HEALTH SERV", "Louisiana Blue"),
]


def num(v) -> int:
    v = str(v or "").replace(",", "").strip()
    return int(float(v)) if re.fullmatch(r"-?\d+(\.\d+)?", v) else 0


def get_json(url: str):
    return json.load(urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=120))


def medicare_counties() -> dict:
    U = f"https://data.cms.gov/data-api/v1/dataset/{MEDICARE_DS}/data"
    out, off = {}, 0
    while True:
        q = urllib.parse.urlencode({"filter[YEAR]": MEDICARE_YEAR, "filter[MONTH]": MEDICARE_MONTH,
                                    "filter[BENE_GEO_LVL]": "County", "size": 5000, "offset": off})
        d = get_json(U + "?" + q)
        for r in d:
            f = (r.get("BENE_FIPS_CD") or "").strip()
            if len(f) != 5:
                continue
            ST_NAME[r["BENE_STATE_ABRVTN"]] = r.get("BENE_STATE_DESC") or r["BENE_STATE_ABRVTN"]
            out[f] = {"name": r["BENE_COUNTY_DESC"], "st": r["BENE_STATE_ABRVTN"],
                      "medicare": {"total": num(r["TOT_BENES"]), "original": num(r["ORGNL_MDCR_BENES"]),
                                   "original_part_b": num(r.get("B_ORGNL_MDCR_BENES")), "ma_other": num(r["MA_AND_OTH_BENES"])}}
        off += len(d)
        if len(d) < 5000:
            break
    return out


def ma_by_county() -> dict:
    d = glob.glob(os.path.join(RAW, "plandir", "**", "MA_Contract_directory_*.csv"), recursive=True)[0]
    brand = {}
    for r in csv.DictReader(open(d, encoding="latin-1")):
        brand[r["Contract Number"]] = (r["Organization Marketing Name"] or r["Legal Entity Name"]).strip(), (r["Parent Organization"] or "").strip()
    f = glob.glob(os.path.join(RAW, "SCC_Enrollment_MA_Alt_*", "SCC_Enrollment_MA_Alt_*.csv"))[0]
    agg: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    parent = {}
    for r in csv.DictReader(open(f, encoding="latin-1")):
        if "PACE" in (r["Organization Type"] or "") or not re.fullmatch(r"\d+", (r["Enrolled"] or "").strip()):
            continue
        fips = (r["FIPS Code"] or "").strip().zfill(5)
        b, p = brand.get(r["Contract ID"], (r["Organization Name"].title(), ""))
        agg[fips][b] += int(r["Enrolled"])
        parent[b] = p
    return {f: [[b, parent.get(b, ""), n] for b, n in c.most_common(12)] for f, c in agg.items()}


def acs_with(table: str) -> dict:
    """C2700x: Under 19 / 19-64 / 65+ 'with coverage' counts (male + female)."""
    path = os.path.join(RAW, f"acs-{table}.dat")
    out = {}
    with open(path) as fh:
        hdr = fh.readline().rstrip("\n").split("|")
        ix = {h: i for i, h in enumerate(hdr)}
        T = table.upper()
        cols = {"u19": (4, 14), "a19_64": (7, 17), "a65": (10, 20)}
        for line in fh:
            if not line.startswith("0500000US"):
                continue
            p = line.rstrip("\n").split("|")
            fips = p[0][-5:]
            out[fips] = {k: num(p[ix[f"{T}_E{a:03d}"]]) + num(p[ix[f"{T}_E{b:03d}"]]) for k, (a, b) in cols.items()}
    return out


def medicaid_states() -> dict:
    plans = json.load(open(os.path.join(RAW, "medicaid_mc_by_plan.json")))
    summ = json.load(open(os.path.join(RAW, "medicaid_mc_summary.json")))
    name_to_st = {v: k for k, v in ST_NAME.items()}
    out = {}
    for r in summ:
        st = name_to_st.get(r["state"])
        if not st:
            continue
        y = r["year"]
        if st in out and out[st]["year"] >= y:
            continue
        out[st] = {"year": y, "total": num(r["total_medicaid_enrollees"]),
                   "comprehensive_mc": num(r["medicaid_enrollment_in_comprehensive_managed_care"]), "plans": []}
    for st, o in out.items():
        sname = ST_NAME[st]
        agg = collections.Counter(); par = {}
        for r in plans:
            if r["state"] != sname or r["year"] != o["year"] or "Comprehensive MCO" not in (r["program_name"] or ""):
                continue
            nm = (r["plan_name"] or "").strip()
            agg[nm] += num(r["total_enrollment"]); par[nm] = (r.get("parent_organization") or "").strip()
        o["plans"] = [[n, par[n], v] for n, v in agg.most_common(15) if v > 0]
    return out


def mlr_states() -> dict:
    d = os.path.join(RAW, "mlr2024")
    hdr = {r["mr_submission_template_id"]: r for r in csv.DictReader(open(os.path.join(d, "MR_Submission_Template_Header.csv"), encoding="latin-1"))}
    agg: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for r in csv.DictReader(open(os.path.join(d, "Part1_2_Summary_Data_Premium_Claims.csv"), encoding="latin-1")):
        if r["row_lookup_code"] != "NUMBER_OF_COVERED_LIVES":
            continue
        h = hdr.get(r["mr_submission_template_id"])
        if not h or len(h["business_state"] or "") != 2:
            continue
        v = sum(float(r.get(c) or 0) for c in ("cmm_individual_total", "cmm_small_group_total", "cmm_large_group_total"))
        if not v:
            v = sum(float(r.get(c) or 0) for c in ("cmm_individual_yearly", "cmm_small_group_yearly", "cmm_large_group_yearly"))
        g = (h["group_affiliation"] or h["company_name"] or "").strip()
        b = next((nm for pat, nm in MLR_BRAND if re.search(pat, g.upper())), None) or (h["dba_marketing_name"] or h["company_name"] or g).strip()
        agg[h["business_state"]][b] += v
    out = {}
    for st, c in agg.items():
        tot = sum(c.values())
        if tot <= 0:
            continue
        out[st] = {"year": MLR_YEAR, "total": int(tot), "insurers": [[b, int(v)] for b, v in c.most_common(10) if v >= 0.01 * tot]}
    return out


def main():
    counties = medicare_counties()
    ma = ma_by_county()
    acs = {t: acs_with(t) for t in ("c27004", "c27005", "c27007", "c27008")}
    for f, c in counties.items():
        c["ma"] = ma.get(f, [])
        c["acs"] = {"employer": acs["c27004"].get(f), "direct": acs["c27005"].get(f),
                    "medicaid": acs["c27007"].get(f), "tricare": acs["c27008"].get(f)}
    states = {}
    for st in sorted({c["st"] for c in counties.values()}):
        states[st] = {"name": ST_NAME.get(st, st), "tricare_region": "West" if st in TRICARE_WEST else "East"}
    for st, v in medicaid_states().items():
        states.setdefault(st, {})["medicaid"] = v
    for st, v in mlr_states().items():
        states.setdefault(st, {})["commercial"] = v
    meta = {
        "built_from": "public aggregate data only (no PHI)",
        "sources": {
            "medicare_county": {"name": "CMS Medicare Monthly Enrollment (county)", "period": f"{MEDICARE_MONTH} {MEDICARE_YEAR}",
                                "url": f"https://data.cms.gov/summary-statistics-on-beneficiary-enrollment/medicare-and-medicaid-reports/medicare-monthly-enrollment"},
            "ma_county": {"name": "CMS Medicare Advantage State/County/Contract Enrollment (abridged)", "period": MA_MONTH,
                          "url": "https://www.cms.gov/data-research/statistics-trends-and-reports/medicare-advantagepart-d-contract-and-enrollment-data/monthly-ma-enrollment-state/county/contract"},
            "ma_directory": {"name": "CMS MA Plan (Contract) Directory", "period": MA_MONTH,
                             "url": "https://www.cms.gov/data-research/statistics-trends-and-reports/medicare-advantagepart-d-contract-and-enrollment-data/ma-plan-directory"},
            "medicaid_plans": {"name": "CMS Medicaid Managed Care Enrollment Report (by program and plan; summary)", "period": "latest year per state (2024 for most)",
                               "url": "https://data.medicaid.gov/dataset/0bef7b8a-c663-5b14-9a46-0b5c2b86b0fe"},
            "acs": {"name": f"U.S. Census Bureau ACS {ACS_VINTAGE} 5-year, tables C27004 (employer), C27005 (direct-purchase), C27007 (Medicaid/means-tested), C27008 (TRICARE)",
                    "period": ACS_VINTAGE, "url": "https://www2.census.gov/programs-surveys/acs/summary_file/2024/table-based-SF/"},
            "mlr": {"name": f"CMS Medical Loss Ratio Public Use File (covered lives, individual + small + large group; fully insured only)", "period": MLR_YEAR,
                    "url": "https://www.cms.gov/marketplace/resources/data/medical-loss-ratio-data-systems-resources"},
            "tricare": {"name": "TRICARE T-5 regions (West = TriWest, East = Humana Military), effective Jan 1 2025", "period": "2025",
                        "url": "https://newsroom.tricare.mil/News/TRICARE-News/Article/3890556/know-how-tricare-regions-are-changing-in-2025"},
        },
    }
    json.dump({"meta": meta, "states": states, "counties": counties}, open(OUT, "w"), separators=(",", ":"))
    print("wrote", OUT, os.path.getsize(OUT), "bytes;", len(counties), "counties")


if __name__ == "__main__":
    main()
