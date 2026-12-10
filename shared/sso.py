"""Google sign-in (OpenID Connect) for the staff/admin side of the CHS Onboarding Suite.

AUTH_MODE=sso (default)       staff pages/APIs need a Google session; the admin password is not accepted.
AUTH_MODE=password            rollback: the previous shared ADMIN_PASSWORD login (per-app cookies) is used instead.

A session is issued only when Google's id_token (RS256 signature, iss, aud, exp and nonce all verified) has
email_verified == true, hd == an allowed domain and an e-mail address in that same domain.
Allowed domains: ALLOWED_EMAIL_DOMAINS (comma list, default drcred.com).

Env: GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, SESSION_SECRET (signs the session cookie), optional PUBLIC_BASE_URL
(otherwise RENDER_EXTERNAL_URL, otherwise the request's own base URL) used to build the redirect URI
<base>/auth/google/callback. Nothing secret is ever logged or returned.
Customer /f/ links, sync-token APIs (/api/sync/*), webhooks and /healthz never go through this module.
"""
from __future__ import annotations

import base64
import contextvars
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import time
from typing import Any
from urllib.parse import quote, urlencode

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

log = logging.getLogger("sso")

SESSION_COOKIE = "chs_sso"
TX_COOKIE = "chs_sso_tx"
SESSION_HOURS = 12
TX_SECONDS = 600
ISSUERS = frozenset({"https://accounts.google.com", "accounts.google.com"})
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
CALLBACK_PATH = "/auth/google/callback"

# Staff e-mail of the request being served (set by require_admin) so audit rows can name the person.
ADMIN_ACTOR: contextvars.ContextVar[str | None] = contextvars.ContextVar("chs_admin_actor", default=None)

router = APIRouter()


# ---- configuration (read per call so env changes and tests apply) ---------------------------------

def auth_mode() -> str:
    return "password" if os.environ.get("AUTH_MODE", "sso").strip().lower() == "password" else "sso"


def sso_enabled() -> bool:
    return auth_mode() == "sso"


def allowed_domains() -> list[str]:
    raw = os.environ.get("ALLOWED_EMAIL_DOMAINS", "") or "drcred.com"
    out = [d.strip().lower().lstrip("@") for d in raw.replace(";", ",").split(",") if d.strip()]
    return out or ["drcred.com"]


def configured() -> bool:
    return bool(os.environ.get("GOOGLE_CLIENT_ID", "").strip() and os.environ.get("GOOGLE_CLIENT_SECRET", "").strip())


_FALLBACK_SECRET = secrets.token_hex(32)


def _secret() -> bytes:
    s = os.environ.get("SESSION_SECRET", "").strip()
    return (s or _FALLBACK_SECRET).encode()   # no env secret: random per process (sessions end at restart); never guessable


def _secure(request: Request) -> bool:
    return request.url.scheme == "https" or os.environ.get("FORCE_HTTPS", "0") == "1"


