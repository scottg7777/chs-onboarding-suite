"""Genesis project push: outbox, payload, retries, duplicate protection, alerts. Genesis is MOCKED (httpx.MockTransport);
nothing here touches the network, the real token or real customer data.
Usage: .venv/bin/python -m pytest -q --tb=no tests/test_genesis_push.py"""
import datetime as dt
import itertools
import json
import os
import sys

import httpx
import pytest
from cryptography.fernet import Fernet

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("CRED_ENC_KEY", "unit-test-key-not-used-in-prod")
from cred_app import db, genesis, intake, main as M, milestone  # noqa: E402

TOKEN = "unit-test-genesis-token-0000"
TIN = "999999999"
_DEALS = itertools.count(970_000_001)
BASE = "https://genesis.example.test/api/v1/"


class FakeGenesis:
    """In-memory stand-in for the Genesis Project Intake API."""

    def __init__(self):
        self.projects, self.groups, self.calls, self.fail = {}, {}, [], {}   # fail: {"POST projects/": [status, ...]}

    def handler(self, req: httpx.Request) -> httpx.Response:
        assert req.headers.get("Authorization") == "Token " + TOKEN, "token must be sent as Authorization: Token <key>"
        path = req.url.path.split("/api/v1/")[1]
        key = f"{req.method} {path}"
        body = json.loads(req.content) if req.content else None
        self.calls.append((key, body))
        q = self.fail.get(key)
        if q:
            st = q.pop(0) if len(q) > 1 else q[0]
            if st:
                return httpx.Response(st, json={"name": ["secret value should never be stored"], "detail": "x"} if st in (400, 422) else {"detail": "boom"})
        if key == "GET projects/":
            term = (req.url.params.get("q") or "").lower()
            return httpx.Response(200, json={"results": [{"id": i, "name": p["name"], "stage": "onboarding", "types": ["credentialing"]}
                                                          for i, p in self.projects.items() if term in p["name"].lower()]})
        if key == "POST projects/":
            if any(p["name"] == body["name"] for p in self.projects.values()):
                return httpx.Response(409, json={"detail": "exists"})
            for f in ("name", "overview_note", "signed_proposal_date", "contacts"):
                if not body.get(f):
                    return httpx.Response(400, json={f: ["required"]})
            pid = f"proj-{len(self.projects) + 1}"
            self.projects[pid] = body
            return httpx.Response(201, json={"id": pid, "name": body["name"], "attached_existing_contacts": []})
        if key == "POST groups/":
            if body["project"] not in self.projects:
                return httpx.Response(422, json={"project": ["not found"]})
            gk = (body["project"], body["name"])
            created = gk not in self.groups
            self.groups.setdefault(gk, dict(body, id=f"grp-{len(self.groups) + 1}"))
            return httpx.Response(201, json={"id": self.groups[gk]["id"], "name": body["name"], "created": created})
        return httpx.Response(404, json={})


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "SQLITE_PATH", str(tmp_path / "cred.db"))
    monkeypatch.setattr(M, "FERNET", Fernet(Fernet.generate_key()))
    monkeypatch.setenv("GENESIS_API_BASE", BASE)
    monkeypatch.setenv("GENESIS_API_TOKEN", TOKEN)
    monkeypatch.setenv("GENESIS_ALLOWED_HOSTS", "genesis.example.test")   # writes are host-allow-listed (demo only in prod)
    monkeypatch.delenv("GENESIS_FORCE_TEST", raising=False)
    db.init()
    M.KB.init()
    fake = FakeGenesis()
    monkeypatch.setattr(genesis, "_client", lambda: httpx.Client(transport=httpx.MockTransport(fake.handler), timeout=5))
    monkeypatch.setattr(genesis, "BACKOFF_SECONDS", (60, 300, 900, 3600))
    return fake


