"""Onboarding v2 (t455u): five onboarding steps, official project, notifications, QuickBooks queue, Projects grid,
project email repository, Genesis demo-only guard and the v1 fallback.
Usage: D=/tmp/chs-suite-test-8197; RCM_ENV=$D/rcm.env CRED_ENV=$D/cred.env BASE=http://127.0.0.1:8197 \
       .venv/bin/python -m pytest -q --tb=no tests/test_onboarding_v2.py
Run against the throwaway local test server (scripts/run_test_server.sh). Synthetic data only (is_test, example.com
addresses, made-up names); never prints secrets or private links."""
import csv
import io
import json
import os
import random
import sys

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.test_first_payment import MADENU, _recap_from  # noqa: E402
from tests.test_milestone import _admin, _basics, _sync  # noqa: E402

BASE = os.environ.get("BASE", "http://127.0.0.1:8097").rstrip("/")
STAFF = {"X-Staff-Name": "Test Runner"}
INBOX = "projects-test@example.com"


def _provision(products=("credentialing", "rcm", "consulting")):
    d = 990_000_000 + random.randint(0, 999_999)
    body = {"deal_id": d, "hubspot_deal_id": str(random.randint(10**11, 10**12 - 1)), "products": list(products),
            "is_test": True, "source": "pending_cw", "practice_name": "Synthetic V2 Clinic PLLC",
            "contact_name": "Test Person", "contact_email": "v2.test@example.com"}
    r = _sync().post("/api/sync/intake", json=body)
    assert r.status_code == 200
    out = r.json()
    return body, out, out["link"].rsplit("/", 1)[1]


def _cleanup(out, pid=None):
    a = _admin()
    if pid:
        a.delete(f"/cred/api/admin/projects/{pid}", params={"confirm": "DELETE"}, headers=STAFF)
    sid = out.get("host_submission_id") or out.get("id")
    if sid:
        a.delete(f"/cred/api/admin/submissions/{sid}", params={"confirm": "DELETE"})


def _payers(n):
    return {f"synthetic_payer_{i}": {"name": f"Synthetic Payer {i}", "group": "Commercial", "states": ["WA"], "stedi_payer_id": "", "in_network": "no"}
            for i in range(n)}


@pytest.fixture()
def inbox():
    a = _admin()
    assert a.put("/cred/api/admin/project-settings", json={"project_email_inbox": INBOX}).status_code == 200
    yield INBOX
    a.put("/cred/api/admin/project-settings", json={"project_email_inbox": ""})


def test_v2_section_order_and_stages():
    body, out, tok = _provision()
    try:
        st = httpx.get(f"{BASE}/cred/api/f/{tok}", timeout=60).json()
        im = st["intake"]
        assert im["flow"] == "v2"
        ids = [x["id"] for x in im["sections"]]
        assert ids[:4] == [10, 7, 16, 17]                           # identity, payers, first payment, project created
        assert all(x["stage"] == "onboarding" for x in im["sections"][:4])
        assert all(x["stage"] == "project_task" for x in im["sections"][4:])
        assert ids.index(21) > ids.index(17) and ids.index(31) > ids.index(17) and ids.index(1) > ids.index(17)
        titles = {x["id"]: x["title"] for x in im["sections"]}
        assert titles[10] == "Identity & group info" and titles[7] == "Payers" and titles[17] == "Project created"
        assert st["project"] is None and st["milestone"]["flow"] == "v2"
    finally:
        _cleanup(out)


def test_rcm_only_deal_has_no_payer_step():
    body, out, tok = _provision(("rcm",))
    try:
        im = httpx.get(f"{BASE}/cred/api/f/{tok}", timeout=60).json()["intake"]
        assert [x["id"] for x in im["sections"]][:3] == [10, 16, 17]
    finally:
        _cleanup(out)


