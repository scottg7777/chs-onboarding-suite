"""Suite-level tests (dispatcher, shared landing, isolation between the two apps, prefixed links, migration guards).
Usage: BASE=http://127.0.0.1:8097 .venv/bin/python -m pytest -q tests/test_suite.py   (works against the live URL too)
Secrets are read from the legacy box folders' .secrets/admin.env and never printed. Deletes what it creates."""
import os
import re

import httpx
import pytest

BASE = os.environ.get("BASE", "http://127.0.0.1:8097").rstrip("/")
RCM = dict(l.strip().split("=", 1) for l in open(os.environ.get("RCM_ENV", "/workspace/rcm-onboarding/.secrets/admin.env")) if "=" in l)
CRED = dict(l.strip().split("=", 1) for l in open(os.environ.get("CRED_ENV", "/workspace/cred-implementation/.secrets/admin.env")) if "=" in l)
PW = RCM["ADMIN_PASSWORD"]


def client():
    return httpx.Client(base_url=BASE, timeout=60)


def test_landing_health_and_prefix_redirects():
    c = client()
    for p in ("/", "/admin"):
        r = c.get(p)
        assert r.status_code == 200 and "Continuant Healthcare Solutions" in r.text and "frame-ancestors 'none'" in r.headers["content-security-policy"]
        assert "Metolius Health" not in r.text and 'class="brand-short">CHS</span>' in r.text
    assert c.get("/healthz").json() == {"ok": True}
    r = c.get("/rcm")
    assert r.status_code == 308 and r.headers["location"].endswith("/rcm/")
    for p in ("/rcm/", "/rcm/admin", "/cred/", "/cred/admin", "/suite-static/landing.js", "/rcm/static/base.css"):
        assert c.get(p).status_code == 200, p
        body = c.get(p).text
        if p.endswith(".css") or p.endswith(".js"):
            continue
        assert "Metolius Health" not in body, p
        assert "Continuant Healthcare Solutions" in body or ">CHS<" in body, p
    assert c.get("/rcm/api/admin/me").status_code == 401 and c.get("/cred/api/admin/me").status_code == 401


def test_welcome_intro_line():
    """First-page lead on both wizards is the short project-gathering sentence (t304u)."""
    c = client()
    wanted = "This form is designed to start gathering the information needed to complete your project."
    old = ("This form collects everything Continuant Healthcare Solutions needs",
           "This form collects what Continuant Healthcare Solutions needs to set up billing")
    for app in ("cred", "rcm"):
        body = c.get(f"/{app}/static/wizard.js").text
        assert body.count(wanted) == 1, app
        assert all(s not in body for s in old), app


def test_sales_process_record_selector_wording():
    """Page-one public-records hint uses 'sales process'; selector prompt lives in the shared UI (t309u)."""
    c = client()
    cred = c.get("/cred/static/wizard.js").text
    rcm = c.get("/rcm/static/wizard.js").text
    ui = c.get("/suite-static/kickoff-ui.js").text
    css = c.get("/suite-static/kickoff.css").text
    wanted = "We matched what you shared with us during the sales process to public records"
    old = "We matched what you shared with us during the sale to public records"
    assert wanted in cred and old not in cred and old not in rcm and old not in ui
    assert "Select which record(s) are yours." in ui and "(Select all that apply)" in ui
    assert "matchedRecordsPanel" in rcm and "record-card" in css


def test_static_paths_are_prefixed():
    c = client()
    for app in ("rcm", "cred"):
        for f in ("admin.html", "admin.js", "home.js", "wizard.html", "wizard.js"):
            t = c.get(f"/{app}/static/{f}").text
            assert not re.search(r'''["'`]/(api/|static/|f/|admin\b)''', t), (app, f)
            assert f'/{app}/' in t, (app, f)


def test_admin_sessions_are_per_app_and_landing_signs_into_both():
    a = client()
    assert a.post("/rcm/api/admin/login", json={"password": PW}).status_code == 200
    assert a.get("/rcm/api/admin/me").status_code == 200
    assert a.get("/cred/api/admin/me").status_code == 401  # separate cookie + separate session secret
    assert a.post("/cred/api/admin/login", json={"password": PW}).status_code == 200
    assert a.get("/cred/api/admin/me").status_code == 200
    a.post("/rcm/api/admin/logout"); a.post("/cred/api/admin/logout")
    assert a.get("/rcm/api/admin/me").status_code == 401


def test_sync_tokens_are_isolated():
    c = client()
    rt, ct = RCM["SYNC_TOKEN"], CRED["SYNC_TOKEN"]
    assert c.get("/rcm/api/sync/linked", headers={"Authorization": f"Bearer {rt}"}).status_code == 200
    assert c.get("/cred/api/sync/linked", headers={"Authorization": f"Bearer {ct}"}).status_code == 200
    assert c.get("/rcm/api/sync/linked", headers={"Authorization": f"Bearer {ct}"}).status_code == 401
    assert c.get("/cred/api/sync/linked", headers={"Authorization": f"Bearer {rt}"}).status_code == 401
    assert c.get("/rcm/api/sync/migration/counts").status_code == 401


@pytest.mark.parametrize("app", ["rcm", "cred"])
def test_invite_links_carry_prefix_and_bare_links_redirect(app):
    a = client()
    assert a.post(f"/{app}/api/admin/login", json={"password": PW}).status_code == 200
    inv = a.post(f"/{app}/api/admin/invites", json={"practice": "Suite Smoke Test Clinic (TEST)", "contact_name": "Test Person",
                                                     "contact_email": "suite.smoke@example.com", "is_test": True}).json()
    try:
        assert f"/{app}/f/" in inv["link"]
        tok = inv["link"].rsplit("/", 1)[1]
        assert a.get(f"/{app}/f/{tok}").status_code == 200
        assert a.get(f"/{app}/api/f/{tok}").status_code == 200
        r = a.get(f"/f/{tok}")
        assert r.status_code == 302 and r.headers["location"] == f"/{app}/f/{tok}"
        other = "cred" if app == "rcm" else "rcm"
        assert a.get(f"/{other}/api/f/{tok}").status_code == 404  # separate databases
        # import is refused while the target has submissions
        h = {"Authorization": f"Bearer {(RCM if app == 'rcm' else CRED)['SYNC_TOKEN']}"}
        r = a.post(f"/{app}/api/sync/migration/import", headers=h, content=b"SQLite format 3\x00junk")
        assert r.status_code == 409
    finally:
        a.delete(f"/{app}/api/admin/submissions/{inv['id']}", params={"confirm": "DELETE"})
    assert a.get(f"/f/{tok}").status_code == 404


def test_import_rejects_non_sqlite():
    c = client()
    r = c.post("/rcm/api/sync/migration/import", headers={"Authorization": f"Bearer {RCM['SYNC_TOKEN']}"}, content=b"not a db")
    assert r.status_code in (400, 409)
