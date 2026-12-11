"""Outbound push of a new project to the Genesis management platform (Project Intake API).

Trigger: milestone.maybe_confirm() stamps intake_deals.customer_confirmed_at (the "Your project has been created" banner)
and calls enqueue(). Enqueue only writes one outbox row, so the customer request never waits on Genesis. A background
worker thread (started from suite.main startup) sends it: check by name, POST projects/, POST groups/. Failures retry with
exponential backoff (5 attempts) and then raise an admin alert. Genesis ids are stored on our side (genesis_outbox).

Safety rules (do not relax):
  * the Genesis token is read from GENESIS_API_TOKEN at call time, sent only in the Authorization header, never logged,
    stored, audited or returned;
  * the TIN is decrypted in memory at send time only, and never written to logs, the audit trail, the outbox or errors;
  * errors keep only the HTTP status and the names of the rejected fields, never values or response bodies;
  * audit events carry names only. Test records (is_test) are skipped unless GENESIS_FORCE_TEST=1 (verification runs only).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import threading
import time
from typing import Any, Callable
from zoneinfo import ZoneInfo

import httpx

from . import db

PT = ZoneInfo("America/Los_Angeles")
MAX_ATTEMPTS = 5
BACKOFF_SECONDS = (60, 300, 900, 3600)        # wait after failed attempt 1..4 (attempt 5 is final)
LEASE_SECONDS = 600
POLL_SECONDS = 5
TIMEOUT = 20.0
PROJECT_TYPES = ["credentialing"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS genesis_outbox (          -- one Genesis push per intake (project + first group); ids are ours to keep
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  intake_id INTEGER UNIQUE NOT NULL REFERENCES intake_deals(id) ON DELETE CASCADE,
  status TEXT NOT NULL DEFAULT 'pending',           -- pending | sending | done | failed
  attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT, last_error TEXT,
  genesis_project_id TEXT, genesis_group_id TEXT, project_adopted INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, started_at TEXT, done_at TEXT, failed_at TEXT, alert_ack_at TEXT
)
"""

_WAKE = threading.Event()
_STOP = threading.Event()
_thread: threading.Thread | None = None


class GenesisError(Exception):
    """Carries a safe message (status + field names only) and whether a retry could help."""

    def __init__(self, msg: str, retry: bool):
        super().__init__(msg)
        self.msg, self.retry = msg, retry


# ------------------------------------------------------------------ config
def base_url() -> str:
    return (os.environ.get("GENESIS_API_BASE") or "").strip().rstrip("/") + "/"


# Production Genesis is READ-ONLY for this app: writes go only to hosts on this allow-list (config: GENESIS_ALLOWED_HOSTS,
# comma-separated; default = the demo API). A base URL on any other host leaves the push unconfigured, so nothing is sent.
DEMO_HOST = "genesis-demo.chs.continuant.com"


def allowed_hosts() -> set[str]:
    raw = os.environ.get("GENESIS_ALLOWED_HOSTS") or DEMO_HOST
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


def base_host() -> str:
    from urllib.parse import urlsplit
    try:
        u = urlsplit((os.environ.get("GENESIS_API_BASE") or "").strip())
    except ValueError:
        return ""
    return (u.hostname or "").lower() if u.scheme == "https" else ""


def host_allowed() -> bool:
    h = base_host()
    return bool(h) and h in allowed_hosts()


def configured() -> bool:
    return bool((os.environ.get("GENESIS_API_TOKEN") or "").strip() and (os.environ.get("GENESIS_API_BASE") or "").strip()
                and host_allowed())


def force_test() -> bool:
    return os.environ.get("GENESIS_FORCE_TEST", "0") == "1"


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(d: dt.datetime) -> str:
    return d.replace(microsecond=0).isoformat()


def _client() -> httpx.Client:
    """Overridable in tests (httpx.MockTransport). The token is attached per request, never stored."""
    return httpx.Client(timeout=TIMEOUT)