def test_full_v2_flow_creates_project_notification_quickbooks_and_email_repo(inbox):
    body, out, tok = _provision()
    pid = None
    try:
        c = httpx.Client(base_url=BASE, timeout=60)
        s = _sync()
        assert s.post("/api/sync/deal-recap", json={"deal_id": body["deal_id"], "publish": True, "recap": _recap_from(MADENU)}).status_code == 200
        assert s.post("/api/sync/project-team", json={"deal_id": body["deal_id"], "ae_name": "Alex Example", "ae_email": "alex.ae@example.com"}).status_code == 200
        st = c.get(f"/cred/api/f/{tok}").json()
        cap = st["recap"]["payer_count"]
        assert cap == 5
        # Step 1 purchase confirmation
        assert c.put(f"/cred/api/f/{tok}/recap-confirm", json={"confirmed": "Y"}).status_code == 200
        # Step 2 identity basics (no EIN yet so no TIN is sent)
        a = _basics()
        a["situation"] = dict(a["situation"], ein_registered="N")
        st = c.put(f"/cred/api/f/{tok}/answers", json={"answers": a, "step": 10}).json()
        assert st["milestone"]["identity_basics"] is True
        assert st["milestone"]["gate_ready"] is False                      # payers + payment still open
        # Step 3 payers: one over the cap is refused, the cap itself is fine
        st = c.put(f"/cred/api/f/{tok}/answers", json={"answers": {"payers": {"mode": "know", "selected": _payers(cap + 1)}}, "step": 7}).json()
        assert len(st["answers"]["payers"]["selected"]) == cap
        assert "contact your Account Executive" in st["errors"]["payers.selected"]
        assert st["milestone"]["payers"] == {"required": True, "selected": cap, "cap": cap, "over": False, "done": True}
        # Step 4 first payment (skip) -> step 5 project created
        st = c.post(f"/cred/api/f/{tok}/invoice/skip").json()
        assert st["milestone"]["customer_confirmed"] is True
        pj = st["project"]
        assert pj and pj["project_code"].startswith("P-") and pj["ae_name"] == "Alex Example"
        assert pj["products"] == ["consulting", "credentialing", "rcm"]
        rows = _admin().get("/cred/api/admin/projects").json()["rows"]
        row = next(r for r in rows if r["project_code"] == pj["project_code"])
        pid = row["id"]
        assert pj["cc_address"] == f"projects-test+proj-{pid}@example.com"
        assert row["leads_needed"] == ["consulting", "credentialing", "rcm"] and row["status"] == "New"
        assert row["first_payment_status"] == "Skipped for now" and row["is_test"] is True
        # Idempotent: a second gate pass does not create a second project or notification
        c.post(f"/cred/api/f/{tok}/milestone/acknowledge")
        assert sum(1 for r in _admin().get("/cred/api/admin/projects").json()["rows"] if r.get("intake_id") == row["intake_id"]) == 1
        # Step 5 notification: AE from the deal owner; the managers Scott named are the defaults
        ns = [n for n in s.get("/api/sync/project-notifications").json()["notifications"] if n["project_id"] == pid]
        assert len(ns) == 1 and ns[0]["kind"] == "new_project"
        r = ns[0]["recipients"]
        assert r["ae"] == "alex.ae@example.com"
        assert {k: r[k] for k in ("project_manager", "consulting_manager", "credential_manager", "rcm_manager")} == {
            "project_manager": "scottg@continuant.com", "consulting_manager": "kim@drcred.com",   # Scott t477u
            "credential_manager": "lindsay@drcred.com", "rcm_manager": "brigette@drcred.com"}
        b = ns[0]["body"]
        assert "Consulting: Kim Evans <kim@drcred.com>, Consulting Manager. Current Lead: NOT ASSIGNED" in b   # Scott t477u
        assert "Credentialing: Lindsay Pauly <lindsay@drcred.com>, Credentialing Manager." in b
        assert "RCM: Brigette Caldwell <brigette@drcred.com>, RCM Manager. Current Lead: NOT ASSIGNED" in b
        assert "FIRST LINE ONLY" in b and ns[0]["subject"].startswith(f"[{pj['project_code']}] ")
        assert ns[0]["reply_to"] == f"projects-test+proj-{pid}@example.com" and ns[0]["message_id"] == f"<suite-proj-{pid}-new-project@example.com>"
        assert f"projects-test+proj-{pid}@example.com" in ns[0]["body"]
        # delivery restriction (Scott only): every message is addressed to Scott; the others are listed as "would have gone to"
        ms = ns[0]["messages"]
        assert ns[0]["mail_restriction"]["allowlist"] == ["scottg@continuant.com"] and len(ms) == 5   # + Kim, Consulting Manager (Scott t477u)
        assert all(m["to"] == ["scottg@continuant.com"] for m in ms)
        by = {m["intended"]["email"]: m for m in ms}
        assert "No reply is needed" in by["alex.ae@example.com"]["body"] and "HOW TO ASSIGN" not in by["alex.ae@example.com"]["body"]
        assert "ACTION NEEDED: you are the Credentialing Manager" in by["lindsay@drcred.com"]["body"] and "own the Credentialing Lead" in by["lindsay@drcred.com"]["body"]
        assert "ACTION NEEDED: you are the RCM Manager" in by["brigette@drcred.com"]["body"]
        assert "Would have gone to: Lindsay Pauly <lindsay@drcred.com> (Credentialing Manager)" in by["lindsay@drcred.com"]["body"]
        assert "kim@drcred.com" in by and "Consulting Manager" in by["kim@drcred.com"]["role"]   # Scott t477u
        assert "Project Manager" in by["scottg@continuant.com"]["role"]
        assert s.post("/api/sync/project-notifications/ack", json={"ids": [ns[0]["id"]], "delivered_by": "test"}).json()["acknowledged"] == 1
        # Step 7 QuickBooks (automatic): customer, invoice per installment, recurring template; nothing paid yet (skipped)
        mine = lambda: {x["item_key"]: x for x in s.get("/api/sync/qb/pending", params={"include_blocked": 1, "include_test": 1}).json()["items"] if x["project_id"] == pid}
        q = mine()
        assert set(q) == {"customer", "invoice:1"}                           # invoice:2 (90 days) and recurring (at completion) wait
        cu, i1 = q["customer"], q["invoice:1"]
        assert cu["ready"] and cu["payload"]["Customer"]["DisplayName"] == "Synthetic Unified Clinic PLLC"
        assert cu["payload"]["match"]["PrimaryEmailAddr"] == "unified.test@example.com"
        assert not i1["ready"] and i1["blocked_by"] == "waiting for the customer to sync"
        assert i1["payload"]["Invoice"]["DocNumber"] == pj["project_code"] + "-1" and i1["payload"]["expected_TotalAmt"] == 2150.0
        assert [ln["Amount"] for ln in i1["payload"]["Invoice"]["Line"]] == [1250.0, 900.0]
        assert '"tin"' not in json.dumps(q).lower() and "TaxIdentifier" not in json.dumps(q)   # never a TIN
        later = adm0 = _admin().get(f"/cred/api/admin/projects/{pid}").json()["quickbooks"]["items"]
        assert {x["item_key"]: x["status"] for x in later} == {"customer": "pending", "invoice:1": "pending", "invoice:2": "waiting", "recurring": "waiting"}
        # connector marks the customer synced -> invoice payload gets its CustomerRef; repeats are idempotent, conflicts refused
        assert not [x for x in s.get("/api/sync/qb/pending", params={"include_blocked": 1}).json()["items"] if x["project_id"] == pid]   # test projects stay out of the default drain
        assert s.post(f"/api/sync/qb/items/{cu['id']}/synced", json={"qbo_id": "9001"}).json()["status"] == "synced"
        assert s.post(f"/api/sync/qb/items/{cu['id']}/synced", json={"qbo_id": "9001"}).status_code == 200
        assert s.post(f"/api/sync/qb/items/{cu['id']}/synced", json={"qbo_id": "9002"}).status_code == 409
        assert s.post(f"/api/sync/qb/items/{cu['id']}/failed", json={"error": "x"}).status_code == 409
        i1 = s.get(f"/api/sync/qb/items/{i1['id']}").json()
        assert i1["ready"] and i1["payload"]["Invoice"]["CustomerRef"] == {"value": "9001"}
        assert s.post(f"/api/sync/qb/items/{i1['id']}/failed", json={"error": "Synthetic ValidationFault"}).json()["status"] == "failed"
        assert mine()["invoice:1"]["last_error"] == "Synthetic ValidationFault"   # failed items stay listed for retry
        assert s.post(f"/api/sync/qb/items/{i1['id']}/synced", json={"qbo_id": "7001", "doc_number": pj["project_code"] + "-1"}).json()["qbo_id"] == "7001"
        assert set(mine()) == set()                                          # nothing else ready until a date / completion / payment
        c.post(f"/cred/api/f/{tok}/milestone/acknowledge")                   # re-check never re-queues a synced item
        assert set(mine()) == set()
        assert s.post("/api/sync/qb/items/999999999/synced", json={"qbo_id": "1"}).status_code == 404
        assert httpx.get(f"{BASE}/cred/api/sync/qb/pending", timeout=30).status_code == 401
        # Step 8 grid: merge-only edit + audit + lead tracking
        adm = _admin()
        before = adm.get(f"/cred/api/admin/projects/{pid}").json()
        d = adm.patch(f"/cred/api/admin/projects/{pid}", json={"fields": {"credentialing_lead": "Casey Cred"}, "if_updated_at": before["updated_at"]}, headers=STAFF).json()
        assert d["credentialing_lead"] == "Casey Cred" and d["leads"]["credentialing"]["assigned_at"]
        for k in ("practice_name", "ae_name", "ae_email", "contact_email", "products", "notes"):
            assert d[k] == before[k]                                     # untouched columns are never blanked
        assert adm.patch(f"/cred/api/admin/projects/{pid}", json={"fields": {"notes": "x"}, "if_updated_at": before["updated_at"]}, headers=STAFF).status_code == 409
        assert adm.patch(f"/cred/api/admin/projects/{pid}", json={"fields": {"pm_email": "not-an-email"}}, headers=STAFF).status_code == 400
        assert adm.patch(f"/cred/api/admin/projects/{pid}", json={"fields": {"project_code": "P-1"}}, headers=STAFF).status_code == 400
        d = adm.patch(f"/cred/api/admin/projects/{pid}", json={"fields": {"consulting_lead": "Cory Consult", "rcm_lead": "Riley RCM"}}, headers=STAFF).json()
        assert d["leads_needed"] == [] and d["status"] == "Leads assigned"
        aud = d["audit"]
        assert any(x["actor"] == "staff:Test Runner" and x["field"] == "credentialing_lead" and x["new_value"].startswith("Casey Cred (unverified") for x in aud)
        assert d["leads"]["credentialing"]["assigned_by"] == "staff:Test Runner" and d["leads"]["credentialing"]["source"] == "grid"
        assert d["leads"]["credentialing"]["verified"] is False and "Credentialing: Casey Cred by staff:Test Runner (unverified)" in d["lead_info"]
        # Step 9 email repository: file by +proj tag, idempotent, unmatched reported
        msg = {"message_id": "<synthetic-1@example.com>", "from": "alex.ae@example.com", "to": ["v2.test@example.com"],
               "cc": [f"projects-test+proj-{pid}@example.com"], "subject": "Kickoff times", "date": "2026-12-09T10:00:00-08:00",
               "snippet": "Here are three times for the kickoff call."}
        r1 = s.post("/api/sync/project-messages", json={"messages": [msg, dict(msg, message_id="<x@example.com>", cc=["someone@example.com"])]}).json()
        assert r1["filed"] == 1 and r1["unmatched"] == 1
        assert s.post("/api/sync/project-messages", json={"messages": [msg]}).json()["duplicate"] == 1
        det = adm.get(f"/cred/api/admin/projects/{pid}").json()
        assert det["message_count"] == 1 and det["messages"][0]["subject"] == "Kickoff times"
        # CSV export
        text = adm.get("/cred/api/admin/projects.csv").text
        rows = list(csv.DictReader(io.StringIO(text)))
        assert any(r["project_code"] == pj["project_code"] and r["credentialing_lead"] == "Casey Cred" for r in rows)
        # Staff-only
        assert httpx.get(f"{BASE}/cred/api/admin/projects", timeout=30).status_code == 401
        assert httpx.post(f"{BASE}/cred/api/sync/project-messages", json={"messages": [msg]}, timeout=30).status_code == 401
    finally:
        _cleanup(out, pid)


