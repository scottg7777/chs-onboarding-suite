"""XLSX/CSV builders for Credentialing Kickoff.

Sensitive values (TIN, SSNs, DOBs, owner home street, bank routing/account numbers) are ONLY ever written as their
masks (last 4); exports never decrypt anything. No password field exists anywhere.
"""
from __future__ import annotations

import datetime as dt
import io

from openpyxl import Workbook
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from .validation import DAY_NAMES, DAYS, DISCLOSURE_KEYS, LABELS, UPLOAD_LABELS

NAVY, TEAL, RED = "0B1F1A", "0A7064", "B42318"
HFILL = PatternFill("solid", fgColor=NAVY)
HFONT = Font(bold=True, color="FFFFFF")
THIN = Side(style="thin", color="DFE5EC")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
STATUSES = ["Not Started", "In Progress", "Blocked", "Complete", "N/A"]
ENR_STATUSES = ["Not Started", "Submitted", "In Process", "Approved", "Denied", "Closed", "N/A"]


def L(v):
    return LABELS.get(v, v or "")


def _matched_selected(a: dict, records: list | None = None) -> str:
    from . import matched_records as mrec
    sel = a.get("matched_records_selected")
    return mrec.format_selected(sel, records)


def _locations_selected(a: dict, locations: list | None = None) -> str:
    from . import matched_records as mrec
    return mrec.format_locations_selected(a.get("practice_locations_selected"), a.get("practice_locations_other") or "", locations)


def _d(iso: str | None) -> dt.date | None:
    try:
        return dt.date.fromisoformat(iso[:10]) if iso else None
    except ValueError:
        return None


def _title(ws, text, sub=""):
    ws["A1"] = text
    ws["A1"].font = Font(bold=True, size=15, color=NAVY)
    ws["A2"] = sub
    ws["A2"].font = Font(italic=True, color="5F6B7A")


def _header(ws, row, cols, widths):
    for i, (c, w) in enumerate(zip(cols, widths), 1):
        cell = ws.cell(row=row, column=i, value=c)
        cell.fill, cell.font, cell.border = HFILL, HFONT, BORDER
        cell.alignment = Alignment(wrap_text=True, vertical="center")
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = ws.cell(row=row + 1, column=1)


def _rows(ws, start, rows, wrap=(), dates=()):
    for i, vals in enumerate(rows, start):
        for j, v in enumerate(vals, 1):
            c = ws.cell(row=i, column=j, value=v)
            c.border = BORDER
            c.alignment = Alignment(wrap_text=j in wrap, vertical="top")
            if j in dates:
                c.number_format = "mm-dd-yyyy"
    return start + len(rows) - 1


def _status_format(ws, first, last, col, ncols, values):
    if last < first:
        return
    dv = DataValidation(type="list", formula1='"' + ",".join(values) + '"', allow_blank=False)
    ws.add_data_validation(dv)
    dv.add(f"{col}{first}:{col}{last}")
    rng = f"A{first}:{get_column_letter(ncols)}{last}"
    for val, color in (("Complete", "E3F4EA"), ("Approved", "E3F4EA"), ("Blocked", "FDECEC"), ("Denied", "FDECEC"),
                       ("In Progress", "FFF6E0"), ("Submitted", "FFF6E0"), ("In Process", "FFF6E0")):
        if val in values:
            ws.conditional_formatting.add(rng, FormulaRule(formula=[f'${col}{first}="{val}"'], fill=PatternFill("solid", fgColor=color)))
    ws.auto_filter.ref = f"A{first - 1}:{get_column_letter(ncols)}{last}"


def _save(wb) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _practice(r: dict) -> str:
    return r["legal_name"] or r["invited_practice"] or f"Submission {r['id']}"


