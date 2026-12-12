#!/usr/bin/env bash
# Exercise the packaged FreeCAD API and independently reopen the exported solids.
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
report=${CAD_NATIVE_CONTRACT_REPORT:?set CAD_NATIVE_CONTRACT_REPORT to an output directory}
runtime=${SANDBOX_COMMAND:-docker}
image=${SANDBOX_IMAGE:?set SANDBOX_IMAGE to the built sandbox}
mkdir -p "$report"
report=$(cd "$report" && pwd)
run=("$runtime" run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges --tmpfs /tmp:rw,mode=1777,size=2g -v "$root/backend/tests:/tests:ro")
for scope in bracket vase; do
  target="$report/$scope-out"
  mkdir -p "$target"
  chmod 777 "$target"
  "${run[@]}" -v "$target:/evidence" -e CAD_USECASE_OUTPUT=/evidence -e "CAD_USECASE_ONLY=$scope" \
    --entrypoint /opt/freecad/bin/FreeCADCmd "$image" -P /opt/cad-agent -c \
    "exec(compile(open('/tests/e2e/freecad_manufacturing_use_cases.py').read(), '/tests/e2e/freecad_manufacturing_use_cases.py', 'exec'))" > "$report/$scope.log" 2>&1
  # FreeCADCmd may exit zero when an assertion aborts the interpreter script.
  grep -Fq CAD_USE_CASES_OK "$report/$scope.log" || { tail -c 4000 "$report/$scope.log" >&2; exit 1; }
done
# Repeat the manual DFM inspection through its public sandbox entry point.
mkdir -p "$report/interactive-dfm"
chmod 777 "$report/interactive-dfm"
printf '%s' analysis > "$report/analysis-mode.txt"
PYTHONPATH="$root/backend" "${CAD_CI_PYTHON:-python3}" -c \
  'from app.dfm.step_analyzer_script import STEP_ANALYSIS_SCRIPT; print(STEP_ANALYSIS_SCRIPT)' > "$report/step-analysis.py"
"${run[@]}" -v "$report/bracket-out/bracket-r4/model.step:/sandbox/input/model.step:ro" \
  -v "$report/analysis-mode.txt:/sandbox/input/mode.txt:ro" -v "$report/step-analysis.py:/sandbox/input/input.py:ro" \
  -v "$report/interactive-dfm:/sandbox/output" --entrypoint python "$image" /opt/cad-agent/executor_entry.py > "$report/interactive-dfm.log" 2>&1
"${run[@]}" -v "$report:/cases:ro" -v "$root/backend/app/dfm/default_rules.json:/rules.json:ro" \
  -e PYTHONPATH=/opt/cad-agent --entrypoint python "$image" /tests/e2e/manufacturing_exchange_contract.py /cases /rules.json \
  > "$report/exchange.log" 2>&1
grep -Fq CAD_EXCHANGE= "$report/exchange.log"
echo CAD_MANUFACTURING_USE_CASES_PASSED