def _project(products=("credentialing", "rcm", "consulting")):
    """Synthetic grid project (no intake) with the default managers."""
    adm = _admin()
    d = adm.post("/cred/api/admin/projects", json={"fields": {"practice_name": "Synthetic Reply Clinic", "products": ",".join(products),
                 "cred_manager_email": "lindsay@drcred.com", "rcm_manager_email": "brigette@drcred.com",
                 "consulting_manager_email": "scottg@continuant.com"}}, headers=STAFF).json()
    return adm, d


def _reply(pid, code, frm, line, **kw):
    m = {"message_id": f"<reply-{random.randint(1, 10**9)}@example.com>", "from": frm, "to": [f"projects-test+proj-{pid}@example.com"],
         "subject": f"Re: [{code}] New project: Synthetic Reply Clinic", "first_line": line,
         "in_reply_to": f"<suite-proj-{pid}-new-project@example.com>", "snippet": line + " On Wed someone wrote: > quoted"}
    m.update(kw)
    return _sync().post("/api/sync/project-messages", json={"messages": [m]}).json()


def _to_project():
    """Synthetic intake taken through steps 1-5 (payment skipped). Returns (out, tok, project id)."""
    body, out, tok = _provision(("credentialing",))
    c = httpx.Client(base_url=BASE, timeout=60)
    s = _sync()
    s.post("/api/sync/deal-recap", json={"deal_id": body["deal_id"], "publish": True, "recap": _recap_from(MADENU)})
    c.put(f"/cred/api/f/{tok}/recap-confirm", json={"confirmed": "Y"})
    a = _basics()
    a["situation"] = dict(a["situation"], ein_registered="N")
    a["payers"] = {"mode": "know", "selected": _payers(2)}
    c.put(f"/cred/api/f/{tok}/answers", json={"answers": a, "step": 7})
    pj = c.post(f"/cred/api/f/{tok}/invoice/skip").json()["project"]
    pid = next(r["id"] for r in _admin().get("/cred/api/admin/projects").json()["rows"] if r["project_code"] == pj["project_code"])
    return out, tok, pid