def _headers() -> dict:
    return {"Authorization": "Token " + (os.environ.get("GENESIS_API_TOKEN") or "").strip(), "Accept": "application/json",
            "User-Agent": "CHS-Onboarding-Suite/1.0"}


def audit(sub_id: int | None, action: str, detail: str = "") -> None:
    """Event names only (detail is an attempt number or an error code, never a payload)."""
    db.execute("INSERT INTO cred_audit (submission_id, at, actor, action, detail) VALUES (?,?,?,?,?)",
               (sub_id, iso(now()), "system", action, detail[:120]))


# ------------------------------------------------------------------ enqueue (called inside the customer request)
def enqueue(it: dict | None) -> bool:
    """Idempotent: one outbox row per intake. Never raises into the caller and never touches the network."""
    try:
        if not it or not it.get("id"):
            return False
        if it.get("is_test") and not force_test():
            return False
        t = iso(now())
        with db.tx() as c:
            cur = c.execute("INSERT INTO genesis_outbox (intake_id, status, next_attempt_at, created_at, updated_at) VALUES (?,?,?,?,?) "
                            "ON CONFLICT (intake_id) DO NOTHING", (it["id"], "pending", t, t, t))
            fresh = cur.rowcount > 0
        if fresh:
            audit(it.get("host_submission_id"), "genesis_enqueued")
            _WAKE.set()
        return fresh
    except Exception:
        return False


# ------------------------------------------------------------------ payload
def _digits(v: Any) -> str:
    return re.sub(r"\D", "", str(v or ""))


def _signed_date(accepted_at: str | None, confirmed_at: str | None) -> str:
    """Qwilr accepted date, else the milestone date (the suite has no separate deal close date). YYYY-MM-DD in Pacific time."""
    for raw in (accepted_at, confirmed_at):
        s = str(raw or "").strip()
        if not s:
            continue
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            return s
        try:
            d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            continue
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.astimezone(PT).date().isoformat()
    return dt.datetime.now(PT).date().isoformat()


def _recap_accepted_at(it: dict) -> str | None:
    r = db.one("SELECT accepted, accepted_at FROM cred_deal_recap WHERE submission_id = ?", (it["host_submission_id"],))
    if r and r.get("accepted_at"):
        return r["accepted_at"]
    if it.get("rcm_submission_id"):
        try:
            from . import intake
            R = intake._rcm()
            rr = R.db.one("SELECT accepted_at FROM rcm_deal_recap WHERE submission_id = ?", (it["rcm_submission_id"],))
            return (rr or {}).get("accepted_at")
        except Exception:
            return None
    return None


def _taxonomy_for(sub_id: int, npi: str) -> str:
    if not npi:
        return ""
    for r in db.all("SELECT taxonomy FROM cred_npi_checks WHERE submission_id = ? AND npi = ? ORDER BY id DESC", (sub_id, npi)):
        m = re.search(r"\b\d{3}[A-Z0-9]{6}X\b", r.get("taxonomy") or "")
        if m:
            return m.group(0)
    return ""


def _contact_role(a: dict, name: str) -> str:
    nm = name.strip().lower()
    sg = a.get("signer") or {}
    if nm and (sg.get("name") or "").strip().lower() == nm and (sg.get("title") or "").strip():
        return sg["title"].strip()[:255]
    for o in (a.get("owners") or {}).get("list") or []:
        if nm and (o.get("name") or "").strip().lower() == nm and (o.get("title") or "").strip():
            return o["title"].strip()[:255]
    return "Primary Contact"