def _tasks_sheet(ws, b: dict):
    r, tasks = b["row"], b["tasks"]
    od, eff = _d(r["opening_date"]), _d(r["earliest_all_effective"])
    _title(ws, f"Credentialing Implementation Task List - {_practice(r)}",
           "Generated from the Credentialing Kickoff form (kickoff CR-01, M4 Credentialing Project in Progress -> M7 Credentialing "
           "Maintenance Active). Durations are business days (Mon-Fri, US federal holidays skipped).")
    if r["opening_risk"]:
        ws["A3"] = (f"OPENING-DATE RISK: practice opens {od:%m-%d-%Y}" if od else "OPENING-DATE RISK") + \
            (f"; all enrollments expected effective by {eff:%m-%d-%Y}." if eff else ".")
        ws["A3"].font = Font(bold=True, color=RED)
    else:
        ws["A3"] = f"Expected all enrollments effective by {eff:%m-%d-%Y} (dependency chain)." if eff else ""
        ws["A3"].font = Font(bold=True, color=TEAL)
    done = sum(1 for t in tasks if t["status"] in ("Complete", "N/A"))
    ws["A4"] = f"{done}/{len(tasks)} tasks Complete or N/A."
    cols = ["Task ID", "Phase", "Milestone", "Task", "Owner (role)", "Named owner", "Depends on", "Duration (BD)", "Start", "Due",
            "Status", "Kickoff ref", "Checklist key", "Rule (why this task exists)", "Notes"]
    hr = 6
    _header(ws, hr, cols, [11, 15, 20, 66, 22, 16, 22, 9, 12, 12, 13, 10, 22, 34, 50])
    last = _rows(ws, hr + 1, [[t["task_code"], t["phase"], t["milestone"], t["title"], t["owner_role"], t["named_owner"] or "",
                               t["depends_on"] or "", t["duration_bd"], _d(t["start_date"]), _d(t["due_date"]), t["status"],
                               t["kickoff_ref"] or "", t["checklist_key"] or "", t["rule"] or "", t["notes"] or ""] for t in tasks],
                 wrap=(4, 14, 15), dates=(9, 10))
    for i, t in enumerate(tasks, hr + 1):
        if t["task_code"] == "CRED-00":
            for j in range(1, len(cols) + 1):
                ws.cell(row=i, column=j).font = Font(bold=True, color=RED)
    _status_format(ws, hr + 1, last, "K", len(cols), STATUSES)


def _disc(d: dict, nq: int) -> str:
    yes = [k.replace("_", " ") for k in DISCLOSURE_KEYS if d.get(k) == "Y"]
    done = sum(1 for k in DISCLOSURE_KEYS if d.get(k))
    if done < nq:
        return f"{done}/{nq} answered" + (f"; Yes: {', '.join(yes)}" if yes else "")
    return f"Yes: {', '.join(yes)}" if yes else f"All {nq} No"


def _info_sheet(ws, b: dict):
    inf = b["info_needed"]
    _title(ws, "Info still needed", "Auto-built from the form (Onboarding Notes). Group items first, then each provider.")
    _header(ws, 4, ["For", "Item", "What is needed"], [30, 34, 90])
    rows = [["Group", i["path"], i["message"]] for i in inf["group"]]
    for p in inf["providers"]:
        rows += [[p["name"], i["path"], i["message"]] for i in p["items"]]
    if not rows:
        rows = [["-", "-", "Nothing outstanding on the form."]]
    last = _rows(ws, 5, rows, wrap=(3,))
    r = last + 2
    ws.cell(row=r, column=1, value="CAQH note to the Account Manager").font = Font(bold=True, color=NAVY)
    for k, line in enumerate(inf["caqh_note_to_am"] or ["No CAQH follow-up needed."], r + 1):
        ws.cell(row=k, column=1, value=line)
    if inf.get("count_note"):
        ws.cell(row=r + 2 + len(inf["caqh_note_to_am"] or [1]), column=1, value=inf["count_note"]).font = Font(bold=True, color=RED)


