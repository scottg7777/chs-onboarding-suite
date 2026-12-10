"""Google SSO for the staff/admin side (AUTH_MODE=sso default; AUTH_MODE=password = rollback).
Usage: .venv/bin/python -m pytest -q --tb=no tests/test_sso.py
In-process (Starlette TestClient over suite.main:app) on throwaway SQLite files; Google is never contacted and no real
secrets or data are used (fake client id/secret, a locally generated RSA key for the id_token signature test)."""
import base64
import glob
import json
import os
import re
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlsplit

import pytest

_TMP = tempfile.mkdtemp(prefix="chs-sso-test-")
for k, v in {"RCM_DB_PATH": f"{_TMP}/rcm.db", "CRED_DB_PATH": f"{_TMP}/cred.db", "RCM_TIN_ENC_KEY": "t" * 40, "CRED_ENC_KEY": "c" * 40,
             "RCM_SESSION_SECRET": "r" * 40, "CRED_SESSION_SECRET": "d" * 40}.items():
    os.environ.setdefault(k, v)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from starlette.testclient import TestClient  # noqa: E402

from cred_app import main as cred_main  # noqa: E402
from rcm_app import main as rcm_main  # noqa: E402
from shared import sso  # noqa: E402
from suite import main as suite_main  # noqa: E402

BASE = "https://suite.example.test"
GOOD = {"email": "Staff.Person@drcred.com", "email_verified": True, "hd": "drcred.com", "name": "Staff Person"}
SYNC = "synthetic-sync-token-for-tests"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    cred_main.db.init()
    rcm_main.db.init()
    monkeypatch.setenv("AUTH_MODE", "sso")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client.apps.googleusercontent.com")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "not-a-real-secret")
    monkeypatch.setenv("SESSION_SECRET", "unit-test-session-secret")
    monkeypatch.setenv("PUBLIC_BASE_URL", BASE)
    monkeypatch.delenv("ALLOWED_EMAIL_DOMAINS", raising=False)
    monkeypatch.setattr(cred_main, "SYNC_TOKEN", SYNC)
    monkeypatch.setattr(cred_main, "ADMIN_PASSWORD", "legacy-test-password")
    monkeypatch.setattr(rcm_main, "ADMIN_PASSWORD", "legacy-test-password")


def client():
    return TestClient(suite_main.app, base_url=BASE, follow_redirects=False)


def start(c, nxt="/cred/admin/projects"):
    r = c.get("/auth/google/login", params={"next": nxt})
    assert r.status_code == 302
    q = parse_qs(urlsplit(r.headers["location"]).query)
    return r, {k: v[0] for k, v in q.items()}


def sign_in(c, claims, monkeypatch, nxt="/cred/admin/projects"):
    r, q = start(c, nxt)

    async def fake(code, verifier, nonce, redirect):
        assert nonce == q["nonce"] and redirect == BASE + "/auth/google/callback"
        return dict(claims)
    monkeypatch.setattr(sso, "fetch_claims", fake)
    return c.get("/auth/google/callback", params={"code": "abc", "state": q["state"]})


def test_login_redirects_to_google_with_pkce_state_nonce():
    c = client()
    r, q = start(c)
    loc = r.headers["location"]
    assert loc.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert q["client_id"] == "test-client.apps.googleusercontent.com"
    assert q["redirect_uri"] == BASE + "/auth/google/callback"
    assert q["response_type"] == "code" and q["scope"] == "openid email profile" and q["hd"] == "drcred.com"
    assert q["code_challenge_method"] == "S256" and len(q["state"]) >= 24 and len(q["nonce"]) >= 24 and q["code_challenge"]
    sc = r.headers["set-cookie"].lower()
    assert "chs_sso_tx=" in sc and "httponly" in sc and "secure" in sc and "samesite=lax" in sc