def build(it: dict) -> tuple[dict, dict]:
    """Returns (project_payload, group_payload_without_project). TIN is added at send time, not here.
    Raises GenesisError(retry=False) when required data is missing."""
    from . import intake, milestone
    from . import main as M
    sid = it["host_submission_id"]
    a, _ = M.load_answers(sid)
    a = intake.enrich_answers(it, a)
    bu, ct = a.get("business") or {}, a.get("contact") or {}
    legal = (bu.get("legal_name") or "").strip()
    practice = (it.get("practice_name") or "").strip()
    name = (legal or practice)[:255]
    email, phone, cname = (ct.get("email") or "").strip(), (ct.get("phone") or "").strip(), (ct.get("name") or "").strip()
    missing = [k for k, v in (("name", name), ("contact.name", cname), ("contact.email", email), ("contact.phone", phone)) if not v]
    if missing:
        raise GenesisError("missing data: " + ", ".join(missing), False)
    pay = milestone.payment_status(M.payments_public(sid), it)
    products = intake.products(it)
    note = (f"Created by the CHS Onboarding Suite when the customer reached the Project Created milestone. "
            f"CHS Customer ID: {it.get('chs_customer_id') or 'n/a'}. HubSpot company id: {it.get('hubspot_company_id') or 'n/a'}. "
            f"Deal id: {it.get('deal_id') or 'n/a'}. HubSpot deal id: {it.get('hubspot_deal_id') or 'n/a'}. Intake id: {it['id']}. "
            f"Products sold: {', '.join(products) or 'n/a'}. First payment: {pay.get('label') or 'n/a'}.")
    project = {
        "name": name, "overview_note": note,
        "signed_proposal_date": _signed_date(_recap_accepted_at(it), it.get("customer_confirmed_at")),
        "types": list(PROJECT_TYPES), "send_invitations": False, "attach_existing_contacts": True,
        "contacts": [{"name": cname[:255], "role": _contact_role(a, cname), "email": email, "phone": phone[:50], "is_primary": True}],
    }
    dba = (bu.get("dba_name") or "").strip() if bu.get("dba_yn") == "Y" else ""
    group: dict[str, Any] = {"name": (dba or practice or legal or name)[:255]}
    if legal:
        group["legal_business_name"] = legal[:255]
    npi = _digits(bu.get("type2_npi")) if bu.get("npi_status") == "have" else ""
    if len(npi) == 10:
        group["group_npi"] = npi
    if (bu.get("specialty") or "").strip():
        group["specialty"] = bu["specialty"].strip()[:255]
    tx = _taxonomy_for(sid, npi)
    if tx:
        group["taxonomy_code"] = tx
    loc = ((a.get("locations") or [{}])[0]) or {}
    if (loc.get("city") or "").strip():
        group["location_name"] = ((loc.get("name") or "").strip() or "Main Office")[:255]
        group["location_city"] = loc["city"].strip()[:255]
        st = (loc.get("state") or "").strip().upper()
        if re.fullmatch(r"[A-Z]{2}", st):
            group["location_state"] = st
    return project, group


def _tin(sid: int) -> str:
    """Decrypts the group TIN in memory. Returns '' unless it is exactly 9 digits. Never logged or stored."""
    from . import main as M
    r = db.one("SELECT value_enc FROM cred_secure WHERE submission_id = ? AND path = 'business.tin'", (sid,))
    d = _digits(M.dec(r["value_enc"])) if r else ""
    return d if len(d) == 9 else ""


# ------------------------------------------------------------------ Genesis calls
def _fields(resp: httpx.Response) -> str:
    """Names of the rejected fields only (never values or the body)."""
    try:
        d = resp.json()
    except ValueError:
        return ""
    if isinstance(d, dict):
        keys = [k for k in d.keys() if re.fullmatch(r"[A-Za-z0-9_]{1,40}", str(k))][:8]
        return (" fields: " + ", ".join(keys)) if keys else ""
    return ""


def _check(resp: httpx.Response, step: str) -> None:
    sc = resp.status_code
    if sc < 400:
        return
    retry = sc in (408, 429) or sc >= 500
    raise GenesisError(f"HTTP {sc} on {step}" + (_fields(resp) if sc in (400, 422) else ""), retry)