def _enroll_sheet(ws, b: dict):
    en = b["enrollments"]
    _title(ws, "Enrollment matrix (payer x enrollee)", "One row per group or provider enrollment. Update status, dates and payer IDs as they come in.")
    cols = ["Payer", "Program", "Enrollee", "Type", "Status", "Submitted", "Last follow-up", "Effective date", "Payer provider ID", "Notes"]
    _header(ws, 4, cols, [36, 14, 32, 16, 13, 12, 13, 13, 18, 40])
    last = _rows(ws, 5, [[e["payer_name"], L(e["program"]) or e["program"], e["enrollee_name"] or e["enrollee"], e["kind"] or "",
                          e["status"], _d(e["submitted_date"]), _d(e["last_follow_up"]), _d(e["effective_date"]),
                          e["payer_provider_id"] or "", e["notes"] or ""] for e in en], wrap=(10,), dates=(6, 7, 8))
    _status_format(ws, 5, last, "E", len(cols), ENR_STATUSES)


def _maint_sheet(ws, b: dict):
    a = b["answers"]
    _title(ws, "M7 maintenance calendar (expirables)", "CAQH re-attestation every 120 days; Medicare revalidation every 5 years; plus these dates.")
    _header(ws, 4, ["Expires", "Item", "Who"], [13, 40, 36])
    rows = []
    for i, p in enumerate(a["providers"]["list"]):
        n = " ".join(x for x in (p.get("first"), p.get("last")) if x) or f"Provider {i + 1}"
        for x in p.get("licenses") or []:
            if x.get("exp"):
                rows.append([_d(x["exp"]), f"{x.get('state', '')} license {x.get('type') or ''}".strip(), n])
        for k, lab in (("dea_exp", "DEA registration"), ("cds_exp", "State CDS registration"), ("board_exp", "Board certification"),
                       ("mal_exp", "Malpractice COI")):
            if p.get(k):
                rows.append([_d(p[k]), lab, n])
    cv, bu = a["coverage"], a["business"]
    for k, lab in (("gl_exp", "General liability COI"), ("wc_exp", "Workers' comp COI")):
        if cv.get(k):
            rows.append([_d(cv[k]), lab, "Group"])
    if bu.get("license_exp"):
        rows.append([_d(bu["license_exp"]), "Business license", "Group"])
    for l in a["locations"]:
        if l.get("lease_end"):
            rows.append([_d(l["lease_end"]), f"Lease ends ({l.get('street1') or 'location'})", "Group"])
    rows.sort(key=lambda x: x[0] or dt.date.max)
    _rows(ws, 5, rows or [[None, "No expiration dates on the form", ""]], dates=(1,))


def _owners_sheet(ws, tasks):
    _title(ws, "Task count by owner role")
    _header(ws, 4, ["Owner role", "Tasks", "Open"], [28, 10, 10])
    roles: dict[str, list[int]] = {}
    for t in tasks:
        x = roles.setdefault(t["owner_role"], [0, 0])
        x[0] += 1
        x[1] += t["status"] not in ("Complete", "N/A")
    _rows(ws, 5, [[k, n, op] for k, (n, op) in sorted(roles.items())])


def tasks_xlsx(b: dict) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Cred Tasks"
    _tasks_sheet(ws, b)
    _info_sheet(wb.create_sheet("Info still needed"), b)
    _enroll_sheet(wb.create_sheet("Enrollment matrix"), b)
    _maint_sheet(wb.create_sheet("Maintenance calendar"), b)
    _owners_sheet(wb.create_sheet("Owners"), b["tasks"])
    return _save(wb)


def _kv(ws, start, pairs):
    for i, (k, v) in enumerate(pairs, start):
        ws.cell(row=i, column=1, value=k).font = Font(bold=True)
        c = ws.cell(row=i, column=2, value=v)
        c.alignment = Alignment(wrap_text=True, vertical="top")
    return start + len(pairs)


