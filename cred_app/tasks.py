"""Generates the Credentialing implementation task list from a submitted Credentialing Kickoff form.

Receiving and verifying the form is the first credentialing step (kickoff template CR-01, milestone M4
"Credentialing Project in Progress"). Tasks map to kickoff rows CR-01..CR-11 and CM-01 (M7 "Credentialing
Maintenance Active") and roll up into customers.db project_checklist via checklist_key.

Durations are business days and mirror Kickoff_Project_Timeline_Template.xlsx: Medicare (PECOS) 45 BD,
Medicaid 60 BD, commercial 65 BD (45 BD to add providers to an existing contract), workers' comp 30 BD.
Start = latest Due of its dependencies + lag (or the form-received date); Due = Start + duration.
If enrollments can't be effective by the practice opening date, an OPENING-DATE RISK task is added.
"""
from __future__ import annotations

import datetime as dt
import re

from .bizdays import add_bd, bd_between, roll
from .validation import LABELS, is_na, location_n

M4, M7 = "M4 Credentialing Project in Progress", "M7 Credentialing Maintenance Active"
PM, CM, CS, CU, RM = "Project Manager", "Credentialing Manager", "Credentialing Specialist/AM", "Customer", "RCM Manager"
DUR = {"medicare": 45, "medicaid": 60, "commercial": 65, "add_to_contract": 45, "workers_comp": 30}
CHECKLIST = [  # key, label  (order = project_checklist.ord)
    ("cred_form_received", "Credentialing Kickoff form received & verified"),
    ("cred_group_docs", "Group documents verified (IRS letter/TIN, W-9, DBA, license, COIs, EFT, locations)"),
    ("cred_provider_files", "Provider files complete (licenses, DEA, board, malpractice, CV)"),
    ("cred_caqh", "CAQH profiles current, attested, Continuant Healthcare Solutions access granted"),
    ("cred_nppes", "NPPES Type 1 / Type 2 records verified"),
    ("cred_medicare_submitted", "Medicare (PECOS) 855B / 855I / 855R submitted"),
    ("cred_medicare_approved", "Medicare approved (PTANs, effective dates)"),
    ("cred_medicaid_submitted", "Medicaid enrollment submitted"),
    ("cred_medicaid_approved", "Medicaid approved (IDs, effective dates)"),
    ("cred_payers_submitted", "Commercial / MCO / workers' comp applications submitted"),
    ("cred_payers_approved", "Payer approvals, effective dates and group linkage confirmed"),
    ("cred_eft_era", "EFT / ERA enrollment per approved payer"),
    ("cred_effective_dates", "All effective dates captured in the enrollment matrix"),
    ("cred_rcm_handoff", "Hand-off to RCM Onboarding (billable-payer list)"),
    ("cred_maintenance", "M7 maintenance: CAQH re-attest, revalidation, expirables calendar"),
]
MEDICAID_RE = re.compile(r"medicaid|medi-cal|masshealth|tenncare|ahcccs|soonercare|husky|kancare|apple health|"
                         r"health first colorado|nj familycare|badgercare|mo healthnet|\bchip\b", re.I)
MEDICARE_RE = re.compile(r"\bmedicare\b|novitas|noridian|palmetto|national government services|wps|first coast|cgs|railroad", re.I)
WC_RE = re.compile(r"workers'? ?comp|work comp|\bwc\b|state fund|industrial", re.I)


def classify(name: str, group: str = "") -> str:
    g = (group or "").lower()
    if "workers" in g or WC_RE.search(name):
        return "workers_comp"
    if "managed care" in g:
        return "medicaid_mco"
    if MEDICARE_RE.search(name) and not re.search(r"advantage|humana|aetna|united|uhc|wellcare|anthem|cigna", name, re.I):
        return "medicare"
    if re.search(r"tricare", name, re.I):
        return "tricare"
    if MEDICAID_RE.search(name):
        return "medicaid" if g == "government" or re.match(r"^(medicaid|medi-cal)", name, re.I) else "medicaid_mco"
    return "commercial"


