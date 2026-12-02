"""HIPAA Business Associate Agreement (BAA) section of the unified onboarding intake (t314u).

The legal text is NOT in this repository: the active template lives in the database (baa_templates), loaded by the box through
POST /cred/api/sync/baa-template. It is rendered verbatim; only the three blanks of the opening paragraph are filled
(agreement date = the day the customer signs, Pacific time; Covered Entity legal name + primary practice address from Section 1)
and the signature block is laid out with the template's labels.

Every signature stores: the exact rendered document text, its SHA-256, the signer's details, typed (and optional drawn) signature,
both consent checkboxes, server-side UTC timestamp, client IP and user agent, plus a record hash over all of that.
The Business Associate (Samuel Mosier) cursive signature is a rendering of the signature block, not a change to the template text;
the document SHA-256 is computed over the legal text with the signature-block values left blank, so filling the BA "By:" and "Date:"
lines does not change the hash. At customer signing the BA countersignature is applied automatically (same timestamp as the customer
signature, date in Pacific time) and the record is marked fully executed. Admin countersign remains for legacy signed-but-not-executed records.
Signed / fully executed PDFs are Fernet-encrypted at rest and served only to an admin or through the customer's own private link.
Field values are never logged.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import io
import json
import re
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from . import db

PACIFIC = ZoneInfo("America/Los_Angeles")
SECTION_ID = 15
BA = {"company": "Continuant Healthcare Solutions", "name": "Samuel Mosier", "title": "Corporate Contracts Manager",
      "email": "contracts@continuant.com", "phone": "(206) 859-2332"}
PLACEHOLDERS = ("{{AGREEMENT_DATE}}", "{{COVERED_ENTITY_NAME}}", "{{COVERED_ENTITY_ADDRESS}}")
MAX_DRAWN = 250_000          # bytes of PNG data URL
SCRIPT_FONT = "DancingScript"
SCRIPT_FONT_PATH = Path(__file__).resolve().parent / "static" / "fonts" / "DancingScript-Regular.ttf"
_SCRIPT_FONT_READY = False


def mmddyyyy(d: dt.date) -> str:
    return d.strftime("%m/%d/%Y")


def _ensure_script_font() -> str:
    """Register the bundled cursive TTF so ReportLab embeds it in PDFs. Returns the font name."""
    global _SCRIPT_FONT_READY
    if not _SCRIPT_FONT_READY:
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        if not SCRIPT_FONT_PATH.is_file():
            raise FileNotFoundError(f"missing bundled script font: {SCRIPT_FONT_PATH}")
        pdfmetrics.registerFont(TTFont(SCRIPT_FONT, str(SCRIPT_FONT_PATH)))
        _SCRIPT_FONT_READY = True
    return SCRIPT_FONT


def auto_countersigned(r: dict | None) -> bool:
    return bool(r and r.get("cs_name") and r.get("cs_at") and r.get("signed_at") and r["cs_at"] == r["signed_at"])


SCHEMA = """
CREATE TABLE IF NOT EXISTS baa_templates (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  version TEXT UNIQUE NOT NULL,                 -- sha256 of the template JSON
  title TEXT NOT NULL, source TEXT, template_json TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS baa_records (          -- one live (non-voided) row per intake; voided rows are kept as history
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  intake_id INTEGER NOT NULL, host_submission_id INTEGER NOT NULL,
  status TEXT NOT NULL,                          -- signed | countersigned | voided
  template_version TEXT NOT NULL, doc_text TEXT NOT NULL, doc_sha256 TEXT NOT NULL,
  ce_name TEXT, ce_address TEXT, agreement_date TEXT,
  signer_name TEXT, signer_title TEXT, signer_email TEXT, signer_phone TEXT, typed_signature TEXT,
  drawn_signature_enc TEXT,                      -- PNG data URL, Fernet-encrypted
  agree_read INTEGER NOT NULL DEFAULT 0, agree_authorized INTEGER NOT NULL DEFAULT 0,
  signed_at TEXT, signed_ip TEXT, signed_ua TEXT, record_sha256 TEXT,
  cs_name TEXT, cs_title TEXT, cs_date TEXT, cs_at TEXT, cs_ip TEXT, cs_record_sha256 TEXT,
  signed_pdf_enc TEXT, executed_pdf_enc TEXT,    -- base64 PDF, Fernet-encrypted
  voided_at TEXT, void_reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_baa_intake ON baa_records(intake_id, status);
CREATE TABLE IF NOT EXISTS suite_settings (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
"""


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(d: dt.datetime) -> str:
    return d.replace(microsecond=0).isoformat()


def pacific_date(d: dt.datetime | None = None) -> dt.date:
    return (d or now()).astimezone(PACIFIC).date()


def long_date(d: dt.date) -> str:
    return f"{d.strftime('%B')} {d.day}, {d.year}"


# ------------------------------------------------------------------ settings + template
def setting(key: str, default: str) -> str:
    r = db.one("SELECT value FROM suite_settings WHERE key = ?", (key,))
    return r["value"] if r and r["value"] is not None else default


def set_setting(key: str, value: str) -> None:
    db.execute("INSERT INTO suite_settings (key, value, updated_at) VALUES (?,?,?) ON CONFLICT (key) DO UPDATE SET value = excluded.value, "
               "updated_at = excluded.updated_at", (key, value, iso(now())))


def required() -> bool:
    return setting("baa_required", "1") == "1"


def template() -> dict | None:
    r = db.one("SELECT * FROM baa_templates WHERE active = 1 ORDER BY id DESC LIMIT 1")
    if not r:
        return None
    t = json.loads(r["template_json"])
    t["version"] = r["version"]
    return t


def enabled() -> bool:
    return template() is not None


def validate_template(t: Any) -> dict:
    if not isinstance(t, dict) or not isinstance(t.get("blocks"), list) or not t["blocks"]:
        raise ValueError("template needs blocks")
    blocks = []
    for b in t["blocks"]:
        if not isinstance(b, dict) or b.get("k") not in ("title", "h", "p") or not isinstance(b.get("t"), str):
            raise ValueError("bad block")
        blocks.append({"k": b["k"], "lvl": max(0, min(8, int(b.get("lvl") or 0))), "t": b["t"]})
    joined = "\n".join(b["t"] for b in blocks)
    if any(p not in joined for p in PLACEHOLDERS):
        raise ValueError("template must contain the three placeholders")
    sig = t.get("signature_labels") if isinstance(t.get("signature_labels"), dict) else {}
    return {"title": str(t.get("title") or "Business Associate Agreement")[:120], "source": str(t.get("source") or "")[:200],
            "blocks": blocks, "signature_labels": sig, "template_signature_block_raw": t.get("template_signature_block_raw") or []}


def store_template(t: dict) -> dict:
    t = validate_template(t)
    raw = json.dumps(t, ensure_ascii=False, sort_keys=True)
    ver = hashlib.sha256(raw.encode()).hexdigest()
    with db.tx() as c:
        if not c.execute("SELECT 1 FROM baa_templates WHERE version = ?", (ver,)).fetchone():
            c.execute("INSERT INTO baa_templates (version, title, source, template_json, active, created_at) VALUES (?,?,?,?,0,?)",
                      (ver, t["title"], t["source"], raw, iso(now())))
        c.execute("UPDATE baa_templates SET active = CASE WHEN version = ? THEN 1 ELSE 0 END", (ver,))
    return {"version": ver, "blocks": len(t["blocks"]), "chars": sum(len(b["t"]) for b in t["blocks"])}


# ------------------------------------------------------------------ covered entity from Section 1
def ce_from_answers(a: dict) -> tuple[str, str, list[str]]:
    bu = a.get("business") if isinstance(a.get("business"), dict) else {}
    name = str(bu.get("legal_name") or "").strip()
    locs = [l for l in (a.get("locations") or []) if isinstance(l, dict)]
    l0 = locs[0] if locs else {}
    street = ", ".join(x for x in (str(l0.get("street1") or "").strip(), str(l0.get("street2") or "").strip()) if x)
    city, state, z = (str(l0.get(k) or "").strip() for k in ("city", "state", "zip"))
    addr = f"{street}, {city}, {state} {z}".strip() if street and city and state and z else ""
    missing = []
    if not name:
        missing.append("Legal business name (Practice identity)")
    if not addr:
        missing.append("Primary practice location address (Locations & addresses)")
    return name, addr, missing


# ------------------------------------------------------------------ rendering
def fill(t: dict, ce_name: str, ce_addr: str, date_s: str) -> list[dict]:
    out = []
    for b in t["blocks"]:
        txt = b["t"].replace(PLACEHOLDERS[0], date_s).replace(PLACEHOLDERS[1], ce_name).replace(PLACEHOLDERS[2], ce_addr)
        out.append({**b, "t": txt})
    return out


def _ba_date(cs: dict) -> str:
    if cs.get("cs_date_short"):
        return cs["cs_date_short"]
    if cs.get("cs_date"):
        return mmddyyyy(dt.date.fromisoformat(cs["cs_date"]))
    return ""


def sig_block(ce_name: str, signer: dict | None = None, cs: dict | None = None, date_s: str = "",
              ba_signature_preview: bool = False) -> dict:
    """Layout labels for the two signature columns.

    The hashed document text (see doc_text) always calls this with no signer, no cs, and
    ba_signature_preview=False, so the "By:" and "Date:" values stay blank and the SHA-256 is stable.
    The customer preview and PDFs pass ba_signature_preview=True (cursive name, date blank) or cs
    (cursive name + Pacific MM/DD/YYYY of the customer's signing).
    """
    signer = signer or {}
    cs = cs or {}
    if cs.get("cs_name"):
        ba_by, ba_date = cs["cs_name"], _ba_date(cs)
    elif ba_signature_preview:
        ba_by, ba_date = BA["name"], ""
    else:
        ba_by, ba_date = "", ""
    return {
        "covered_entity": [("FOR COVERED ENTITY:", ""), ("", ce_name), ("By:", signer.get("typed_signature") or ""),
                           ("Print Name:", signer.get("signer_name") or ""), ("Title:", signer.get("signer_title") or ""),
                           ("Date:", date_s if signer else ""), ("Email:", signer.get("signer_email") or ""),
                           ("Phone:", signer.get("signer_phone") or "")],
        "business_associate": [("FOR BUSINESS ASSOCIATE:", ""), ("", BA["company"]), ("By:", ba_by),
                               ("Print Name:", cs.get("cs_name") or BA["name"]), ("Title:", cs.get("cs_title") or BA["title"]),
                               ("Date:", ba_date), ("Email:", BA["email"]), ("Phone:", BA["phone"])],
    }


def doc_text(blocks: list[dict], ce_name: str) -> str:
    """Canonical text of the document exactly as shown for signing (signature lines blank). Its SHA-256 is stored with the signature."""
    lines = [("    " * b["lvl"]) + b["t"] for b in blocks]
    sb = sig_block(ce_name)
    for side in ("covered_entity", "business_associate"):
        lines += [f"{k} {v}".strip() for k, v in sb[side]]
    return "\n".join(lines) + "\n"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def current(intake_id: int) -> dict | None:
    return db.one("SELECT * FROM baa_records WHERE intake_id = ? AND status != 'voided' ORDER BY id DESC LIMIT 1", (intake_id,))


def status_of(intake_id: int | None) -> str:
    if not intake_id or not enabled():
        return "not_applicable" if not enabled() else "not_started"
    r = current(intake_id)
    return r["status"] if r else "not_started"


STATUS_LABEL = {"not_started": "Not started", "signed": "Signed by customer", "countersigned": "Countersigned (fully executed)",
                "not_applicable": "No BAA template loaded"}


def preview(a: dict, when: dt.datetime | None = None) -> dict:
    t = template()
    if not t:
        return {"enabled": False}
    name, addr, missing = ce_from_answers(a)
    d = long_date(pacific_date(when))
    blocks = fill(t, name or "[Covered Entity legal name from Section 1]", addr or "[primary practice address from Section 1]", d)
    text = doc_text(blocks, name)
    return {"enabled": True, "ready": not missing, "missing": missing, "title": t["title"], "template_version": t["version"],
            "agreement_date": d, "ce_name": name, "ce_address": addr, "blocks": blocks,
            "signature": sig_block(name, ba_signature_preview=True),
            "doc_sha256": sha(text), "doc_text": text, "ba": BA}


def public_record(r: dict | None) -> dict | None:
    if not r:
        return None
    return {"status": r["status"], "signer_name": r["signer_name"], "signer_title": r["signer_title"], "signer_email": r["signer_email"],
            "signer_phone": r["signer_phone"], "typed_signature": r["typed_signature"], "signed_at": r["signed_at"],
            "agreement_date": r["agreement_date"], "doc_sha256": r["doc_sha256"], "ce_name": r["ce_name"], "ce_address": r["ce_address"],
            "countersigned": r["status"] == "countersigned", "cs_name": r["cs_name"], "cs_title": r["cs_title"], "cs_date": r["cs_date"],
            "cs_at": r["cs_at"]}


def admin_record(r: dict | None) -> dict | None:
    if not r:
        return None
    out = public_record(r)
    out.update(id=r["id"], signed_ip=r["signed_ip"], signed_ua=r["signed_ua"], record_sha256=r["record_sha256"],
               template_version=r["template_version"], drawn=bool(r["drawn_signature_enc"]), cs_record_sha256=r["cs_record_sha256"],
               has_signed_pdf=bool(r["signed_pdf_enc"]), has_executed_pdf=bool(r["executed_pdf_enc"]))
    return out


# ------------------------------------------------------------------ signing
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[A-Za-z]{2,}$")


def clean_sign(b: dict) -> tuple[dict, dict[str, str]]:
    g = lambda k, n=120: re.sub(r"\s+", " ", str(b.get(k) or "")).strip()[:n]
    v = {"signer_name": g("signer_name"), "signer_title": g("signer_title"), "signer_email": g("signer_email", 200),
         "signer_phone": g("signer_phone", 40), "typed_signature": g("typed_signature")}
    errs = {}
    for k, lab in (("signer_name", "your full name"), ("signer_title", "your title"), ("signer_email", "your email"),
                   ("signer_phone", "your phone"), ("typed_signature", "your typed signature")):
        if not v[k]:
            errs[f"baa.{k}"] = f"Please enter {lab}."
    if v["signer_email"] and not EMAIL_RE.match(v["signer_email"]):
        errs["baa.signer_email"] = "Please enter a valid email address."
    if v["signer_phone"] and len(re.sub(r"\D", "", v["signer_phone"])) < 10:
        errs["baa.signer_phone"] = "Please enter a 10-digit phone number."
    if v["typed_signature"] and v["signer_name"] and v["typed_signature"].lower().replace(".", "") != v["signer_name"].lower().replace(".", ""):
        errs["baa.typed_signature"] = "Type your full name exactly as entered above to sign."
    if b.get("agree") is not True:
        errs["baa.agree"] = "Please confirm you have read and agree, and are authorized to sign for the Covered Entity."
    drawn = b.get("drawn_signature")
    if drawn:
        if not (isinstance(drawn, str) and drawn.startswith("data:image/png;base64,") and len(drawn) <= MAX_DRAWN):
            errs["baa.drawn_signature"] = "The drawn signature could not be read. Clear it and try again, or leave it blank."
        else:
            try:
                raw = base64.b64decode(drawn.split(",", 1)[1], validate=True)
                if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise ValueError
                from PIL import Image as PILImage
                im = PILImage.open(io.BytesIO(raw))
                if im.width > 2400 or im.height > 1200:
                    raise ValueError
                im.load()                       # fully decodes: rejects truncated / corrupt images
            except Exception:  # noqa: BLE001
                errs["baa.drawn_signature"] = "The drawn signature could not be read. Clear it and try again, or leave it blank."
    v["drawn_signature"] = drawn if drawn and "baa.drawn_signature" not in errs else None
    return v, errs


def record_hash(r: dict) -> str:
    keys = ("doc_sha256", "template_version", "ce_name", "ce_address", "agreement_date", "signer_name", "signer_title", "signer_email",
            "signer_phone", "typed_signature", "agree_read", "agree_authorized", "signed_at", "signed_ip", "signed_ua")
    payload = json.dumps({k: r.get(k) for k in keys}, sort_keys=True) + "|drawn:" + sha(r.get("drawn_plain") or "")
    return sha(payload)


def sign(intake_id: int, host_id: int, a: dict, b: dict, ip: str, ua: str, enc: Callable[[str], str]) -> dict:
    if current(intake_id):
        raise PermissionError("already signed")
    pv = preview(a)
    if not pv.get("enabled"):
        raise LookupError("no template")
    if not pv["ready"]:
        raise ValueError("identity incomplete")
    if b.get("doc_sha256") != pv["doc_sha256"]:
        raise RuntimeError("document changed")
    v, errs = clean_sign(b)
    if errs:
        return {"errors": errs}
    t = iso(now())
    r = {"intake_id": intake_id, "host_submission_id": host_id, "status": "countersigned", "template_version": pv["template_version"],
         "doc_text": pv["doc_text"], "doc_sha256": pv["doc_sha256"], "ce_name": pv["ce_name"], "ce_address": pv["ce_address"],
         "agreement_date": pv["agreement_date"], **{k: v[k] for k in ("signer_name", "signer_title", "signer_email", "signer_phone",
                                                                      "typed_signature")},
         "agree_read": 1, "agree_authorized": 1, "signed_at": t, "signed_ip": (ip or "")[:64], "signed_ua": (ua or "")[:300],
         "drawn_plain": v["drawn_signature"]}
    r["record_sha256"] = record_hash(r)
    r["drawn_signature_enc"] = enc(v["drawn_signature"]) if v["drawn_signature"] else None
    # Auto-countersign as Samuel Mosier at the same instant; date is the Pacific calendar date of signed_at.
    cs = {"cs_name": BA["name"], "cs_title": BA["title"], "cs_date": pacific_date(dt.datetime.fromisoformat(t)).isoformat(),
          "cs_at": t, "cs_ip": "auto"}
    cs["cs_record_sha256"] = sha(json.dumps({**cs, "record_sha256": r["record_sha256"], "doc_sha256": r["doc_sha256"],
                                              "auto": True}, sort_keys=True))
    r.update(cs)
    blocks = json.loads(json.dumps(pv["blocks"]))
    signed_pdf = build_pdf(pv["title"], blocks, r, drawn=v["drawn_signature"], executed=False)
    executed_pdf = build_pdf(pv["title"], blocks, r, drawn=v["drawn_signature"], executed=True)
    r["signed_pdf_enc"] = enc(base64.b64encode(signed_pdf).decode())
    r["executed_pdf_enc"] = enc(base64.b64encode(executed_pdf).decode())
    r.pop("drawn_plain")
    cols = [k for k in r]
    rid = db.execute(f"INSERT INTO baa_records ({', '.join(cols)}, created_at, updated_at) VALUES ({', '.join('?' for _ in cols)}, ?, ?)",
                     (*[r[k] for k in cols], t, t))
    return {"id": rid, "record": public_record(current(intake_id))}


def blocks_of(r: dict) -> list[dict]:
    """Re-creates the signed blocks from the stored document text (exactly what was signed)."""
    t = db.one("SELECT template_json FROM baa_templates WHERE version = ?", (r["template_version"],))
    tpl = json.loads(t["template_json"])
    return fill(tpl, r["ce_name"], r["ce_address"], r["agreement_date"])


def countersign(r: dict, name: str, title: str, date_iso: str, ip: str, enc: Callable[[str], str], dec: Callable[[str], str | None]) -> dict:
    d = dt.date.fromisoformat(date_iso)
    t = iso(now())
    cs = {"cs_name": name, "cs_title": title, "cs_date": d.isoformat(), "cs_at": t, "cs_ip": (ip or "")[:64]}
    cs["cs_record_sha256"] = sha(json.dumps({**cs, "record_sha256": r["record_sha256"], "doc_sha256": r["doc_sha256"]}, sort_keys=True))
    tpl = db.one("SELECT title FROM baa_templates WHERE version = ?", (r["template_version"],))
    drawn = dec(r["drawn_signature_enc"]) if r["drawn_signature_enc"] else None
    merged = {**r, **cs}
    pdf = build_pdf(tpl["title"], blocks_of(r), merged, drawn=drawn, executed=True)
    db.execute("UPDATE baa_records SET status = 'countersigned', cs_name = ?, cs_title = ?, cs_date = ?, cs_at = ?, cs_ip = ?, cs_record_sha256 = ?, "
               "executed_pdf_enc = ?, updated_at = ? WHERE id = ?",
               (cs["cs_name"], cs["cs_title"], cs["cs_date"], cs["cs_at"], cs["cs_ip"], cs["cs_record_sha256"],
                enc(base64.b64encode(pdf).decode()), t, r["id"]))
    return db.one("SELECT * FROM baa_records WHERE id = ?", (r["id"],))


def void(r: dict, reason: str) -> None:
    db.execute("UPDATE baa_records SET status = 'voided', voided_at = ?, void_reason = ?, updated_at = ? WHERE id = ?",
               (iso(now()), reason[:200], iso(now()), r["id"]))


def pdf_bytes(r: dict, which: str, dec: Callable[[str], str | None]) -> bytes | None:
    col = "executed_pdf_enc" if which == "executed" else "signed_pdf_enc"
    v = dec(r[col]) if r.get(col) else None
    return base64.b64decode(v) if v else None


# ------------------------------------------------------------------ PDF
LABEL_RE = re.compile(r"^(\(?[0-9A-Za-z]{1,5}[.)]|[0-9]{1,2}|[ivx]{1,4})\s+")


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build_pdf(title: str, blocks: list[dict], r: dict | None, drawn: str | None = None, executed: bool = False, draft: bool = False) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.platypus import Image, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    r = r or {}
    base = ParagraphStyle("b", fontName="Times-Roman", fontSize=10.5, leading=13.6, spaceAfter=6)
    st_title = ParagraphStyle("t", parent=base, fontName="Times-Bold", fontSize=13, alignment=TA_CENTER, spaceAfter=12)
    st_h = ParagraphStyle("h", parent=base, fontName="Times-Bold", alignment=TA_CENTER, spaceBefore=6, spaceAfter=8)
    small = ParagraphStyle("s", parent=base, fontName="Helvetica", fontSize=8.5, leading=11, spaceAfter=2)
    sig_style = ParagraphStyle("sig", parent=base, fontName="Times-Italic", fontSize=15, leading=18, spaceAfter=0)
    story: list = []
    if draft:
        story.append(Paragraph("UNSIGNED DRAFT &mdash; for review only. Sign in your onboarding form.", ParagraphStyle(
            "d", parent=small, textColor=colors.HexColor("#9a3412"), alignment=TA_CENTER, spaceAfter=10)))
    for b in blocks:
        if b["k"] == "title":
            story.append(Paragraph(f"<u>{_esc(b['t'])}</u>", st_title))
        elif b["k"] == "h":
            story.append(Paragraph(_esc(b["t"]), st_h))
        else:
            lab = LABEL_RE.match(b["t"])
            left = 22 * b["lvl"] + (24 if lab else 0)
            story.append(Paragraph(_esc(b["t"]), ParagraphStyle(f"p{b['lvl']}{bool(lab)}", parent=base, leftIndent=left,
                                                                  firstLineIndent=-24 if lab else 0)))
    signer = {k: r.get(k) for k in ("typed_signature", "signer_name", "signer_title", "signer_email", "signer_phone")} if r.get("signed_at") else None
    cs = None
    if r.get("cs_name"):
        cs = {"cs_name": r["cs_name"], "cs_title": r["cs_title"], "cs_date": r["cs_date"]}
    sb = sig_block(r.get("ce_name") or "", signer, cs, r.get("agreement_date") or "",
                   ba_signature_preview=draft or not r.get("signed_at"))
    script = _ensure_script_font()

    def col(side: str, sig_img=None) -> list:
        out = []
        ba = side == "business_associate"
        for k, v in sb[side]:
            if k == "By:" and ba:
                if v:
                    out.append(Paragraph(f"By: <font name='{script}' size='20'>{_esc(v)}</font>",
                                         ParagraphStyle("ba-by", parent=base, fontSize=11, leading=24, spaceAfter=2)))
                else:
                    out.append(Paragraph("By: ________________________", base))
            elif k == "By:" and v:
                if sig_img is not None:
                    out.append(sig_img)
                out.append(Paragraph(_esc(v), sig_style))
                out.append(Paragraph("By: (electronic signature)", small))
            elif k.startswith("FOR "):
                out.append(Paragraph(f"<b>{_esc(k)}</b>", base))
            elif not k:
                out.append(Paragraph(_esc(v) or "________________________", base))
            else:
                out.append(Paragraph(f"{_esc(k)} {_esc(v) if v else '________________________'}", base))
        return out

    img = None
    if drawn:
        try:
            raw = base64.b64decode(drawn.split(",", 1)[1])
            img = Image(io.BytesIO(raw))
            w, h = img.imageWidth, img.imageHeight
            scale = min(2.4 * inch / w, 0.75 * inch / h, 1)
            img.drawWidth, img.drawHeight = w * scale, h * scale
            img.hAlign = "LEFT"
        except Exception:  # noqa: BLE001
            img = None
    tbl = Table([[col("covered_entity", img), col("business_associate")]], colWidths=[3.25 * inch, 3.25 * inch])
    tbl.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    story += [Spacer(1, 10), tbl]
    if r.get("signed_at"):
        story.append(PageBreak())
        story.append(Paragraph("Electronic signature audit trail", st_title))
        signed_utc = dt.datetime.fromisoformat(r["signed_at"])
        rows = [
            ("Document", title), ("Document SHA-256", r.get("doc_sha256")), ("Template version", r.get("template_version")),
            ("Covered Entity", r.get("ce_name")), ("Covered Entity address", r.get("ce_address")), ("Agreement date", r.get("agreement_date")),
            ("Signed by", f"{r.get('signer_name')}, {r.get('signer_title')}"), ("Signer email", r.get("signer_email")),
            ("Signer phone", r.get("signer_phone")), ("Typed signature", r.get("typed_signature")),
            ("Drawn signature", "Yes (shown on the signature page)" if drawn else "No"),
            ("Consent", "I have read and agree to this Agreement, and I am authorized to sign it on behalf of the Covered Entity: checked"),
            ("Signed at (server)", f"{signed_utc.astimezone(PACIFIC).strftime('%B %-d, %Y %-I:%M:%S %p %Z')} ({r['signed_at']})"),
            ("Signer IP address", r.get("signed_ip")), ("Signer user agent", r.get("signed_ua")), ("Signature record SHA-256", r.get("record_sha256")),
        ]
        if r.get("cs_name"):
            cs_at = dt.datetime.fromisoformat(r["cs_at"])
            how = ("Applied automatically at customer signing" if auto_countersigned(r)
                   else "Recorded by administrator")
            rows += [("Countersigned by", f"{r['cs_name']}, {r['cs_title']} ({BA['company']})"),
                     ("Countersignature", how),
                     ("Countersignature date", mmddyyyy(dt.date.fromisoformat(r["cs_date"]))),
                     ("Countersigned at (server)", f"{cs_at.astimezone(PACIFIC).strftime('%B %-d, %Y %-I:%M:%S %p %Z')} ({r['cs_at']})"),
                     ("Countersignature record SHA-256", r.get("cs_record_sha256"))]
        else:
            rows.append(("Business Associate countersignature", "Pending"))
        data = [[Paragraph(f"<b>{_esc(k)}</b>", small), Paragraph(_esc(str(v or "")), small)] for k, v in rows]
        at = Table(data, colWidths=[1.9 * inch, 4.6 * inch])
        at.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#cbd5e1")),
                                ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#f1f5f9"))]))
        story += [at, Spacer(1, 10), Paragraph(
            "The Document SHA-256 is computed over the exact text of the Agreement shown to the signer at the time of signing, "
            "including the signature-block labels with the By and Date values left blank. The cursive Business Associate "
            "signature and the countersignature date are recorded in this audit trail and drawn on the signature page; "
            "they do not change the hashed document text. Any change to that hashed text produces a different value.", small)]
    footer = ("Fully executed" if executed else "Signed by Covered Entity" if r.get("signed_at") else "Unsigned draft")
    short = (r.get("doc_sha256") or "")[:16]

    def on_page(canv, doc):
        canv.saveState()
        canv.setFont("Helvetica", 7.5)
        canv.setFillColor(colors.HexColor("#64748b"))
        canv.drawString(inch * 0.9, 0.55 * inch, f"{title} \u00b7 {footer}" + (f" \u00b7 doc SHA-256 {short}\u2026" if short else ""))
        canv.drawRightString(letter[0] - inch * 0.9, 0.55 * inch, f"Page {doc.page}")
        canv.restoreState()

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, leftMargin=0.95 * inch, rightMargin=0.95 * inch, topMargin=0.9 * inch, bottomMargin=0.9 * inch,
                            title=title, author=BA["company"], subject="HIPAA Business Associate Agreement")
    doc.build(story, onFirstPage=on_page, onLaterPages=on_page)
    return buf.getvalue()


def draft_pdf(a: dict) -> bytes | None:
    pv = preview(a)
    if not pv.get("enabled"):
        return None
    return build_pdf(pv["title"], pv["blocks"], {"ce_name": pv["ce_name"], "agreement_date": ""}, draft=True)