def test_quickbooks_customer_is_matched_not_duplicated():
    s = _sync()
    out1, _t1, p1 = _to_project()
    out2 = p2 = None
    try:
        cu1 = next(x for x in _admin().get(f"/cred/api/admin/projects/{p1}").json()["quickbooks"]["items"] if x["item_key"] == "customer")
        want = cu1["qbo_id"] if cu1["status"] == "synced" else "5150"        # an earlier test may already have synced this customer
        if cu1["status"] != "synced":
            s.post(f"/api/sync/qb/items/{cu1['id']}/synced", json={"qbo_id": want})
        out2, _t2, p2 = _to_project()                     # same practice name + contact email (synthetic fixture)
        det = _admin().get(f"/cred/api/admin/projects/{p2}").json()["quickbooks"]["items"]
        cu = next(x for x in det if x["item_key"] == "customer")
        assert cu["status"] == "synced" and cu["qbo_id"] == want
        i1 = next(x for x in s.get("/api/sync/qb/pending", params={"include_test": 1}).json()["items"] if x["project_id"] == p2 and x["item_key"] == "invoice:1")
        assert i1["ready"] and i1["payload"]["Invoice"]["CustomerRef"]["value"] == want
    finally:
        _cleanup(out1, p1)
        if out2:
            _cleanup(out2, p2)