def _t(code, title, phase, owner, deps="", dur=0, lag=0, ck=None, ref="", rule="", notes="", status="Not Started", ms=M4):
    return dict(task_code=code, title=title, phase=phase, milestone=ms, owner_role=owner, depends_on=deps, duration_bd=dur,
                lag_bd=lag, checklist_key=ck, kickoff_ref=ref, rule=rule, notes=notes, status=status)


def pname(r: dict, i: int) -> str:
    n = " ".join(x for x in (r.get("first"), r.get("last")) if x).strip()
    return (n + (", " + r["credentials"] if r.get("credentials") else "")) if n else f"Provider {i + 1}"


def generate(a: dict, payers: list[dict], scope: dict, received: dt.date, uploads: dict[str, int] | None = None,
             npi_summary: str = "") -> tuple[list[dict], dict, list[dict]]:
    """Returns (tasks, meta, enrollment_plan)."""
    si, bu, pr, cv, bk = (a.get(k) or {} for k in ("situation", "business", "practice", "coverage", "banking"))
    provs = [r for r in ((a.get("providers") or {}).get("list") or []) if isinstance(r, dict)]
    locs = (a.get("locations") or [])[:location_n(pr.get("location_count"))]
    excluded = {x.strip().lower() for x in re.split(r"[,;/]+", scope.get("excluded_programs") or "") if x.strip()}
    medicare = si.get("medicare") == "Y" and "medicare" not in excluded
    medicaid = si.get("medicaid") == "Y" and "medicaid" not in excluded
    california = si.get("california") == "Y" or any((l or {}).get("state") == "CA" for l in locs)
    sit = si.get("kind") or ""
    rec_group = scope.get("rec_group")
    if rec_group is None:
        rec_group = sit in ("brand_new", "established_new_payers", "ownership_change", "other", "")
    rec_group = bool(rec_group)
    T: list[dict] = []
    add = T.append
    group_docs: list[str] = []

    # ------------------------------------------------------------ Intake & group documents
    add(_t("CRED-01", "Credentialing Kickoff form received & verified (all answers complete, uploads open, no blanks)", "Intake", CS,
           "", 2, ck="cred_form_received", ref="CR-01", rule="Always", status="In Progress",
           notes=f"Form received {received:%m-%d-%Y}. Situation: {LABELS.get(sit, sit or '?')}."))
    excl_txt = ", ".join(sorted(excluded)) or "none"
    add(_t("CRED-02", f"Confirm scope with the customer: {'group (Rec Grp) + ' if rec_group else ''}{len(provs)} provider(s) (Rec Prov), "
           f"{len(payers)} payer(s), excluded programs: {excl_txt}", "Intake", PM, "CRED-01", 1, ck="cred_group_docs",
           rule="Always", notes=f"Deal expected {scope.get('providers_expected') or '?'} provider(s); form lists {len(provs)}."))
    deps_name = "CRED-01"
    if si.get("ein_registered") != "Y":
        add(_t("CRED-03A", "Register the business with the IRS and obtain the EIN letter (CP575); upload it to the form", "Group documents",
               CU, "CRED-01", 10, ck="cred_group_docs", rule="No EIN yet (required for Medicare/Medicaid group enrollment)"))
        deps_name = "CRED-03A"
    add(_t("CRED-03", "Verify legal business name and TIN exactly match across the IRS letter (CP575/147C), W-9 and EFT document",
           "Group documents", CS, deps_name, 1, ck="cred_group_docs", ref="CR-01", rule="Always (exact match required by payers)"))
    group_docs.append("CRED-03")
    if bu.get("dba_yn") == "Y":
        add(_t("CRED-04", f"Verify DBA proof for \u201c{bu.get('dba_name') or 'DBA'}\u201d", "Group documents", CS, "CRED-01", 1,
               ck="cred_group_docs", rule="Operating under a DBA"))
        group_docs.append("CRED-04")
    if bu.get("license") == "Y":
        add(_t("CRED-05", "Verify business license (number, state, expiration)", "Group documents", CS, "CRED-01", 1,
               ck="cred_group_docs", rule="Business license on file"))
        group_docs.append("CRED-05")
    elif bu.get("license") == "N":
        add(_t("CRED-05", "Obtain the required local/state business license and upload it", "Group documents", CU, "CRED-01", 10,
               ck="cred_group_docs", rule="No business license yet"))
        group_docs.append("CRED-05")
    if bu.get("npi_status") == "need":
        add(_t("CRED-06", "Obtain the group (Type 2) NPI in NPPES (legal name, TIN, taxonomy, practice and mailing addresses)", "NPPES",
               CS, deps_name, 5, ck="cred_nppes", ref="CR-03", rule="Group NPI needed"))
    else:
        add(_t("CRED-06", f"Verify group Type 2 NPI {bu.get('type2_npi') or ''} in NPPES: legal name, taxonomy and addresses match the form",
               "NPPES", CS, "CRED-01", 1, ck="cred_nppes", ref="CR-03", rule="Group NPI on file",
               notes=("NPPES: " + npi_summary) if npi_summary else "Run 'NPI checks' in the admin view (public NPPES registry)."))
    if cv.get("clia") == "Y":
        add(_t("CRED-07", f"Verify CLIA certificate {cv.get('clia_number') or ''}", "Group documents", CS, "CRED-01", 1,
               ck="cred_group_docs", rule="Lab testing (CLIA on file)"))
        group_docs.append("CRED-07")
    elif cv.get("clia") == "applying":
        add(_t("CRED-07", "Apply for CLIA certificate (CMS-116 to the state agency); upload the certificate when issued", "Group documents",
               CU, "CRED-03", 25, ck="cred_group_docs", rule="CLIA needed"))
        group_docs.append("CRED-07")
    for k, code, name in (("gl", "CRED-08", "general liability"), ("wc", "CRED-09", "workers' compensation")):
        v = cv.get(k)
        if v == "Y":
            add(_t(code, f"Verify {name} certificate of insurance (carrier, policy, dates)", "Group documents", CS, "CRED-01", 1,
                   ck="cred_group_docs", rule=f"{name.capitalize()} coverage on file"))
        elif v == "plan":
            add(_t(code, f"Bind {name} coverage and upload the COI (a quote with a future effective date is acceptable)",
                   "Group documents", CU, "CRED-01", 10, ck="cred_group_docs", rule=f"{name.capitalize()} coverage planned"))
        else:
            add(_t(code, f"Confirm no {name} coverage is acceptable for the selected payers (some commercial payers require it)"
                   + ("; document the state exemption" if k == "wc" else ""), "Group documents", CM, "CRED-01", 2,
                   ck="cred_group_docs", rule=f"No {name} coverage"))
        group_docs.append(code)
    add(_t("CRED-10", ("Verify EFT document: " + LABELS.get(bk.get("doc_type"), "bank letter/voided check")
                       + ". Name on account must EXACTLY match the IRS legal name; bank letter on letterhead signed by a bank rep; "
                         "direct-deposit forms are not accepted"), "Group documents", CS, "CRED-03", 1, ck="cred_group_docs",
           rule="Always (needed for EFT enrollment)"))
    group_docs.append("CRED-10")
    add(_t("CRED-11", f"Verify proof of practice location for {len(locs) or 1} location(s) (lease/occupancy dates), county, "
           "phone and hours; keep them identical in NPPES and CAQH", "Group documents", CS, "CRED-01", 1, ck="cred_group_docs",
           rule="Always"))
    group_docs.append("CRED-11")
    add(_t("CRED-12", "Verify signed W-9: tax classification and remittance (pay-to) address match what payers will be given",
           "Group documents", CS, "CRED-03", 1, ck="cred_group_docs", rule="Always"))
    group_docs.append("CRED-12")
    if medicare or medicaid:
        add(_t("CRED-13", "Verify owners/managing employees and authorized official for CMS-855B / Medicaid disclosure "
               "(DOB, SSN, birthplace, home address on file, encrypted)", "Group documents", CS, "CRED-01", 1,
               ck="cred_group_docs", rule="Medicare or Medicaid enrollment"))
        group_docs.append("CRED-13")

    # ------------------------------------------------------------ Providers
    caqh_codes, file_codes, nppes_codes = [], [], []
    for i, r in enumerate(provs):
        n, nn = pname(r, i), f"{i + 1:02d}"
        miss = []
        if not r.get("licenses"):
            miss.append("license")
        if r.get("dea_yn") == "Y" and not r.get("dea_number"):
            miss.append("DEA")
        lic = "; ".join(f"{x.get('state', '')} {x.get('number', '')} exp {x.get('exp', '')}" for x in (r.get("licenses") or []) if isinstance(x, dict))
        add(_t(f"CRED-20.{nn}", f"Provider file complete & primary-source verified: {n} (licenses, DEA, board, malpractice COI, "
               "CV with 5-year history and gaps explained, education)", "Provider files", CS, "CRED-01", 3, ck="cred_provider_files",
               ref="CR-01", rule="One per provider", notes=(f"Licenses: {lic}." if lic else "") + (f" Missing: {', '.join(miss)}." if miss else "")))
        file_codes.append(f"CRED-20.{nn}")
        cdeps = f"CRED-20.{nn}"
        if r.get("caqh_status") in ("active", "needs_update") and r.get("caqh_access") == "N":
            add(_t(f"CRED-22.{nn}", f"Grant Continuant Healthcare Solutions access to the CAQH ProView profile: {n} (login holder: {r.get('caqh_login_holder') or '?'}; "
                   "no passwords by email)", "CAQH", CU, "CRED-01", 2, ck="cred_caqh", ref="CR-02", rule="CAQH access not yet granted"))
            cdeps += f",CRED-22.{nn}"
        st = r.get("caqh_status")
        title, dur = ({"none": (f"Create CAQH ProView profile, upload documents, attest and authorize payers: {n}", 5),
                       "needs_update": (f"Update CAQH ProView profile (practice location, documents) and re-attest: {n}", 3)}
                      .get(st, (f"Review CAQH ProView profile {r.get('caqh_id') or ''} is complete and attestation current: {n}", 1)))
        add(_t(f"CRED-21.{nn}", title, "CAQH", CS, cdeps, dur, ck="cred_caqh", ref="CR-02", rule=f"CAQH status: {LABELS.get(st, st or '?')}"))
        caqh_codes.append(f"CRED-21.{nn}")
        add(_t(f"CRED-23.{nn}", f"Verify/update NPPES Type 1 record for {n} (NPI {r.get('npi') or '?'}): taxonomy and practice location",
               "NPPES", CS, "CRED-01", 1, ck="cred_nppes", ref="CR-03", rule="One per provider"))
        nppes_codes.append(f"CRED-23.{nn}")
    group_ready = ",".join(["CRED-06"] + group_docs)

    # ------------------------------------------------------------ Medicare (PECOS)
    approvals: list[str] = []
    plan: list[dict] = []
    if medicare:
        need_pecos = rec_group or any(r.get("pecos_access") != "Y" for r in provs)
        if need_pecos:
            add(_t("CRED-40", "Grant Continuant Healthcare Solutions PECOS access (CMS I&A surrogacy) for the group and each provider; no passwords are shared",
                   "Medicare", CU, "CRED-01", 3, ck="cred_medicare_submitted", ref="CR-04", rule="Medicare enrollment"))
        mdeps = ["CRED-40"] if need_pecos else []
        if rec_group and sit != "adding_providers":
            add(_t("CRED-41", "Submit CMS-855B group enrollment in PECOS (with CMS-588 EFT, owners/managing employees, practice locations)",
                   "Medicare", CS, ",".join([group_ready] + mdeps), 5, ck="cred_medicare_submitted", ref="CR-04",
                   rule="Medicare; group enrollment (Rec Grp)"))
            mdeps.append("CRED-41")
            plan.append(dict(payer_key="MEDICARE", payer_name="Medicare (PECOS)", program="medicare", enrollee="group",
                             enrollee_name=bu.get("legal_name") or "Group", kind="group"))
        mcodes = []
        for i, r in enumerate(provs):
            nn, n = f"{i + 1:02d}", pname(r, i)
            has_ptan = bool(r.get("medicare_ptan")) and not is_na(r.get("medicare_ptan") or "")
            title = (f"Submit CMS-855R reassignment to the group (existing PTAN {r['medicare_ptan']}): {n}" if has_ptan
                     else f"Submit CMS-855I individual enrollment + CMS-855R reassignment to the group: {n}")
            add(_t(f"CRED-42.{nn}", title, "Medicare", CS, ",".join(mdeps + [f"CRED-20.{nn}", f"CRED-23.{nn}"]), 5,
                   ck="cred_medicare_submitted", ref="CR-04", rule="Medicare; one per provider"))
            mcodes.append(f"CRED-42.{nn}")
            plan.append(dict(payer_key="MEDICARE", payer_name="Medicare (PECOS)", program="medicare", enrollee=r.get("uid") or nn,
                             enrollee_name=n, kind="reassignment" if has_ptan else "individual"))
        add(_t("CRED-43", "Medicare approval: PTANs and effective dates received; confirm reassignments in PECOS", "Medicare", CM,
               ",".join([c for c in mdeps if c == "CRED-41"] + mcodes) or "CRED-40", DUR["medicare"], ck="cred_medicare_approved",
               ref="CR-05", rule="Medicare (payer-dependent, ~45 BD)"))
        approvals.append("CRED-43")
        add(_t("CRED-80.MC", "Medicare EFT (CMS-588 in PECOS) and ERA/835 enrollment with the MAC EDI department", "EFT / ERA", CS,
               "CRED-43", 10, ck="cred_eft_era", rule="Medicare"))
    # ------------------------------------------------------------ Medicaid (fee-for-service)
    states = sorted({(l or {}).get("state") for l in locs if (l or {}).get("state")})
    if medicaid:
        mdeps = [group_ready] + file_codes + nppes_codes
        if california:
            add(_t("CRED-50", "California Medi-Cal extra requirements: PAVE portal application, DHCS disclosure forms, possible "
                   "pre-enrollment site visit; Medi-Cal NPI/location rules", "Medicaid", CS, "CRED-03", 10,
                   ck="cred_medicaid_submitted", ref="CR-06", rule="Location in California"))
            mdeps.append("CRED-50")
        add(_t("CRED-51", f"Submit state Medicaid enrollment: group + rendering providers ({', '.join(states) or 'state'})", "Medicaid",
               CS, ",".join(mdeps), 5, ck="cred_medicaid_submitted", ref="CR-06", rule="Medicaid enrollment (not excluded)"))
        add(_t("CRED-52", "Medicaid approval: Medicaid IDs and effective dates received", "Medicaid", CM, "CRED-51", DUR["medicaid"],
               ck="cred_medicaid_approved", ref="CR-07", rule="Medicaid (payer-dependent, ~60 BD)"))
        approvals.append("CRED-52")
        add(_t("CRED-80.MD", "Medicaid EFT and ERA/835 enrollment", "EFT / ERA", CS, "CRED-52", 10, ck="cred_eft_era", rule="Medicaid"))
        for st in states or ["?"]:
            plan.append(dict(payer_key=f"MEDICAID:{st}", payer_name=f"Medicaid {st}", program="medicaid", enrollee="group",
                             enrollee_name=bu.get("legal_name") or "Group", kind="group"))
            for i, r in enumerate(provs):
                plan.append(dict(payer_key=f"MEDICAID:{st}", payer_name=f"Medicaid {st}", program="medicaid",
                                 enrollee=r.get("uid") or f"{i + 1:02d}", enrollee_name=pname(r, i), kind="individual"))

    # ------------------------------------------------------------ Commercial / MCO / TRICARE / workers' comp, one pair per payer
    skipped = []
    n = 0
    for p in payers:
        prog = p.get("program") or "commercial"
        if prog in ("medicare", "medicaid"):
            continue  # handled above
        if prog == "medicaid_mco" and not medicaid:
            skipped.append(p["payer_name"])
            continue
        n += 1
        nn = f"{n:02d}"
        innet = p.get("in_network") == "yes"
        kind = "add_to_contract" if innet else ("workers_comp" if prog == "workers_comp" else "commercial")
        deps = [group_ready] + caqh_codes + (["CRED-52"] if prog == "medicaid_mco" else [])
        who = f"group + {len(provs)} provider(s)" if rec_group and not innet else f"{len(provs)} provider(s)"
        title = (f"Add {len(provs)} provider(s) to the existing {p['payer_name']} contract / confirm group linkage" if innet
                 else f"Submit {p['payer_name']} credentialing & contracting application ({who})")
        add(_t(f"CRED-60.{nn}", title, "Payer applications", CS, ",".join(deps), 5, ck="cred_payers_submitted", ref="CR-08",
               rule={"medicaid_mco": "Medicaid managed care plan (needs Medicaid ID)", "workers_comp": "Workers' compensation payer",
                     "tricare": "TRICARE"}.get(prog, "Commercial payer") + (" - already in network" if innet else "")))
        add(_t(f"CRED-61.{nn}", f"{p['payer_name']}: approval, effective date and group linkage confirmed", "Payer applications", CM,
               f"CRED-60.{nn}", DUR[kind], ck="cred_payers_approved", ref="CR-09",
               rule=f"Payer-dependent (~{DUR[kind]} BD)"))
        approvals.append(f"CRED-61.{nn}")
        add(_t(f"CRED-80.{nn}", f"{p['payer_name']}: EFT and ERA/835 enrollment", "EFT / ERA", CS, f"CRED-61.{nn}", 10,
               ck="cred_eft_era", rule="One per approved payer"))
        if rec_group and not innet:
            plan.append(dict(payer_key=p["payer_key"], payer_name=p["payer_name"], program=prog, enrollee="group",
                             enrollee_name=bu.get("legal_name") or "Group", kind="group"))
        for i, r in enumerate(provs):
            plan.append(dict(payer_key=p["payer_key"], payer_name=p["payer_name"], program=prog, enrollee=r.get("uid") or f"{i + 1:02d}",
                             enrollee_name=pname(r, i), kind="add_to_contract" if innet else "individual"))
    if skipped:
        T[1]["notes"] += f" Medicaid managed-care plans skipped because Medicaid is excluded: {', '.join(skipped)}."

    # ------------------------------------------------------------ Follow-up, effective dates, hand-off, M7
    add(_t("CRED-90", "Payer follow-up every 10-14 days on every open application; bi-weekly status report to the customer (recurring)",
           "Follow-up", CM, "CRED-01", 0, lag=5, ref="CR-10", rule="Always"))
    add(_t("CRED-91", "All approvals and effective dates captured in the enrollment matrix; group linkage verified on payer rosters",
           "Effective dates", CM, ",".join(approvals) or "CRED-01", 2, ck="cred_effective_dates", ref="CR-11", rule="Always"))
    if scope.get("rcm_also_sold"):
        add(_t("CRED-92", "Hand off effective dates, payer IDs and the billable-payer list to RCM Onboarding (feeds RCM gate 1 and claims start)",
               "Hand-off", CM, "CRED-91", 1, ck="cred_rcm_handoff", rule="RCM also purchased"))
    exp = []
    today = received
    for i, r in enumerate(provs):
        for x in (r.get("licenses") or []):
            if isinstance(x, dict) and x.get("exp"):
                exp.append((x["exp"], f"{pname(r, i)} {x.get('state', '')} license"))
        for k, lab in (("dea_exp", "DEA"), ("board_exp", "board certification"), ("mal_exp", "malpractice COI")):
            if r.get(k):
                exp.append((r[k], f"{pname(r, i)} {lab}"))
    for k, lab in (("gl_exp", "general liability COI"), ("wc_exp", "workers' comp COI")):
        if cv.get(k):
            exp.append((cv[k], lab))
    if bu.get("license_exp"):
        exp.append((bu["license_exp"], "business license"))
    exp.sort()
    soon = [f"{d} {w}" for d, w in exp if d <= (today + dt.timedelta(days=365)).isoformat()]
    add(_t("CRED-93", "Set up the M7 maintenance calendar: CAQH re-attestation every 120 days per provider, Medicare revalidation "
           "(5 years), Medicaid revalidation (state cycle), license/DEA/board/COI expirables", "Maintenance", CS, "CRED-91", 2,
           ck="cred_maintenance", ref="CM-01", rule="Always", ms=M7,
           notes=("Expiring within 12 months: " + "; ".join(soon[:12])) if soon else "No expirations within 12 months on the form."))
    add(_t("CRED-94", "M7 Credentialing Maintenance Active declared (all in-scope enrollments Approved or closed with reason)",
           "Maintenance", CM, "CRED-93", 0, ck="cred_maintenance", ref="CM-01", rule="Always", ms=M7))

    meta = schedule(T, received, bu.get("opening_date") or "", approvals)
    meta["expirables"] = exp
    return T, meta, plan


