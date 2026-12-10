#!/usr/bin/env bash
# Local TEST server on throwaway SQLite files with random, never-printed secrets (no real data, no box secrets).
#   scripts/run_test_server.sh [port]        default 8197, files under /tmp/chs-suite-test-<port> (mode 700)
# Tests:  D=/tmp/chs-suite-test-8197; RCM_ENV=$D/rcm.env CRED_ENV=$D/cred.env BASE=http://127.0.0.1:8197 \
#         .venv/bin/python -m pytest -q --tb=no tests/
set -euo pipefail
cd "$(dirname "$0")/.."
PORT=${1:-8197}
DIR=${TEST_DIR:-/tmp/chs-suite-test-$PORT}
mkdir -p "$DIR" && chmod 700 "$DIR"
umask 077
r() { python3 -c 'import secrets;print(secrets.token_urlsafe(32))'; }
if [ ! -f "$DIR/rcm.env" ]; then
  PW=$(r)
  printf 'ADMIN_PASSWORD=%s\nSESSION_SECRET=%s\nTIN_ENC_KEY=%s\nSYNC_TOKEN=%s\n' "$PW" "$(r)" "$(r)" "$(r)" > "$DIR/rcm.env"
  printf 'ADMIN_PASSWORD=%s\nSESSION_SECRET=%s\nTIN_ENC_KEY=%s\nSYNC_TOKEN=%s\n' "$PW" "$(r)" "$(r)" "$(r)" > "$DIR/cred.env"
fi
export RCM_ENV="$DIR/rcm.env" CRED_ENV="$DIR/cred.env" RCM_DB_PATH="$DIR/rcm.db" CRED_DB_PATH="$DIR/cred.db" PORT
exec ./run_local.sh