def submission_xlsx(b: dict) -> bytes:
    r, a, m = b["row"], b["answers"], b["masks"]
    wb = Workbook()
    ws = wb.active
    ws.title = "Group"
    _title(ws, f"Credentialing Kickoff - {_practice(r)}", "Sensitive values are masked (last 4). Reveal is admin-only in the app and audit-logged.")
    ws.column_dimensions["A"].width, ws.column_dimensions["B"].width = 38, 80
    co, si, bu, pr, cv, bk, sg, om = (a[k] for k in ("contact", "situation", "business", "practice", "coverage", "banking", "signer", "office_manager"))
    addr = lambda d: ", ".join(x for x in (d.get("street1"), d.get("street2"), d.get("city"), d.get("state"), d.get("zip")) if x)
    pairs = [("Status", r["status"]), ("Submitted", r["submitted_at"] or ""), ("Edits after submit", r["edit_count"]),
             ("Contact", f"{co['name']} | {co['email']} | {co['phone']}"), ("Situation", L(si["kind"]) + (f" - {si['other']}" if si.get("other") else "")),
             ("Enroll Medicare / Medicaid", f"{L(si['medicare'])} / {L(si['medicaid'])}"), ("Any location in California", L(si["california"])),
             ("Registered with IRS (EIN)", L(si["ein_registered"])), ("Legal name (as on IRS letter)", bu["legal_name"]),
             ("TIN / EIN", m.get("business.tin", "")), ("Entity type", L(bu["entity_type"])), ("DBA", bu["dba_name"] if bu["dba_yn"] == "Y" else L(bu["dba_yn"])),
             ("Business license", f"{L(bu['license'])} {bu['license_number']} {bu['license_state']} exp {bu['license_exp']}".strip()),
             ("Specialty", bu["specialty"]), ("Opening date", bu["opening_date"]),
             ("Group NPI (Type 2)", bu["type2_npi"] if bu["npi_status"] == "have" else L(bu["npi_status"])),
             ("Matched public records selected", _matched_selected(a, b.get("matched_records"))),
             ("Practice locations confirmed", _locations_selected(a, b.get("matched_locations"))),
             ("EHR", bu["ehr"]),
             ("Billing", bu["billing_agency"]),
             ("Authorized signer", (f"Owner {int(sg['mode']) + 1}" if (sg.get("mode") or "").isdigit() else f"{sg['name']}, {sg['title']} | {sg['email']} | {sg['phone']}")),
             ("Office manager", f"{om['name']} | {om['email']} | {om['phone']}"),
             ("Practice phone / fax / email", f"{pr['phone']} / {pr['fax']} / {pr['email']}"), ("Website", pr["website"]),
             ("Patient limitations", pr["patient_limits"]), ("Mailing address", "Same as primary" if pr["mailing_same"] == "Y" else addr(pr["mailing"])),
             ("Remittance address", L(pr["remit_mode"]) if pr["remit_mode"] != "other" else addr(pr["remit"])),
             ("Hours", "; ".join(f"{DAY_NAMES[d][:3]} " + ("closed" if pr["hours"][d]["closed"] else f"{pr['hours'][d]['open']}-{pr['hours'][d]['close']}") for d in DAYS)),
             ("Hours at other locations", pr["hours_notes"]),
             ("CLIA", f"{L(cv['clia'])} {cv['clia_number']}".strip()),
             ("General liability", f"{L(cv['gl'])} {cv['gl_carrier']} {cv['gl_policy']} {cv['gl_eff']} to {cv['gl_exp']}".strip()),
             ("Workers' comp", f"{L(cv['wc'])} {cv['wc_carrier']} {cv['wc_policy']} {cv['wc_eff']} to {cv['wc_exp']}".strip()),
             ("EFT document", L(bk["doc_type"])), ("Bank", bk["bank_name"]), ("Name on account", bk["account_name"]),
             ("Account type", L(bk["account_type"])), ("Routing", m.get("banking.routing", "")), ("Account", m.get("banking.account", ""))]
    _kv(ws, 4, pairs)

    o = wb.create_sheet("Owners")
    _title(o, "Owners (5% or more) and managing officials", "DOB, SSN and home street masked.")
    cols = ["#", "Name", "Title", "% owned", "DOB", "SSN", "Birth city", "Birth state", "Birth country", "Home street", "Home city", "State", "ZIP"]
    _header(o, 4, cols, [4, 26, 18, 9, 13, 14, 16, 10, 14, 20, 16, 7, 9])
    _rows(o, 5, [[i + 1, x["name"], x["title"], x["pct"], m.get(f"owners.{x['uid']}.dob", ""), m.get(f"owners.{x['uid']}.ssn", ""),
                  x["birth_city"], x["birth_state"], x["birth_country"], m.get(f"owners.{x['uid']}.home_street", ""), x["home_city"],
                  x["home_state"], x["home_zip"]] for i, x in enumerate(a["owners"]["list"][:int(a["owners"]["count"] or 0) if (a["owners"]["count"] or "").isdigit() else 0])])

    lw = wb.create_sheet("Locations")
    _title(lw, "Practice locations and proof of location")
    cols = ["#", "Name", "Street", "Suite", "City", "State", "ZIP", "County", "Phone", "Landlord", "Lease start", "Lease end"]
    _header(lw, 4, cols, [4, 22, 26, 10, 16, 7, 9, 14, 15, 24, 12, 12])
    _rows(lw, 5, [[i + 1, x["name"], x["street1"], x["street2"], x["city"], x["state"], x["zip"], x["county"], x["phone"], x["landlord"],
                   _d(x["lease_start"]), _d(x["lease_end"])] for i, x in enumerate(a["locations"])], dates=(11, 12))

    pv = wb.create_sheet("Providers")
    _title(pv, "Providers", "DOB and SSN masked. No CAQH/PECOS passwords are collected.")
    cols = ["#", "First", "Last", "Credentials", "NPI", "Specialty", "Taxonomy", "Email", "Phone", "DOB", "SSN", "Start date", "Licenses",
            "DEA", "Board", "CAQH", "CAQH ID", "CHS CAQH access", "Medicare PTAN", "PECOS access", "Malpractice", "Mal. exp",
            "Education", "Training", "Hospitals", "Gaps", "Existing enrollments",
            "Gender", "Birth place", "Home street", "Home city/state/ZIP", "Locations seen", "State CDS", "Covering physician",
            "Midlevel", "Supervising physician", "Attestation", "Attestation explanation"]
    _header(pv, 4, cols, [4, 12, 14, 10, 12, 18, 18, 22, 14, 12, 13, 12, 30, 22, 20, 14, 10, 10, 12, 10, 26, 11, 30, 30, 24, 24, 30,
                          10, 24, 18, 24, 22, 24, 20, 9, 22, 30, 40])
    nq = len(DISCLOSURE_KEYS)
    rows = []
    for i, p in enumerate(a["providers"]["list"]):
        u = p["uid"]
        rows.append([i + 1, p["first"], p["last"], p["credentials"], p["npi"], p["specialty"], p["taxonomy"], p["email"], p["phone"],
                     m.get(f"providers.{u}.dob", ""), m.get(f"providers.{u}.ssn", ""), _d(p["start_date"]),
                     "; ".join(f"{x['state']} {x['number']} {x['type']} exp {x['exp']}".strip() for x in p["licenses"]),
                     f"{p['dea_number']} {p['dea_state']} exp {p['dea_exp']}".strip() if p["dea_yn"] == "Y" else L(p["dea_yn"]),
                     f"{p['board_name']} exp {p['board_exp']}".strip() if p["board"] == "Y" else L(p["board"]),
                     L(p["caqh_status"]), p["caqh_id"], L(p["caqh_access"]) + (f" (login holder: {p['caqh_login_holder']})" if p["caqh_login_holder"] else ""),
                     p["medicare_ptan"], L(p["pecos_access"]), f"{p['mal_carrier']} {p['mal_policy']} {p['mal_limits']}".strip(), _d(p["mal_exp"]),
                     p["education"], p["training"], p["hospitals"], p["gaps"], p["existing_enrollments"],
                     L(p.get("gender")), ", ".join(x for x in (p.get("birth_city"), p.get("birth_state"), p.get("birth_country")) if x),
                     m.get(f"providers.{u}.home_street", ""), " ".join(x for x in (p.get("home_city"), p.get("home_state"), p.get("home_zip")) if x),
                     L(p.get("practice_locations")) + (f": {p['practice_locations_detail']}" if p.get("practice_locations_detail") else ""),
                     f"{p['cds_number']} {p['cds_state']} exp {p['cds_exp']}".strip() if p.get("cds_yn") == "Y" else L(p.get("cds_yn")),
                     p.get("covering_name") if p.get("covering_yn") == "Y" else L(p.get("covering_yn")), L(p.get("midlevel")),
                     p.get("supervising_physician") or "", _disc(p.get("disclosures") or {}, nq), p.get("disclosure_explain") or ""])
    _rows(pv, 5, rows, wrap=(13, 23, 24, 25, 26, 27, 37, 38), dates=(12, 22))

    py = wb.create_sheet("Payers")
    _title(py, "Target payers", "From the payer picker (Stedi payer list, CMS MAC map, Continuant Healthcare Solutions-verified Medicaid MCO lists) plus typed entries.")
    _header(py, 4, ["Payer", "Group", "Program", "States", "Stedi payer ID", "Already in network"], [42, 24, 14, 12, 14, 16])
    _rows(py, 5, [[p["payer_name"], p["payer_group"], p["program"], p["states"], p["stedi_payer_id"], L(p["in_network"])] for p in b["payers"]])

    up = wb.create_sheet("Uploads")
    _title(up, "Uploaded documents", "Files are encrypted at rest; download from the admin view.")
    _header(up, 4, ["Document", "Ref", "File name", "Size (KB)", "Uploaded"], [36, 12, 40, 10, 22])
    _rows(up, 5, [[UPLOAD_LABELS.get(u["kind"], u["kind"]), u["ref"], u["name"], round((u["size"] or 0) / 1024), u["uploaded_at"]] for u in b["uploads"]])

    nc = wb.create_sheet("NPI checks")
    _title(nc, "NPPES registry checks")
    _header(nc, 4, ["NPI", "Used for", "Result", "NPPES name", "Type", "Taxonomy", "Checked"], [12, 16, 14, 32, 8, 36, 22])
    _rows(nc, 5, [[c["npi"], c["used_for"], c["result"], c["nppes_name"], c["enumeration_type"], c["taxonomy"], c["checked_at"]] for c in b["npi_checks"]])

    sc = wb.create_sheet("Notes & scope")
    s_ = b["scope"]
    _title(sc, "Internal onboarding notes (admin only)")
    sc.column_dimensions["A"].width, sc.column_dimensions["B"].width, sc.column_dimensions["C"].width = 30, 10, 90
    n = _kv(sc, 4, [("Rec Grp (group enrollment)", "Auto" if s_["rec_group"] is None else ("Yes" if s_["rec_group"] else "No")),
                    ("Rec Prov (providers in scope)", s_["rec_providers"] or ""), ("Providers expected (deal)", s_["providers_expected"] or ""),
                    ("Payer target count", s_["payer_target_count"] or ""), ("Excluded programs", s_["excluded_programs"]),
                    ("Account manager", s_["account_manager"]), ("RCM also sold", "Yes" if s_["rcm_also_sold"] else "No"),
                    ("Narrative", s_["narrative"])])
    _header(sc, n + 1, ["Date", "Initials", "Note"], [30, 10, 90])
    _rows(sc, n + 2, [[_d(x["at"]), x["initials"], x["note"]] for x in b["notes"]], wrap=(3,), dates=(1,))

    ch = wb.create_sheet("Change history")
    _title(ch, "Changes made after submission (EDIT flow)", "Sensitive fields show only that they were updated.")
    _header(ch, 4, ["Edit #", "When", "Field", "Change", "Old value", "New value"], [7, 22, 40, 26, 40, 40])
    _rows(ch, 5, [[c["edit_no"], c["at"], c["path"], c["change"], c["old_value"] or "", c["new_value"] or ""] for c in b["changes"]], wrap=(5, 6))

    _tasks_sheet(wb.create_sheet("Cred Tasks"), b)
    _info_sheet(wb.create_sheet("Info still needed"), b)
    _enroll_sheet(wb.create_sheet("Enrollment matrix"), b)
    if b.get("intake"):
        _intake_sheets(wb, b)
    return _save(wb)