def make_intake(is_test=False, legal="Synthetic Legal Clinic PLLC", practice="Synthetic Practice", dba="", accepted_at=None,
                products=("credentialing",), npi_status="have", npi="1234567893", tin=TIN, state="fl", confirm=False):
    deal = next(_DEALS)
    sub = M.new_submission("closed_won", practice, "Test Person", "gen.test@example.com", "test", is_test)
    sid = sub["id"]
    db.execute("UPDATE cred_submissions SET contact_name=?, contact_email=?, contact_phone=?, legal_name=?, dba_yn=?, dba_name=?, specialty=?, "
               "npi_status=?, type2_npi=? WHERE id=?",
               ("Test Person", "gen.test@example.com", "555-0100", legal, "Y" if dba else "N", dba, "Family Medicine", npi_status, npi, sid))
    db.execute("INSERT INTO cred_locations (submission_id, seq, name, city, state) VALUES (?,?,?,?,?)", (sid, 0, "ZZ Office", "Testville", state))
    if tin:
        db.execute("INSERT INTO cred_secure (submission_id, path, kind, value_enc, masked, updated_at) VALUES (?,?,?,?,?,?)",
                   (sid, "business.tin", "tin", M.enc(tin), "***-**-" + tin[-4:], "2026-12-03T00:00:00+00:00"))
    it = intake.create(sid, deal_id=deal, hs_id="123456789012", customer_id=None, practice=practice, prods=set(products), rcm_id=None, is_test=is_test)
    if accepted_at:
        M.KB.db.execute("INSERT INTO cred_deal_recap (submission_id, deal_id, accepted, accepted_at, pushed_at) VALUES (?,?,?,?,?)",
                        (sid, deal, 1, accepted_at, "2026-12-03T00:00:00+00:00"))
    if confirm:
        db.execute("UPDATE intake_deals SET customer_confirmed_at = ? WHERE id = ?", ("2026-12-03T22:00:00+00:00", it["id"]))
    return intake.by_id(it["id"])


def row_of(it):
    return db.one("SELECT * FROM genesis_outbox WHERE intake_id = ?", (it["id"],))


def dump_everything_text():
    parts = [json.dumps(db.all("SELECT * FROM genesis_outbox")), json.dumps(db.all("SELECT * FROM cred_audit"))]
    return "\n".join(parts)


# ------------------------------------------------------------------ trigger / outbox
def test_enqueue_skips_test_records_and_is_idempotent(env):
    assert genesis.enqueue(make_intake(is_test=True)) is False
    it = make_intake()
    assert genesis.enqueue(it) is True and genesis.enqueue(it) is False
    assert db.one("SELECT COUNT(*) AS n FROM genesis_outbox")["n"] == 1 and row_of(it)["status"] == "pending"


def test_force_flag_allows_test_record_for_verification_runs(env, monkeypatch):
    monkeypatch.setenv("GENESIS_FORCE_TEST", "1")
    assert genesis.enqueue(make_intake(is_test=True)) is True


def test_milestone_stamp_enqueues_without_touching_the_network(env, monkeypatch):
    def boom():
        raise AssertionError("the customer request must never call Genesis")
    monkeypatch.setattr(genesis, "_client", boom)
    it = make_intake()
    snap = {"gate_ready": True}
    milestone.maybe_confirm(it, snap)
    assert snap["customer_confirmed"] and row_of(it)["status"] == "pending"
    milestone.maybe_confirm(intake.by_id(it["id"]), {"gate_ready": True})       # second call: still one row
    assert db.one("SELECT COUNT(*) AS n FROM genesis_outbox")["n"] == 1
    assert any(a["action"] == "genesis_enqueued" for a in db.all("SELECT action FROM cred_audit"))


# ------------------------------------------------------------------ payload
def test_payload_mapping(env):
    it = make_intake(dba="Synthetic DBA Clinic", accepted_at="2026-11-30T18:30:00Z", products=("credentialing", "rcm"), confirm=True)
    project, group = genesis.build(it)
    assert project["name"] == "Synthetic Legal Clinic PLLC" and project["types"] == ["credentialing"]
    assert project["signed_proposal_date"] == "2026-11-30"                   # Qwilr accepted date (Pacific)
    assert project["send_invitations"] is False and project["attach_existing_contacts"] is True and "assigned_to" not in project
    assert project["contacts"] == [{"name": "Test Person", "role": "Primary Contact", "email": "gen.test@example.com", "phone": "555-0100", "is_primary": True}]
    note = project["overview_note"]
    assert str(it["deal_id"]) in note and "123456789012" in note and f"Intake id: {it['id']}" in note and "credentialing, rcm" in note
    assert "http" not in note and TIN not in note
    assert group["name"] == "Synthetic DBA Clinic" and group["legal_business_name"] == "Synthetic Legal Clinic PLLC"
    assert group["group_npi"] == "1234567893" and group["specialty"] == "Family Medicine"
    assert (group["location_name"], group["location_city"], group["location_state"]) == ("ZZ Office", "Testville", "FL")
    assert "tin" not in group and "project" not in group                       # the TIN is added only at send time