def test_manager_reply_sets_lead_for_their_product_only(inbox):
    adm, d = _project()
    pid, code = d["id"], d["project_code"]
    try:
        s = _sync()
        assert s.post("/api/sync/project-staff", json={"staff": [{"name": "Casey Sample", "email": "casey.sample@example.com"}]}).json()["count"] == 1
        # Credentialing Manager names a known staff member by email -> verified, canonical name stored
        r = _reply(pid, code, "Lindsay Pauly <Lindsay@drcred.com>", "casey.sample@example.com")
        assert r["results"][0]["lead"] == {"status": "lead_assigned", "products": ["credentialing"], "lead": "Casey Sample", "verified": True}
        # RCM Manager names someone not on the staff list -> stored as given, unverified
        r = _reply(pid, code, "brigette@drcred.com", "Lead: Jamie Example")
        assert r["results"][0]["lead"]["status"] == "lead_assigned" and r["results"][0]["lead"]["verified"] is False
        # Not the owner: the AE, or the Credentialing Manager naming an RCM lead, or a non-reply CC -> no change
        assert "lead" not in _reply(pid, code, "alex.ae@example.com", "Someone Else")["results"][0]
        assert _reply(pid, code, "lindsay@drcred.com", "RCM: Someone Else")["results"][0]["lead"]["status"] == "not_owner_of_rcm"
        assert "lead" not in _reply(pid, code, "lindsay@drcred.com", "Hi team, update below", subject="Kickoff notes", in_reply_to="")["results"][0]
        assert _reply(pid, code, "scottg@continuant.com", "")["results"][0]["lead"]["status"] == "no_lead_named"
        det = adm.get(f"/cred/api/admin/projects/{pid}").json()
        L = det["leads"]
        assert L["credentialing"]["lead"] == "Casey Sample" and L["credentialing"]["email"] == "casey.sample@example.com"
        assert L["credentialing"]["assigned_by"] == "reply:lindsay@drcred.com" and L["credentialing"]["source"] == "email_reply"
        assert L["rcm"]["lead"] == "Jamie Example" and L["rcm"]["verified"] is False and L["rcm"]["assigned_by"] == "reply:brigette@drcred.com"
        assert L["consulting"]["lead"] == "" and L["consulting"]["owner_name"] == "Scott Graham"
        assert det["leads_needed"] == ["consulting"] and det["message_count"] == 6
        # A manager (or anyone on staff) can still set / override the Lead in the grid
        d2 = adm.patch(f"/cred/api/admin/projects/{pid}", json={"fields": {"consulting_lead": "Scott Graham"}}, headers={"X-Staff-Name": "Scott"}).json()
        assert d2["leads"]["consulting"]["verified"] is True and d2["leads"]["consulting"]["assigned_by"] == "staff:Scott" and d2["status"] == "Leads assigned"
        assert any(a["actor"] == "reply:brigette@drcred.com" and a["field"] == "rcm_lead" and "unverified" in a["new_value"] for a in d2["audit"])
    finally:
        _sync().post("/api/sync/project-staff", json={"staff": []})
        adm.delete(f"/cred/api/admin/projects/{pid}", params={"confirm": "DELETE"}, headers=STAFF)


