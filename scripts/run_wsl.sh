#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
source .venv/bin/activate
source .env
export MEDINS_DB="${MEDINS_DB:-$PWD/jobs.sqlite3}" OPENBLAS_NUM_THREADS=1
[[ ${WSL_DISTRO_NAME:-} =~ ^[A-Za-z0-9_.-]+$ ]] || exit 1
source scripts/wsl_keepalive.sh
start_wsl_keepalive "$$"
api_pid=''
worker_pid=''
cleanup() {
    if [[ -n $api_pid ]]; then kill "$api_pid" 2>/dev/null || true; fi
    if [[ -n $worker_pid ]]; then kill "$worker_pid" 2>/dev/null || true; fi
    wait || true
}
trap cleanup EXIT
trap 'exit 0' INT TERM HUP
MEDINS_API_KEY="${MEDINS_API_KEY:?missing API key}" MEDINS_CLIENT_HASHES="${MEDINS_CLIENT_HASHES:-}" \
    python -m uvicorn server.main:app --host 127.0.0.1 --port 38471 --limit-concurrency "${API_CONCURRENCY:-4}" --no-access-log &
api_pid=$!
export TASK_WORKERS PREP_WORKERS AGENT_WORKERS STD_WORKERS JOB_MAX_ATTEMPTS JOB_TIMEOUT_SECONDS
export WORKER_GRACE_SECONDS IMAGE_RETENTION_SECONDS RESULT_RETENTION_SECONDS
MINERU_TOKEN="${MINERU_TOKEN:-}" python -m server.worker &
worker_pid=$!
wait -n "$api_pid" "$worker_pid"