def test_name_and_date_fallbacks_and_missing_data(env):
    it = make_intake(legal="", practice="Practice Only Name", confirm=True)
    project, group = genesis.build(it)
    assert project["name"] == "Practice Only Name" and project["signed_proposal_date"] == "2026-12-03"   # milestone date fallback
    assert group["name"] == "Practice Only Name"
    db.execute("UPDATE cred_submissions SET contact_email = '' WHERE id = ?", (it["host_submission_id"],))
    with pytest.raises(genesis.GenesisError) as e:
        genesis.build(it)
    assert e.value.retry is False and "contact.email" in e.value.msg


def test_group_npi_only_when_they_have_one(env):
    _, group = genesis.build(make_intake(npi_status="none", npi="", confirm=True))
    assert "group_npi" not in group


# ------------------------------------------------------------------ send
def test_successful_push_sends_tin_and_stores_ids(env):
    it = make_intake(confirm=True)
    genesis.enqueue(it)
    assert genesis.run_pending() == 1
    r = row_of(it)
    assert r["status"] == "done" and r["genesis_project_id"] == "proj-1" and r["genesis_group_id"] == "grp-1" and r["attempts"] == 1
    keys = [c[0] for c in env.calls]
    assert keys == ["GET projects/", "POST projects/", "POST groups/"]           # lookup first, then create, then group
    grp = env.calls[2][1]
    assert grp["project"] == "proj-1" and grp["tin"] == TIN and grp["group_npi"] == "1234567893"
    blob = dump_everything_text()
    assert TIN not in blob and TOKEN not in blob                                # never stored in outbox or audit
    assert [a["action"] for a in db.all("SELECT action FROM cred_audit WHERE action LIKE 'genesis_%' ORDER BY id")] == ["genesis_enqueued", "genesis_synced"]


def test_bad_tin_is_omitted_not_sent(env):
    it = make_intake(confirm=True, tin="12345")
    genesis.enqueue(it)
    genesis.run_pending()
    assert "tin" not in env.calls[-1][1] and row_of(it)["status"] == "done"


def test_existing_project_is_adopted_not_duplicated(env):
    env.projects["proj-9"] = {"name": "Synthetic Legal Clinic PLLC"}
    it = make_intake(confirm=True)
    genesis.enqueue(it)
    genesis.run_pending()
    r = row_of(it)
    assert r["status"] == "done" and r["genesis_project_id"] == "proj-9" and r["project_adopted"] == 1
    assert "POST projects/" not in [c[0] for c in env.calls]


def test_409_on_create_is_treated_as_already_created(env, monkeypatch):
    it = make_intake(confirm=True)
    genesis.enqueue(it)
    real = env.handler
    state = {"first_lookup": True}

    def racy(req):
        if req.method == "GET" and state["first_lookup"]:                       # lookup misses, then someone else creates it
            state["first_lookup"] = False
            env.projects["proj-7"] = {"name": "Synthetic Legal Clinic PLLC"}
            return httpx.Response(200, json={"results": []})
        return real(req)
    monkeypatch.setattr(genesis, "_client", lambda: httpx.Client(transport=httpx.MockTransport(racy), timeout=5))
    genesis.run_pending()
    r = row_of(it)
    assert r["status"] == "done" and r["genesis_project_id"] == "proj-7" and r["project_adopted"] == 1