def test_mail_deliver_script_logs_and_enforces_allowlist(tmp_path):
    import subprocess, sys as _sys
    m = lambda to, role: {"to": to, "role": role, "subject": "[P-00007] New project", "body": "Body", "reply_to": "projects-test+proj-7@example.com",
                          "message_id": "<suite-proj-7-new-project-x@example.com>"}
    n = {"id": 1, "kind": "new_project", "messages": [m(["scottg@continuant.com"], "PM"), m(["lindsay@drcred.com"], "bad")]}   # 2nd must be dropped
    f = tmp_path / "feed.json"
    f.write_text(json.dumps({"notifications": [n]}))
    out = subprocess.run([_sys.executable, "scripts/project_mail_deliver.py", "--from-json", str(f), "--out", str(tmp_path / "log")],
                         capture_output=True, text=True, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         env={**os.environ, "PROJECT_MAIL_ALLOWLIST": "scottg@continuant.com"})
    assert out.returncode == 0 and "1 message(s) logged, nothing sent; 1 non-allowlisted" in out.stdout
    files = sorted((tmp_path / "log").iterdir())
    assert len(files) == 1
    eml = files[0].read_text()
    assert "To: scottg@continuant.com\n" in eml and "lindsay" not in eml and "Reply-To: projects-test+proj-7@example.com" in eml
    nosmtp = subprocess.run([_sys.executable, "scripts/project_mail_deliver.py", "--from-json", str(f), "--send"], capture_output=True, text=True,
                            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))), env={k: v for k, v in os.environ.items() if k != "SMTP_HOST"})
    assert nosmtp.returncode == 2 and "SMTP_HOST is not set" in nosmtp.stderr


def test_default_inbox_and_manager_defaults(monkeypatch):
    from cred_app import projects as P
    monkeypatch.setattr(P, "setting", lambda k: P.CONFIG_DEFAULTS.get(k, ""))
    assert P.cc_address(12) == "scott.graham+proj-12@drcred.com"
    monkeypatch.setattr(P, "setting", lambda k: "projects@drcred.com" if k == "project_email_inbox" else P.CONFIG_DEFAULTS.get(k, ""))
    assert P.cc_address(12) == "projects+proj-12@drcred.com"          # the later switch is this one setting
    assert P.CONFIG_DEFAULTS["project_notify_cred_manager_name"] == "Lindsay Pauly" and P.CONFIG_DEFAULTS["project_notify_rcm_manager"] == "brigette@drcred.com"


def test_intake_confirmed_under_v1_keeps_v1_steps_and_gets_no_project():
    """A customer who confirmed before the v2 cut-over keeps the v1 steps on the same link; nothing creates a project for them."""
    import sqlite3
    body, out, tok = _provision(("credentialing",))
    try:
        dbp = os.environ["CRED_DB_PATH"]
        with sqlite3.connect(dbp) as cx:
            cx.execute("UPDATE intake_deals SET customer_confirmed_at = '2026-01-01T00:00:00+00:00' WHERE id = ?", (out["intake_id"],))
        c = httpx.Client(base_url=BASE, timeout=60)
        st = c.get(f"/cred/api/f/{tok}").json()
        ids = [x["id"] for x in st["intake"]["sections"]]
        assert st["intake"]["flow"] == "v1" and ids[:3] == [10, 16, 7] and 17 not in ids
        assert st["milestone"]["customer_confirmed"] is True and st["project"] is None
        assert c.post(f"/cred/api/f/{tok}/milestone/acknowledge").status_code == 200       # re-check: still no project
        assert c.get(f"/cred/api/f/{tok}").json()["project"] is None
        assert not any(r.get("intake_id") == out["intake_id"] for r in _admin().get("/cred/api/admin/projects").json()["rows"])
    finally:
        _cleanup(out)