def _baa_rows(bz: dict | None) -> list[tuple[str, str]]:
    """HIPAA BAA status for the Deal & phases sheet (no IP / user agent / signature images in the workbook)."""
    if not bz or not bz.get("enabled"):
        return []
    r = bz.get("record") or {}
    return [("BAA status", bz.get("status_label") or ""), ("BAA required before submit", "Yes" if bz.get("required") else "No"),
            ("BAA signed by", f"{r.get('signer_name')}, {r.get('signer_title')}" if r else ""), ("BAA agreement date", r.get("agreement_date") or ""),
            ("BAA signed at (UTC)", r.get("signed_at") or ""),
            ("BAA countersigned", f"{r.get('cs_name')}, {r.get('cs_title')} ({r.get('cs_date')})" if r.get("cs_name") else ""),
            ("BAA document SHA-256", r.get("doc_sha256") or "")]


def _intake_sheets(wb, b: dict) -> None:
    """Unified intake: the deal's single managed project (phases in order), the RCM-only answers and consulting answers."""
    it = b["intake"]
    ws = wb.create_sheet("Deal & phases", 0)
    _title(ws, f"Onboarding project - {_practice(b['row'])}", "One intake and one managed project per deal. Identity is collected once and shared.")
    ws.column_dimensions["A"].width, ws.column_dimensions["B"].width = 38, 80
    n = _kv(ws, 4, [("Products sold (phase order)", ", ".join(p.title() if p != "rcm" else "RCM" for p in it["products"])),
                    ("Deal id", it["deal_id"] or ""), ("HubSpot deal id", it["hubspot_deal_id"] or ""), ("Intake status", it["status"]),
                    ("Identity verified", it["identity_verified_at"] or ""), ("Submitted", it["submitted_at"] or ""),
                    ("Built from older forms", ", ".join(f"{k} #{v}" for k, v in (it.get("migrated_from") or {}).items() if k in ("cred", "rcm")))]
               + _baa_rows(it.get("baa")))
    _header(ws, n + 1, ["#", "Phase", "Status", "Data complete"], [6, 30, 20, 24])
    _rows(ws, n + 2, [[p["seq"], p["phase"].title() if p["phase"] != "rcm" else "RCM (billing)", p["status"], p["data_complete_at"] or ""]
                      for p in it["phases"]])
    r = it.get("rcm")
    if r:
        rs = wb.create_sheet("RCM")
        _title(rs, "RCM (billing) answers", "Identity, locations, TIN, billing contacts and providers come from the shared sections.")
        rs.column_dimensions["A"].width, rs.column_dimensions["B"].width = 38, 80
        a = r["answers"]
        g, sy, bi, py = a.get("group", {}), a.get("systems", {}), a.get("billing", {}), a.get("payers", {})
        bc = (b["answers"].get("billing_contacts") or {})
        who = lambda c: " ".join(x for x in (c.get("first"), c.get("last")) if x) + (f" | {c.get('email')} | {c.get('phone')}" if c.get("email") else "")
        m = _kv(rs, 4, [("RCM record status", r["status"]), ("Go-live date", g.get("go_live_date") or ""),
                        ("Group type", g.get("group_type") or "(from Credentialing)"), ("Treats Medicare", g.get("treats_medicare") or ""),
                        ("Bills under", g.get("billing_npi_mode") or ""), ("Facility charges", g.get("bills_facility_charges") or ""),
                        ("Medicare group PTAN", g.get("medicare_group_ptan") or ""),
                        ("Primary billing contact", who(bc.get("primary") or {})), ("Secondary billing contact", who(bc.get("secondary") or {})),
                        ("EHR / PM access", sy.get("pm_emr_access") or ""), ("Payer portal access", sy.get("payer_portal_access") or ""),
                        ("Clearinghouse", sy.get("clearinghouse_name") or sy.get("uses_clearinghouse") or ""),
                        ("Procedures billed", bi.get("procedure_summary") or ""), ("Claims timing", bi.get("claims_timing_other") or bi.get("claims_timing") or ""),
                        ("Objectives", "; ".join(x for x in (bi.get("objectives") or []) if x)),
                        ("In network today", py.get("in_network_text") or ""), ("Fee schedules", py.get("fee_schedules") or ""),
                        ("TIN on the RCM record", "Yes (encrypted)" if r["tin_on_file"] else "No")])
        _header(rs, m + 1, ["Task", "Title", "Status", "Due"], [12, 60, 16, 14])
        _rows(rs, m + 2, [[x["task_code"], x["title"], x["status"], _d(x["due_date"])] for x in r["tasks"]], dates=(4,))
    c = it.get("consulting")
    if c is not None:
        cs = wb.create_sheet("Consulting")
        _title(cs, "Consulting answers")
        cs.column_dimensions["A"].width, cs.column_dimensions["B"].width = 38, 80
        _kv(cs, 4, [("Focus", c.get("focus") or ""), ("Great outcome", c.get("goals") or ""), ("Challenges", c.get("challenges") or ""),
                    ("Timeline", c.get("timeline") or ""), ("Stakeholders", c.get("stakeholders") or ""), ("Notes", c.get("notes") or "")])


