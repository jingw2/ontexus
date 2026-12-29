#!/usr/bin/env bash
# =============================================================================
# I-FRONTEND agent E2E harness.
#
# Starts the pinned API + Celery worker + Vite frontend against disposable
# PostgreSQL/Redis, seeds the MVP fixture (admin login + a governed Agent), runs
# the Playwright suite under frontend/src/test/e2e, and tears everything down.
# The protected marker frontend/test-results/.last-run.json is snapshotted
# before and restored after every run.
#
# Usage (from the repo root):
#   bash scripts/run_agent_e2e.sh [--no-stack] [playwright args...]
#
#   --no-stack        run Playwright without starting the stack (static/red
#                     contract runs against an already-running stack)
#   -- <spec>         e.g. `bash scripts/run_agent_e2e.sh -- agent-navigation.spec.ts`
#
# Environment overrides:
#   AGENT_E2E_API_BASE   API base (default http://localhost:8000)
#   AGENT_E2E_DB_URL     disposable PostgreSQL URL (required without --no-stack)
#   AGENT_E2E_REDIS_URL  Redis URL (default redis://localhost:6379/0)
# =============================================================================
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
FRONTEND="$ROOT/frontend"
BACKEND="$ROOT/backend"
MARKER="$FRONTEND/test-results/.last-run.json"
SNAPSHOT="$FRONTEND/src/test/e2e/fixtures/.last-run.snapshot.json"
API_BASE="${AGENT_E2E_API_BASE:-http://localhost:8000}"
REDIS_URL="${AGENT_E2E_REDIS_URL:-redis://localhost:6379/0}"

if [ -n "${AGENT_E2E_PYTHON:-}" ]; then
  PYTHON_BIN="$AGENT_E2E_PYTHON"
elif [ -x "$BACKEND/.venv/bin/python" ]; then
  PYTHON_BIN="$BACKEND/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN="$(command -v python3)"
elif command -v python >/dev/null 2>&1; then
  PYTHON_BIN="$(command -v python)"
else
  echo "[run_agent_e2e] no usable Python interpreter found" >&2
  exit 2
fi

if [ ! -x "$PYTHON_BIN" ]; then
  echo "[run_agent_e2e] Python interpreter is not executable: $PYTHON_BIN" >&2
  exit 2
fi

NO_STACK=0
PLAYWRIGHT_ARGS=()
for arg in "$@"; do
  case "$arg" in
    --no-stack) NO_STACK=1 ;;
    *) PLAYWRIGHT_ARGS+=("$arg") ;;
  esac
done

# The helper defaults to real UI login outside this harness.  Within the
# single-worker E2E harness, opt into per-context refresh-cookie rotation after
# the first genuine login; auth and business-journey specs explicitly opt out.
export AGENT_E2E_REUSE_LOGIN="${AGENT_E2E_REUSE_LOGIN:-1}"

PIDS=()
API_PID=""
WORKER_PID=""

process_alive() {
  local pid="$1"
  local state
  kill -0 "$pid" 2>/dev/null || return 1
  state="$(ps -o stat= -p "$pid" 2>/dev/null || true)"
  case "$state" in
    Z*) return 1 ;;
  esac
}

cleanup() {
  if [ "${#PIDS[@]}" -gt 0 ]; then
    for pid in "${PIDS[@]}"; do
      kill "$pid" 2>/dev/null || true
    done
  fi
  if [ -f "$SNAPSHOT" ]; then
    cp "$SNAPSHOT" "$MARKER"
    echo "[run_agent_e2e] restored $MARKER from snapshot"
  else
    rm -f "$MARKER"
  fi
}
trap cleanup EXIT

if [ -f "$MARKER" ]; then
  cp "$MARKER" "$SNAPSHOT"
  echo "[run_agent_e2e] snapshot $MARKER -> $SNAPSHOT"
fi

if [ "$NO_STACK" -eq 1 ]; then
  cd "$FRONTEND"
  if [ ${#PLAYWRIGHT_ARGS[@]} -gt 0 ]; then
    npx playwright test --config src/test/e2e/playwright.config.ts "${PLAYWRIGHT_ARGS[@]}"
  else
    npx playwright test --config src/test/e2e/playwright.config.ts
  fi
  exit $?
fi

if [ -z "${AGENT_E2E_DB_URL:-}" ]; then
  echo "AGENT_E2E_DB_URL is required for a full stack run (use --no-stack for static runs)" >&2
  exit 2
fi

echo "[run_agent_e2e] starting API on $API_BASE"
(
  cd "$BACKEND"
  exec env \
    DATABASE_URL="$AGENT_E2E_DB_URL" \
    REDIS_URL="$REDIS_URL" \
    FIRST_ADMIN_USER="${AGENT_E2E_ADMIN_USER:-admin}" \
    FIRST_ADMIN_PASSWORD="${AGENT_E2E_ADMIN_PASSWORD:-admin123}" \
    "$PYTHON_BIN" -m uvicorn app.main:app --host 127.0.0.1 --port 8000
) &
API_PID="$!"
PIDS+=("$API_PID")

echo "[run_agent_e2e] starting Celery worker"
cd "$BACKEND"
DATABASE_URL="$AGENT_E2E_DB_URL" REDIS_URL="$REDIS_URL" \
  "$PYTHON_BIN" -m celery -A app.tasks.celery_app worker --loglevel=warning --concurrency=1 &
WORKER_PID="$!"
PIDS+=("$WORKER_PID")
cd "$ROOT"

for _ in $(seq 1 60); do
  if ! process_alive "$API_PID"; then
    echo "[run_agent_e2e] API process exited before becoming healthy" >&2
    exit 1
  fi
  if ! process_alive "$WORKER_PID"; then
    echo "[run_agent_e2e] Celery worker exited before the API became healthy" >&2
    exit 1
  fi
  if curl -fsS "$API_BASE/health" >/dev/null 2>&1; then break; fi
  sleep 1
done
if ! process_alive "$API_PID"; then
  echo "[run_agent_e2e] API process exited during health checks" >&2
  exit 1
fi
curl -fsS "$API_BASE/health" >/dev/null || { echo "[run_agent_e2e] API did not become healthy" >&2; exit 1; }
echo "[run_agent_e2e] API healthy"

echo "[run_agent_e2e] seeding MVP fixture"
AGENT_E2E_API_BASE="$API_BASE" node --experimental-strip-types "$FRONTEND/src/test/e2e/fixtures/agentMvp.ts"

cd "$FRONTEND"
if [ ${#PLAYWRIGHT_ARGS[@]} -gt 0 ]; then
  npx playwright test --config src/test/e2e/playwright.config.ts "${PLAYWRIGHT_ARGS[@]}"
else
  npx playwright test --config src/test/e2e/playwright.config.ts
fi