def test_allowed_domain_signs_in_and_session_cookie_flags(monkeypatch):
    c = client()
    r = sign_in(c, GOOD, monkeypatch)
    assert r.status_code == 302 and r.headers["location"] == "/cred/admin/projects"
    sc = [v for k, v in r.headers.multi_items() if k == "set-cookie" and v.startswith("chs_sso=")][0].lower()
    assert "httponly" in sc and "secure" in sc and "samesite=lax" in sc and "path=/" in sc
    assert c.get("/cred/api/admin/me").json()["email"] == "staff.person@drcred.com"
    assert c.get("/rcm/api/admin/me").status_code == 200
    assert c.get("/cred/admin/projects").status_code == 200
    assert c.get("/auth/me").json()["email"] == "staff.person@drcred.com"


@pytest.mark.parametrize("claims", [
    {"email": "someone@gmail.com", "email_verified": True},                                   # wrong domain, no hd
    {"email": "someone@gmail.com", "email_verified": True, "hd": "drcred.com"},               # forged hd
    {"email": "x@drcred.com.evil.example", "email_verified": True, "hd": "drcred.com"},       # look-alike suffix
    {"email": "x@evil-drcred.com", "email_verified": True, "hd": "evil-drcred.com"},
    {"email": "x@drcred.com", "email_verified": False, "hd": "drcred.com"},                   # unverified e-mail
    {"email": "x@drcred.com", "hd": "drcred.com"},                                            # email_verified missing
    {"email": "x@drcred.com", "email_verified": True},                                        # missing hd (consumer account)
    {"email": "x@drcred.com", "email_verified": True, "hd": "other.example"},                 # hd mismatch
    {"email_verified": True, "hd": "drcred.com"},                                             # no e-mail
])
def test_denied_identities(claims, monkeypatch):
    c = client()
    r = sign_in(c, claims, monkeypatch)
    assert r.status_code == 403 and "chs_sso=" not in r.headers.get("set-cookie", "")
    assert c.get("/cred/api/admin/me").status_code == 401


def test_allowed_domains_is_configurable(monkeypatch):
    monkeypatch.setenv("ALLOWED_EMAIL_DOMAINS", "drcred.com, Example.org")
    other = {"email": "a@example.org", "email_verified": True, "hd": "example.org"}
    assert sign_in(client(), other, monkeypatch).status_code == 302
    monkeypatch.setenv("ALLOWED_EMAIL_DOMAINS", "example.org")
    assert sign_in(client(), GOOD, monkeypatch).status_code == 403


def test_callback_state_mismatch_and_missing_transaction(monkeypatch):
    c = client()
    start(c)

    async def boom(*a, **k):
        raise AssertionError("token exchange must not run")
    monkeypatch.setattr(sso, "fetch_claims", boom)
    r = c.get("/auth/google/callback", params={"code": "abc", "state": "not-the-state"})
    assert r.status_code == 400 and "chs_sso=" not in r.headers.get("set-cookie", "")
    assert client().get("/auth/google/callback", params={"code": "abc", "state": "x"}).status_code == 400   # no tx cookie
    assert c.get("/cred/api/admin/me").status_code == 401


def test_provider_error_and_failed_exchange(monkeypatch):
    c = client()
    r, q = start(c)
    assert c.get("/auth/google/callback", params={"error": "access_denied", "state": q["state"]}).status_code == 400
    r, q = start(c)

    async def bad(*a, **k):
        raise ValueError("nonce mismatch")
    monkeypatch.setattr(sso, "fetch_claims", bad)
    assert c.get("/auth/google/callback", params={"code": "abc", "state": q["state"]}).status_code == 400


def test_protected_pages_redirect_and_apis_401():
    c = client()
    for p in ("/", "/admin", "/rcm/admin", "/cred/admin", "/cred/admin/projects"):
        r = c.get(p)
        assert r.status_code == 302, p
        assert r.headers["location"].startswith("/auth/google/login?next="), p
    assert r.headers["location"] == "/auth/google/login?next=%2Fcred%2Fadmin%2Fprojects"
    assert c.get("/cred/api/admin/submissions").status_code == 401
    assert c.get("/rcm/api/admin/submissions").status_code == 401
    assert c.get("/cred/api/admin/projects").status_code == 401
    assert c.post("/cred/api/admin/login", json={"password": "legacy-test-password"}).status_code == 410
    assert c.post("/rcm/api/admin/login", json={"password": "legacy-test-password"}).status_code == 410


