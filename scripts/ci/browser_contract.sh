#!/usr/bin/env bash
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
export PYTHONPATH="$root:$root/backend"
api_port=${CAD_BROWSER_API_PORT:-18041}
web_port=${CAD_BROWSER_WEB_PORT:-18111}
export CAD_NATIVE_E2E_URL=http://127.0.0.1:$api_port
export CAD_NATIVE_E2E_WEB=http://127.0.0.1:$web_port
export CAD_API_TARGET="$CAD_NATIVE_E2E_URL"
export CAD_NATIVE_E2E_COMMAND='["python"]'
export CAD_NATIVE_E2E_PRIVATE="${RUNNER_TEMP:?}/cad-browser-private.json"
billing_private="$RUNNER_TEMP/cad-billing-private.json"
report_root=${CAD_BROWSER_REPORT_ROOT:-$root/reports}
export CAD_BROWSER_CONTRACT_REPORT="$report_root/browser-contract"
export CAD_TASK_STATE_REPORT_DIR="$report_root/browser-parameters"
export CAD_PARAMETER_REJECTION_REPORT="$report_root/browser-rejection"
export CAD_LAYOUT_REPORT_DIR="$report_root/browser-layout"
export CAD_LAYOUT_FIXTURE="$CAD_TASK_STATE_REPORT_DIR/fixture.json"
export CAD_BROWSER_FAULT_CONTRACTS=1
export CAD_MONITOR_E2E_REPORT="$report_root/browser-monitor"
export CAD_CONSTRAINT_BROWSER_REPORT="$report_root/browser-constraint-repair"
export CAD_NATIVE_PARAMETER_REPORT="$report_root/native-parameters"
export CAD_PRODUCT_BROWSER_REPORT="$report_root/browser-product"
export CAD_ACCEPTANCE_FOLLOWUP_REPORT="$report_root/browser-acceptance-followup"
export CAD_MONITOR_E2E_URL="http://127.0.0.1:${CAD_BROWSER_MONITOR_PORT:-18092}/"
export TEMPORAL_TASK_QUEUE="${CAD_CI_SCOPE:-browser-contract-${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-1}}-v1"
export TEMPORAL_AGENT_V2_TASK_QUEUE="${CAD_CI_SCOPE:-browser-contract-${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-1}}-v2"
export APP_ENVIRONMENT=test DURABLE_CONTROL_PLANE_ENABLED=true AUTH_REQUIRED=true
# Headless scenarios also exercise reconnect/reload submissions. Keep admission
# enabled with a test workload budget; production retains its configured limit.
export RATE_LIMIT_PER_MINUTE=120
export AUTH_TOKEN_SECRET="$(python -c 'import secrets;print(secrets.token_hex(32))')"
export ADMIN_PASSWORD="$(python -c 'import secrets;print(secrets.token_urlsafe(24))')"
mkdir -p "$report_root"
cd "$root/backend"
python tests/e2e/create_ci_account.py
python -m uvicorn app.main:app --host 127.0.0.1 --port "$api_port" > "$report_root/browser-api.log" 2>&1 &
api_pid=$!
python -m app.workers.workflow_worker > "$report_root/browser-worker.log" 2>&1 &
worker_pid=$!
python -m uvicorn app.monitoring:app --host 127.0.0.1 --port "${CAD_BROWSER_MONITOR_PORT:-18092}" > "$report_root/browser-monitor.log" 2>&1 &
monitor_pid=$!
(cd "$root/frontend" && exec node node_modules/vite/bin/vite.js --host 127.0.0.1 --port "$web_port") > "$report_root/browser-web.log" 2>&1 &
web_pid=$!
cleanup() {
  kill "$api_pid" "$worker_pid" "$web_pid" "$monitor_pid" 2>/dev/null || true
  wait "$api_pid" "$worker_pid" "$web_pid" "$monitor_pid" 2>/dev/null || true
  rm -f "$CAD_NATIVE_E2E_PRIVATE" "$billing_private"
}
trap cleanup EXIT
for attempt in {1..90}; do
  # This contract executes a real compiled native plan, without a Provider key.
  # Require the durable dependencies, not the unrelated LLM readiness claim.
  if python - "$CAD_NATIVE_E2E_URL/ready" <<'PYREADY'
import json, sys, urllib.request, urllib.error
try:
    try:
        response = urllib.request.urlopen(sys.argv[1])
    except urllib.error.HTTPError as response_error:
        response = response_error
    value = json.load(response)
    sys.exit(0 if value.get('durable_control_plane', {}).get('status') == 'ready' else 1)
except (OSError, ValueError):
    sys.exit(1)