# ------------------------------------------------------------------ retries, failure, alerts
def test_backoff_then_final_failure_raises_alert_and_hides_values(env):
    it = make_intake(confirm=True)
    genesis.enqueue(it)
    env.fail["POST projects/"] = [503]
    waits = []
    for n in range(1, 6):
        db.execute("UPDATE genesis_outbox SET next_attempt_at = '2000-01-01T00:00:00+00:00' WHERE intake_id = ?", (it["id"],))
        genesis.run_pending()
        r = row_of(it)
        assert r["attempts"] == n
        if n < 5:
            assert r["status"] == "pending"
            waits.append((dt.datetime.fromisoformat(r["next_attempt_at"]) - dt.datetime.now(dt.timezone.utc)).total_seconds())
    assert r["status"] == "failed" and r["last_error"] == "HTTP 503 on project create" and r["failed_at"]
    assert [round(w / 60) for w in waits] == [1, 5, 15, 60]                       # exponential backoff
    al = genesis.alerts()
    assert len(al) == 1 and al[0]["intake_id"] == it["id"] and set(al[0]) == {"intake_id", "deal_id", "practice_name", "attempts", "last_error", "failed_at"}
    assert genesis.admin_view(it["id"])["alert_open"] is True
    assert [c[0] for c in env.calls].count("POST projects/") == 5
    assert TIN not in dump_everything_text() and TOKEN not in dump_everything_text()
    assert genesis.ack_alerts([it["id"]]) == 1 and genesis.alerts() == []


def test_validation_error_fails_immediately_with_field_names_only(env):
    it = make_intake(confirm=True)
    genesis.enqueue(it)
    env.fail["POST projects/"] = [400]
    genesis.run_pending()
    r = row_of(it)
    assert r["status"] == "failed" and r["attempts"] == 1
    assert r["last_error"] == "HTTP 400 on project create fields: name, detail"
    assert "secret value" not in dump_everything_text()


def test_admin_retry_reuses_ids_and_never_duplicates(env):
    it = make_intake(confirm=True)
    genesis.enqueue(it)
    env.fail["POST groups/"] = [400]
    genesis.run_pending()
    r = row_of(it)
    assert r["status"] == "failed" and r["genesis_project_id"] == "proj-1" and not r["genesis_group_id"]
    env.fail.clear()
    assert genesis.retry(it["id"]) is True
    assert row_of(it)["status"] == "pending" and row_of(it)["attempts"] == 0
    genesis.run_pending()
    r = row_of(it)
    assert r["status"] == "done" and r["genesis_group_id"] == "grp-1" and len(env.projects) == 1
    assert [c[0] for c in env.calls].count("POST projects/") == 1
    assert any(a["action"] == "genesis_retry_requested" for a in db.all("SELECT action FROM cred_audit"))


def test_not_configured_waits_without_burning_attempts(env, monkeypatch):
    monkeypatch.delenv("GENESIS_API_TOKEN")
    it = make_intake(confirm=True)
    genesis.enqueue(it)
    genesis.run_pending()
    r = row_of(it)
    assert r["status"] == "pending" and r["attempts"] == 0 and r["last_error"] == "not configured" and not env.calls
    assert genesis.admin_view(it["id"])["label"].startswith("Waiting")


def test_test_record_enqueued_before_force_is_marked_skipped(env, monkeypatch):
    monkeypatch.setenv("GENESIS_FORCE_TEST", "1")
    it = make_intake(is_test=True, confirm=True)
    genesis.enqueue(it)
    monkeypatch.delenv("GENESIS_FORCE_TEST")
    genesis.run_pending()
    assert row_of(it)["status"] == "done" and row_of(it)["last_error"] == "skipped: test record" and not env.calls


def test_worker_recovers_rows_stuck_sending(env):
    it = make_intake(confirm=True)
    genesis.enqueue(it)
    db.execute("UPDATE genesis_outbox SET status='sending', started_at='2000-01-01T00:00:00+00:00' WHERE intake_id = ?", (it["id"],))
    genesis._recover_stale()
    assert row_of(it)["status"] == "pending"


def test_admin_ui_has_genesis_section_and_retry():
    js = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cred_app/static/admin.js")).read()
    assert "Genesis sync" in js and 'data-act="genesis-retry"' in js and "/genesis/retry" in js and "genesis-alert" in js
