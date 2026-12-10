"""CHS Onboarding Suite: one ASGI service that serves both onboarding apps.

  /            shared admin landing page (staff sign in with Google, @drcred.com only; AUTH_MODE=password = old password)
  /admin       same landing page
  /auth/...    Google sign-in (OIDC): /auth/google/login, /auth/google/callback, /auth/logout, /auth/me
  /rcm/...     RCM Onboarding   (rcm_app; wizard links /rcm/f/<token>, admin /rcm/admin, sync /rcm/api/sync/*)
  /cred/...    Credentialing Kickoff (cred_app; wizard links /cred/f/<token>, admin /cred/admin, sync /cred/api/sync/*)
  /healthz     health check for Render

Each sub-app is unchanged inside: the dispatcher strips its prefix before handing the request over, and each app adds
its own prefix to the links it generates (MOUNT_PREFIX). Each app keeps its own SQLite file on the shared disk, its own
encryption key, session secret and sync token (RCM_* / CRED_* env vars). ADMIN_PASSWORD is shared (used only when AUTH_MODE=password).
"""
from __future__ import annotations

import os

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from cred_app import intake as cred_intake, main as cred_main
from rcm_app import main as rcm_main
from shared import sso

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
FORCE_HTTPS = os.environ.get("FORCE_HTTPS", "0") == "1"
CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; "
       "font-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'")

landing = FastAPI(title="Continuant Healthcare Solutions Onboarding Suite", docs_url=None, redoc_url=None, openapi_url=None)
landing.include_router(sso.router)   # /auth/google/login, /auth/google/callback, /auth/logout, /auth/me
landing.mount("/suite-static", StaticFiles(directory=STATIC), name="suite-static")


@landing.on_event("startup")
def _startup() -> None:
    # The sub-apps never receive lifespan events through the dispatcher, so run their startup work here.
    rcm_main.db.init()
    cred_main.db.init()
    rcm_main.KB.init()
    cred_main.KB.init()
    from cred_app import genesis
    genesis.start_worker()       # outbound Genesis project push (outbox + retries)


@landing.middleware("http")
async def headers(request: Request, call_next):
    resp = await call_next(request)
    h = resp.headers
    h["Content-Security-Policy"] = CSP
    h["X-Content-Type-Options"] = "nosniff"
    h["X-Frame-Options"] = "DENY"
    h["Referrer-Policy"] = "no-referrer"
    h["X-Robots-Tag"] = "noindex, nofollow"
    h["Cache-Control"] = "no-store"
    if request.url.scheme == "https":
        h["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return resp


@landing.get("/")
@landing.get("/admin")
def home() -> FileResponse:
    return FileResponse(os.path.join(STATIC, "landing.html"), media_type="text/html")


@landing.get("/healthz")
def healthz():
    return {"ok": True}


@landing.get("/robots.txt", response_class=PlainTextResponse)
def robots() -> str:
    return "User-agent: *\nDisallow: /\n"


@landing.get("/f/{token}")
def bare_link(token: str):
    """A wizard link without its app prefix: send it to whichever app issued the token (no data is shown here).
    Records folded into a unified intake go to the deal's single onboarding link."""
    if rcm_main.TOKEN_RE.match(token or ""):
        host = rcm_main._intake_host_token(token)
        if host:
            return RedirectResponse(f"/intake/f/{host}", status_code=302)
        if rcm_main.db.one("SELECT 1 AS x FROM rcm_submissions WHERE token = ?", (token,)):
            return RedirectResponse(f"/rcm/f/{token}", status_code=302)
        r = cred_main.db.one("SELECT id FROM cred_submissions WHERE token = ?", (token,))
        if r:
            if cred_intake.by_host(r["id"]):
                return RedirectResponse(f"/intake/f/{token}", status_code=302)
            return RedirectResponse(f"/cred/f/{token}", status_code=302)
    return JSONResponse({"detail": "This link isn't valid."}, status_code=404)


@landing.get("/intake/f/{token}")
def intake_link(token: str):
    """Unified onboarding intake: ONE private link per deal (identity once, then each product sold).
    The page talks to the Credentialing Kickoff engine API (/cred/api/f/<token>)."""
    if cred_main.TOKEN_RE.match(token or ""):
        r = cred_main.db.one("SELECT id FROM cred_submissions WHERE token = ?", (token,))
        if r and cred_intake.by_host(r["id"]):
            return FileResponse(os.path.join(os.path.dirname(cred_main.__file__), "static", "intake.html"), media_type="text/html",
                                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex"})
        if r:
            return RedirectResponse(f"/cred/f/{token}", status_code=302)
        host = rcm_main._intake_host_token(token)
        if host:
            return RedirectResponse(f"/intake/f/{host}", status_code=302)
    return JSONResponse({"detail": "This link isn't valid."}, status_code=404)


MOUNTS = (("/rcm", rcm_main.app), ("/cred", cred_main.app))


async def app(scope, receive, send):
    """Top-level ASGI app: HTTPS redirect, then dispatch by prefix (prefix stripped), else the landing app."""
    if scope["type"] == "http":
        path = scope["path"]
        if FORCE_HTTPS and scope.get("scheme") == "http" and path != "/healthz":
            qs = scope.get("query_string", b"").decode("latin-1")
            host = dict(scope["headers"]).get(b"host", b"").decode("latin-1")
            await RedirectResponse(f"https://{host}{path}" + (f"?{qs}" if qs else ""), status_code=308)(scope, receive, send)
            return
        if sso.sso_enabled() and scope.get("method") in ("GET", "HEAD") and sso.is_admin_page(path):
            blocked = sso.page_gate(Request(scope))     # staff pages: no Google session -> redirect to sign-in
            if blocked is not None:
                await blocked(scope, receive, send)
                return
        for prefix, sub in MOUNTS:
            if path == prefix:
                await RedirectResponse(prefix + "/", status_code=308)(scope, receive, send)
                return
            if path.startswith(prefix + "/"):
                child = dict(scope)
                child["path"] = path[len(prefix):]
                raw = scope.get("raw_path")
                if raw and raw.startswith(prefix.encode()):
                    child["raw_path"] = raw[len(prefix):]
                await sub(child, receive, send)
                return
    await landing(scope, receive, send)
