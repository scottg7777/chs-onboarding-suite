#!/usr/bin/env bash
# Runs the combined suite on http://127.0.0.1:${PORT:-8097} with SQLite files under ./var.
# Secrets come from the two legacy box folders' .secrets/admin.env files and are never printed:
#   ADMIN_PASSWORD (shared), RCM_* from rcm-onboarding, CRED_* from cred-implementation.
cd "$(dirname "$0")"
RCM_ENV=${RCM_ENV:-/workspace/rcm-onboarding/.secrets/admin.env}
CRED_ENV=${CRED_ENV:-/workspace/cred-implementation/.secrets/admin.env}
val() { grep -m1 "^$2=" "$1" | cut -d= -f2-; }
export ADMIN_PASSWORD="$(val "$RCM_ENV" ADMIN_PASSWORD)"
export RCM_SESSION_SECRET="$(val "$RCM_ENV" SESSION_SECRET)" RCM_TIN_ENC_KEY="$(val "$RCM_ENV" TIN_ENC_KEY)" RCM_SYNC_TOKEN="$(val "$RCM_ENV" SYNC_TOKEN)"
export CRED_SESSION_SECRET="$(val "$CRED_ENV" SESSION_SECRET)" CRED_ENC_KEY="$(val "$CRED_ENV" TIN_ENC_KEY)" CRED_SYNC_TOKEN="$(val "$CRED_ENV" SYNC_TOKEN)"
# Local runs use the legacy password login (the HTTP test-suite signs in with it). Production defaults to Google SSO:
# AUTH_MODE=sso with GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET / SESSION_SECRET set.
export AUTH_MODE="${AUTH_MODE:-password}"
export RCM_DB_PATH="${RCM_DB_PATH:-$PWD/var/rcm_onboarding.db}" CRED_DB_PATH="${CRED_DB_PATH:-$PWD/var/cred_implementation.db}"
exec .venv/bin/uvicorn suite.main:app --host 127.0.0.1 --port "${PORT:-8097}" --no-access-log