def test_open_routes_are_not_gated():
    c = client()
    assert c.get("/healthz").status_code == 200
    for p in ("/rcm/", "/cred/", "/robots.txt", "/suite-static/landing.js", "/cred/static/projects.js"):
        assert c.get(p).status_code == 200, p
    r = c.get("/cred/f/" + "a" * 40)          # customer private link route: never redirected to Google
    assert r.status_code != 302 or "/auth/" not in r.headers.get("location", "")
    assert c.get("/f/" + "a" * 40).status_code in (302, 404)
    assert "/auth/" not in c.get("/f/" + "a" * 40).headers.get("location", "")


def test_sync_token_and_webhook_routes_unchanged():
    c = client()
    assert c.get("/cred/api/sync/linked").status_code == 401                                    # token still required
    assert c.get("/cred/api/sync/linked", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.get("/cred/api/sync/linked", headers={"Authorization": f"Bearer {SYNC}"}).status_code == 200
    r = c.post("/cred/api/stripe/webhook", content=b"{}")
    assert r.status_code != 302 and "Please sign in" not in r.text


def test_logout_and_tampered_or_expired_cookie(monkeypatch):
    c = client()
    sign_in(c, GOOD, monkeypatch)
    assert c.get("/cred/api/admin/me").status_code == 200
    good = c.cookies.get("chs_sso")
    body, sig = good.split(".")
    for bad in (body + "." + sig[:-2] + "xx", sso._pack("session", {"email": "x@drcred.com", "exp": int(time.time()) - 5}), "garbage"):
        c2 = client()
        c2.cookies.set("chs_sso", bad)
        assert c2.get("/cred/api/admin/me").status_code == 401
    # wrong signing secret
    monkeypatch.setenv("SESSION_SECRET", "another-secret")
    assert c.get("/cred/api/admin/me").status_code == 401
    monkeypatch.setenv("SESSION_SECRET", "unit-test-session-secret")
    r = c.post("/auth/logout")
    assert r.status_code == 200 and "chs_sso=" in r.headers["set-cookie"] and "Max-Age=0" in r.headers["set-cookie"]
    c.cookies.clear()
    assert c.get("/cred/api/admin/me").status_code == 401


def test_next_is_sanitised(monkeypatch):
    for bad in ("//evil.example", "https://evil.example/", "/\\evil.example", "/auth/logout"):
        r = sign_in(client(), GOOD, monkeypatch, nxt=bad)
        assert r.headers["location"] == "/", bad


def test_not_configured_fails_closed(monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET")
    c = client()
    assert c.get("/auth/google/login").status_code == 503
    assert c.get("/cred/admin").status_code == 503
    assert c.get("/cred/api/admin/me").status_code == 401


def test_staff_email_is_the_audit_actor(monkeypatch):
    c = client()
    sign_in(c, GOOD, monkeypatch)
    r = c.post("/cred/api/admin/projects", json={"fields": {"practice_name": "Synthetic SSO Clinic"}}, headers={"X-Staff-Name": "Typed Name"})
    assert r.status_code == 200, r.text
    row = r.json()
    assert row["updated_by"] == "staff.person@drcred.com"
    assert row["audit"] and all(a["actor"] == "staff.person@drcred.com" for a in row["audit"])
    c.delete(f"/cred/api/admin/projects/{row['id']}", params={"confirm": "DELETE"})


def test_password_mode_rollback(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "password")
    c = client()
    assert c.get("/auth/me").json() == {"mode": "password"}
    assert c.get("/cred/admin").status_code == 200 and c.get("/").status_code == 200       # no Google redirect
    assert c.get("/auth/google/login").status_code == 302 and c.get("/auth/google/login").headers["location"] == "/"
    assert c.get("/cred/api/admin/me").status_code == 401
    assert c.post("/cred/api/admin/login", json={"password": "wrong"}).status_code == 401
    assert c.post("/cred/api/admin/login", json={"password": "legacy-test-password"}).status_code == 200
    assert c.get("/cred/api/admin/me").status_code == 200
    assert c.post("/rcm/api/admin/login", json={"password": "legacy-test-password"}).status_code == 200
    assert c.get("/rcm/api/admin/me").status_code == 200
    # a Google session is not accepted in password mode
    c2 = client()
    c2.cookies.set("chs_sso", sso._pack("session", {"email": "x@drcred.com", "exp": int(time.time()) + 600}))
    assert c2.get("/cred/api/admin/me").status_code == 401


# ---- id_token verification (signature, iss, aud, exp, nonce) with a locally generated key ----------------------------

def _jwt(key, claims, kid="k1", alg="RS256"):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    b = lambda d: sso._b64(json.dumps(d).encode())
    head, pay = b({"alg": alg, "kid": kid}), b(claims)
    sig = key.sign(f"{head}.{pay}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{pay}.{sso._b64(sig)}"


def _jwk(key, kid="k1"):
    n = key.public_key().public_numbers()
    i2b = lambda i: sso._b64(i.to_bytes((i.bit_length() + 7) // 8, "big"))
    return {"kty": "RSA", "kid": kid, "n": i2b(n.n), "e": i2b(n.e)}


def test_id_token_verification(monkeypatch):
    import asyncio
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    async def jwks(force=False):
        return [_jwk(key)]
    monkeypatch.setattr(sso, "_jwks", jwks)
    cid = "test-client.apps.googleusercontent.com"
    ok = {"iss": "https://accounts.google.com", "aud": cid, "exp": int(time.time()) + 300, "nonce": "N1", "email": "a@drcred.com"}
    v = lambda tok, nonce="N1": asyncio.run(sso.verify_id_token(tok, nonce, cid))
    assert v(_jwt(key, ok))["email"] == "a@drcred.com"
    for bad, why in ((_jwt(key, ok), "nonce"), (_jwt(other, ok), "sig"), (_jwt(key, {**ok, "aud": "x"}), "aud"),
                     (_jwt(key, {**ok, "iss": "https://evil.example"}), "iss"), (_jwt(key, {**ok, "exp": 1}), "exp"),
                     (_jwt(key, ok, alg="none"), "alg"), ("a.b", "malformed")):
        with pytest.raises(ValueError):
            v(bad, "WRONG" if why == "nonce" else "N1")


# ---- regression: the Projects grid JS must not touch SSO before it is declared (blank grid, 2026-12-09) ---------------



def test_static_js_does_not_use_const_before_declaration():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    files = glob.glob(os.path.join(root, "*", "static", "*.js"))
    assert files
    for f in files:
        src = open(f, encoding="utf-8").read()
        for name in ("SSO",):
            decl = re.search(r"\b(?:const|let)\s+" + name + r"\s*=", src)
            if not decl:
                continue
            # first top-level statement that reads the name (skip declarations and lines inside functions defined earlier
            # would be fine, but a top-level "NAME." call before the declaration is a temporal-dead-zone ReferenceError)
            for m in re.finditer(r"(?m)^\s{0,2}" + name + r"\s*\.", src):
                assert m.start() > decl.start(), f"{os.path.relpath(f, root)}: {name} is used before its const declaration"


def test_grid_page_and_api_succeed_with_sso_session(monkeypatch):
    c = client()
    sign_in(c, GOOD, monkeypatch)
    page = c.get("/cred/admin/projects")
    assert page.status_code == 200 and "projects.js" in page.text
    js = c.get("/cred/static/projects.js")
    assert js.status_code == 200
    r = c.get("/cred/api/admin/projects")
    assert r.status_code == 200 and isinstance(r.json().get("rows"), list)
    assert c.get("/auth/me").json()["email"] == "staff.person@drcred.com"