PYREADY
  then
    if curl --fail --silent "$CAD_NATIVE_E2E_WEB" >/dev/null; then break; fi
  fi
  kill -0 "$api_pid" "$worker_pid" "$web_pid"
  test "$attempt" -lt 90
  sleep 1
done
group=${1:-all}
case "$group" in all|intake|delivery) ;; *) exit 2 ;; esac
if [[ $group != delivery ]]; then
  python tests/e2e/browser_contract.py
  # Billing entitlements belong to separate accounts.
  CAD_NATIVE_E2E_PRIVATE="$billing_private" python tests/e2e/create_ci_account.py
  CAD_NATIVE_E2E_PRIVATE="$billing_private" python tests/e2e/customer_billing_browser.py
  python tests/e2e/task_state_browser.py candidate
  python tests/e2e/parameter_rejection_browser.py
  python tests/e2e/workspace_layout_browser.py
  python tests/e2e/monitoring_permissions_browser.py
fi
# The incident fixture owns a worker with controlled provider proposals. Model
# jobs are claimed from this database, so no second provider runner may compete.
kill "$worker_pid"
wait "$worker_pid" || true
if [[ $group != delivery ]]; then
  python tests/e2e/constraint_failure_browser.py
  python tests/e2e/chat_acceptance_browser.py
  python tests/e2e/source_intake_browser.py
  python tests/e2e/intake_semantics_browser.py
fi
[[ $group != intake ]] || exit 0
python tests/e2e/hole_population_browser.py seed
python -m app.workers.workflow_worker >> "$report_root/browser-worker.log" 2>&1 &
worker_pid=$!
python tests/e2e/hole_population_browser.py browser
python tests/e2e/native_parameter_contract.py
"${SANDBOX_COMMAND:-docker}" run --rm --network none --read-only \
  --cap-drop ALL --security-opt no-new-privileges --tmpfs /tmp:rw,size=2g \
  -v "$CAD_NATIVE_PARAMETER_REPORT:/measurements:ro" \
  -v "$root/backend/tests/e2e:/tests:ro" --entrypoint /opt/freecad/bin/FreeCADCmd \
  "${SANDBOX_IMAGE:?SANDBOX_IMAGE required}" \
  -c "exec(compile(open('/tests/native_parameter_measurements.py').read(), '/tests/native_parameter_measurements.py', 'exec'))" \
  > "$CAD_NATIVE_PARAMETER_REPORT/kernel.log" 2>&1
grep -F 'CAD_NATIVE_PARAMETER_MEASUREMENTS=' "$CAD_NATIVE_PARAMETER_REPORT/kernel.log"
if grep -Fq 'Traceback (most recent call last)' "$CAD_NATIVE_PARAMETER_REPORT/kernel.log"; then exit 1; fi
python tests/e2e/product_acceptance_browser.py
export CAD_BROWSER_WORKER_PID="$worker_pid"
python tests/e2e/acceptance_rule_contract.py
python tests/e2e/acceptance_followup_browser.py
export CAD_DRAFT_RECONCILIATION_REPORT="$report_root/draft-reconciliation"
python tests/e2e/dfm_draft_reconciliation_browser.py

export CAD_PILOT_DIR="$report_root/work-order"
mkdir -p "$CAD_PILOT_DIR"
chmod 777 "$CAD_PILOT_DIR"
work_order_kernel() {
  "${SANDBOX_COMMAND:-docker}" run --rm --network none --read-only \
    --cap-drop ALL --security-opt no-new-privileges --tmpfs /tmp:rw,mode=1777,size=1g \
    -e PILOT_VERIFY="$1" -v "$CAD_PILOT_DIR:/pilot:rw" -v "$root/backend/tests/e2e:/tests:ro" \
    --entrypoint /opt/freecad/bin/FreeCADCmd "$SANDBOX_IMAGE" \
    -c "exec(compile(open('/tests/work_order_plate_kernel.py').read(), '/tests/work_order_plate_kernel.py', 'exec'))" \
    > "$CAD_PILOT_DIR/$2.log" 2>&1
  grep -F "$3=" "$CAD_PILOT_DIR/$2.log"
  if grep -Fq 'Traceback (most recent call last)' "$CAD_PILOT_DIR/$2.log"; then return 1; fi
}
work_order_kernel '' source PILOT_SOURCE
python tests/e2e/work_order_acceptance.py | tee "$CAD_PILOT_DIR/http.log"
work_order_kernel 1 roundtrip PILOT_ROUNDTRIP
python tests/e2e/work_order_browser.py | tee "$CAD_PILOT_DIR/browser.log"