def _request(c: httpx.Client, method: str, path: str, **kw) -> httpx.Response:
    try:
        return c.request(method, base_url() + path, headers=_headers(), **kw)
    except httpx.HTTPError as exc:
        raise GenesisError("network error: " + type(exc).__name__, True)


def find_project(c: httpx.Client, name: str) -> str | None:
    """Exact-name lookup via GET projects/?q=. Returns the Genesis id or None."""
    r = _request(c, "GET", "projects/", params={"q": name[:60]})
    _check(r, "project lookup")
    try:
        rows = r.json().get("results") or []
    except ValueError:
        raise GenesisError("bad response on project lookup", True)
    want = name.strip().lower()
    for p in rows:
        if str(p.get("name") or "").strip().lower() == want and p.get("id"):
            return str(p["id"])
    return None


def push(it: dict, row: dict) -> dict:
    """Runs the check -> create -> group sequence. Saves ids as soon as each is known. Returns the updated ids."""
    project, group = build(it)
    pid, gid = row.get("genesis_project_id"), row.get("genesis_group_id")
    adopted = bool(row.get("project_adopted"))
    with _client() as c:
        if not pid:
            existing = find_project(c, project["name"])          # always look first: never blind-create (also covers retries)
            if existing:
                pid, adopted = existing, True
            else:
                r = _request(c, "POST", "projects/", json=project)
                if r.status_code == 409:                           # first call actually worked: look the id up
                    pid, adopted = find_project(c, project["name"]), True
                    if not pid:
                        raise GenesisError("HTTP 409 but project not found by name", True)
                else:
                    _check(r, "project create")
                    try:
                        pid = str(r.json()["id"])
                    except (ValueError, KeyError, TypeError):
                        raise GenesisError("project create returned no id", True)
            db.execute("UPDATE genesis_outbox SET genesis_project_id = ?, project_adopted = ?, updated_at = ? WHERE id = ?",
                       (pid, 1 if adopted else 0, iso(now()), row["id"]))
        if not gid:
            body = dict(group, project=pid)
            tin = _tin(it["host_submission_id"])
            if tin:
                body["tin"] = tin
            r = _request(c, "POST", "groups/", json=body)
            del body, tin
            _check(r, "group create")
            try:
                gid = str(r.json()["id"])
            except (ValueError, KeyError, TypeError):
                raise GenesisError("group create returned no id", True)
            db.execute("UPDATE genesis_outbox SET genesis_group_id = ?, updated_at = ? WHERE id = ?", (gid, iso(now()), row["id"]))
    return {"project_id": pid, "group_id": gid, "adopted": adopted}


# ------------------------------------------------------------------ worker
def _claim() -> dict | None:
    t = iso(now())
    with db.tx() as c:
        r = c.execute("SELECT * FROM genesis_outbox WHERE status = 'pending' AND (next_attempt_at IS NULL OR next_attempt_at <= ?) "
                      "ORDER BY id LIMIT 1", (t,)).fetchone()
        if not r:
            return None
        cur = c.execute("UPDATE genesis_outbox SET status = 'sending', started_at = ?, updated_at = ? WHERE id = ? AND status = 'pending'",
                        (t, t, r["id"]))
        return dict(r) if cur.rowcount else None