def schedule(T: list[dict], received: dt.date, opening_iso: str, approvals: list[str]) -> dict:
    by = {t["task_code"]: t for t in T}
    for t in T:
        t["depends_on"] = ",".join(dict.fromkeys(d for d in (t["depends_on"] or "").split(",") if d and d in by and d != t["task_code"]))
    done: dict[str, tuple[dt.date, dt.date]] = {}

    def calc(code: str, stack=()) -> tuple[dt.date, dt.date]:
        if code in done:
            return done[code]
        if code in stack:
            raise ValueError(f"dependency cycle at {code}")
        t = by[code]
        deps = [d for d in t["depends_on"].split(",") if d]
        base = max((calc(d, stack + (code,))[1] for d in deps), default=roll(received))
        start = add_bd(base, t["lag_bd"])
        done[code] = (start, add_bd(start, t["duration_bd"]))
        return done[code]

    for t in T:
        s, d = calc(t["task_code"])
        t["start_date"], t["due_date"] = s.isoformat(), d.isoformat()
    earliest = max((done[c][1] for c in approvals), default=None)
    med = done["CRED-43"][1] if "CRED-43" in done else None
    meta = {"earliest_all_effective": earliest.isoformat() if earliest else None,
            "earliest_medicare_effective": med.isoformat() if med else None, "risk": False}
    if opening_iso and earliest:
        try:
            req = dt.date.fromisoformat(opening_iso)
        except ValueError:
            req = None
        if req and req >= received and earliest > req:
            first = min((done[c][1] for c in approvals))
            slow = sorted(approvals, key=lambda c: -done[c][1].toordinal())[:3]
            why = "; ".join(f"{c} {by[c]['title'][:60]} (due {done[c][1]:%m-%d-%Y})" for c in slow)
            slip = bd_between(req, earliest)
            T.insert(1, dict(task_code="CRED-00", title=(f"OPENING-DATE RISK: the practice opens {req:%m-%d-%Y}, but payer enrollments are "
                             f"expected to be effective {first:%m-%d-%Y} (first) to {earliest:%m-%d-%Y} (all), {slip} business day(s) late. "
                             "Discuss self-pay/hold scheduling and retro-effective dates with the customer at kickoff."),
                             phase="Intake", milestone=M4, owner_role=PM, depends_on="CRED-01", duration_bd=1, lag_bd=0,
                             checklist_key=None, kickoff_ref="", rule="Opening date earlier than the enrollment chain allows",
                             notes=f"Slowest enrollments: {why}.", status="Blocked",
                             start_date=done["CRED-01"][1].isoformat(), due_date=add_bd(done["CRED-01"][1], 1).isoformat()))
            meta.update(risk=True, slip_bd=slip, drivers=why)
    return meta