FLAT_COLS = ["id", "status", "source", "is_test", "customer_id", "legal_name", "tin_masked", "entity_type", "dba", "type2_npi", "specialty",
             "opening_date", "situation", "medicare", "medicaid", "california", "owners", "locations", "providers", "payers",
             "routing_masked", "account_masked", "bank_name", "completeness_pct", "edit_count", "opening_risk", "earliest_all_effective",
             "uploads", "created_at", "submitted_at", "verified_at"]


def flat_row(r: dict, a: dict, masks: dict, ups: dict, customer_id, payers: list[dict]) -> list:
    bu, si = a["business"], a["situation"]
    return [r["id"], r["status"], r["source"], r["is_test"], customer_id, bu["legal_name"], masks.get("business.tin", ""), L(bu["entity_type"]),
            bu["dba_name"] if bu["dba_yn"] == "Y" else "", bu["type2_npi"], bu["specialty"], bu["opening_date"], L(si["kind"]),
            si["medicare"], si["medicaid"], si["california"], a["owners"]["count"], a["practice"]["location_count"],
            len(a["providers"]["list"]), len(payers), masks.get("banking.routing", ""), masks.get("banking.account", ""),
            a["banking"]["bank_name"], r["completeness_pct"], r["edit_count"], r["opening_risk"], r["earliest_all_effective"] or "",
            sum(ups.values()), r["created_at"], r["submitted_at"] or "", r["verified_at"] or ""]


def table_xlsx(title: str, cols: list[str], rows: list[list]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Submissions"
    _header(ws, 1, cols, [max(10, min(40, len(c) + 4)) for c in cols])
    _rows(ws, 2, rows)
    return _save(wb)