def process_one(row: dict) -> str:
    """Handles one claimed row. Returns the new status."""
    from . import intake
    it = intake.by_id(row["intake_id"])
    sid = (it or {}).get("host_submission_id")
    t = iso(now())
    if not it:
        db.execute("UPDATE genesis_outbox SET status = 'failed', last_error = ?, failed_at = ?, updated_at = ? WHERE id = ?",
                   ("intake not found", t, t, row["id"]))
        return "failed"
    if it.get("is_test") and not force_test():
        db.execute("UPDATE genesis_outbox SET status = 'done', last_error = 'skipped: test record', done_at = ?, updated_at = ? WHERE id = ?",
                   (t, t, row["id"]))
        return "done"
    if not configured():       # no credentials on this server (or a non-demo host): wait without using up attempts
        nxt = iso(now() + dt.timedelta(minutes=10))
        why = "blocked: GENESIS_API_BASE host is not in GENESIS_ALLOWED_HOSTS (production Genesis is read-only)" \
            if (os.environ.get("GENESIS_API_BASE") or "").strip() and not host_allowed() else "not configured"
        db.execute("UPDATE genesis_outbox SET status = 'pending', last_error = ?, next_attempt_at = ?, updated_at = ? WHERE id = ?",
                   (why, nxt, t, row["id"]))
        return "pending"
    attempts = int(row.get("attempts") or 0) + 1
    try:
        push(it, db.one("SELECT * FROM genesis_outbox WHERE id = ?", (row["id"],)) or row)
    except GenesisError as exc:
        final = (not exc.retry) or attempts >= MAX_ATTEMPTS
        t = iso(now())
        if final:
            db.execute("UPDATE genesis_outbox SET status = 'failed', attempts = ?, last_error = ?, failed_at = ?, alert_ack_at = NULL, "
                       "updated_at = ? WHERE id = ?", (attempts, exc.msg[:300], t, t, row["id"]))
            audit(sid, "genesis_failed", f"attempt {attempts}")
            return "failed"
        nxt = iso(now() + dt.timedelta(seconds=BACKOFF_SECONDS[min(attempts, len(BACKOFF_SECONDS)) - 1]))
        db.execute("UPDATE genesis_outbox SET status = 'pending', attempts = ?, last_error = ?, next_attempt_at = ?, updated_at = ? WHERE id = ?",
                   (attempts, exc.msg[:300], nxt, t, row["id"]))
        audit(sid, "genesis_retry_scheduled", f"attempt {attempts}")
        return "pending"
    except Exception as exc:                      # a bug must not wedge the queue or leak anything
        t = iso(now())
        final = attempts >= MAX_ATTEMPTS
        msg = "internal error: " + type(exc).__name__
        if final:
            db.execute("UPDATE genesis_outbox SET status = 'failed', attempts = ?, last_error = ?, failed_at = ?, alert_ack_at = NULL, "
                       "updated_at = ? WHERE id = ?", (attempts, msg, t, t, row["id"]))
            audit(sid, "genesis_failed", f"attempt {attempts}")
            return "failed"
        nxt = iso(now() + dt.timedelta(seconds=BACKOFF_SECONDS[min(attempts, len(BACKOFF_SECONDS)) - 1]))
        db.execute("UPDATE genesis_outbox SET status = 'pending', attempts = ?, last_error = ?, next_attempt_at = ?, updated_at = ? WHERE id = ?",
                   (attempts, msg, nxt, t, row["id"]))
        audit(sid, "genesis_retry_scheduled", f"attempt {attempts}")
        return "pending"
    t = iso(now())
    db.execute("UPDATE genesis_outbox SET status = 'done', attempts = ?, last_error = NULL, done_at = ?, updated_at = ? WHERE id = ?",
               (attempts, t, t, row["id"]))
    audit(sid, "genesis_synced", f"attempt {attempts}")
    return "done"


def run_pending(limit: int = 20) -> int:
    n = 0
    while n < limit:
        row = _claim()
        if not row:
            break
        process_one(row)
        n += 1
    return n


def _recover_stale() -> None:
    cutoff = iso(now() - dt.timedelta(seconds=LEASE_SECONDS))
    db.execute("UPDATE genesis_outbox SET status = 'pending', updated_at = ? WHERE status = 'sending' AND started_at < ?", (iso(now()), cutoff))


def _loop() -> None:
    while not _STOP.is_set():
        try:
            _recover_stale()
            run_pending()
        except Exception:
            pass                                   # keep the worker alive; row-level errors are recorded in process_one
        _WAKE.wait(POLL_SECONDS)
        _WAKE.clear()


def start_worker() -> None:
    global _thread
    if _thread and _thread.is_alive():
        return
    _STOP.clear()
    _thread = threading.Thread(target=_loop, name="genesis-outbox", daemon=True)
    _thread.start()