def test_messages_for_restriction_and_lift():
    from cred_app import projects as P
    n = {"project_id": None, "kind": "new_project", "subject": "[P-1] New project", "body": "Body\nHOW TO ASSIGN YOUR LEAD BY EMAIL\nx\nProject email repository: CC y",
         "reply_to": "r+proj-1@example.com", "message_id": "<suite-proj-1-new-project@example.com>",
         "recipients": {"ae": "alex.ae@example.com", "project_manager": "scottg@continuant.com", "consulting_manager": "scottg@continuant.com",
                        "credential_manager": "lindsay@drcred.com", "rcm_manager": "brigette@drcred.com"}}
    ms = P.messages_for(n, ["scottg@continuant.com"])
    assert len(ms) == 4                                                  # Scott's two roles merge into one message
    assert all(m["to"] == ["scottg@continuant.com"] for m in ms)         # nobody else is ever addressed
    held = [m for m in ms if m["held_back"]]
    assert sorted(m["held_back"][0]["email"] for m in held) == ["alex.ae@example.com", "brigette@drcred.com", "lindsay@drcred.com"]
    assert all("Would have gone to:" in m["body"] and m["subject"].startswith("[Review copy] ") for m in held)
    cred = next(m for m in held if m["intended"]["email"] == "lindsay@drcred.com")
    assert "(Credentialing Manager)" in cred["body"]
    ae = next(m for m in held if m["intended"]["email"] == "alex.ae@example.com")
    assert "HOW TO ASSIGN" not in ae["body"]
    free = P.messages_for(n, None)                                       # restriction lifted (*)
    assert sorted(m["to"][0] for m in free) == ["alex.ae@example.com", "brigette@drcred.com", "lindsay@drcred.com", "scottg@continuant.com"]
    assert not any(m["held_back"] for m in free)
    assert len({m["message_id"] for m in ms}) == 4


def test_allowlist_setting_is_validated_and_defaults_to_scott():
    cfg = _admin().get("/cred/api/admin/project-settings").json()
    assert cfg["project_mail_allowlist"]["value"] == "scottg@continuant.com" and cfg["mail_restricted"] is True
    assert _admin().put("/cred/api/admin/project-settings", json={"project_mail_allowlist": "scottg@continuant.com, nope"}).status_code == 400
    r = _admin().put("/cred/api/admin/project-settings", json={"project_mail_allowlist": "scottg@continuant.com, scott.graham@drcred.com"}).json()
    assert r["project_mail_allowlist"]["source"] == "setting"
    r = _admin().put("/cred/api/admin/project-settings", json={"project_mail_allowlist": ""}).json()
    assert r["project_mail_allowlist"]["source"] == "default" and r["mail_restricted"] is True


def test_purchase_flag_notifies_and_blocks_project():
    body, out, tok = _provision(("credentialing",))
    try:
        c = httpx.Client(base_url=BASE, timeout=60)
        s = _sync()
        s.post("/api/sync/deal-recap", json={"deal_id": body["deal_id"], "publish": True, "recap": _recap_from(MADENU)})
        c.put(f"/cred/api/f/{tok}/recap-confirm", json={"confirmed": "N", "correction": ""})
        c.put(f"/cred/api/f/{tok}/recap-confirm", json={"confirmed": "N", "correction": "We bought 3 providers, not 2."})
        a = _basics()
        a["situation"] = dict(a["situation"], ein_registered="N")
        a["payers"] = {"mode": "know", "selected": _payers(2)}
        c.put(f"/cred/api/f/{tok}/answers", json={"answers": a, "step": 7})
        st = c.post(f"/cred/api/f/{tok}/invoice/skip").json()
        assert st["milestone"]["purchase_flagged"] and not st["milestone"]["gate_ready"] and st["project"] is None
        ns = [n for n in s.get("/api/sync/project-notifications").json()["notifications"] if n["intake_id"] == out["intake_id"]]
        assert len(ns) == 1 and ns[0]["kind"] == "purchase_flagged" and "3 providers, not 2" in ns[0]["body"]
        s.post("/api/sync/project-notifications/ack", json={"ids": [ns[0]["id"]]})
    finally:
        _cleanup(out)


