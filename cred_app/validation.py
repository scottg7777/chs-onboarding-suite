"""Server-side validation for the Credentialing Kickoff form. Single source of truth for required fields:
the wizard asks the server for errors after every save, so rules are not duplicated in JavaScript.

Sensitive values (TIN, SSNs, DOBs, owner and provider home street, bank routing/account numbers) never appear in the
answers dict; validate() only sees whether each one is on file (``secure`` = set of stored secure paths).
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Any
from .npi_review import validate_group, validate_provider

EMAIL_RE = re.compile(r"^[^@\s<>]{1,64}@[^@\s<>]{1,190}\.[A-Za-z]{2,24}$")
NA_RE = re.compile(r"^\s*(n/?a|not applicable|does not apply|none)\s*$", re.I)
STATES = ["AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA",
          "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR",
          "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "PR", "VI", "GU"]
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY_NAMES = {"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday", "fri": "Friday", "sat": "Saturday", "sun": "Sunday"}
CHOICES = {
    "situation.kind": ["brand_new", "established_new_payers", "adding_providers", "ownership_change", "maintenance", "other"],
    "situation.medicare": ["Y", "N"], "situation.medicaid": ["Y", "N"], "situation.california": ["Y", "N"],
    "situation.ein_registered": ["Y", "N"],
    "business.entity_type": ["llc", "pllc", "pc", "corp", "scorp", "partnership", "sole_prop", "nonprofit", "other"],
    "business.dba_yn": ["Y", "N"], "business.license": ["Y", "N", "NA"], "business.npi_status": ["have", "need"],
    "owners.count": ["1", "2", "3", "4", "5", "6"],
    "practice.location_count": ["1", "2", "3", "4", "5+"], "practice.hours_same_all": ["Y", "N"],
    "practice.mailing_same": ["Y", "N"], "practice.remit_mode": ["primary", "mailing", "other"],
    "coverage.clia": ["Y", "applying", "N"], "coverage.gl": ["Y", "plan", "N"], "coverage.wc": ["Y", "plan", "N"],
    "banking.doc_type": ["bank_letter", "voided_check"], "banking.account_type": ["checking", "savings"],
    "provider.credentials": [], "provider.dea_yn": ["Y", "N", "NA"], "provider.board": ["Y", "eligible", "N"],
    "provider.caqh_status": ["active", "needs_update", "none"], "provider.caqh_access": ["Y", "N"],
    "provider.pecos_access": ["Y", "N", "NA"],
    "provider.gender": ["female", "male", "undisclosed"], "provider.locations": ["loc_primary", "loc_all", "loc_some"],
    "provider.cds_yn": ["Y", "N", "NA"], "provider.covering_yn": ["Y", "N", "NA"], "provider.midlevel": ["Y", "N"],
    "provider.disclosure": ["Y", "N"],
    "payer.in_network": ["yes", "no", "unsure"],
}
LABELS = {
    "brand_new": "Brand new practice, never enrolled with any payer",
    "established_new_payers": "Established practice adding new payers",
    "adding_providers": "Existing group adding new providers",
    "ownership_change": "Change of ownership, TIN or legal name",
    "maintenance": "Revalidation / maintenance only",
    "other": "Other",
    "Y": "Yes", "N": "No", "NA": "Not applicable", "plan": "No, but we plan to have coverage", "applying": "Applying / need one",
    "have": "We have one", "need": "We need one", "eligible": "Board eligible",
    "llc": "LLC", "pllc": "PLLC", "pc": "Professional Corporation (PC)", "corp": "C Corporation", "scorp": "S Corporation",
    "partnership": "Partnership", "sole_prop": "Sole proprietor", "nonprofit": "Nonprofit",
    "primary": "Same as primary practice address", "mailing": "Same as mailing address",
    "bank_letter": "Bank letter on bank letterhead", "voided_check": "Voided check",
    "checking": "Checking", "savings": "Savings", "active": "Active and attested", "needs_update": "Exists but needs updating",
    "female": "Female", "male": "Male", "undisclosed": "Prefer not to say",
    "loc_primary": "Primary location only", "loc_all": "All of our locations", "loc_some": "Some of our locations",
    "none": "No CAQH profile yet", "yes": "Yes", "no": "No", "unsure": "Not sure",
}
CREDENTIALS = ["MD", "DO", "DPM", "DDS", "DMD", "OD", "DC", "PhD", "PsyD", "NP", "APRN", "FNP", "PMHNP", "CNM", "CRNA", "PA-C",
               "LCSW", "LICSW", "LPC", "LPCC", "LMHC", "LMFT", "LCPC", "BCBA", "BCaBA", "RBT", "PT", "DPT", "OT", "OTR/L", "SLP",
               "CCC-SLP", "RD", "LAc", "Other"]
SECURE_KINDS = {"tin": "TIN / EIN", "ssn": "SSN", "dob": "Date of birth", "home_street": "Home street address",
                "routing": "Bank routing number", "account": "Bank account number"}
# step numbers in the wizard (0 welcome, 1..7 sections, 8 review, 9 submitted)
# Section ids are stable (stored in current_step); the wizard shows them easiest-first: 1, 4, 7, 2, 3, 5, 6.
# The group NPI is asked in section 1 (so its NPPES lookup can prefill the practice address); the W-9 sits with the TIN in 2.
STEP_OF_PREFIX = [("contact.", 1), ("situation.", 1), ("business.npi_status", 1), ("business.type2_npi", 1), ("npi_review.group", 1), ("npi_review.providers", 6), ("business.", 2),
                  ("uploads.ein_letter", 2), ("uploads.dba_proof", 2), ("uploads.business_license", 2), ("uploads.w9", 2),
                  ("owners.", 3), ("signer.", 3), ("office_manager.", 3),
                  ("practice.", 4), ("locations.", 4), ("uploads.lease", 4), ("uploads.address_file", 4),
                  ("coverage.", 5), ("banking.", 5), ("uploads.clia_cert", 5), ("uploads.gl_coi", 5), ("uploads.wc_coi", 5),
                  ("uploads.eft_doc", 5), ("providers.", 6), ("uploads.provider_", 6), ("payers.", 7)]
MAX_PROVIDERS = 15
UPLOAD_LABELS = {
    "ein_letter": "IRS EIN letter (CP575 / 147C)", "dba_proof": "Proof of DBA", "business_license": "Business license",
    "w9": "Signed W-9", "lease": "Lease / proof of practice location", "address_file": "Location list",
    "clia_cert": "CLIA certificate", "gl_coi": "General liability COI", "wc_coi": "Workers' comp COI",
    "eft_doc": "Bank letter / voided check", "provider_cv": "Provider CV", "provider_coi": "Provider malpractice COI",
    "provider_license": "Provider license copy", "provider_dea": "Provider DEA certificate", "provider_board": "Board certificate",
    "provider_cds": "Provider state CDS certificate", "provider_diploma": "Provider highest-degree diploma",
    "provider_roster": "Provider roster", "other": "Other document",
}
# Provider attestation / disclosure questions (same set as the legacy Jotform "Provider Questionnaire - Onboarding").
# Answered Yes/No per provider; any Yes needs an explanation. Keys are stable (stored in cred_providers.disclosures_json).
DISCLOSURES = [
    ("license_action", "Has your license, registration or certification to practice in your profession ever been voluntarily or "
     "involuntarily relinquished, denied, suspended, revoked, restricted, or have you ever been subject to a fine, reprimand, consent "
     "order, probation or any conditions or limitations by any state or professional licensing, registration or certification board?"),
    ("license_challenge", "Has there been any challenge to your licensure, registration or certification?"),
    ("privileges_action", "Have your clinical privileges or medical staff membership at any hospital or healthcare institution, voluntarily "
     "or involuntarily, ever been denied, suspended, revoked, restricted, denied renewal or subject to probationary or other disciplinary "
     "conditions (for reasons other than non-completion of medical records when quality of care was not adversely affected), or have "
     "proceedings toward any of those ends been instituted or recommended by any hospital or healthcare institution, medical staff or "
     "committee, or governing board?"),
    ("privileges_surrender", "Have you voluntarily or involuntarily surrendered, limited your privileges or not reapplied for privileges "
     "while under investigation?"),
    ("mco_termination", "Have you ever been terminated for cause or not renewed for cause from participation, or been subject to any "
     "disciplinary action, by any managed care organizations (including HMOs, PPOs, or provider organizations such as IPAs, PHOs)?"),
    ("training_discipline", "Were you ever placed on probation, disciplined, formally reprimanded, suspended or asked to resign during an "
     "internship, residency, fellowship, preceptorship or other clinical education program? If you are currently in a training program, "
     "have you been placed on probation, disciplined, formally reprimanded, suspended or asked to resign?"),
    ("training_withdrawal", "Have you ever, while under investigation or to avoid an investigation, voluntarily withdrawn or prematurely "
     "terminated your status as a student or employee in any internship, residency, fellowship, preceptorship, or other clinical "
     "education program?"),
    ("board_revoked", "Have any of your board certifications or eligibility ever been revoked?"),
    ("board_surrender", "Have you ever chosen not to re-certify or voluntarily surrendered your board certification(s) while under investigation?"),
    ("dea_cds_action", "Have your Federal DEA and/or State Controlled Dangerous Substances (CDS) certificate(s) or authorization(s) ever been "
     "challenged, denied, suspended, revoked, restricted, denied renewal, or voluntarily or involuntarily relinquished?"),
    ("medicare_medicaid_sanction", "Have you ever been disciplined, excluded from, debarred, suspended, reprimanded, sanctioned, censured, "
     "disqualified or otherwise restricted in regard to participation in the Medicare or Medicaid program, or in regard to other federal "
     "or state governmental health care plans or programs?"),
    ("under_investigation", "Are you currently the subject of an investigation by any hospital, licensing authority, DEA or CDS authorizing "
     "entities, education or training program, Medicare or Medicaid program, or any other private, federal or state health program or a "
     "defendant in any civil action that is reasonably related to your qualifications, competence, functions, or duties as a medical "
     "professional for alleged fraud, an act of violence, child abuse or a sexual offence or sexual misconduct?"),
    ("npdb_report", "To your knowledge, has information pertaining to you ever been reported to the National Practitioner Data Bank or "
     "Healthcare Integrity and Protection Data Bank?"),
    ("regulatory_sanction", "Have you ever received sanctions from or are you currently the subject of investigation by any regulatory "
     "agencies (e.g., CLIA, OSHA, etc.)?"),
    ("misconduct_10yr", "Have you ever been convicted of, pled guilty to, pled nolo contendere to, sanctioned, reprimanded, restricted, "
     "disciplined or resigned in exchange for no investigation or adverse action within the last ten years for sexual harassment or "
     "other illegal misconduct?"),
    ("military_action", "Are you currently being investigated or have you ever been sanctioned, reprimanded, or cautioned by a military "
     "hospital, facility, or agency, or voluntarily terminated or resigned while under investigation or in exchange for no investigation "
     "by a hospital or healthcare facility of any military agency?"),
    ("liability_cancelled", "Has your professional liability coverage ever been cancelled, restricted, declined or not renewed by the "
     "carrier based on your individual liability history?"),
    ("liability_surcharge", "Have you ever been assessed a surcharge, or rated in a high-risk class for your specialty, by your professional "
     "liability insurance carrier, based on your individual liability history?"),
    ("liability_actions", "Have you had any professional liability actions (pending, settled, arbitrated, mediated or litigated) within the "
     "past 10 years? If yes, provide information for each case."),
    ("felony", "Have you ever been convicted of, pled guilty to, or pled nolo contendere to any felony?"),
    ("misdemeanor_10yr", "In the past ten years have you been convicted of, pled guilty to, or pled nolo contendere to any misdemeanor "
     "(excluding minor traffic violations) or been found liable or responsible for any civil offense that is reasonably related to your "
     "qualifications, competence, functions, or duties as a medical professional, or for fraud, an act of violence, child abuse or a "
     "sexual offence or sexual misconduct?"),
    ("court_martial", "Have you ever been court-martialed for actions related to your duties as a medical professional?"),
    ("illegal_drugs", "Are you currently engaged in the illegal use of drugs? (\"Currently\" means sufficiently recent to justify a "
     "reasonable belief that the use of drugs may have an ongoing impact on one's ability to practice medicine. It is not limited to the "
     "day of, or within a matter of days or weeks before the date of application; rather, it has occurred recently enough to indicate "
     "the individual is actively engaged in such conduct. Illegal use of drugs refers to drugs whose possession or distribution is "
     "unlawful under the Controlled Substances Act, 21 U.S.C. 812.22. It does not include the use of a drug taken under supervision by a "
     "licensed health care professional, or other uses authorized by the Controlled Substances Act or other provision of Federal law. "
     "The term does include, however, the unlawful use of prescription controlled substances.)"),
    ("chemical_impairment", "Do you use any chemical substances that would in any way impair or limit your ability to practice medicine "
     "and perform the functions of your job with reasonable skill and safety?"),
    ("patient_risk", "Do you have any reason to believe that you would pose a risk to the safety or well being of your patients?"),
    ("essential_functions", "Are you unable to perform the essential functions of a practitioner in your area of practice even with "
     "reasonable accommodation?"),
]
DISCLOSURE_KEYS = [k for k, _ in DISCLOSURES]
US_NAMES = ("us", "usa", "united states", "united states of america", "u.s.", "u.s.a.")


def step_of(path: str) -> int:
    for p, s in STEP_OF_PREFIX:
        if path.startswith(p):
            return s
    return 0


def is_na(v: Any) -> bool:
    return isinstance(v, str) and bool(NA_RE.match(v))


def npi_valid(npi: str) -> bool:
    if not re.fullmatch(r"\d{10}", npi or "") or npi[0] not in "12":
        return False
    total = 0
    for i, ch in enumerate(reversed("80840" + npi[:9])):
        d = int(ch)
        if i % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return (10 - total % 10) % 10 == int(npi[9])


def norm_npi(v: Any) -> str:
    s = str(v or "").strip()
    return "N/A" if is_na(s) else re.sub(r"\D", "", s)[:10] if re.fullmatch(r"[\d\s-]*", s) else s[:20]


def tin_valid(d: str) -> bool:
    return bool(re.fullmatch(r"\d{9}", d)) and len(set(d)) > 1


def ssn_valid(d: str) -> bool:
    if not re.fullmatch(r"\d{9}", d):
        return False
    area, grp, ser = d[:3], d[3:5], d[5:]
    return area not in ("000", "666") and not area.startswith("9") and grp != "00" and ser != "0000"


def routing_valid(d: str) -> bool:
    if not re.fullmatch(r"\d{9}", d) or len(set(d)) == 1:
        return False
    w = [3, 7, 1] * 3
    return sum(int(c) * k for c, k in zip(d, w)) % 10 == 0


def account_valid(d: str) -> bool:
    return bool(re.fullmatch(r"\d{4,17}", d))


def dob_valid(v: str, today: dt.date) -> bool:
    try:
        d = dt.date.fromisoformat(v)
    except ValueError:
        return False
    age = (today - d).days / 365.25
    return 18 <= age <= 100


def norm_phone(v: Any) -> str:
    s = str(v or "").strip()
    d = re.sub(r"\D", "", s)
    if len(d) == 11 and d.startswith("1"):
        d = d[1:]
    return f"({d[:3]}) {d[3:6]}-{d[6:]}" if len(d) == 10 else s[:30]


def phone_valid(v: str) -> bool:
    return bool(re.fullmatch(r"\(\d{3}\) \d{3}-\d{4}", v or "")) and v[1] not in "01"


def date_ok(v: str) -> bool:
    try:
        dt.date.fromisoformat(v)
        return True
    except (ValueError, TypeError):
        return False


def location_n(count: str) -> int:
    return {"1": 1, "2": 2, "3": 3, "4": 4, "5+": 4}.get(count or "", 1)



def _is_na(v: str) -> bool:
    return bool(re.match(r"^\s*(n/?a|not applicable|does not apply|none)\s*$", str(v or ""), re.I))


def _split_plans(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"[\n,;]+", str(text or "")) if p.strip() and not _is_na(p)]


def enrollment_names_on_file(answers: dict, known: list | None = None) -> list[str]:
    """Plan names already on file from payer in-network flags, provider answers (incl. Jotform), RCM text, or Stedi/provider-status."""
    seen, names = set(), []

    def add(n):
        t = str(n or "").strip()
        k = t.lower()
        if t and not _is_na(t) and k not in seen:
            seen.add(k)
            names.append(t)

    sel = ((answers or {}).get("payers") or {}).get("selected") or {}
    if isinstance(sel, dict):
        for p in sel.values():
            if isinstance(p, dict) and p.get("in_network") == "yes":
                add(p.get("name"))
    for pr in ((answers or {}).get("providers") or {}).get("list") or []:
        if isinstance(pr, dict):
            for n in _split_plans(pr.get("existing_enrollments")):
                add(n)
    rcm = (((answers or {}).get("rcm") or {}).get("payers") or {}).get("in_network_text")
    for n in _split_plans(rcm):
        add(n)
    for x in known or []:
        add(x if isinstance(x, str) else (x or {}).get("name") if isinstance(x, dict) else None)
    return names


def validate(a: dict, uploads: dict[str, int], secure: set[str], today: dt.date) -> dict[str, str]:
    """Returns {path: message} for every missing or malformed answer. Empty dict = ready to submit."""
    e: dict[str, str] = {}
    co, si, bu, ow = (a.get(k) or {} for k in ("contact", "situation", "business", "owners"))
    sg, om, pr, cv, bk = (a.get(k) or {} for k in ("signer", "office_manager", "practice", "coverage", "banking"))
    pv, py = a.get("providers") or {}, a.get("payers") or {}
    locs = a.get("locations") or []
    REQ = "This answer is required (enter N/A if it doesn't apply)."

    def req(path: str, val: Any, msg: str = REQ) -> bool:
        if val is None or (isinstance(val, str) and not val.strip()):
            e[path] = msg
            return False
        return True

    def choice(path: str, val: Any, key: str | None = None) -> None:
        if req(path, val, "Please choose an option."):
            if val not in CHOICES[key or path]:
                e[path] = "Please choose one of the listed options."

    def email(path: str, val: Any) -> None:
        if req(path, val, "Enter an email address.") and not EMAIL_RE.match(val.strip()):
            e[path] = "That email address doesn't look right."

    def phone(path: str, val: Any, required: bool = True) -> None:
        v = str(val or "")
        if not v.strip():
            if required:
                e[path] = "Enter a phone number."
            return
        if not is_na(v) and not phone_valid(norm_phone(v)):
            e[path] = "Enter a 10-digit US phone number, like (555) 123-4567."

    def date(path: str, val: Any, required: bool = True, msg: str = "Enter a date.") -> None:
        v = str(val or "")
        if not v:
            if required:
                e[path] = msg
            return
        if not date_ok(v):
            e[path] = "Enter a valid date."

    def npi(path: str, val: Any) -> None:
        v = str(val or "").strip()
        if not v:
            e[path] = "Enter the 10-digit NPI."
        elif not npi_valid(v):
            e[path] = "That NPI doesn't pass the NPI check-digit test. Please double-check the 10 digits."

    def addr(prefix: str, d: dict, zip_required: bool = True) -> None:
        req(prefix + ".street1", d.get("street1"), "Enter the street address.")
        req(prefix + ".city", d.get("city"), "Enter the city.")
        st = d.get("state") or ""
        if req(prefix + ".state", st, "Choose the state.") and st not in STATES:
            e[prefix + ".state"] = "Choose the state."
        z = str(d.get("zip") or "")
        if zip_required and req(prefix + ".zip", z, "Enter the ZIP code.") and not re.fullmatch(r"\d{5}(-\d{4})?", z):
            e[prefix + ".zip"] = "ZIP should be 5 digits (or ZIP+4)."

    def up(kind: str, msg: str) -> None:
        if not uploads.get(kind):
            e["uploads." + kind] = msg

    # ---- 1 About you
    req("contact.name", co.get("name"), "Who should we contact for information?")
    email("contact.email", co.get("email"))
    phone("contact.phone", co.get("phone"))
    choice("situation.kind", si.get("kind"))
    if si.get("kind") == "other":
        req("situation.other", si.get("other"), "Tell us a bit about your situation.")
    choice("situation.medicare", si.get("medicare"))
    choice("situation.medicaid", si.get("medicaid"))
    choice("situation.california", si.get("california"))
    choice("situation.ein_registered", si.get("ein_registered"))

    # ---- 2 Business
    req("business.legal_name", bu.get("legal_name"), "Enter the legal business name exactly as it appears on your IRS letter.")
    if si.get("ein_registered") == "Y":
        if "business.tin" not in secure:
            e["business.tin"] = "Enter your 9-digit TIN / EIN."
        up("ein_letter", "Upload your IRS EIN letter (CP575 or 147C).")
    choice("business.entity_type", bu.get("entity_type"))
    choice("business.dba_yn", bu.get("dba_yn"))
    if bu.get("dba_yn") == "Y":
        req("business.dba_name", bu.get("dba_name"), "Enter the DBA name.")
        up("dba_proof", "Upload proof of your DBA (assumed-name certificate or state filing).")
    choice("business.license", bu.get("license"))
    if bu.get("license") == "Y":
        req("business.license_number", bu.get("license_number"), "Enter the license number.")
        up("business_license", "Upload a copy of your business license.")
    req("business.specialty", bu.get("specialty"), "Enter the specialty of the practice.")
    date("business.opening_date", bu.get("opening_date"), msg="Enter the date your practice opened (or will open).")
    choice("business.npi_status", bu.get("npi_status"))
    if bu.get("npi_status") == "have":
        npi("business.type2_npi", bu.get("type2_npi"))
        validate_group(e, a, bu.get("type2_npi"))
    req("business.ehr", bu.get("ehr"), "Which EMR/EHR do you use? (enter N/A if none yet)")
    req("business.billing_agency", bu.get("billing_agency"), "Who does your billing? (enter N/A if none yet)")

    # ---- 3 Owners & officials
    choice("owners.count", ow.get("count"))
    n_own = int(ow.get("count") or 0) if (ow.get("count") or "").isdigit() else 0
    owners = (ow.get("list") or [])[:n_own]
    tot = 0.0
    for i in range(n_own):
        o = owners[i] if i < len(owners) and isinstance(owners[i], dict) else {}
        p = f"owners.list.{i}"
        uid = o.get("uid") or ""
        req(p + ".name", o.get("name"), "Enter the owner's full legal name.")
        pct = str(o.get("pct") or "").strip().rstrip("%")
        if req(p + ".pct", pct, "Enter the percentage owned."):
            try:
                v = float(pct)
                if not 0 < v <= 100:
                    raise ValueError
                tot += v
            except ValueError:
                e[p + ".pct"] = "Enter a number between 1 and 100."
        if f"owners.{uid}.dob" not in secure:
            e[p + ".dob"] = "Enter the owner's date of birth."
        if f"owners.{uid}.ssn" not in secure:
            e[p + ".ssn"] = "Enter the owner's SSN (stored encrypted)."
        req(p + ".birth_city", o.get("birth_city"), "Enter the city of birth.")
        req(p + ".birth_country", o.get("birth_country"), "Enter the country of birth.")
        if (o.get("birth_country") or "").strip().lower() in US_NAMES:
            req(p + ".birth_state", o.get("birth_state"), "Enter the state of birth.")
        if f"owners.{uid}.home_street" not in secure:
            e[p + ".home_street"] = "Enter the owner's home street address (stored encrypted)."
        req(p + ".home_city", o.get("home_city"), "Enter the city.")
        if req(p + ".home_state", o.get("home_state"), "Choose the state.") and o.get("home_state") not in STATES:
            e[p + ".home_state"] = "Choose the state."
        if req(p + ".home_zip", o.get("home_zip"), "Enter the ZIP code.") and not re.fullmatch(r"\d{5}(-\d{4})?", str(o.get("home_zip"))):
            e[p + ".home_zip"] = "ZIP should be 5 digits."
    if n_own and not any(k.startswith("owners.list.") and k.endswith(".pct") for k in e) and abs(tot - 100) > 0.5:
        e["owners.total_pct"] = f"Ownership adds up to {tot:g}%. It should total 100%."
    mode = sg.get("mode") or ""
    if req("signer.mode", mode, "Choose who can sign to add providers to your group contracts.") and mode == "other":
        req("signer.name", sg.get("name"), "Enter the authorized official's name.")
        req("signer.title", sg.get("title"), "Enter their title.")
        email("signer.email", sg.get("email"))
        phone("signer.phone", sg.get("phone"))
    elif mode and mode != "other" and not (mode.isdigit() and int(mode) < n_own):
        e["signer.mode"] = "Choose who can sign to add providers to your group contracts."
    req("office_manager.name", om.get("name"), "Enter the office manager (or N/A).")
    if not is_na(om.get("name") or ""):
        email("office_manager.email", om.get("email"))
        phone("office_manager.phone", om.get("phone"))

    # ---- 4 Practice & locations
    phone("practice.phone", pr.get("phone"))
    phone("practice.fax", pr.get("fax"))
    email("practice.email", pr.get("email"))
    req("practice.website", pr.get("website"), "Enter your website (or N/A). Payers list it in their directories.")
    choice("practice.location_count", pr.get("location_count"))
    n_loc = location_n(pr.get("location_count"))
    for i in range(n_loc):
        l = locs[i] if i < len(locs) and isinstance(locs[i], dict) else {}
        p = f"locations.{i}"
        addr(p, l)
        req(p + ".county", l.get("county"), "Enter the county.")
        if i:
            phone(p + ".phone", l.get("phone"))
        if not uploads.get(f"lease:{i}"):
            e[f"uploads.lease:{i}"] = "Upload your lease or other proof of this practice location."
        date(p + ".lease_start", l.get("lease_start"), msg="Enter the lease (or occupancy) start date.")
        if l.get("lease_end") and not date_ok(l["lease_end"]):
            e[p + ".lease_end"] = "Enter a valid date."
    if pr.get("location_count") == "5+":
        up("address_file", "Upload a list of all practice locations (address, county, phone).")
    hours = pr.get("hours") or {}
    if not any(not (hours.get(d) or {}).get("closed") for d in DAYS):
        e["practice.hours"] = "Enter your office hours for at least one day."
    for d in DAYS:
        h = hours.get(d) or {}
        if h.get("closed"):
            continue
        if not h.get("open") or not h.get("close"):
            e[f"practice.hours.{d}"] = f"Enter open and close times for {DAY_NAMES[d]}, or mark it closed."
        elif h["open"] >= h["close"]:
            e[f"practice.hours.{d}"] = f"{DAY_NAMES[d]}: closing time should be after opening time."
    if n_loc > 1:
        choice("practice.hours_same_all", pr.get("hours_same_all"))
        if pr.get("hours_same_all") == "N":
            req("practice.hours_notes", pr.get("hours_notes"), "Describe the hours at your other locations.")
    req("practice.patient_limits", pr.get("patient_limits"), "Enter any patient limitations, like ages 18+ (or N/A).")
    choice("practice.mailing_same", pr.get("mailing_same"))
    if pr.get("mailing_same") == "N":
        addr("practice.mailing", pr.get("mailing") or {})
    choice("practice.remit_mode", pr.get("remit_mode"))
    if pr.get("remit_mode") == "other":
        addr("practice.remit", pr.get("remit") or {})
    up("w9", "Upload a signed and dated W-9 that lists your payment (remittance) address.")

    # ---- 5 Coverage & banking
    choice("coverage.clia", cv.get("clia"))
    if cv.get("clia") == "Y":
        if req("coverage.clia_number", cv.get("clia_number"), "Enter the 10-character CLIA number.") and \
                not re.fullmatch(r"\d{2}D\d{7}", str(cv.get("clia_number")).strip().upper()):
            e["coverage.clia_number"] = "CLIA numbers look like 12D3456789."
        up("clia_cert", "Upload your CLIA certificate.")
    for k, name in (("gl", "general liability"), ("wc", "workers' compensation")):
        choice(f"coverage.{k}", cv.get(k))
        if cv.get(k) == "Y":
            req(f"coverage.{k}_carrier", cv.get(f"{k}_carrier"), "Enter the insurance carrier.")
            req(f"coverage.{k}_policy", cv.get(f"{k}_policy"), "Enter the policy number.")
            date(f"coverage.{k}_exp", cv.get(f"{k}_exp"), msg="Enter the policy expiration date.")
            up(f"{k}_coi", f"Upload your {name} certificate of insurance (a quote with a future effective date is OK).")
    choice("banking.doc_type", bk.get("doc_type"))
    up("eft_doc", "Upload your bank letter or voided check for direct deposit.")
    req("banking.bank_name", bk.get("bank_name"), "Enter the bank name.")
    req("banking.account_name", bk.get("account_name"), "Enter the name on the bank account.")
    if bk.get("account_name") and bu.get("legal_name") and _canon(bk["account_name"]) != _canon(bu["legal_name"]):
        e["banking.account_name"] = ("The name on the account must exactly match your legal business name on the IRS letter "
                                     f"(\u201c{bu['legal_name'].strip()}\u201d). Payers reject EFT set-up when they differ.")
    choice("banking.account_type", bk.get("account_type"))
    if "banking.routing" not in secure:
        e["banking.routing"] = "Enter the 9-digit routing (ABA) number."
    if "banking.account" not in secure:
        e["banking.account"] = "Enter the account number."

    # ---- 6 Providers
    rows = [r for r in (pv.get("list") or []) if isinstance(r, dict)]
    if not rows:
        e["providers.list"] = "Add at least one provider."
    for i, r in enumerate(rows[:MAX_PROVIDERS]):
        p, uid = f"providers.list.{i}", r.get("uid") or ""
        req(p + ".first", r.get("first"), "First name.")
        req(p + ".last", r.get("last"), "Last name.")
        req(p + ".credentials", r.get("credentials"), "Degree / credentials, like MD or LCSW.")
        npi(p + ".npi", r.get("npi"))
        validate_provider(e, a, i, r.get("npi"))
        req(p + ".specialty", r.get("specialty"), "Specialty.")
        email(p + ".email", r.get("email"))
        if f"providers.{uid}.dob" not in secure:
            e[p + ".dob"] = "Date of birth (stored encrypted)."
        if f"providers.{uid}.ssn" not in secure:
            e[p + ".ssn"] = "SSN (stored encrypted)."
        date(p + ".start_date", r.get("start_date"), msg="Start date with your group.")
        lic = [x for x in (r.get("licenses") or []) if isinstance(x, dict)]
        if not lic:
            e[p + ".licenses"] = "Add at least one state license."
        for j, x in enumerate(lic):
            lp = f"{p}.licenses.{j}"
            if req(lp + ".state", x.get("state"), "State.") and x.get("state") not in STATES:
                e[lp + ".state"] = "State."
            req(lp + ".number", x.get("number"), "License number.")
            date(lp + ".exp", x.get("exp"), msg="Expiration date.")
        choice(p + ".dea_yn", r.get("dea_yn"), "provider.dea_yn")
        if r.get("dea_yn") == "Y":
            if req(p + ".dea_number", r.get("dea_number"), "DEA number.") and not re.fullmatch(r"[A-Za-z]{2}\d{7}", str(r.get("dea_number")).strip()):
                e[p + ".dea_number"] = "DEA numbers are 2 letters and 7 digits."
            date(p + ".dea_exp", r.get("dea_exp"), msg="DEA expiration date.")
        choice(p + ".board", r.get("board"), "provider.board")
        if r.get("board") == "Y":
            req(p + ".board_name", r.get("board_name"), "Certifying board.")
        choice(p + ".caqh_status", r.get("caqh_status"), "provider.caqh_status")
        if r.get("caqh_status") in ("active", "needs_update"):
            if req(p + ".caqh_id", r.get("caqh_id"), "CAQH ProView ID.") and not re.fullmatch(r"\d{5,9}", str(r.get("caqh_id")).strip()):
                e[p + ".caqh_id"] = "CAQH IDs are 5 to 9 digits."
            choice(p + ".caqh_access", r.get("caqh_access"), "provider.caqh_access")
            if r.get("caqh_access") == "N":
                req(p + ".caqh_login_holder", r.get("caqh_login_holder"), "Who holds the CAQH login?")
        choice(p + ".pecos_access", r.get("pecos_access"), "provider.pecos_access")
        # Jotform parity: personal details, locations, CDS, covering/supervising physician, document uploads, attestation
        choice(p + ".gender", r.get("gender"), "provider.gender")
        req(p + ".birth_city", r.get("birth_city"), "City of birth.")
        req(p + ".birth_country", r.get("birth_country"), "Country of birth.")
        if (r.get("birth_country") or "").strip().lower() in US_NAMES:
            req(p + ".birth_state", r.get("birth_state"), "State of birth.")
        if f"providers.{uid}.home_street" not in secure:
            e[p + ".home_street"] = "Home street address (stored encrypted)."
        req(p + ".home_city", r.get("home_city"), "City.")
        if req(p + ".home_state", r.get("home_state"), "State.") and r.get("home_state") not in STATES:
            e[p + ".home_state"] = "State."
        if req(p + ".home_zip", r.get("home_zip"), "ZIP code.") and not re.fullmatch(r"\d{5}(-\d{4})?", str(r.get("home_zip"))):
            e[p + ".home_zip"] = "ZIP should be 5 digits."
        choice(p + ".practice_locations", r.get("practice_locations"), "provider.locations")
        if r.get("practice_locations") == "loc_some":
            req(p + ".practice_locations_detail", r.get("practice_locations_detail"), "Which locations will this provider see patients at?")
        if not uploads.get(f"provider_license:{uid}"):
            e[f"uploads.provider_license:{uid}"] = "Upload the professional license (or license verification report)."
        if r.get("dea_yn") == "Y" and not uploads.get(f"provider_dea:{uid}"):
            e[f"uploads.provider_dea:{uid}"] = "Upload the DEA certificate."
        if r.get("board") == "Y" and not uploads.get(f"provider_board:{uid}"):
            e[f"uploads.provider_board:{uid}"] = "Upload the board certification."
        choice(p + ".cds_yn", r.get("cds_yn"), "provider.cds_yn")
        if r.get("cds_yn") == "Y":
            req(p + ".cds_number", r.get("cds_number"), "CDS number.")
            if req(p + ".cds_state", r.get("cds_state"), "CDS state.") and r.get("cds_state") not in STATES:
                e[p + ".cds_state"] = "CDS state."
            date(p + ".cds_exp", r.get("cds_exp"), msg="CDS expiration date.")
            if not uploads.get(f"provider_cds:{uid}"):
                e[f"uploads.provider_cds:{uid}"] = "Upload the state CDS certificate."
        choice(p + ".covering_yn", r.get("covering_yn"), "provider.covering_yn")
        if r.get("covering_yn") == "Y":
            req(p + ".covering_name", r.get("covering_name"), "Covering physician's name.")
        choice(p + ".midlevel", r.get("midlevel"), "provider.midlevel")
        if not uploads.get(f"provider_diploma:{uid}"):
            e[f"uploads.provider_diploma:{uid}"] = "Upload the highest-degree diploma."
        dis = r.get("disclosures") if isinstance(r.get("disclosures"), dict) else {}
        for k in DISCLOSURE_KEYS:
            choice(f"{p}.disclosures.{k}", dis.get(k), "provider.disclosure")
        if any(dis.get(k) == "Y" for k in DISCLOSURE_KEYS):
            req(p + ".disclosure_explain", r.get("disclosure_explain"), "Please explain each question answered Yes.")
        req(p + ".mal_carrier", r.get("mal_carrier"), "Malpractice carrier (or N/A if covered under the group).")
        if not is_na(r.get("mal_carrier") or ""):
            date(p + ".mal_exp", r.get("mal_exp"), msg="Malpractice expiration date.")
        if not uploads.get(f"provider_coi:{uid}"):
            e[f"uploads.provider_coi:{uid}"] = "Upload the malpractice certificate of insurance (COI)."
        if not uploads.get(f"provider_cv:{uid}"):
            e[f"uploads.provider_cv:{uid}"] = "Upload a CV with employment and education dates as MM/YY - MM/YY."
        req(p + ".education", r.get("education"), "Professional school, degree and graduation year.")
        req(p + ".gaps", r.get("gaps"), "Explain any gap over 6 months in the last 5 years (or N/A).")
    if len(rows) > MAX_PROVIDERS or pv.get("roster"):
        up("provider_roster", "Upload your provider roster spreadsheet.")

    # ---- 7 Payers
    sel = (py.get("selected") or {}) if isinstance(py.get("selected"), dict) else {}
    other = (py.get("other") or "").strip()
    if py.get("mode") not in ("know", "analyze") and not sel and (not other or is_na(other)):
        e["payers.mode"] = "Choose whether you know which payers you want, or want us to analyze the top payers for your area."
    if py.get("mode") == "analyze" and not sel and not (isinstance(py.get("recommendation"), dict) and py["recommendation"].get("results")):
        e["payers.recommendation"] = "Click Make Recommendations, or switch to picking the payers yourself."
    if not sel and (not other or is_na(other)):
        e["payers.selected"] = "Pick the insurance plans you want to be enrolled with (or list them under Other)."
    for k, p in sel.items():
        if isinstance(p, dict) and p.get("in_network") not in CHOICES["payer.in_network"]:
            e[f"payers.in_network.{k}"] = f"Already in network with {p.get('name') or 'this plan'}? Choose Yes, No or Not sure."
    return e


def _canon(s: str) -> str:
    """Exact-match check that ignores only case, periods, commas and extra spaces."""
    return re.sub(r"\s+", " ", re.sub(r"[.,]", "", s or "")).strip().lower()