def stop_worker() -> None:
    _STOP.set()
    _WAKE.set()


# ------------------------------------------------------------------ admin helpers (no field values, no payloads)
def public_row(r: dict | None) -> dict:
    base = {"configured": configured(), "host_allowed": host_allowed(), "max_attempts": MAX_ATTEMPTS}
    if not r:
        return {**base, "status": "none", "label": "Not queued yet"}
    labels = {"pending": "Queued", "sending": "Sending", "done": "Synced to Genesis", "failed": "Failed"}
    if r["status"] == "pending" and r.get("last_error") == "not configured":
        label = "Waiting: Genesis credentials not set on this server"
    else:
        label = labels.get(r["status"], r["status"])
    return {**base, "status": r["status"], "label": label, "attempts": r["attempts"], "next_attempt_at": r["next_attempt_at"],
            "last_error": r["last_error"], "project_id": r["genesis_project_id"], "group_id": r["genesis_group_id"],
            "adopted_existing": bool(r["project_adopted"]), "queued_at": r["created_at"], "done_at": r["done_at"],
            "failed_at": r["failed_at"], "alert_open": r["status"] == "failed" and not r["alert_ack_at"]}


def admin_view(intake_id: int) -> dict:
    return public_row(db.one("SELECT * FROM genesis_outbox WHERE intake_id = ?", (intake_id,)))


def retry(intake_id: int) -> bool:
    """Admin Retry: puts a failed or stuck row back in the queue (keeps stored Genesis ids so nothing is created twice)."""
    t = iso(now())
    r = db.one("SELECT * FROM genesis_outbox WHERE intake_id = ?", (intake_id,))
    if not r:
        it = db.one("SELECT * FROM intake_deals WHERE id = ?", (intake_id,))
        if not it or not it.get("customer_confirmed_at"):
            return False
        return enqueue(it)
    if r["status"] == "sending":
        return False
    db.execute("UPDATE genesis_outbox SET status = 'pending', attempts = 0, next_attempt_at = ?, alert_ack_at = NULL, updated_at = ? WHERE id = ?",
               (t, t, r["id"]))
    it = db.one("SELECT host_submission_id FROM intake_deals WHERE id = ?", (intake_id,))
    audit((it or {}).get("host_submission_id"), "genesis_retry_requested")
    _WAKE.set()
    return True


def alerts() -> list[dict]:
    """Open alerts: rows that failed their final attempt and were not acknowledged. Safe fields only."""
    out = []
    for r in db.all("SELECT o.*, d.deal_id, d.practice_name FROM genesis_outbox o JOIN intake_deals d ON d.id = o.intake_id "
                    "WHERE o.status = 'failed' AND o.alert_ack_at IS NULL ORDER BY o.failed_at"):
        out.append({"intake_id": r["intake_id"], "deal_id": r["deal_id"], "practice_name": r["practice_name"], "attempts": r["attempts"],
                    "last_error": r["last_error"], "failed_at": r["failed_at"]})
    return out


def ack_alerts(intake_ids: list) -> int:
    """Marks alerts as notified (used by the box after it emails Scott, or by an admin)."""
    n = 0
    with db.tx() as c:
        for i in [x for x in intake_ids if isinstance(x, int)][:200]:
            n += c.execute("UPDATE genesis_outbox SET alert_ack_at = ? WHERE intake_id = ? AND status = 'failed' AND alert_ack_at IS NULL",
                           (iso(now()), i)).rowcount
    return n


def ping() -> dict:
    """Read-only connectivity check (GET projects/?q=). Returns status only."""
    if not configured():
        return {"ok": False, "detail": "not configured"}
    try:
        with _client() as c:
            r = _request(c, "GET", "projects/", params={"q": "zz connectivity check"})
        return {"ok": r.status_code == 200, "http": r.status_code}
    except GenesisError as exc:
        return {"ok": False, "detail": exc.msg}