def test_grid_add_and_delete_with_confirm():
    adm = _admin()
    d = adm.post("/cred/api/admin/projects", json={"fields": {"practice_name": "Synthetic Grid Row", "products": "rcm, cred"}}, headers=STAFF).json()
    assert d["products"] == "credentialing,rcm" and d["leads_needed"] == ["credentialing", "rcm"] and d["project_code"].startswith("P-")
    assert adm.post("/cred/api/admin/projects", json={"fields": {"practice_name": ""}}, headers=STAFF).status_code == 400
    assert adm.delete(f"/cred/api/admin/projects/{d['id']}", headers=STAFF).status_code == 400
    assert adm.delete(f"/cred/api/admin/projects/{d['id']}", params={"confirm": "DELETE"}, headers=STAFF).status_code == 200
    assert all(r["id"] != d["id"] for r in adm.get("/cred/api/admin/projects").json()["rows"])
    page = httpx.get(f"{BASE}/cred/admin/projects", timeout=30)
    assert page.status_code == 200 and "staff only" in page.text and "Continuant Healthcare Solutions" in page.text


def test_settings_and_config_keys():
    cfg = _admin().get("/cred/api/admin/project-settings").json()
    for k in ("project_notify_pm", "project_notify_cred_manager", "project_notify_rcm_manager", "project_notify_ae", "project_email_inbox"):
        assert k in cfg and cfg[k]["env"].startswith("PROJECT_")
    assert cfg["project_notify_pm"]["value"]                              # falls back to the default recipient
    assert cfg["quickbooks"]["connected"] is False
    assert _admin().put("/cred/api/admin/project-settings", json={"project_notify_pm": "nope"}).status_code == 400


# ------------------------------------------------------------------ in-process (no server)
def test_genesis_writes_only_to_allowed_demo_host(monkeypatch):
    from cred_app import genesis
    monkeypatch.setenv("GENESIS_API_TOKEN", "unit-test-token")
    monkeypatch.delenv("GENESIS_ALLOWED_HOSTS", raising=False)
    monkeypatch.setenv("GENESIS_API_BASE", "https://genesis-demo.chs.continuant.com/api/v1/")
    assert genesis.configured() is True
    for prod in ("https://genesis.chs.continuant.com/api/v1/", "https://app.genesis.example.com/api/v1/", "http://genesis-demo.chs.continuant.com/api/v1/"):
        monkeypatch.setenv("GENESIS_API_BASE", prod)
        assert genesis.configured() is False, prod


def test_flow_flag_v1_restores_old_order(monkeypatch):
    from cred_app import intake
    it = {"sold_credentialing": 1, "sold_rcm": 1, "sold_consulting": 0}
    monkeypatch.setenv("ONBOARDING_FLOW", "v1")
    assert intake.section_order(it)[:3] == [10, 16, 7] and 17 not in intake.section_order(it)
    monkeypatch.setenv("ONBOARDING_FLOW", "v2")
    assert intake.section_order(it)[:4] == [10, 7, 16, 17]


def test_unchecking_a_payer_is_saved_but_other_answers_merge():
    from suite.answer_merge import merge_answers
    cur = {"payers": {"mode": "know", "selected": {"a": {"name": "A"}, "b": {"name": "B"}}, "other": "X"}, "contact": {"name": "N"}}
    out = merge_answers(cur, {"payers": {"selected": {"a": {"name": "A"}}}})
    assert list(out["payers"]["selected"]) == ["a"] and out["payers"]["other"] == "X" and out["payers"]["mode"] == "know"
    assert out["contact"] == {"name": "N"}
    assert merge_answers(cur, {"contact": {"email": "e@example.com"}})["payers"] == cur["payers"]     # absent key untouched


def test_email_tag_parsing_and_cc_address(monkeypatch):
    from cred_app import projects
    assert projects.tags_in(["A <projects+proj-12@example.com>", "x@example.com", "projects+PROJ-7@example.com"]) == [12, 7]
    monkeypatch.setattr(projects, "setting", lambda k: "repo+old@example.com" if k == "project_email_inbox" else "")
    assert projects.cc_address(42) == "repo+proj-42@example.com"


def test_customer_copy_branding():
    js = httpx.get(f"{BASE}/suite-static/kickoff-ui.js", timeout=30).text
    assert "Something's not right" in js and "Scope of work" in js and "Payment terms" in js
    wiz = httpx.get(f"{BASE}/cred/static/wizard.js", timeout=30).text
    assert "Your project has been created" in wiz and "contact your Account Executive" in wiz and "Checked with external data" in wiz
    assert "Continuant Healthcare Solutions" in wiz
