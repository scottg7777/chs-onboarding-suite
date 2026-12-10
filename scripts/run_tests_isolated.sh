#!/usr/bin/env bash
# Runs each test file against a freshly restarted local TEST server (scripts/run_test_server.sh), so the app's
# in-memory rate limits (e.g. 10 admin logins / 15 min) don't make later files fail. Synthetic data only; --tb=no.
#   scripts/run_tests_isolated.sh [port] [test files...]
cd "$(dirname "$0")/.."
PORT=${1:-8197}; shift || true
D=${TEST_DIR:-/tmp/chs-suite-test-$PORT}
FILES=("$@"); [ ${#FILES[@]} -eq 0 ] && FILES=(tests/test_*.py)
for f in "${FILES[@]}"; do
  pkill -f "uvicorn suite.main:app --host 127.0.0.1 --port $PORT" 2>/dev/null; sleep 1
  rm -f "$D"/cred.db "$D"/cred.db-* "$D"/rcm.db "$D"/rcm.db-*    # fresh throwaway DBs per file (test dir only)
  (nohup scripts/run_test_server.sh "$PORT" > "$D.log" 2>&1 &)
  for i in $(seq 1 30); do curl -sf "127.0.0.1:$PORT/healthz" >/dev/null && break; sleep 0.5; done
  # the DB paths point the few tests that open the DB directly at the TEST server's temp DBs (never ./var)
  r=$(RCM_ENV=$D/rcm.env CRED_ENV=$D/cred.env RCM_DB_PATH=$D/rcm.db CRED_DB_PATH=$D/cred.db BASE=http://127.0.0.1:$PORT timeout 600 .venv/bin/python -m pytest -q --tb=no -rfE -p no:cacheprovider "$f" 2>&1 | grep -E '^(FAILED|ERROR)|passed|failed|error' | grep -v Warning)
  echo "== $f"; echo "$r"
done