def base_url(request: Request) -> str:
    b = (os.environ.get("PUBLIC_BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    return b or str(request.base_url).rstrip("/")


def redirect_uri(request: Request) -> str:
    return base_url(request) + CALLBACK_PATH


# ---- signed cookies -------------------------------------------------------------------------------

def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _pack(kind: str, data: dict) -> str:
    body = _b64(json.dumps(data, separators=(",", ":")).encode())
    sig = _b64(hmac.new(_secret(), f"{kind}.{body}".encode(), hashlib.sha256).digest())
    return f"{body}.{sig}"


def _unpack(kind: str, value: str) -> dict | None:
    try:
        body, sig = value.split(".", 1)
        want = _b64(hmac.new(_secret(), f"{kind}.{body}".encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, want):
            return None
        d = json.loads(_unb64(body))
        if not isinstance(d, dict) or int(d.get("exp", 0)) < time.time():
            return None
        return d
    except Exception:
        return None


def current_user(request: Request) -> dict | None:
    d = _unpack("session", request.cookies.get(SESSION_COOKIE, ""))
    if not d or not d.get("email"):
        return None
    return {"email": str(d["email"]), "name": str(d.get("name") or "")}


def require_user(request: Request) -> dict | None:
    """For the apps' require_admin: the signed-in staff user (also recorded as the audit actor), else None."""
    u = current_user(request)
    ADMIN_ACTOR.set(u["email"] if u else None)
    return u


def actor(default: str = "admin") -> str:
    return ADMIN_ACTOR.get() or default


def resolve_actor(a: str) -> str:
    """Audit helpers call this: the generic 'admin' actor becomes the signed-in staff e-mail when there is one."""
    return (ADMIN_ACTOR.get() or a) if a == "admin" else a


# ---- identity policy ------------------------------------------------------------------------------

def _truthy(v: Any) -> bool:
    return v is True or (isinstance(v, str) and v.strip().lower() == "true")


def evaluate_identity(claims: dict) -> tuple[bool, str]:
    """(admitted, short reason code). Never includes claim values."""
    email = str(claims.get("email") or "").strip().lower()
    if not email or email.count("@") != 1:
        return False, "no_email"
    if not _truthy(claims.get("email_verified")):
        return False, "email_not_verified"
    domain = email.split("@", 1)[1]
    if domain not in allowed_domains():
        return False, "wrong_domain"
    hd = str(claims.get("hd") or "").strip().lower()
    if not hd:
        return False, "missing_hd"
    if hd != domain:
        return False, "wrong_hosted_domain"
    return True, "ok"


# ---- Google OIDC ----------------------------------------------------------------------------------

_jwks_cache: dict[str, Any] = {"at": 0.0, "keys": []}


async def _jwks(force: bool = False) -> list[dict]:
    if force or time.time() - _jwks_cache["at"] > 3600 or not _jwks_cache["keys"]:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(JWKS_URL)
            r.raise_for_status()
            _jwks_cache.update(at=time.time(), keys=r.json().get("keys", []))
    return _jwks_cache["keys"]


async def verify_id_token(raw: str, nonce: str, client_id: str) -> dict:
    """Verifies RS256 signature (Google JWKS), iss, aud, exp and nonce; returns the claims or raises ValueError."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    try:
        h64, p64, s64 = raw.split(".")
        header = json.loads(_unb64(h64))
        claims = json.loads(_unb64(p64))
        sig = _unb64(s64)
    except Exception:
        raise ValueError("malformed id_token")
    if header.get("alg") != "RS256":
        raise ValueError("bad alg")
    key = None
    for force in (False, True):
        key = next((k for k in await _jwks(force) if k.get("kid") == header.get("kid") and k.get("kty") == "RSA"), None)
        if key:
            break
    if not key:
        raise ValueError("unknown signing key")
    pub = rsa.RSAPublicNumbers(int.from_bytes(_unb64(key["e"]), "big"), int.from_bytes(_unb64(key["n"]), "big")).public_key()
    try:
        pub.verify(sig, f"{h64}.{p64}".encode(), padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature:
        raise ValueError("bad signature")
    aud = claims.get("aud")
    if claims.get("iss") not in ISSUERS:
        raise ValueError("bad issuer")
    if aud != client_id and not (isinstance(aud, list) and client_id in aud):
        raise ValueError("bad audience")
    if int(claims.get("exp", 0)) < time.time() - 30:
        raise ValueError("expired")
    if not nonce or not hmac.compare_digest(str(claims.get("nonce") or ""), nonce):
        raise ValueError("nonce mismatch")
    return claims


async def fetch_claims(code: str, verifier: str, nonce: str, redirect: str) -> dict:
    """Exchanges the authorization code (PKCE) and returns verified id_token claims. Tests replace this."""
    cid = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(TOKEN_URL, data={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect,
                                          "client_id": cid, "client_secret": os.environ.get("GOOGLE_CLIENT_SECRET", "").strip(),
                                          "code_verifier": verifier})
    if r.status_code != 200:
        err = ""
        try:
            e = r.json().get("error")
            err = e if isinstance(e, str) and re.fullmatch(r"[a-z_]{1,40}", e) else ""
        except Exception:
            pass
        raise ValueError(f"token exchange failed {r.status_code} {err}".strip())
    idt = r.json().get("id_token")
    if not idt:
        raise ValueError("no id_token")
    return await verify_id_token(idt, nonce, cid)


# ---- pages ----------------------------------------------------------------------------------------

_PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title><meta name="robots" content="noindex"><link rel="stylesheet" href="/suite-static/sso.css"></head>
<body><main class="card">{body}</main></body></html>"""


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(_PAGE.format(title=html.escape(title), body=body), status_code=status,
                        headers={"Cache-Control": "no-store"})


def _signin_button(next_path: str = "/") -> str:
    return f'<a class="btn" href="/auth/google/login?next={quote(next_path, safe="")}">Sign in with Google</a>'


def not_configured_page() -> HTMLResponse:
    return _page("Sign-in not configured", "<h1>Sign-in not configured</h1><p>Google sign-in has not been set up for this site yet, "
                 "so staff access is locked. Ask the administrator to finish the setup.</p>", 503)


def safe_next(n: str | None) -> str:
    n = (n or "").strip()
    if not n.startswith("/") or n.startswith("//") or "\\" in n or any(ord(ch) < 32 for ch in n) or n.startswith("/auth/"):
        return "/"
    return n[:300]


def _tx_clear(resp: Response) -> None:
    resp.delete_cookie(TX_COOKIE, path="/auth")


def _fail(request: Request, status: int, msg: str) -> HTMLResponse:
    resp = _page("Sign-in failed", f'<h1>Sign-in failed</h1><p class="err">{html.escape(msg)}</p>' + _signin_button(), status)
    _tx_clear(resp)
    return resp


# ---- routes ---------------------------------------------------------------------------------------

@router.get("/auth/me", include_in_schema=False)
def auth_me(request: Request) -> dict:
    if not sso_enabled():
        return {"mode": "password"}
    u = current_user(request)
    return {"mode": "sso", "email": u["email"] if u else None, "name": u["name"] if u else None}


@router.get("/auth/google/login", include_in_schema=False)
def login(request: Request):
    if not sso_enabled():
        return RedirectResponse("/", status_code=302)
    nxt = safe_next(request.query_params.get("next"))
    if not configured():
        return not_configured_page()
    if current_user(request):
        return RedirectResponse(nxt, status_code=302)
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    challenge = _b64(hashlib.sha256(verifier.encode()).digest())
    q = {"client_id": os.environ.get("GOOGLE_CLIENT_ID", "").strip(), "redirect_uri": redirect_uri(request), "response_type": "code",
         "scope": "openid email profile", "state": state, "nonce": nonce, "code_challenge": challenge,
         "code_challenge_method": "S256", "prompt": "select_account"}
    doms = allowed_domains()
    if len(doms) == 1:
        q["hd"] = doms[0]     # hint only; the hd claim is enforced on the callback
    resp = RedirectResponse(AUTH_URL + "?" + urlencode(q), status_code=302)
    resp.set_cookie(TX_COOKIE, _pack("tx", {"s": state, "n": nonce, "v": verifier, "next": nxt, "exp": int(time.time()) + TX_SECONDS}),
                    max_age=TX_SECONDS, httponly=True, secure=_secure(request), samesite="lax", path="/auth")
    return resp


@router.get(CALLBACK_PATH, include_in_schema=False)
async def callback(request: Request):
    if not sso_enabled():
        return RedirectResponse("/", status_code=302)
    if not configured():
        return not_configured_page()
    tx = _unpack("tx", request.cookies.get(TX_COOKIE, ""))
    qp = request.query_params
    if not tx:
        return _fail(request, 400, "That sign-in attempt expired or did not start here. Please try again.")
    if not hmac.compare_digest(str(qp.get("state") or ""), str(tx.get("s") or "")) or not qp.get("state"):
        log.warning("sso callback: state mismatch")
        return _fail(request, 400, "Google sign-in could not be verified. Please try again.")
    if qp.get("error") or not qp.get("code"):
        log.warning("sso callback: provider error=%s", re.sub(r"[^a-z_]", "", str(qp.get("error") or "no_code"))[:40])
        return _fail(request, 400, "Google sign-in was not completed. Please try again.")
    try:
        claims = await fetch_claims(str(qp["code"]), str(tx["v"]), str(tx["n"]), redirect_uri(request))
    except Exception as e:
        log.warning("sso callback: token/id_token check failed: %s", str(e)[:80] if isinstance(e, ValueError) else e.__class__.__name__)
        return _fail(request, 400, "Google sign-in could not be completed. Please try again.")
    ok, why = evaluate_identity(claims)
    if not ok:
        log.warning("sso sign-in rejected: %s", why)
        resp = _page("Access denied", '<h1>Access denied</h1><p class="err">Staff access is limited to verified '
                     + html.escape(" / ".join("@" + d for d in allowed_domains()))
                     + ' Google accounts.</p>' + _signin_button() + '', 403)
        _tx_clear(resp)
        return resp
    exp = int(time.time()) + SESSION_HOURS * 3600
    resp = RedirectResponse(safe_next(tx.get("next")), status_code=302)
    resp.set_cookie(SESSION_COOKIE, _pack("session", {"email": str(claims["email"]).strip().lower(), "name": str(claims.get("name") or "")[:80],
                                                      "exp": exp}),
                    max_age=SESSION_HOURS * 3600, httponly=True, secure=_secure(request), samesite="lax", path="/")
    _tx_clear(resp)
    log.info("sso sign-in ok")
    return resp


@router.api_route("/auth/logout", methods=["GET", "POST"], include_in_schema=False)
def logout(request: Request):
    resp = _page("Signed out", "<h1>Signed out</h1><p>You have been signed out of the CHS Onboarding Suite.</p>" + _signin_button())
    resp.delete_cookie(SESSION_COOKIE, path="/")
    _tx_clear(resp)
    return resp


# ---- page gate (used by the suite dispatcher) -----------------------------------------------------

def is_admin_page(path: str) -> bool:
    p = path.rstrip("/")
    if p in ("", "/admin") or p.startswith("/admin/"):
        return True
    return any(p == pre or p.startswith(pre + "/") for pre in ("/rcm/admin", "/cred/admin"))


def page_gate(request: Request) -> Response | None:
    """In SSO mode, staff HTML pages redirect to Google sign-in when there is no valid session. None = let it through."""
    if not sso_enabled() or request.method not in ("GET", "HEAD") or not is_admin_page(request.url.path):
        return None
    if not configured():
        return not_configured_page()
    if current_user(request):
        return None
    nxt = request.url.path + (("?" + request.url.query) if request.url.query else "")
    return RedirectResponse("/auth/google/login?next=" + quote(safe_next(nxt), safe=""), status_code=302)
